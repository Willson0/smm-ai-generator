from dataclasses import dataclass


@dataclass(frozen=True)
class Model:
    provider_id: str
    name: str
    description: str
    kinds: tuple[str, ...]
    seconds: tuple[int, ...]


DEFAULT_MODELS = ("kling4", "seedance25", "kling4ref")

MODELS = {
    "kling4": Model("kling-4.0/keyframe-to-video", "Kling 4.0",
                    "1080p SDR. Стабильная композиция, детали объекта, движение камеры, первая сцена по фото",
                    ("text", "image"), tuple(range(3, 31))),
    "seedance25": Model("bytedance/seedance-2-5", "Seedance 2.5",
                        "1080p. Быстрые смены планов, действие, нативные звуковые эффекты, видео и фото как референс",
                        ("text", "image", "video"), tuple(range(4, 31))),
    "kling4ref": Model("kling-4.0/reference-to-video", "Kling 4.0 Reference",
                       "1080p SDR. Сохранение композиции изображения или движения и ритма исходного видео",
                       ("image", "video"), tuple(range(3, 31))),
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
    prompt = variant["prompt"]
    if "voiceover" in variant:
        prompt += (" Use vertical 9:16 mobile framing. Keep the subject clear of the lower and right UI areas. "
                   "No added text, letters, graphics, dialogue, singing or voice-over. Use only action sounds and ambience.")
    inputs = {"prompt": prompt}
    if key in {"kling4", "kling4ref"}:
        inputs.update(aspect_ratio="9:16", duration=seconds, resolution="1080p", dynamic_range="sdr")
        if kind == "image" and key == "kling4":
            inputs.update(first_frame_url=reference, prompt=f"Open with @first_frame. {prompt}")
        elif kind == "image":
            inputs.update(image_urls=[reference], prompt=f"Use @image_1 as the visual reference. {prompt}")
        elif kind == "video":
            inputs.update(video_urls=[reference], keep_original_sound=False,
                          prompt=f"Use the motion and pacing of @video_1 as reference. {prompt}")
    elif key == "kling":
        inputs.update(aspect_ratio="9:16", duration=str(seconds), sound=variant["audio"], mode="std", multi_shots=False)
        if kind == "image":
            inputs["image_urls"] = [reference]
    elif key == "grok":
        inputs.update(aspect_ratio="9:16", duration=seconds, resolution="720p", mode="normal", nsfw_checker=True)
    elif key in {"seedance", "seedance25"}:
        inputs.update(aspect_ratio="9:16", duration=seconds, resolution="1080p" if key == "seedance25" else "720p",
                      generate_audio=variant["audio"], nsfw_checker=True)
        if kind == "image":
            inputs["first_frame_url"] = reference
            if key == "seedance25":
                inputs["aspect_ratio"] = "adaptive"
        if kind == "video":
            inputs["reference_video_urls"] = [reference]
            if key == "seedance25":
                inputs["omni_reference_task_type"] = "reference"
    elif key == "wan":
        inputs.update(duration=str(seconds), resolution="720p", video_urls=[reference], multi_shots=False, nsfw_checker=True)
    return {"model": MODELS[key].provider_id, "input": inputs}



def voice_payload(text):
    return {"model": "elevenlabs/text-to-speech-multilingual-v2", "input": {
        "text": text, "language_code": "ru", "voice": "EXAVITQu4vr4xnSDxMaL",
        "stability": 0.5, "similarity_boost": 0.75, "speed": 1.05,
    }}
