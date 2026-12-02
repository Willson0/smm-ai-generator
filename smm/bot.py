import asyncio
import logging
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .kie_repair import known_repair
from .media import CUT_STYLES, EDITS, silent
from .models import MODELS, duration
from .providers import ProviderRejected, ServiceError, https_url
from .storage import WAITING
from .story import DEFAULT_SCENES, TRANSITIONS


LOG = logging.getLogger(__name__)
URL_PATTERN = re.compile(r"https://[^\s<>]+", flags=re.IGNORECASE)
ID_PATTERN = re.compile(r"[0-9a-f]{32}")
MODES = {"auto": "⚡ Авто", "guided": "🎛 По шагам"}
STAGES = {
    "research": "Поиск трендов", "pick_idea": "Выбор идеи", "prompts": "Подготовка промптов",
    "pick_prompt": "Выбор промпта", "pick_model": "Выбор модели", "pick_edit": "Выбор монтажа",
    "confirm": "Подтверждение запуска", "generate": "Подготовка к генерации",
    "submitting": "Запуск в Kie AI", "poll": "Генерация в Kie AI", "finish": "Монтаж и публикация",
    "check_story": "Проверка сгенерированных сцен", "story_voice": "Озвучка по сценам",
    "repair": "Исправление запроса Kie AI", "revise": "План правок", "collect": "Сохранение сцены", "assemble": "Сборка сцен",
    "done": "Готово", "failed": "Ошибка", "cancelled": "Отменено",
}
COMMANDS = {
    "start": "Открыть главное меню", "new": "Выбрать режим для нового ролика",
    "auto": "Запустить автоматический режим", "guided": "Запустить режим по шагам",
    "story": "Создать историю из нескольких сцен", "edit": "Исправить готовый ролик",
    "jobs": "Последние задания", "schedule": "Настроить автозапуск",
    "credits": "Баланс Kie AI", "limits": "Пятичасовой лимит Codex", "id": "Показать ID Telegram",
}


def button(label, data):
    return {"text": label, "callback_data": data}


def choice(job, value):
    return f'job:{job["id"]}:{job["stage"]}:{value}'


def resume_stage(data):
    if not data.get("can_resume", True):
        return None
    if data.get("retry_stage"):
        return data["retry_stage"]
    if data.get("task_id"):
        return "poll"
    if known_repair(data.get("request") or {}, data.get("error") or ""):
        return "generate"
    return None


def summary(data):
    model = data["model"]["key"]
    variant = data["variant"]
    cut = CUT_STYLES.get(variant.get("style"))
    edit = " · ".join(filter(None, (cut, EDITS[data["edit"]])))
    shots = variant.get("shots")
    format_text = (f'{len(shots)} сцен · ≈{variant["seconds"]} с · 9:16' if shots else
                   f'{MODELS[model].name} · {duration(model, variant["seconds"])} с · 9:16')
    lines = [data["idea"]["title"], format_text, edit]
    if data["edit"] == "hook" and variant["overlay"]:
        lines.append(f'Текст на экране — {variant["overlay"]}')
    return "\n".join(lines)


