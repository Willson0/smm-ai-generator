from dataclasses import dataclass


@dataclass(frozen=True)
class Model:
    provider_id: str
    name: str
    description: str
    kinds: tuple[str, ...]
    seconds: tuple[int, ...]


MODELS = {
    "kling": Model("kling-3.0/video", "Kling 3.0", "Кинематографичная камера, кадрирование и контролируемое движение",
                   ("text", "image"), tuple(range(3, 16))),
    "grok": Model("grok-imagine/text-to-video", "Grok Imagine", "Динамичные короткие сцены с нативным звуком",
                  ("text",), tuple(range(6, 16))),
    "seedance": Model("bytedance/seedance-2-fast", "Seedance 2.0 Fast", "Сцены из текста, первого кадра или движения по видео",
                      ("text", "image", "video"), tuple(range(4, 16))),
    "wan": Model("wan/2-6-video-to-video", "Wan 2.6", "Изменение сцены и стилистики по готовому видео",
                 ("video",), (5, 10)),
}


def compatible(enabled, kind):
    return [key for key in enabled if kind in MODELS[key].kinds]


def duration(key, requested):
    return min(MODELS[key].seconds, key=lambda value: abs(value - requested))


def payload(key, variant, kind, reference=None):
    seconds = duration(key, variant["seconds"])
    inputs = {"prompt": variant["prompt"]}
    if key == "kling":
        inputs.update(aspect_ratio="9:16", duration=str(seconds), sound=variant["audio"], mode="std", multi_shots=False)
        if kind == "image":
            inputs["image_urls"] = [reference]
    elif key == "grok":
        inputs.update(aspect_ratio="9:16", duration=seconds, resolution="720p", mode="normal", nsfw_checker=True)
    elif key == "seedance":
        inputs.update(aspect_ratio="9:16", duration=seconds, resolution="720p",
                      generate_audio=variant["audio"], nsfw_checker=True)
        if kind == "image":
            inputs["first_frame_url"] = reference
        if kind == "video":
            inputs["reference_video_urls"] = [reference]
    elif key == "wan":
        inputs.update(duration=str(seconds), resolution="720p", video_urls=[reference], multi_shots=False, nsfw_checker=True)
    return {"model": MODELS[key].provider_id, "input": inputs}
