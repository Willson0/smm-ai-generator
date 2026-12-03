import json
import re
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError, validators

from .providers import ServiceError, https_url


CATALOG = json.loads(Path(__file__).with_name("studio_catalog.json").read_text(encoding="utf-8"))
STUDIO_MODES = {"audio": "Генерация аудио", "video": "Генерация видео", "montage": "Монтаж по промпту"}
DEFAULT_STUDIO_MODEL = {"audio": "eleven4", "video": "seedance25"}
ASSET = re.compile(r"@file([1-9][0-9]?)\Z")
MAX_MATERIALS = 15
MAX_SETTINGS_BYTES = 128 * 1024
MATERIAL_FORMATS = {
    "image/jpeg": ("image", ".jpg"), "image/png": ("image", ".png"), "image/webp": ("image", ".webp"),
    "video/mp4": ("video", ".mp4"), "video/quicktime": ("video", ".mov"), "video/webm": ("video", ".webm"),
    "video/x-matroska": ("video", ".mkv"), "audio/mpeg": ("audio", ".mp3"), "audio/wav": ("audio", ".wav"),
    "audio/x-wav": ("audio", ".wav"), "audio/mp4": ("audio", ".m4a"), "audio/aac": ("audio", ".aac"),
    "audio/ogg": ("audio", ".ogg"), "audio/flac": ("audio", ".flac"), "audio/midi": ("midi", ".mid"),
}
EXTENSIONS = {suffix: mime for mime, (_, suffix) in MATERIAL_FORMATS.items()}
EXTENSIONS.update({".jpeg": "image/jpeg", ".midi": "audio/midi", ".opus": "audio/ogg"})


def decimal_multiple(validator, step, value, _schema):
    if validator.is_type(value, "number") and Decimal(str(value)) % Decimal(str(step)):
        yield ValidationError(f"Value must be a multiple of {step}")


MODEL_VALIDATOR = validators.extend(Draft202012Validator, {"multipleOf": decimal_multiple})


def telegram_material(message):
    if message.get("photo"):
        media, mime = message["photo"][-1], "image/jpeg"
    else:
        media = next((message[key] for key in ("video", "animation", "audio", "voice", "document") if message.get(key)), None)
        if not media:
            return None
        mime = media.get("mime_type") or ""
        if mime not in MATERIAL_FORMATS:
            extension = Path(media.get("file_name") or "").suffix.lower()
            mime = EXTENSIONS.get(extension) or (
                "video/mp4" if message.get("video") or message.get("animation") else "audio/ogg" if message.get("voice") else "")
    if mime not in MATERIAL_FORMATS:
        raise ServiceError("Этот файл не поддерживается. Пришлите фото, видео или аудио.")
    kind, suffix = MATERIAL_FORMATS[mime]
    return {"id": media["file_id"], "name": (media.get("file_name") or kind + suffix)[:120],
            "size": media.get("file_size", 0), "mime": mime, "kind": kind, "suffix": suffix}


def map_strings(value, transform, field=""):
    if isinstance(value, dict):
        return {key: map_strings(item, transform, key) for key, item in value.items()}
    if isinstance(value, list):
        return [map_strings(item, transform, field) for item in value]
    return transform(value, field) if isinstance(value, str) else value


def settings_json(value):
    try:
        # Reject NaN and Infinity so a request remains valid after persistence and submission.
        parsed = json.loads(value)
        json.dumps(parsed, allow_nan=False)
    except (ValueError, RecursionError):
        raise ServiceError("Нужен корректный JSON-объект с параметрами модели.") from None
    if not isinstance(parsed, dict):
        raise ServiceError("Пришлите JSON-объект с параметрами модели.")
    return parsed


def text_settings(model, value):
    if model in {"eleven4", "eleven4turbo"}:
        return {"text": value, "voice": "Sarah", "language_code": "ru"}
    if model == "eleven2":
        return {"text": value, "voice": "EXAVITQu4vr4xnSDxMaL", "language_code": "ru"}
    if model == "eleven3":
        return {"dialogue": [{"text": value, "voice": "EXAVITQu4vr4xnSDxMaL"}], "language_code": "ru"}
    if model == "suno":
        return {"custom_mode": True, "instrumental": True, "model": "V6", "title": "Инструментал", "style": value}
    if model == "kling":
        return {"prompt": value, "aspect_ratio": "9:16", "sound": True, "duration": "5", "mode": "std", "multi_shots": False}
    fields = CATALOG[model]["schema"]["properties"]
    inputs = {"prompt": value}
    if "9:16" in fields.get("aspect_ratio", {}).get("enum", []):
        inputs["aspect_ratio"] = "9:16"
    return inputs


def quick_references(model, inputs, materials):
    grouped = {kind: [f"@file{index}" for index, asset in enumerate(materials, 1) if asset["kind"] == kind]
               for kind in ("image", "video", "audio", "midi")}
    fields = CATALOG[model]["schema"]["properties"]
    for kind, group in grouped.items():
        if not group:
            continue
        field = next((candidate for candidate in (f"reference_{kind}_urls", f"{kind}_urls", f"{kind}_url")
                      if candidate in fields), None)
        if field and field.endswith("_urls"):
            inputs[field] = group
        elif field and len(group) == 1:
            inputs[field] = group[0]
        elif model == "kling4" and kind == "image" and len(group) <= 2:
            inputs["first_frame_url"] = group[0]
            inputs["prompt"] = f"Start from @first_frame. {inputs['prompt']}"
            if len(group) == 2:
                inputs["last_frame_url"] = group[1]
                inputs["prompt"] += " End on @last_frame."
        else:
            raise ServiceError("Этой модели нужны другие референсы. Выберите модель или задайте привязки через /params.")
        if model == "kling4ref":
            tags = ", ".join(f"@{kind}_{index}" for index in range(1, len(group) + 1))
            inputs["prompt"] += f" References: {tags}."
    return inputs


