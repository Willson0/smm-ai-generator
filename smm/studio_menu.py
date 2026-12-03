import re

from .studio import ASSET, CATALOG, MODEL_VALIDATOR, text_settings
from .voice import VOICES


LABELS = {
    "text": "Текст озвучки", "voice": "Голос", "dialogue": "Реплики диалога",
    "stability": "Стабильность голоса", "similarity_boost": "Сходство с голосом",
    "language_code": "Язык", "audio_effects": "Звуковые эффекты", "filter_preset_id": "Фильтр голоса",
    "background_noise_id": "Фоновый шум", "environment_id": "Акустика", "distance": "Расстояние до микрофона",
    "send_level": "Сила реверберации", "pan": "Положение в стерео", "style": "Стиль",
    "speed": "Скорость речи", "prompt": "Описание", "title": "Название",
    "custom_mode": "Своя настройка песни", "instrumental": "Только инструментал", "model": "Версия Suno",
    "negative_tags": "Что исключить", "vocal_gender": "Тип вокала", "style_weight": "Влияние стиля",
    "weirdness_constraint": "Экспериментальность", "audio_weight": "Влияние аудиореференса",
    "duration": "Длительность", "variety": "Разнообразие", "lyrics": "Текст песни",
    "persona_id": "Идентификатор персоны", "persona_model": "Тип персоны",
    "output_format": "Формат файла", "image_urls": "Изображения", "video_urls": "Видео",
    "audio_urls": "Аудио", "midi_urls": "MIDI", "video_url": "Исходное видео",
    "first_frame_url": "Начальный кадр", "last_frame_url": "Конечный кадр", "keyframe_urls": "Промежуточные кадры",
    "reference_image_url": "Изображение-референс", "reference_image_urls": "Изображения-референсы",
    "reference_video_urls": "Видео-референсы", "reference_audio_urls": "Аудиореференсы",
    "omni_reference_task_type": "Как использовать референс", "return_last_frame": "Сохранить последний кадр",
    "generate_audio": "Создать звук", "resolution": "Разрешение", "aspect_ratio": "Пропорции кадра",
    "web_search": "Поиск в интернете", "draft": "Черновой рендер", "nsfw_checker": "Проверка контента",
    "dynamic_range": "Динамический диапазон", "keep_original_sound": "Сохранить звук оригинала",
    "elements": "Персонажи и объекты", "name": "Имя", "tag": "Метка в описании", "description": "Описание",
    "voice_url": "Аудиообразец голоса", "voices": "Голоса персонажей", "audio_url": "Аудиофайл",
    "sound": "Создать звук", "mode": "Режим генерации", "multi_shots": "Несколько сцен",
    "multi_prompt": "Описания отдельных сцен", "kling_elements": "Персонажи и объекты",
    "element_input_urls": "Изображения объекта", "element_input_audio_urls": "Аудио объекта",
    "start_time": "Начало фрагмента", "end_time": "Конец фрагмента", "task_id": "Идентификатор задачи Kie",
    "index": "Номер результата в задаче",
}
COMMON = ("prompt", "text", "lyrics", "voice", "dialogue", "language_code", "style", "aspect_ratio",
          "duration", "resolution", "generate_audio", "sound", "instrumental", "video_url")
VALUES = {
    "true": "Вкл.", "false": "Выкл.", "ru": "Русский", "en": "Английский", "es": "Испанский", "fr": "Французский",
    "de": "Немецкий", "it": "Итальянский", "pt": "Португальский", "uk": "Украинский", "zh": "Китайский",
    "ja": "Японский", "ko": "Корейский", "ar": "Арабский", "tr": "Турецкий", "f": "Женский", "m": "Мужской",
    "adaptive": "По референсу", "auto": "Автоматически", "reference": "Ориентир", "edit": "Изменить видео",
    "std": "Стандарт", "pro": "Повышенное качество", "normal": "Обычный", "fun": "Креативный",
    "voice_persona": "Голос", "style_persona": "Стиль",
    "old_radio": "Старое радио", "robot": "Робот", "cheap_microphone": "Простой микрофон",
    "phone": "Телефон", "low_quality_phone": "Телефон, слабый сигнал", "bright_phone": "Телефон, яркий звук",
    "call_center": "Кол-центр", "cafe": "Кафе", "city": "Город", "keyboard": "Клавиатура",
    "small_room": "Малая комната", "big_room": "Большая комната", "hall": "Зал",
    "tunnel": "Тоннель", "street": "Улица", "valley": "Долина", "forest": "Лес",
    "sdr": "SDR", "hdr": "HDR", "9:16": "9:16 · вертикально", "16:9": "16:9 · горизонтально", "1:1": "1:1 · квадрат",
}
VOICE_IDS = dict(zip(CATALOG["eleven2"]["schema"]["properties"]["voice"]["enum"], VOICES, strict=True))
PAGE_SIZE = 8