class Bot:
    def __init__(self, config, storage, telegram, kie, codex=None):
        self.config = config
        self.store = storage
        self.telegram = telegram
        self.kie = kie
        self.codex = codex

    async def start(self):
        await self.telegram.call("getMe")
        await self.telegram.call("setMyCommands", commands=[
            {"command": command, "description": description} for command, description in COMMANDS.items()
        ])
        if (await self.telegram.call("getWebhookInfo")).get("url"):
            raise ServiceError("У бота настроен webhook. Удалите его перед запуском long polling.")
        if not self.config.manager_ids:
            LOG.info("Список MANAGER_IDS пуст. Узнайте свой ID командой /id и добавьте его в .env.")

    async def poll(self):
        while True:
            try:
                updates = await self.telegram.call(
                    "getUpdates", offset=self.store.setting("offset", 0), timeout=28,
                    allowed_updates=["message", "callback_query"],
                )
                for update in updates:
                    try:
                        await self.update(update)
                    except ServiceError as error:
                        LOG.warning("%s", str(error))
                        await asyncio.sleep(2)
                        break
                    except Exception:
                        LOG.exception("Ошибка обработки Telegram update %s", update["update_id"])
                    self.store.put("offset", update["update_id"] + 1)
            except ServiceError as error:
                LOG.warning("%s", str(error))
                await asyncio.sleep(5)

    async def update(self, update):
        if "callback_query" in update:
            await self.callback(update["callback_query"], update["update_id"])
            return
        message = update.get("message", {})
        sender = message.get("from", {}).get("id")
        if not sender:
            return
        chat = message["chat"]["id"]
        thread = message.get("message_thread_id") if message.get("is_topic_message") else None
        text = message.get("text", "").strip()
        head, _, arg = text.partition(" ")
        command = head.split("@", 1)[0].lower() if head.startswith("/") else ""
        if command == "/id":
            await self.telegram.send(chat, f"Ваш ID — {sender}\nID чата — {chat}", thread=thread)
            return
        if sender not in self.config.manager_ids:
            if command == "/start":
                await self.telegram.send(chat, "Доступ открывается по ID пользователя. Узнайте его командой /id.", thread=thread)
            return
        key = f"{chat}:{sender}:{thread or 0}"
        if command in {"/start", "/new"}:
            await self.menu(chat, thread)
        elif command in {"/auto", "/guided"}:
            mode = command[1:]
            self.store.put(f"mode:{key}", mode)
            await self.enqueue(chat, sender, mode, self.text_brief(arg, thread), update["update_id"])
        elif command == "/story":
            count, _, subject = arg.strip().partition(" ")
            maximum = getattr(self.config, "max_scenes", DEFAULT_SCENES)
            brief = self.text_brief(arg, thread)
            brief["requested_scenes"] = min(3, maximum)
            if count.isascii() and count.isdigit():
                if len(count) != 1 or not 1 <= int(count) <= maximum:
                    await self.telegram.send(chat, f"Доступно от 1 до {maximum} сцен.", thread=thread)
                    return
                brief = self.text_brief(subject, thread)
                brief["requested_scenes"] = int(count)
            await self.enqueue(chat, sender, "auto", brief, update["update_id"])
        elif command == "/edit":
            prefix, _, instruction = arg.strip().partition(" ")
            await self.request_edit(chat, sender, thread, key, prefix, instruction, update["update_id"])
        elif command == "/jobs":
            await self.jobs(chat, sender, thread)
        elif command == "/limits":
            await self.send_limits(chat, thread)
        elif command == "/credits":
            try:
                credits = await self.kie.credits()
                await self.telegram.send(chat, f"Баланс Kie AI — {credits} кредитов.", thread=thread)
            except ServiceError as error:
                await self.telegram.send(chat, str(error), thread=thread)
        elif command == "/schedule":
            await self.schedule(chat, sender, thread, key, arg)
        elif command:
            await self.menu(chat, thread)
        else:
            pending = self.store.setting(f"edit:{key}")
            if pending and text:
                await self.request_edit(chat, sender, thread, key, pending, text, update["update_id"])
                return
            brief = await self.brief(message, thread)
            if brief:
                mode = self.store.setting(f"mode:{key}")
                if mode:
                    await self.enqueue(chat, sender, mode, brief, update["update_id"])
                else:
                    self.store.put(f"draft:{key}", brief)
                    await self.telegram.send(chat, "Материал получен. Как подготовить ролик?", self.mode_rows("draft"), thread)

    async def limits_message(self, *, show_errors=False):
        try:
            window = await self.codex.limits()
            if window is None:
                return "Codex не сообщил пятичасовое окно для этого аккаунта." if show_errors else None
            used = min(100, max(0, window["usedPercent"]))
            message = f"Лимит Codex за 5 часов · использовано {used:g}% · осталось {100 - used:g}%."
            if window.get("resetsAt"):
                message += f"\nСброс — {self.time(window['resetsAt'])}."
            return message
        except (ServiceError, KeyError, TypeError, ValueError):
            return "Не удалось получить лимиты Codex. Проверьте авторизацию и сетевой доступ." if show_errors else None

    async def send_limits(self, chat, thread):
        await self.telegram.send(chat, await self.limits_message(show_errors=True), thread=thread)

    @staticmethod
    def text_brief(text, thread):
        data = {"text": text.strip()[:5000], "thread": thread}
        match = URL_PATTERN.search(data["text"])
        if match:
            source = match.group().rstrip(".,;:!?)]}")
            if https_url(source):
                data["source_url"] = source
        return data

    async def brief(self, message, thread):
        data = self.text_brief(message.get("text") or message.get("caption") or "", thread)
        if message.get("photo"):
            media, kind = message["photo"][-1], "image"
        elif message.get("video") or message.get("animation"):
            media, kind = message.get("video") or message["animation"], "video"
        else:
            media = message.get("document")
            mime = (media or {}).get("mime_type", "")
            kind = "video" if mime.startswith("video/") else "image" if mime.startswith("image/") else None
        if media and kind:
            maximum = 20 if self.config.telegram_base == "https://api.telegram.org" else 100
            if (media.get("file_size") or 0) > maximum * 1024 * 1024:
                await self.telegram.send(
                    message["chat"]["id"], f"Файл больше {maximum} МБ. Пришлите короткий фрагмент или публичную ссылку.",
                    thread=thread,
                )
                return None
            data.update(file_id=media["file_id"], file_kind=kind, filename=media.get("file_name") or "Telegram")
        if media and not kind:
            await self.telegram.send(message["chat"]["id"], "Пришлите видео MP4/MOV, фото, ссылку или текст идеи.", thread=thread)
            return None
        return data if data["text"] or data.get("file_id") else None

    @staticmethod
    def mode_rows(action):
        return [[button(label, f"{action}:{mode}") for mode, label in MODES.items()]]

    async def menu(self, chat, thread):
        await self.telegram.send(
            chat, "Как подготовить следующий ролик?\n\n"
            "⚡ Авто — от поиска тренда до готового MP4.\n"
            "🎛 По шагам — выберите идею, промпт, модель и монтаж.\n\n"
            "Пришлите идею, ссылку на тренд, видео или фото. Можно начать с поиска без исходников.",
            self.mode_rows("mode"), thread,
        )

    async def request_edit(self, chat, owner, thread, key, prefix, instruction, update_id):
        if not re.fullmatch(r"[0-9a-f]{8,32}", prefix):
            await self.telegram.send(chat, "Откройте готовый ролик через /jobs и нажмите «Исправить ролик» "
                                    "или отправьте /edit ID что изменить.", thread=thread)
            return
        parent = self.store.completed(prefix, chat, owner, thread)
        if not parent:
            await self.telegram.send(chat, "Готовый ролик с этим ID здесь не найден.", thread=thread)
            return
        if not instruction.strip():
            self.store.put(f"edit:{key}", parent["id"])
            await self.telegram.send(chat, "Напишите правку одним сообщением. Например: убери первую плашку, "
                                    "оставь звук и сократи вторую сцену на секунду.", thread=thread)
            return
        brief = {"text": instruction.strip()[:5000], "thread": thread, "parent_id": parent["id"]}
        with self.store.transaction():
            job = self.store.insert(chat, owner, parent["mode"], brief, update_id)
            self.store.set(f"edit:{key}", None)
        await self.announce(job)

    async def enqueue(self, chat, owner, mode, brief, update_id=None):
        job = self.store.create(chat, owner, mode, brief, update_id)
        await self.announce(job)

    async def announce(self, job):
        label = f'{MODES[job["mode"]]} · {job["id"][:8]}'
        message = ("Codex готовит правку по сохранённым сценам." if job["data"].get("parent_id")
                   else "Codex ищет идеи и проверяет источники.")
        await self.telegram.send(
            job["chat"], f"{label}\nЗадание принято. {message}",
            [[button("Отменить", choice(job, "cancel"))]], job["data"].get("thread"),
        )

    async def callback(self, query, update_id):
        sender = query["from"]["id"]
        message = query.get("message")
        if sender not in self.config.manager_ids or not message:
            await self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text="Нет доступа.")
            return
        chat = message["chat"]["id"]
        thread = message.get("message_thread_id") if message.get("is_topic_message") else None
        values = query.get("data", "").split(":")
        if len(values) == 2 and values[0] in {"mode", "draft", "blank"} and values[1] in MODES:
            await self.telegram.call("answerCallbackQuery", callback_query_id=query["id"])
            action, mode = values
            key = f"{chat}:{sender}:{thread or 0}"
            self.store.put(f"mode:{key}", mode)
            if action == "draft":
                with self.store.transaction():
                    draft = self.store.setting(f"draft:{key}")
                    job = self.store.insert(chat, sender, mode, draft, update_id) if draft else None
                    self.store.set(f"draft:{key}", None)
                if job:
                    await self.announce(job)
            elif action == "blank":
                await self.enqueue(chat, sender, mode, {"text": "", "thread": thread}, update_id)
            else:
                await self.telegram.send(
                    chat, f"{MODES[mode]}\nПришлите текст, ссылку, фото или видео.",
                    [[button("Найти тренд с нуля", f"blank:{mode}")]], thread,
                )
            return
        if len(values) == 4 and values[0] == "job" and ID_PATTERN.fullmatch(values[1]):
            job = self.store.get(values[1])
            if job and job["chat"] == chat and job["owner"] == sender:
                if values[3] == "limits" and job["stage"] == "done":
                    await self.telegram.call("answerCallbackQuery", callback_query_id=query["id"])
                    await self.send_limits(chat, thread)
                    return
                if values[3] == "edit" and job["stage"] == "done" and job["data"].get("thread") == thread:
                    await self.telegram.call("answerCallbackQuery", callback_query_id=query["id"])
                    key = f"{chat}:{sender}:{thread or 0}"
                    await self.request_edit(chat, sender, thread, key, job["id"], "", update_id)
                    return
                reply = self.select(job, values[2], values[3])
                await self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text=reply)
                if values[3] == "open":
                    await self.show(job)
                elif reply == "Выбор сохранён":
                    try:
                        await self.telegram.call("editMessageReplyMarkup", chat_id=chat, message_id=message["message_id"],
                                                 reply_markup={"inline_keyboard": []})
                    except ServiceError:
                        pass
                return
        await self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text="Кнопка недоступна.")

    def select(self, job, expected, value):
        stage, data = job["stage"], job["data"]
        if value == "open":
            return "Текущий статус"
        if value == "cancel":
            if stage in WAITING or stage in {"research", "prompts", "revise", "generate", "repair"}:
                self.store.move(job, "cancelled", notify=True)
                return "Выбор сохранён"
            return "Отмена доступна до отправки задания в Kie."
        if stage != expected:
            return "Этот этап уже пройден. Откройте /jobs."
        if stage == "failed" and value == "resume":
            target = resume_stage(data)
            if target:
                self.store.move(job, target, deadline=time.time() + self.config.kie_timeout_minutes * 60,
                                download_attempts=0, retry_stage=None, notify=True)
                return "Выбор сохранён"
        if stage == "confirm" and value == "run":
            self.store.move(job, "generate")
            return "Выбор сохранён"
        if value.isascii() and value.isdigit() and len(value) == 1:
            index = int(value)
            if stage == "pick_edit":
                available = self.edits(data)
                if index < len(available):
                    edit, style = available[index]
                    variant = {**data["variant"], "style": style} if style else data["variant"]
                    self.store.move(job, "confirm", notify=True, edit=edit, variant=variant)
                    return "Выбор сохранён"
            options = {
                "pick_idea": ("ideas", "prompts", "idea"),
                "pick_prompt": ("variants", "pick_model", "variant"),
                "pick_model": ("models", "pick_edit", "model"),
            }
            if stage in options:
                field, target, key = options[stage]
                if index < len(data[field]):
                    self.store.move(job, target, notify=target in WAITING, **{key: data[field][index]})
                    return "Выбор сохранён"
        return "Выберите один из доступных вариантов."

    @staticmethod
    def edits(data):
        recommended = data["recommended_edit"]
        style = data["variant"].get("style")
        if not style:
            return [(edit, None) for edit in (recommended, *(key for key in EDITS if key != recommended))]
        recommended_option = (recommended, style)
        options = [*(("hook", cut) for cut in CUT_STYLES), ("clean", style), ("mute", style)]
        return [recommended_option, *(option for option in options if option != recommended_option)]

    async def jobs(self, chat, owner, thread):
        jobs = self.store.recent(chat, owner, thread)
        if not jobs:
            await self.telegram.send(chat, "В этом чате ещё нет заданий. Начните через /new.", thread=thread)
            return
        rows = []
        for job in jobs:
            idea = job["data"].get("idea", {})
            rows.append([button(f'{STAGES[job["stage"]]} · {idea.get("title", job["id"][:8])}'[:62], choice(job, "open"))])
        await self.telegram.send(chat, "Последние ролики", rows, thread)

    async def schedule(self, chat, owner, thread, key, arg):
        schedules = self.store.setting("schedules", {})
        existing = schedules.get(key)
        hours, _, brief = arg.strip().partition(" ")
        if hours == "off":
            schedules.pop(key, None)
            self.store.put("schedules", schedules)
            response = "Автозапуск выключен."
        elif hours.isascii() and hours.isdigit() and len(hours) <= 3 and 6 <= int(hours) <= 168:
            interval = int(hours)
            eta = time.time() + interval * 3600
            schedules[key] = {"chat": chat, "owner": owner, "thread": thread, "hours": interval,
                              "next": eta, "brief": self.text_brief(brief, thread)}
            self.store.put("schedules", schedules)
            response = f"Автозапуск каждые {interval} ч. Первый запуск — {self.time(eta)}."
        else:
            response = ("/schedule 24 идеи для кофейни — новый ролик каждые 24 ч.\n"
                        "/schedule off — выключить. Доступный интервал — от 6 до 168 ч.")
            if existing:
                response += f'\nСейчас каждые {existing["hours"]} ч. Следующий запуск — {self.time(existing["next"])}.'
        await self.telegram.send(chat, response, thread=thread)

    @staticmethod
    def time(timestamp):
        return datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Yekaterinburg")).strftime("%d.%m %H:%M (ЕКБ)")

    async def notify(self):
        while True:
            job = self.store.notification()
            if not job:
                await asyncio.sleep(0.7)
                continue
            try:
                await self.show(job)
            except ProviderRejected as error:
                if error.code in {400, 403}:
                    self.store.notified(job)
                LOG.warning("Уведомление %s не доставлено. %s", job["id"], error)
                await asyncio.sleep(4)
                continue
            except ServiceError as error:
                LOG.warning("%s", error)
                await asyncio.sleep(4)
                continue
            self.store.notified(job)

    async def show(self, job):
        stage, data = job["stage"], job["data"]
        title = f'{STAGES[stage]} · {job["id"][:8]}'
        values = []
        rows = []
        if stage == "pick_idea":
            for index, idea in enumerate(data["ideas"], 1):
                source = idea["sources"][0]["url"][:220] if idea["sources"] else "Свежий источник не подтверждён"
                values.append(f'{index}. {idea["title"]}\n{idea["concept"]}\n{source}')
                rows.append([button(f'{index}. {idea["title"]}', choice(job, str(index - 1)))])
            if data["reference_notes"]:
                values.insert(0, data["reference_notes"])
        elif stage == "pick_prompt":
            for index, variant in enumerate(data["variants"], 1):
                values.append(f'{index}. {variant["label"]} · {variant["seconds"]} с\n'
                              f'{variant["prompt"][:450]}' + (f'\nОзвучка — {variant["voiceover"]}' if variant.get("voiceover") else ""))
                if variant.get("shots"):
                    scenes = " → ".join(shot.get("beat") or shot["title"] for shot in variant["shots"])
                    values.append(scenes[:500])
                rows.append([button(f'{index}. {variant["label"]}', choice(job, str(index - 1)))])
        elif stage == "pick_model":
            for index, entry in enumerate(data["models"]):
                key = entry["key"]
                label = f'{MODELS[key].name} · {duration(key, data["variant"]["seconds"])} с'
                values.append(f'{label}\n{entry["reason"]}')
                rows.append([button(("★ " if not index else "") + label, choice(job, str(index)))])
        elif stage == "pick_edit":
            for index, (edit, style) in enumerate(self.edits(data)):
                label = CUT_STYLES[style] if edit == "hook" and style else EDITS[edit]
                rows.append([button(("★ " if not index else "") + label, choice(job, str(index)))])
        elif stage == "confirm":
            values.append(summary(data))
            if data.get("revision_note"):
                values.append(data["revision_note"])
            shots = data["variant"].get("shots")
            if shots:
                paid = sum(shot.get("action") != "keep" for shot in shots)
                values.append(f"Новых видеозаданий Kie AI — {paid}.")
                values.extend(f"{number + 1}. {shot['title']} · {TRANSITIONS[shot['join']]}"
                              for number, shot in enumerate(shots))
            else:
                values.append("При запуске Kie AI спишет кредиты.")
            has_lines = data["variant"].get("voiceover") or any(shot.get("narration") for shot in shots or [])
            if has_lines and not silent(data["variant"], data["edit"]):
                values.append("Если понадобится новая озвучка, бот создаст отдельное задание Kie AI.")
            rows.append([button("Запустить генерацию", choice(job, "run"))])
        elif stage == "repair":
            values.append(f'Сцена {data.get("scene_index", 1)}. Исправляю причину отказа и повторяю отправку.')
        elif stage == "poll":
            model = data.get("active_model", data["model"]["key"])
            shots = data["variant"].get("shots")
            if shots:
                values.append(f'Сцена {data.get("scene_index", 1)} из {len(shots)}')
            values.append(f'{MODELS[model].name} · задача Kie {data["task_id"]}')
        elif stage == "done":
            url = f'{self.config.public_url}/r/{job["id"]}/'
            note = data.get("reference_notes", "")
            values.extend((summary(data), f'{data["video"]["seconds"]:g} с · {data["video"]["bytes"] / 2**20:.1f} МБ', url))
            if data["video"].get("voice_note"):
                values.append(data["video"]["voice_note"])
            if note.startswith("Видео по ссылке"):
                values.append(note)
            if self.config.public_url.startswith("https://"):
                rows.append([{"text": "Открыть ролик и промпт", "url": url}])
            values.extend(data.get("story_review_notes", [])[:2])
            rows.append([button("Исправить ролик", choice(job, "edit"))])
            if self.codex:
                limits = await self.limits_message()
                if limits:
                    values.append(limits)
                rows.append([button("Лимит Codex", choice(job, "limits"))])
        elif stage == "failed":
            values.append(data.get("error", "Проверьте /jobs."))
            if resume_stage(data):
                rows.append([button("Продолжить обработку", choice(job, "resume"))])
        if stage in WAITING or stage in {"research", "prompts", "revise", "generate", "repair"}:
            rows.append([button("Отменить", choice(job, "cancel"))])
        await self.telegram.send(job["chat"], "\n\n".join([title, *values]), rows, data.get("thread"))