def validation_message(error):
    field = ".".join(map(str, error.absolute_path)) or "параметры запроса"
    if error.validator == "required":
        missing = [key for key in error.validator_value if key not in error.instance]
        return f"{field} — заполните {', '.join(missing)}."
    if error.validator == "additionalProperties":
        known = error.schema.get("properties", {})
        return f"{field} — неизвестные поля: {', '.join(sorted(set(error.instance) - set(known)))[:160]}."
    if error.validator == "enum":
        return f"{field} — допустимые значения: {', '.join(map(str, error.validator_value))[:300]}."
    if error.validator in {"maxLength", "minLength", "maximum", "minimum", "maxItems", "minItems", "type", "multipleOf"}:
        label = {"type": "тип", "maxLength": "максимум символов", "minLength": "минимум символов",
                 "maximum": "максимум", "minimum": "минимум", "maxItems": "максимум элементов",
                 "minItems": "минимум элементов", "multipleOf": "шаг"}[error.validator]
        return f"{field} — {label}: {error.validator_value}."
    return f"{field} — проверьте сочетание параметров в документации модели."


def request_for(model, inputs, materials, uploads=None):
    entry = CATALOG[model]
    schema = entry["schema"]

    def substitute(value, field):
        reference = ASSET.fullmatch(value) if field.endswith(("_url", "_urls")) else None
        if reference:
            slot = int(reference[1])
            if slot > len(materials):
                raise ServiceError(f"Файл {value} ещё не загружен.")
            return uploads[str(slot)] if uploads is not None else f"https://example.org/studio-file/{slot}"
        return value

    expanded = map_strings(inputs, substitute)
    error = next(MODEL_VALIDATOR(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
                 .iter_errors(expanded), None)
    if error:
        raise ServiceError(validation_message(error))
    if model in {"eleven4", "eleven4turbo"} and not (inputs.get("dialogue") or (inputs.get("text") and inputs.get("voice"))):
        raise ServiceError("Для одной реплики укажите text и voice. Для диалога заполните dialogue.")
    if model in {"seedance25", "seedance25flash"} and (inputs.get("first_frame_url") or inputs.get("last_frame_url")):
        if inputs.get("aspect_ratio", "adaptive") != "adaptive":
            raise ServiceError("Для первого или последнего кадра Seedance 2.5 установите aspect_ratio: adaptive.")
        expanded.setdefault("aspect_ratio", "adaptive")
    return {"model": entry["model"], "input": expanded}


def uploaded_slots(inputs):
    slots = set()

    def collect(value, field):
        if field.endswith(("_url", "_urls")) and (match := ASSET.fullmatch(value)):
            slots.add(int(match[1]))
        return value

    map_strings(inputs, collect)
    return sorted(slots)


def parameter_lines(schema, prefix=""):
    required = schema.get("required", [])
    for name, spec in schema.get("properties", {}).items():
        key = f"{prefix}{name}"
        options = spec.get("enum")
        label = " / ".join(map(str, options)) if options else spec.get("type", "см. документацию")
        if "minimum" in spec and "maximum" in spec:
            label = f"{label} {spec['minimum']}–{spec['maximum']}"
        if "default" in spec and not isinstance(spec["default"], (dict, list)):
            label = f"{label} · по умолчанию {json.dumps(spec['default'], ensure_ascii=False)}"
        yield f"{key} — {label}" + (" · обязательно" if name in required else "")
        yield from parameter_lines(spec, key + ".")
        yield from parameter_lines(spec.get("items", {}), key + "[].")


def result_urls(record, model):
    try:
        if model == "suno" and record.get("response"):
            tracks = record["response"]["data"]
            urls = [track.get("audio_url") or track.get("audioUrl") for track in tracks]
        else:
            values = record["resultJson"]
            if isinstance(values, str):
                values = json.loads(values)
            urls = values.get("resultUrls") or []
        if not isinstance(urls, list):
            raise TypeError
        files = list(dict.fromkeys(url for value in urls if (url := https_url(value))))
    except (KeyError, AttributeError, TypeError, ValueError):
        files = []
    if not files:
        raise ServiceError("Kie AI вернул пустой список файлов.")
    return files[:10]


def artifact_format(info, requested):
    streams = info.get("streams", [])
    formats = set(info.get("format", {}).get("format_name", "").split(","))
    video = next((stream for stream in streams if stream["codec_type"] == "video"), None)
    if video and (formats & {"image2", "jpeg_pipe", "png_pipe", "webp_pipe", "gif"}):
        suffix = {"mjpeg": "jpg", "png": "png", "webp": "webp", "gif": "gif"}.get(video.get("codec_name"))
        if suffix:
            return "image", suffix
    if video and "mov" in formats:
        return "video", "mov" if requested == "mov" else "mp4"
    if video and "webm" in formats:
        return "video", "webm"
    if any(stream["codec_type"] == "audio" for stream in streams):
        for suffix in ("mp3", "wav", "aac", "ogg", "flac"):
            if suffix in formats:
                return "audio", suffix
        if "mov" in formats:
            return "audio", "m4a"
    raise ServiceError("Kie AI вернул файл в неподдерживаемом формате.")


def public_parameters(value):
    return map_strings(value, lambda text, field: "Ссылка на материал"
                       if field.endswith(("_url", "_urls")) and text.startswith(("https://", "http://")) else text)