def field_name(path):
    if not path:
        return "Настройки"
    field = path[-1]
    return f"Позиция {field + 1}" if isinstance(field, int) else LABELS.get(field, field)


def schema_at(schema, path):
    for key in path:
        schema = schema["items"] if isinstance(key, int) else schema["properties"][key]
    return schema


def at(data, path):
    for key in path:
        try:
            data = data[key]
        except (KeyError, IndexError, TypeError):
            return None
    return data


def write_value(inputs, path, value=None, *, remove=False):
    data = inputs
    for index, key in enumerate(path[:-1]):
        child = at(data, [key])
        if child is None:
            child = [] if isinstance(path[index + 1], int) else {}
            if isinstance(data, list) and key == len(data):
                data.append(child)
            else:
                data[key] = child
        data = child
    key = path[-1]
    if remove:
        del data[key]
        if not data and path[:-1]:
            write_value(inputs, path[:-1], remove=True)
    elif isinstance(data, list) and key == len(data):
        data.append(value)
    else:
        data[key] = value


def initial_inputs(draft):
    if "input" in draft:
        return draft["input"]
    inputs = text_settings(draft["model"], draft["text"])
    if not draft["text"]:
        inputs.pop(primary_field(draft["model"]), None)
    return inputs


def primary_field(model):
    if model == "eleven3":
        return "dialogue"
    if model == "suno":
        return "style"
    return "text" if model.startswith("eleven") else "prompt"


def add_reference_tags(model, inputs):
    prompt = inputs.get("prompt")
    if not prompt or model not in {"kling4", "kling4ref"}:
        return inputs
    fields = {"image_urls": "image", "video_urls": "video", "keyframe_urls": "keyframe"}
    tags = [f"@{prefix}_{index}" for field, prefix in fields.items()
            for index in range(1, len(inputs.get(field, [])) + 1)]
    tags.extend(f"@{field.removesuffix('_url')}" for field in ("first_frame_url", "last_frame_url") if inputs.get(field))
    for field in ("elements", "voices"):
        tags.extend("@" + item["name"] for item in inputs.get(field, []) if item.get("name"))
    missing = [tag for tag in tags if not re.search(re.escape(tag) + r"(?!\w)", prompt)]
    return {**inputs, "prompt": prompt + "\nИспользуй материалы: " + ", ".join(missing)} if missing else inputs


def value_label(value, materials, field=""):
    if value is None:
        return "выбрать"
    if isinstance(value, bool):
        return "Вкл." if value else "Выкл."
    if isinstance(value, list):
        return f"{len(value)} поз."
    if isinstance(value, dict):
        return "настроено" if value else "выбрать"
    label = str(value)
    if match := ASSET.fullmatch(label):
        slot = int(match[1]) - 1
        return materials[slot]["name"] if slot < len(materials) else "Файл отсутствует"
    if label.startswith(("https://", "http://")):
        return "По ссылке"
    if field in {"duration", "start_time", "end_time"} and label.lstrip("-").replace(".", "").isdigit():
        return "Автоматически" if label == "-1" else label + " с"
    return VOICE_IDS.get(label, VALUES.get(label, label)).replace("\n", " ")[:48]


def options_for(spec, field, model, materials):
    if "enum" in spec:
        return spec["enum"]
    if spec.get("type") == "boolean":
        return [True, False]
    if field == "voice" and model in {"eleven4", "eleven4turbo"}:
        return VOICES
    if field == "language_code" and "enum" not in spec:
        return ("ru", "en", "es", "fr", "de", "it", "pt", "uk", "zh", "ja", "ko", "ar", "tr")
    if field.endswith(("_url", "_urls")):
        kind = next((kind for kind in ("audio", "video", "image", "midi") if kind in field), None)
        if field in {"first_frame_url", "last_frame_url", "keyframe_urls", "element_input_urls"}:
            kind = "image"
        if field == "voice_url":
            kind = "audio"
        return [f"@file{i}" for i, asset in enumerate(materials, 1) if kind is None or asset["kind"] == kind]
    if spec.get("type") in {"integer", "number"}:
        presets = ([-1, 4, 5, 6, 8, 10, 15, 20, 30, 60, 120] if field == "duration" else
                   [spec.get("minimum", 0), spec.get("default"), 0.25, 0.5, 0.75, spec.get("maximum", 1)])
        check = MODEL_VALIDATOR(spec)
        return list(dict.fromkeys(value for value in presets if check.is_valid(value)))
    return []


def numeric_value(raw, spec):
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", raw):
        raise ValueError
    return int(raw) if spec["type"] == "integer" else float(raw)


