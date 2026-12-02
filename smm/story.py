import os
import shutil

from .models import MODELS, compatible
from .providers import ServiceError


MAX_SCENES = 8
DEFAULT_SCENES = 4
FIRST_FRAME_MODELS = {"kling4", "kling", "seedance25", "seedance"}
TRANSITIONS = {"cut": "Склейка", "match": "Продолжение с последнего кадра", "motion": "Референс движения"}


def shot_path(root, job_id, number):
    return root / "sources" / job_id / f"scene-{number:02d}.mp4"


def narration_path(root, job_id, scene):
    return root / "sources" / job_id / f"narration-{scene:02d}.mp3"


def archive(source, target):
    if target.is_file():
        return
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    try:
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copyfile(source, temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def available_transitions(enabled):
    result = ["cut"]
    if FIRST_FRAME_MODELS.intersection(enabled):
        result.append("match")
    if compatible(enabled, "video"):
        result.append("motion")
    return result


def choose_model(enabled, kind, *preferred, first_frame=False):
    candidates = compatible(enabled, kind)
    if first_frame:
        candidates = [key for key in candidates if key in FIRST_FRAME_MODELS]
    if not candidates:
        raise ServiceError("В KIE_MODELS нет модели, совместимой с референсом этой сцены.")
    return next((key for key in preferred if key in candidates), candidates[0])


def shot_for_agent(shot):
    model = MODELS.get(shot.get("model"))
    return {**{field: shot.get(field) for field in ("title", "prompt", "seconds", "actual_seconds", "join", "trim_in", "trim_out", "beat", "narration", "after")},
            "model": model.name if model else None}
