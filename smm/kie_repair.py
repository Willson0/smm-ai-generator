import re

from .models import MODELS
from .providers import ServiceError


MAX_REPAIRS = 2
SEEDANCE_FRAME_ERROR = "first-frame and first-last-frame tasks only support adaptive aspect ratio"
ASSET_TAG = re.compile(r"@(?:first_frame|last_frame|keyframe_\d+|image_\d+|video_\d+)")
RESOLUTIONS = {
    "kling4": {"720p", "1080p", "4k"}, "kling4ref": {"720p", "1080p", "4k"},
    "seedance25": {"480p", "720p", "1080p", "4k"}, "seedance": {"480p", "720p"},
    "grok": {"480p", "720p", "1080p"}, "wan": {"720p", "1080p"},
}


def seedance_frame_request(request):
    inputs = request.get("input") or {}
    return request.get("model") == MODELS["seedance25"].provider_id and bool(inputs.get("first_frame_url"))


def known_repair(request, error):
    if (seedance_frame_request(request) and request["input"].get("aspect_ratio") != "adaptive"
            and SEEDANCE_FRAME_ERROR in error.lower()):
        return {"aspect_ratio": "adaptive"}
    return None


def may_repair_error(message):
    return not any(word in message.lower() for word in (
        "moderation", "policy", "safety", "prohibited", "credit", "quota", "sensitive",
    ))


def repair_options(request, model):
    inputs = request["input"]
    options = {"prompt": "English visual prompt, 20–2400 characters, with all original asset tags"}
    if inputs.get("duration") != -1:
        options["duration"] = list(MODELS[model].seconds)
    if "resolution" in inputs and model in RESOLUTIONS:
        options["resolution"] = sorted(RESOLUTIONS[model])
    if seedance_frame_request(request):
        options["aspect_ratio"] = ["adaptive"]
    elif model in {"seedance", "seedance25"} and inputs.get("duration") != -1:
        options["aspect_ratio"] = ["9:16", "adaptive"]
    for field in ("sound", "generate_audio"):
        if field in inputs:
            options[field] = ["true", "false"]
    return options


def corrected_request(request, model, changes):
    options = repair_options(request, model)
    original = request["input"]
    inputs = original.copy()
    for field, raw_value in changes.items():
        value = raw_value.strip()
        if field not in options:
            raise ServiceError(f"Параметр Kie «{field}» недоступен для этой сцены.")
        if field == "prompt":
            if not 20 <= len(value) <= 2400 or set(ASSET_TAG.findall(value)) != set(ASSET_TAG.findall(original["prompt"])):
                raise ServiceError("Исправленный промпт потерял ссылку на референс или имеет неверную длину.")
        elif field == "duration":
            if not value.isascii() or not value.isdecimal() or int(value) not in options[field]:
                raise ServiceError("Исправленная длительность недопустима для модели Kie.")
            value = int(value) if isinstance(original[field], int) else value
        elif value not in options[field]:
            raise ServiceError(f"Недопустимое значение параметра Kie «{field}».")
        elif field in {"sound", "generate_audio"}:
            value = value == "true"
        inputs[field] = value
    if inputs == original:
        raise ServiceError("Codex не нашёл изменений для повторного запроса Kie.")
    return {**request, "input": inputs}


def describe_failed_request(request):
    inputs = {}
    for key, value in request["input"].items():
        if key.endswith("_url"):
            value = bool(value)
        elif key.endswith("_urls"):
            value = len(value)
        inputs[key] = value
    return {**request, "input": inputs}


def redact_provider_error(error):
    return re.sub(r"https?://[^\s]+", "[ссылка]", error)
