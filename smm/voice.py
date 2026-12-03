import re


VOICE_MODEL = "elevenlabs/text-to-speech-v4"
VOICES = ("Adam", "Alice", "Bill", "Brian", "Callum", "Charlie", "Chris", "Daniel", "Eric", "George",
          "Harry", "Jessica", "Laura", "Liam", "Lily", "Matilda", "River", "Roger", "Sarah", "Will")
VOICE_EFFECTS = {
    "filter_preset_id": ("old_radio", "robot", "cheap_microphone", "phone", "low_quality_phone", "bright_phone"),
    "background_noise_id": ("call_center", "cafe", "city", "keyboard"),
    "environment_id": ("small_room", "big_room", "hall", "tunnel", "street", "valley", "forest"),
}
EFFECT_RANGES = {"distance": (0, 1), "send_level": (0, 1), "pan": (-1, 1)}
AUDIO_TAG = re.compile(r"\[[a-z][a-z -]{0,30}\]", re.IGNORECASE | re.ASCII)


def voice_payload(line, plan=None):
    inputs = {"text": line, "voice": "Sarah", "language_code": "ru", "stability": 0.5, "similarity_boost": 0.75}
    if plan:
        segments = plan["segments"]
        if not 1 <= len(segments) <= 4 or any(
            segment["voice"] not in VOICES or not AUDIO_TAG.sub("", segment["text"]).strip()
            or len(segment["text"]) > len(line) + 70 or len(AUDIO_TAG.findall(segment["text"])) > 2
            for segment in segments
        ):
            raise ValueError("invalid speech segments")
        # Direction and speaker assignment may change. The footage-approved words stay in order.
        spoken = " ".join(AUDIO_TAG.sub("", segment["text"]) for segment in segments)
        if spoken.split() != line.split():
            raise ValueError("speech differs from the approved line")
        if len(segments) == 1:
            inputs.update(voice=segments[0]["voice"], text=segments[0]["text"].strip())
        else:
            del inputs["text"], inputs["voice"]
            inputs["dialogue"] = [{"text": segment["text"].strip(), "voice": segment["voice"]} for segment in segments]
        for key in ("stability", "similarity_boost"):
            if 0 <= plan[key] <= 1:
                inputs[key] = plan[key]
        effects = {key: plan[key] for key, choices in VOICE_EFFECTS.items() if plan[key] in choices}
        effects.update({key: plan[key] for key, (low, high) in EFFECT_RANGES.items()
                        if plan[key] is not None and low <= plan[key] <= high})
        if effects:
            inputs["audio_effects"] = effects
    return {"model": VOICE_MODEL, "input": inputs}