def menu(draft, path, page=0, keypad=None):
    model = draft["model"]
    inputs, materials = initial_inputs(draft), draft["materials"]
    spec = schema_at(CATALOG[model]["schema"], path)
    current = at(inputs, path)
    field = next((part for part in reversed(path) if isinstance(part, str)), "")
    kind = spec.get("type")
    title = f'{CATALOG[model]["name"]} · {field_name(path)}'
    rows, entries = [], []

    if keypad is not None:
        title += f"\n\nЗначение · {keypad or '—'}"
        if "minimum" in spec and "maximum" in spec:
            title += f"\nДиапазон · {spec['minimum']}–{spec['maximum']}"
        for digits in ("123", "456", "789", "-0."):
            rows.append([(digit, ["number", path, (keypad + digit)[:16]]) for digit in digits
                         if digit != "." or kind != "integer"])
        rows.append([("Стереть знак", ["number", path, keypad[:-1]]), ("Сохранить число", ["apply", path, keypad])])
        rows.append([("Назад", ["open", path])])
        return title, rows

    if kind == "object":
        keys = list(spec["properties"])
        if not path:
            first = [key for key in COMMON if key in keys][:6]
            groups = [first, [key for key in keys if key not in first]]
            references = [key for key in keys if key.endswith(("_url", "_urls")) or key in {
                "elements", "kling_elements", "voices",
            }]
            if page == -1:
                keys, page = references, 0
                rows.append([("Основные настройки", ["open", path])])
            elif page == 0:
                keys = groups[0]
                if references:
                    rows.append([("Материалы и кадры", ["open", path, -1])])
                if groups[1]:
                    rows.append([("Все настройки", ["open", path, 1])])
            else:
                keys, page = groups[1], page - 1
                rows.append([("Основные настройки", ["open", path])])
        for key in keys:
            value = at(inputs, [*path, key])
            default = spec["properties"][key].get("default")
            label = (value_label(default, materials, key) + " (по умолчанию)" if value is None and default is not None
                     else value_label(value, materials, key))
            entries.append((f"{field_name([key])} · {label}", ["open", [*path, key]]))
    elif kind == "array":
        for index, item in enumerate(current or []):
            value = item.get("text") or item.get("name") or item.get("prompt") if isinstance(item, dict) else item
            entries.append((f"{index + 1}. {value_label(value, materials, field)}", ["open", [*path, index]]))
        if len(current or []) < spec.get("maxItems", 10000):
            rows.append([("Добавить", ["add", path])])
        if not current:
            title += "\n\nСписок пуст."
    else:
        options = options_for(spec, field, model, materials)
        entries = [(("✓ " if item == current else "") + value_label(item, materials, field), ["set", path, item])
                   for item in options]
        if kind in {"number", "integer"} and "enum" not in spec:
            rows.append([("Другое число", ["number", path, ""])])
        if kind == "string" and "enum" not in spec:
            label = "Вставить ссылку" if field.endswith(("_url", "_urls")) else "Отправить текст"
            if field == "voice":
                label = "Указать другой голос"
            rows.append([(label, ["text", path])])
            if field.endswith(("_url", "_urls")):
                title += "\n\nПришлите файл в чат, чтобы выбрать его здесь."
        if current is not None:
            title += "\n\nСейчас · " + value_label(current, materials, field)

    offset = page * PAGE_SIZE
    if len(entries) > PAGE_SIZE:
        turn = page + 1 if not path else page
        if page:
            rows.append([("Предыдущие", ["open", path, turn - 1])])
        if offset + PAGE_SIZE < len(entries):
            rows.append([("Следующие", ["open", path, turn + 1])])
    rows = [[entry] for entry in entries[offset:offset + PAGE_SIZE]] + rows
    if path:
        parent = path[:-1]
        if current is not None or (isinstance(path[-1], int) and path[-1] < len(at(inputs, parent) or [])):
            rows.append([("Убрать значение", ["remove", path])])
        back = int(not parent and path[0] not in [key for key in COMMON if key in CATALOG[model]["schema"]["properties"]][:6])
        rows.append([("Назад", ["open", parent, back])])
    return title, rows


def summary_lines(inputs, materials, path=()):
    if isinstance(inputs, dict):
        for key, value in inputs.items():
            yield from summary_lines(value, materials, (*path, key))
    elif isinstance(inputs, list):
        for index, item in enumerate(inputs):
            yield from summary_lines(item, materials, (*path, index))
    else:
        field = next((key for key in reversed(path) if isinstance(key, str)), "")
        label = " → ".join(field_name(path[:i]) for i in range(1, len(path) + 1))
        value = value_label(inputs, materials, field)
        if isinstance(inputs, str) and field in {"text", "prompt", "lyrics", "description", "style"}:
            value = inputs[:250]
        yield f"{label} · {value}"
