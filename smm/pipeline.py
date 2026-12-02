import asyncio
import logging
import shutil
import time
import traceback

from .media import edit_video, prepare_reference, social_media
from .models import MODELS, compatible, payload, voice_payload
from .providers import ProviderRejected, ServiceError, download
from .report import render


LOG = logging.getLogger(__name__)


class Pipeline:
    def __init__(self, config, storage, codex, telegram, kie, session, font):
        self.config = config
        self.storage = storage
        self.codex = codex
        self.telegram = telegram
        self.kie = kie
        self.session = session
        self.font = font

    async def serve(self):
        while True:
            self.storage.due(self.config.manager_ids)
            job = self.storage.next_job()
            if job is None:
                await asyncio.sleep(1)
                continue
            try:
                await getattr(self, job["stage"])(job)
            except ServiceError as error:
                if job["stage"] == "finish":
                    LOG.warning("Обработка результата Kie, задача %s — %s", job["id"], error)
                self.storage.move(job, "failed", error=str(error), notify=True)
            except Exception as error:
                # The exception text and locals can contain a signed media URL.
                location = " -> ".join(
                    f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(error.__traceback__)
                )
                LOG.error("Сбой на этапе %s, задача %s — %s (%s)",
                          job["stage"], job["id"], type(error).__name__, location)
                current = self.storage.get(job["id"])
                if current["stage"] == "submitting":
                    self.storage.move(current, "failed", error="Проверьте историю заданий Kie перед повторным запуском.",
                                      notify=True)
                else:
                    self.storage.move(job, "failed", error="Внутренняя ошибка на этапе обработки.", notify=True)

    def workspace(self, job):
        path = self.config.data / "work" / job["id"]
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path

    async def reference(self, job):
        data = job["data"]
        workspace = self.workspace(job)
        if data.get("file_id"):
            kind = data["file_kind"]
            source = workspace / ("upload.jpg" if kind == "image" else "upload.mp4")
            if not source.exists():
                await self.telegram.file(data["file_id"], source)
        elif data.get("source_url"):
            kind = "video"
            source = await social_media(data["source_url"], workspace)
        else:
            return "text", None, [], ""
        if source is None:
            return "text", None, [], "Видео по ссылке недоступно для скачивания. Использованы доступные веб-источники."
        try:
            prepared, frames = await prepare_reference(workspace, source, kind)
        except ServiceError:
            if data.get("file_id"):
                raise
            return "text", None, [], "Видео по ссылке не удалось подготовить. Использованы доступные веб-источники."
        return kind, prepared, frames, "Загруженное медиа" if data.get("file_id") else "Видео из публичной ссылки"

    async def research(self, job):
        data = job["data"]
        kind, reference, frames, notes = await self.reference(job)
        candidates = compatible(self.config.kie_models, kind)
        if not candidates:
            raise ServiceError("В KIE_MODELS нет модели, которая принимает такой материал.")
        previous = [
            item["data"]["idea"]["title"] for item in self.storage.recent(job["chat"], job["owner"], data.get("thread"))
            if item["id"] != job["id"] and item["stage"] == "done"
        ]
        ideas = await self.codex.research(
            {"text": data["text"], "url": data.get("source_url"), "reference": notes,
             "channel": "TikTok, Instagram Reels, YouTube Shorts"}, frames, previous
        )
        details = {"ideas": ideas, "kind": kind, "reference_name": reference.name if reference else None,
                   "reference_notes": notes, "candidates": candidates}
        if job["mode"] == "auto":
            self.storage.move(job, "prompts", idea=ideas[0], **details)
        else:
            self.storage.move(job, "pick_idea", notify=True, **details)

    async def prompts(self, job):
        data = job["data"]
        variants, models, edit = await self.codex.prompts(
            data["idea"], {"text": data["text"], "kind": data["kind"], "reference": data["reference_notes"]},
            data["candidates"]
        )
        if job["mode"] == "auto":
            self.storage.move(job, "generate", variant=variants[0], model=models[0], edit=edit)
        else:
            self.storage.move(job, "pick_prompt", notify=True, variants=variants, models=models, recommended_edit=edit)

    async def generate(self, job):
        data = job["data"]
        credits = await self.kie.credits()
        if credits < self.config.kie_min_credits:
            raise ServiceError(f"Недостаточно кредитов Kie AI. Текущий баланс — {credits}.")
        reference_url = None
        if data["reference_name"]:
            reference_url = await self.kie.upload(self.workspace(job) / data["reference_name"], job["id"])
        request = payload(data["model"]["key"], data["variant"], data["kind"], reference_url)
        if not self.storage.move(job, "submitting", request=request):
            return
        submitting = self.storage.get(job["id"])
        try:
            task_id = await self.kie.submit(request)
        except ProviderRejected as error:
            retries = data.get("submit_retries", 0)
            if error.code == 429 and retries < 3:
                self.storage.move(submitting, "generate", delay=30 * (retries + 1), submit_retries=retries + 1,
                                  request=None)
            elif error.code in {400, 401, 402, 403, 404, 422, 429}:
                self.storage.move(submitting, "failed", notify=True, error=str(error))
            else:
                self.uncertain_submission(submitting)
        except ServiceError:
            self.uncertain_submission(submitting)
        else:
            self.storage.move(submitting, "poll", delay=8, task_id=task_id, notify=True,
                              deadline=time.time() + self.config.kie_timeout_minutes * 60)

    def uncertain_submission(self, job):
        self.storage.move(
            job, "failed", notify=True,
            error="Kie не подтвердил запуск. Проверьте историю заданий Kie перед повторным запуском.",
        )

    async def poll(self, job):
        data = job["data"]
        if time.time() >= data["deadline"]:
            raise ServiceError("Истекло время ожидания Kie. Нажмите «Продолжить ожидание» для той же задачи.")
        try:
            record = await self.kie.record(data["task_id"])
        except ServiceError:
            self.storage.move(job, "poll", delay=30, notify=None)
            return
        if record["state"] == "fail":
            self.storage.move(job, "failed", notify=True, can_resume=False,
                              error=f"Kie завершил генерацию с ошибкой. {str(record.get('failMsg') or '')[:350]}")
            return
        if record["state"] == "success":
            self.storage.move(job, "finish", result_url=self.kie.result_url(record))
            return
        self.storage.move(job, "poll", delay=12, notify=None)

    async def start_voice(self, job):
        if not self.storage.move(job, "finish", voice_status="submitting"):
            return
        submitting = self.storage.get(job["id"])
        try:
            task_id = await self.kie.submit(voice_payload(submitting["data"]["variant"]["voiceover"]))
        except ServiceError:
            self.storage.move(submitting, "finish", voice_status="unavailable",
                              voice_note="Kie не подтвердил запуск русской озвучки.")
        else:
            self.storage.move(submitting, "finish", delay=3, voice_status="polling",
                              voice_task_id=task_id, voice_deadline=time.time() + 180)

    async def poll_voice(self, job, workspace):
        data = job["data"]
        if time.time() >= data["voice_deadline"]:
            self.storage.move(job, "finish", voice_status="unavailable",
                              voice_note="Истекло время ожидания русской озвучки.")
            return
        try:
            record = await self.kie.record(data["voice_task_id"])
            state = record.get("state") if isinstance(record, dict) else None
            if state == "success":
                await download(self.session, self.kie.result_url(record), workspace / "voice.mp3", 10 * 1024 * 1024)
        except ServiceError:
            self.storage.move(job, "finish", delay=12)
            return
        if state == "success":
            self.storage.move(job, "finish", voice_status="ready")
        elif state == "fail":
            self.storage.move(job, "finish", voice_status="unavailable",
                              voice_note="Kie завершил русскую озвучку с ошибкой.")
        else:
            self.storage.move(job, "finish", delay=6)

    async def finish(self, job):
        data = job["data"]
        workspace = self.workspace(job)
        original = workspace / "generated.mp4"
        if not original.exists():
            try:
                await download(self.session, data["result_url"], original, 250 * 1024 * 1024)
            except ServiceError as error:
                attempts = data.get("download_attempts", 0) + 1
                LOG.warning("Скачивание результата Kie, задача %s, попытка %s — %s", job["id"], attempts, error)
                if attempts < 3:
                    self.storage.move(job, "finish", delay=15, download_attempts=attempts)
                    return
                raise
        with_voice = False
        voice_note = data.get("voice_note", "")
        if data["variant"].get("voiceover") and data["edit"] != "mute":
            voice_status = data.get("voice_status")
            if voice_status is None:
                await self.start_voice(job)
                return
            if voice_status == "polling":
                await self.poll_voice(job, workspace)
                return
            if voice_status == "ready":
                with_voice = (workspace / "voice.mp3").is_file()
                if not with_voice:
                    voice_note = "Файл русской озвучки недоступен."
            elif voice_status == "submitting":
                voice_note = "Запуск озвучки прервался до подтверждения Kie."
        public = self.config.data / "results" / job["id"]
        public.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            video = await edit_video(workspace, public, data["variant"], data["edit"], self.font, with_voice=with_voice)
        except ServiceError as error:
            if not with_voice:
                raise
            LOG.warning("Монтаж с озвучкой, задача %s — %s", job["id"], error)
            video = await edit_video(workspace, public, data["variant"], data["edit"], self.font)
            voice_note = "Не удалось добавить русскую озвучку при монтаже."
        video["voice_note"] = voice_note
        render(job, public, video)
        self.storage.move(job, "done", notify=True, video=video)
        await asyncio.to_thread(shutil.rmtree, workspace, True)
