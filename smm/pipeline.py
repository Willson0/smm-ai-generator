import asyncio
import logging
import re
import shutil
import time
import traceback

from .kie_repair import (
    MAX_REPAIRS, corrected_request, describe_failed_request, known_repair, may_repair_error, redact_provider_error, repair_options,
)
from .media import assemble_story, edit_video, extract_story_frame, prepare_reference, probe, review_strip, silent, social_media
from .models import MODELS, compatible, duration, payload
from .montage import inspect, inventory, render_montage, validate_plan
from .providers import ProviderRejected, ServiceError, download
from .report import render, render_studio
from .story import DEFAULT_SCENES, archive, available_transitions, choose_model, narration_path, shot_for_agent, shot_path
from .studio import artifact_format, request_for, result_urls, uploaded_slots
from .voice import voice_payload


LOG = logging.getLogger(__name__)
RETRY_STAGES = {"revise", "generate", "collect", "assemble", "check_story", "story_voice", "finish",
                "media_submit", "media_poll", "media_collect", "montage"}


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
                retry = job["stage"] if job["stage"] in RETRY_STAGES else None
                self.storage.move(job, "failed", error=str(error), notify=True, retry_stage=retry)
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
                    retry = job["stage"] if job["stage"] in RETRY_STAGES else None
                    self.storage.move(job, "failed", error="Внутренняя ошибка на этапе обработки.",
                                      notify=True, retry_stage=retry)

    def workspace(self, job):
        path = self.config.data / "work" / job["id"]
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path

    async def studio_material(self, job, slot):
        material = job["data"]["materials"][slot - 1]
        path = self.workspace(job) / f'material-{slot:02d}{material["suffix"]}'
        if not path.is_file():
            temporary = path.with_suffix(".pending")
            try:
                await self.telegram.file(material["id"], temporary)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return path

    async def media_submit(self, job):
        data = job["data"]
        if await self.kie.credits() < self.config.kie_min_credits:
            raise ServiceError("Недостаточно кредитов в Kie AI.")
        uploads = {}
        for slot in uploaded_slots(data["studio_inputs"]):
            path = await self.studio_material(job, slot)
            uploads[str(slot)] = await self.kie.upload(path, f'{job["id"]}-{slot}',
                                                      content_type=data["materials"][slot - 1]["mime"])
        request = request_for(data["studio_model"], data["studio_inputs"], data["materials"], uploads)
        if not self.storage.move(job, "submitting", request=request, retry_stage=None):
            return
        submitting = self.storage.get(job["id"])
        try:
            task_id = await self.kie.submit(request)
        except ProviderRejected as error:
            retries = data.get("submit_retries", 0)
            if error.code == 429 and retries < 3:
                self.storage.move(submitting, "media_submit", delay=30 * (retries + 1), submit_retries=retries + 1)
            elif error.code in {400, 401, 402, 403, 404, 422, 429}:
                self.storage.move(submitting, "failed", can_resume=False, notify=True,
                                  error=redact_provider_error(str(error)))
            else:
                self.uncertain_submission(submitting)
        except ServiceError:
            self.uncertain_submission(submitting)
        else:
            self.storage.move(submitting, "media_poll", delay=8, task_id=task_id, notify=True,
                              deadline=time.time() + self.config.kie_timeout_minutes * 60)

    async def media_poll(self, job):
        data = job["data"]
        if time.time() >= data["deadline"]:
            raise ServiceError("Истекло время ожидания. Можно продолжить проверку этой же задачи Kie.")
        try:
            record = await self.kie.record(data["task_id"])
        except ServiceError:
            self.storage.move(job, "media_poll", delay=25)
            return
        if isinstance(record, dict):
            state = str(record.get("state") or record.get("status") or "").lower()
            if state == "success":
                assets = result_urls(record, data["studio_model"])
                self.storage.move(job, "media_collect", asset_urls=assets)
                return
            if state in {"fail", "failed", "create_task_failed", "generate_audio_failed", "sensitive_word_error"}:
                reason = redact_provider_error(str(record.get("failMsg") or record.get("errorMessage") or "")[:350])
                self.storage.move(job, "failed", notify=True, can_resume=False, error=f"Kie завершил задачу с ошибкой. {reason}")
                return
        self.storage.move(job, "media_poll", delay=12)

    async def media_collect(self, job):
        workspace = self.workspace(job)
        data = job["data"]
        destination = self.config.data / "results" / job["id"]
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        artifacts = []
        total_size = 0
        for index, url in enumerate(data["asset_urls"], 1):
            path = workspace / f"received-{index:02d}.raw"
            if not path.is_file():
                await download(self.session, url, path, min(500, 750 - total_size) * 2**20)
            total_size += (path.stat().st_size + 2**20 - 1) // 2**20
            info = await inspect(workspace, path, result=True)
            kind, extension = artifact_format(info, data["studio_inputs"].get("output_format"))
            name = f"asset-{index:02d}.{extension}"
            await asyncio.to_thread(archive, path, destination / name)
            artifacts.append({"kind": kind, "filename": name, "bytes": path.stat().st_size})
        if not any(item["kind"] == job["mode"] for item in artifacts):
            raise ServiceError("В ответе Kie отсутствует файл нужного типа.")
        await self.publish_studio(job, destination, artifacts)

    async def montage(self, job):
        data = job["data"]
        workspace = self.workspace(job)
        paths = [await self.studio_material(job, slot) for slot in range(1, len(data["materials"]) + 1)]
        entries, images = await inventory(workspace, data["materials"], paths)
        plan = data.get("montage_plan")
        if not plan:
            brief = {"request": data["text"], "materials": entries}
            proposed = await self.codex.montage(brief, images)
            try:
                plan = validate_plan(proposed, entries)
            except ServiceError as error:
                corrected = await self.codex.montage(
                    {**brief, "previous_plan": proposed, "validation_error": str(error)}, images,
                )
                plan = validate_plan(corrected, entries)
            if not self.storage.move(job, "montage", montage_plan=plan):
                return
            job = self.storage.get(job["id"])
        destination = self.config.data / "results" / job["id"]
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        await render_montage(workspace, destination, entries, paths, plan, self.font)
        video = destination / "video.mp4"
        await self.publish_studio(job, destination, [{"kind": "video", "filename": video.name, "bytes": video.stat().st_size}])

    async def publish_studio(self, job, destination, artifacts):
        render_studio(job, destination, artifacts)
        self.storage.move(job, "done", notify=True, artifacts=artifacts)
        await asyncio.to_thread(shutil.rmtree, self.workspace(job), True)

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
            data["idea"], {"text": data["text"], "kind": data["kind"], "reference": data["reference_notes"],
                           "max_scenes": getattr(self.config, "max_scenes", DEFAULT_SCENES),
                           "requested_scenes": data.get("requested_scenes"),
                           "available_transitions": available_transitions(self.config.kie_models),
                           "scene_models": {key: MODELS[key].kinds for key in self.config.kie_models}},
            data["candidates"]
        )
        if job["mode"] == "auto":
            self.storage.move(job, "generate", variant=variants[0], model=models[0], edit=edit)
        else:
            self.storage.move(job, "pick_prompt", notify=True, variants=variants, models=models, recommended_edit=edit)

    async def revision_sources(self, parent):
        data = parent["data"]
        items = data.get("scenes")
        if items:
            if not data["variant"].get("timed_narration"):
                return items
            tracks = {track["scene"]: track for track in data.get("story_narration", []) if track["state"] == "ready"}
            return [{**shot, "narration": tracks.get(index, {}).get("text", ""),
                     "after": tracks.get(index, {}).get("after", shot.get("after", 0.5))}
                    for index, shot in enumerate(items, 1)]
        target = shot_path(self.config.data, parent["id"], 1)
        if not target.is_file():
            url = data.get("result_url")
            if not url:
                raise ServiceError("У этого старого ролика отсутствует исходник Kie.")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                await download(self.session, url, target, 250 * 1024 * 1024)
            except ServiceError:
                try:
                    record = await self.kie.record(data["task_id"])
                    await download(self.session, self.kie.result_url(record), target, 250 * 1024 * 1024)
                except (KeyError, ServiceError):
                    raise ServiceError("Исходник старого ролика недоступен. Новые исходники сохраняются на сервере.") from None
        return [{**shot_for_agent({"title": data["idea"]["title"], **data["variant"]}),
                 "model": data["model"]["key"], "task_id": data.get("task_id"), "join": "cut",
                 "trim_in": 0, "trim_out": 0}]

    async def revise(self, job):
        data = job["data"]
        parent = self.storage.get(data["parent_id"])
        items = await self.revision_sources(parent)
        workspace = self.workspace(job)
        frames = []
        for number in range(1, len(items) + 1):
            source = shot_path(self.config.data, parent["id"], number)
            if not source.is_file():
                raise ServiceError(f"Исходник сцены {number} недоступен.")
            frame = workspace / f"revision-{number:02d}.jpg"
            if not frame.is_file():
                await extract_story_frame(workspace, source, frame)
            frames.append(frame)
        original = parent["data"]
        plan = await self.codex.revision({
            "request": data["text"], "idea": original["idea"],
            "shots": [shot_for_agent(item) for item in items],
            "montage": {key: original["variant"].get(key) for key in ("overlay", "payoff", "cards", "caption", "voiceover", "style", "audio", "muted", "timed_narration")},
            "edit": original["edit"], "max_scenes": getattr(self.config, "max_scenes", DEFAULT_SCENES),
            "models": {key: MODELS[key].kinds for key in self.config.kie_models},
            "available_transitions": available_transitions(self.config.kie_models),
        }, frames)
        shots = plan.pop("shots")
        for shot in shots:
            if shot["action"] == "keep":
                previous = items[shot["source"] - 1]
                actual = previous.get("actual_seconds")
                if actual and actual - shot["trim_in"] - shot["trim_out"] < 0.3:
                    raise ServiceError(f'Обрезка оставляет меньше 0,3 с в исходной сцене {shot["source"]}.')
                shot.update(title=previous["title"], prompt=previous["prompt"],
                            seconds=previous["seconds"], model=previous["model"],
                            task_id=previous.get("task_id"))
        edit = plan.pop("edit")
        note = plan.pop("note")
        replace_voice = plan.pop("replace_voice", False)
        variant = {**original["variant"], **plan, "seconds": sum(shot["seconds"] for shot in shots), "shots": shots}
        needs_video = any(shot["action"] != "keep" for shot in shots)
        needs_voice = bool(variant.get("voiceover") and not silent(variant, edit))
        if variant.get("timed_narration") and not silent(variant, edit):
            saved = {track["scene"]: track["text"] for track in original.get("story_narration", []) if track["state"] == "ready"}
            needs_voice = any(shot.get("narration") and (replace_voice or shot["narration"] != saved.get(shot["source"]))
                              for shot in shots)
        parent_voice = self.config.data / "sources" / parent["id"] / "voice.mp3"
        if (needs_voice and not replace_voice and not variant.get("timed_narration") and parent_voice.is_file()
                and variant["voiceover"] == original["variant"].get("voiceover")):
            await asyncio.to_thread(archive, parent_voice, workspace / "voice.mp3")
            needs_voice = False
        state = "confirm" if job["mode"] == "guided" and (needs_video or needs_voice) else "generate"
        self.storage.move(job, state, notify=state == "confirm", idea=original["idea"], variant=variant,
                          edit=edit, model=original["model"], kind="text", reference_name=None, revision_note=note,
                          request=original.get("request"), replace_voice=replace_voice)

    async def scene_request(self, job, shot, number):
        data = job["data"]
        workspace = self.workspace(job)
        selected = data["model"]["key"]
        use_selected = not data.get("parent_id") and (job["mode"] == "guided" or number == 1)
        preferred = (selected, shot["model"]) if use_selected else (shot["model"], selected)
        join = shot["join"]
        kind, reference, transform = "text", None, False
        if shot.get("action") == "edit":
            kind = "video"
            source = shot_path(self.config.data, data["parent_id"], shot["source"])
            transform = True
        elif number > 1 and join == "motion":
            kind = "video"
            source = shot_path(self.config.data, job["id"], number - 1)
        elif number > 1 and join == "match":
            kind = "image"
            previous = shot_path(self.config.data, job["id"], number - 1)
            reference = previous.with_suffix(".last.jpg")
            if not reference.is_file():
                await extract_story_frame(workspace, previous, reference, last=True,
                                          trim_out=data["scenes"][-1].get("trim_out", 0))
        elif number == 1 and data.get("reference_name"):
            kind, reference = data["kind"], workspace / data["reference_name"]
        if kind == "video" and reference is None:
            staging = workspace / f"reference-{number:02d}"
            staging.mkdir(exist_ok=True)
            copied = staging / "input.mp4"
            await asyncio.to_thread(archive, source, copied)
            reference, _ = await prepare_reference(staging, copied, "video", video_limit=15 if transform else 8,
                                                   make_frames=False)
        model = choose_model(self.config.kie_models, kind, *(("seedance25", *preferred) if transform else preferred),
                             first_frame=join == "match" and number > 1 and not transform)
        reference_url = await self.kie.upload(reference, f'{job["id"]}-s{number:02d}') if reference else None
        request = payload(model, {**data["variant"], "prompt": shot["prompt"], "seconds": shot["seconds"]}, kind, reference_url)
        if transform and model == "seedance25":
            info = await probe(workspace, str(reference))
            if float(info.get("format", {}).get("duration", 0)) >= 4:
                request["input"].update(omni_reference_task_type="edit", aspect_ratio="adaptive", duration=-1)
        return model, request

    async def generate(self, job):
        data = job["data"]
        shots = data["variant"].get("shots")
        number = data.get("scene_index", 1)
        if shots and shots[number - 1].get("action") == "keep":
            await self.collect(job)
            return
        credits = await self.kie.credits()
        if credits < self.config.kie_min_credits:
            raise ServiceError(f"Недостаточно кредитов Kie AI. Текущий баланс — {credits}.")
        if shots:
            model, request = await self.scene_request(job, shots[number - 1], number)
        else:
            model = data["model"]["key"]
            reference_url = None
            if data["reference_name"]:
                reference_url = await self.kie.upload(self.workspace(job) / data["reference_name"], job["id"])
            request = payload(model, data["variant"], data["kind"], reference_url)
        await self.submit_video(job, model, request)

    async def repair(self, job):
        data = job["data"]
        model = data.get("active_model", data["model"]["key"])
        request = data["request"]
        error = data["repair_error"]
        corrected = data.get("repair_pending")
        if not corrected:
            changes = known_repair(request, error)
            try:
                if changes is None:
                    changes = await self.codex.repair_kie(
                        redact_provider_error(error), describe_failed_request(request), repair_options(request, model),
                    )
                corrected = corrected_request(request, model, changes)
            except ServiceError as failure:
                raise ServiceError(f"{failure} Причина отказа Kie: {redact_provider_error(error)}") from None
        LOG.info("Повтор сцены Kie после исправления параметров, задача %s, сцена %s",
                 job["id"], data.get("scene_index", 1))
        await self.submit_video(job, model, corrected)

    def queue_repair(self, job, error):
        data = job["data"]
        count = data.get("repair_attempts", 0)
        if not data.get("request") or count >= MAX_REPAIRS or not may_repair_error(error):
            return False
        return self.storage.move(job, "repair", repair_error=error, repair_attempts=count + 1,
                                 repair_pending=None, task_id=None, submit_retries=0, notify=True)

    async def submit_video(self, job, model, request):
        data = job["data"]
        if not self.storage.move(job, "submitting", request=request, active_model=model, retry_stage=None):
            return
        submitting = self.storage.get(job["id"])
        try:
            task_id = await self.kie.submit(request)
        except ProviderRejected as error:
            retries = data.get("submit_retries", 0)
            if error.code == 429 and retries < 3:
                self.storage.move(submitting, job["stage"], delay=30 * (retries + 1), submit_retries=retries + 1,
                                  repair_pending=request if job["stage"] == "repair" else None)
            elif error.code in {400, 422} and self.queue_repair(submitting, str(error)):
                return
            elif error.code in {400, 401, 402, 403, 404, 422, 429}:
                self.storage.move(submitting, "failed", notify=True, error=str(error))
            else:
                self.uncertain_submission(submitting)
        except ServiceError:
            self.uncertain_submission(submitting)
        else:
            self.storage.move(submitting, "poll", delay=8, task_id=task_id, notify=True,
                              repair_pending=None, submit_retries=0, deadline=time.time() + self.config.kie_timeout_minutes * 60)

    def uncertain_submission(self, job):
        self.storage.move(
            job, "failed", notify=True,
            error="Kie не подтвердил запуск. Проверьте историю заданий Kie перед повторным запуском.",
        )

    async def poll(self, job):
        data = job["data"]
        if time.time() >= data["deadline"]:
            raise ServiceError("Истекло время ожидания Kie. Нажмите «Продолжить обработку» для той же задачи.")
        try:
            record = await self.kie.record(data["task_id"])
        except ServiceError:
            self.storage.move(job, "poll", delay=30, notify=None)
            return
        state = record.get("state") if isinstance(record, dict) else None
        if state == "fail":
            reason = str(record.get("failMsg") or "")[:350]
            recoverable = any(word in reason.lower() for word in (
                "invalid", "parameter", "prompt", "aspect ratio", "duration", "resolution", "internal",
                "server error", "temporary", "overload",
            ))
            if recoverable and self.queue_repair(job, reason):
                return
            self.storage.move(job, "failed", notify=True, can_resume=False,
                              error=f"Kie завершил генерацию с ошибкой. {reason}")
            return
        if state == "success":
            stage = "collect" if data["variant"].get("shots") else "finish"
            self.storage.move(job, stage, result_url=self.kie.result_url(record))
            return
        self.storage.move(job, "poll", delay=12, notify=None)

    async def collect(self, job):
        data = job["data"]
        shots = data["variant"]["shots"]
        number = data.get("scene_index", 1)
        shot = shots[number - 1]
        target = shot_path(self.config.data, job["id"], number)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        reused = shot.get("action") == "keep"
        if reused:
            source = shot_path(self.config.data, data["parent_id"], shot["source"])
            await asyncio.to_thread(archive, source, target)
            entry = {**shot, "reused": True}
        else:
            if not target.is_file():
                try:
                    await download(self.session, data["result_url"], target, 250 * 1024 * 1024)
                except ServiceError:
                    attempts = data.get("download_attempts", 0) + 1
                    if attempts < 3:
                        self.storage.move(job, "collect", delay=15, download_attempts=attempts)
                        return
                    raise
            request = data["request"]
            entry = {**shot, "model": data["active_model"], "task_id": data["task_id"],
                     "requested_seconds": request["input"]["duration"], "provider_prompt": request["input"]["prompt"]}
        info = await probe(self.workspace(job), str(target))
        try:
            entry["actual_seconds"] = round(float(info.get("format", {}).get("duration")), 2)
        except (ValueError, TypeError):
            pass
        stage = "assemble" if number == len(shots) else "generate"
        self.storage.move(job, stage, scenes=[*data.get("scenes", []), entry], scene_index=number + 1,
                          task_id=None, result_url=None, download_attempts=0, submit_retries=0, retry_stage=None,
                          repair_attempts=0, repair_error=None, repair_pending=None)

    async def assemble(self, job):
        data = job["data"]
        windows = await assemble_story(self.workspace(job), [
            (shot_path(self.config.data, job["id"], number), shot) for number, shot in enumerate(data["scenes"], 1)
        ])
        stage = "check_story" if data["variant"].get("timed_narration") else "finish"
        self.storage.move(job, stage, scene_windows=windows, retry_stage=None)

    async def check_story(self, job):
        data = job["data"]
        variant = data["variant"]
        windows = data["scene_windows"]
        notes = []
        reviewed = {}
        if data.get("parent_id"):
            reviewed = {number: (shot.get("narration", ""), shot.get("after", 0.5))
                        for number, shot in enumerate(data["scenes"], 1)}
        else:
            samples = (0.12, 0.5, 0.82)
            workspace = self.workspace(job)
            frames = []
            try:
                for number, shot in enumerate(data["scenes"], 1):
                    window = windows[number - 1]
                    source = shot_path(self.config.data, job["id"], number)
                    samples_for_scene = []
                    for index, point in enumerate(samples, 1):
                        frame = workspace / f"check-{number:02d}-{index}.jpg"
                        offset = shot.get("trim_in", 0) + (window["end"] - window["start"]) * point
                        await extract_story_frame(workspace, source, frame, offset=offset)
                        samples_for_scene.append(frame)
                    strip = workspace / f"review-{number:02d}.jpg"
                    await asyncio.to_thread(review_strip, samples_for_scene, strip)
                    frames.append(strip)
                result = await self.codex.review_footage({
                    "brief": data["text"], "idea": data["idea"], "overlay": variant.get("overlay", ""),
                    "payoff": variant.get("payoff", ""), "samples": list(samples),
                    "shots": [shot_for_agent(shot) for shot in data["scenes"]],
                    "scene_windows": windows,
                }, frames)
                notes = [str(note).strip()[:250] for note in result["notes"][:5] if note]
                for value in result["shots"]:
                    number, frame = value["scene"], value["evidence_frame"]
                    if 1 <= number <= len(windows) and frame in (1, 2, 3):
                        shot = data["scenes"][number - 1]
                        if shot.get("narration"):
                            after = max(shot.get("after", 0.12), samples[frame - 1])
                            reviewed[number] = (value["narration"].strip()[:140], after)
                variant = {**variant, "overlay": result["overlay"].strip()[:75], "payoff": result["payoff"].strip()[:75]}
            except (ServiceError, KeyError, TypeError, ValueError) as error:
                LOG.warning("Проверка кадров, задача %s — %s", job["id"], type(error).__name__)
                notes = ["Проверка сгенерированных кадров недоступна. Покадровая озвучка пропущена."]
                reviewed = {}
                variant = {**variant, "overlay": "", "payoff": ""}
        tracks = []
        if not silent(variant, data["edit"]):
            for number, (line, after) in sorted(reviewed.items()):
                if not re.search(r"[а-яё]", line, re.IGNORECASE):
                    continue
                window = windows[number - 1]
                start = window["start"] + (window["end"] - window["start"]) * after + 0.12
                if window["end"] - start <= 0.3:
                    continue
                tracks.append({"scene": number, "text": line, "after": after,
                               "start": start, "end": window["end"], "state": "new"})
        if tracks:
            requests = await self.voice_requests(job, tracks)
            for track in tracks:
                track["request"] = requests.get(track["scene"], voice_payload(track["text"]))
        self.storage.move(job, "story_voice" if tracks else "finish", story_narration=tracks,
                          story_review_notes=notes, variant=variant)

    async def voice_requests(self, job, tracks, *, rejected=None, error=None):
        data = job["data"]
        brief = {"brief": data["text"], "idea": data["idea"]["title"], "tracks": [
            {"scene": track["scene"], "text": track["text"], "seconds": round(track["end"] - track["start"], 2)}
            for track in tracks
        ]}
        if rejected:
            brief.update(previous_request=rejected, kie_error=redact_provider_error(str(error)))
        requests = {}
        try:
            result = await self.codex.plan_voice(brief)
            for plan in result["tracks"][:len(tracks)]:
                try:
                    scene = plan["scene"]
                    line = next((track["text"] for track in tracks if track["scene"] == scene), None)
                    if line and scene not in requests:
                        requests[scene] = voice_payload(line, plan)
                except (KeyError, TypeError, ValueError):
                    LOG.warning("Некорректный план озвучки, задача %s", job["id"])
        except (ServiceError, KeyError, TypeError):
            LOG.warning("Режиссура озвучки недоступна, задача %s", job["id"])
        return requests

    async def submit_voice(self, job, track, request):
        try:
            return await self.kie.submit(request), request
        except ProviderRejected as error:
            if error.code not in {400, 422} or not may_repair_error(str(error)):
                raise
            requests = await self.voice_requests(job, [track], rejected=request, error=error)
            corrected = requests.get(track["scene"], voice_payload(track["text"]))
            if corrected == request:
                raise
            return await self.kie.submit(corrected), corrected

    async def story_voice(self, job):
        data = job["data"]
        tracks = data["story_narration"]
        index = next((index for index, item in enumerate(tracks)
                      if item["state"] in {"new", "submitting", "polling"}), None)
        if index is None:
            self.storage.move(job, "finish")
            return
        track = tracks[index]
        target = narration_path(self.config.data, job["id"], track["scene"])

        def save(current, state, *, delay=0, **values):
            tracks[index] = {**tracks[index], **values, "state": state}
            return self.storage.move(current, "story_voice", delay=delay, story_narration=tracks)

        if target.is_file():
            save(job, "ready")
        elif track["state"] == "submitting":
            save(job, "skipped")
        elif track["state"] == "new":
            if data.get("parent_id") and not data.get("replace_voice"):
                scene = data["scenes"][track["scene"] - 1]
                parent = self.storage.get(data["parent_id"])
                saved = next((item for item in parent["data"].get("story_narration", [])
                              if item["scene"] == scene["source"] and item["text"] == track["text"]
                              and item["state"] == "ready"), None)
                if saved:
                    source = narration_path(self.config.data, parent["id"], saved["scene"])
                    if source.is_file():
                        await asyncio.to_thread(archive, source, target)
                        save(job, "ready", request=saved.get("request"))
                        return
            if save(job, "submitting"):
                current = self.storage.get(job["id"])
                try:
                    request = track.get("request") or voice_payload(track["text"])
                    task_id, request = await self.submit_voice(current, track, request)
                except ServiceError as error:
                    LOG.warning("Запуск озвучки, задача %s, сцена %s — %s",
                                job["id"], track["scene"], redact_provider_error(str(error)))
                    save(current, "skipped")
                else:
                    save(current, "polling", delay=3, task_id=task_id, request=request, deadline=time.time() + 180)
        elif time.time() >= track["deadline"]:
            save(job, "skipped")
        else:
            try:
                record = await self.kie.record(track["task_id"])
                state = record.get("state") if isinstance(record, dict) else None
                if state == "success":
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    await download(self.session, self.kie.result_url(record), target, 10 * 1024 * 1024)
            except ServiceError:
                save(job, "polling", delay=10)
                return
            if state == "success":
                save(job, "ready")
            elif state == "fail":
                save(job, "skipped")
            else:
                save(job, "polling", delay=6)

    async def start_voice(self, job):
        variant = job["data"]["variant"]
        track = {"scene": 1, "text": variant["voiceover"], "start": 0, "end": variant["seconds"]}
        requests = await self.voice_requests(job, [track])
        request = requests.get(1, voice_payload(track["text"]))
        if not self.storage.move(job, "finish", voice_status="submitting"):
            return
        submitting = self.storage.get(job["id"])
        try:
            task_id, request = await self.submit_voice(submitting, track, request)
        except ServiceError:
            self.storage.move(submitting, "finish", voice_status="unavailable",
                              voice_note="Kie не подтвердил запуск русской озвучки.")
        else:
            self.storage.move(submitting, "finish", delay=3, voice_status="polling",
                              voice_task_id=task_id, voice_request=request, voice_deadline=time.time() + 180)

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
        if not data.get("scenes"):
            await asyncio.to_thread(archive, original, shot_path(self.config.data, job["id"], 1))
        with_voice = False
        voice_note = data.get("voice_note", "")
        if (data["variant"].get("voiceover") and not data["variant"].get("timed_narration")
                and not silent(data["variant"], data["edit"])):
            voice_status = data.get("voice_status")
            if voice_status is None:
                if (workspace / "voice.mp3").is_file():
                    self.storage.move(job, "finish", voice_status="ready")
                else:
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
        tracks = data.get("story_narration", [])
        timed_voice = [{**track, "path": narration_path(self.config.data, job["id"], track["scene"])}
                       for track in tracks if track["state"] == "ready"]
        try:
            video = await edit_video(workspace, public, data["variant"], data["edit"], self.font,
                                     with_voice=with_voice, timed_voice=timed_voice)
        except ServiceError as error:
            if not with_voice and not timed_voice:
                raise
            LOG.warning("Монтаж с озвучкой, задача %s — %s", job["id"], error)
            video = await edit_video(workspace, public, data["variant"], data["edit"], self.font)
            voice_note = "Не удалось добавить русскую озвучку при монтаже."
        if with_voice and video["voiceover"]:
            await asyncio.to_thread(archive, workspace / "voice.mp3",
                                    self.config.data / "sources" / job["id"] / "voice.mp3")
        if not voice_note and len(video["voice_cues"]) < len(tracks):
            voice_note = "Некоторые реплики пропущены: озвучка недоступна или не помещается в свою сцену."
        video["voice_note"] = voice_note
        render(job, public, video)
        self.storage.move(job, "done", notify=True, video=video)
        await asyncio.to_thread(shutil.rmtree, workspace, True)
