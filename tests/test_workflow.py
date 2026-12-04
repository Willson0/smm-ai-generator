import shutil
import time
import unittest
import wave
from array import array
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from smm.bot import Bot, choice
from smm.media import edit_video, ffmpeg, font_path, prepare_reference, probe
from smm.models import DEFAULT_MODELS, compatible, payload
from smm.pipeline import Pipeline
from smm.providers import Kie, ProviderRejected, ServiceError
from smm.report import application
from smm.storage import Storage
from smm.story import shot_path
from smm.studio import request_for
from smm.voice import VOICE_MODEL, voice_payload


IDEA = {
    "title": "Лёд в солнечном луче",
    "concept": "Крупный план стакана с холодным кофе в утреннем свете.",
    "hook": "Слышите, как тает лёд?",
    "trend": "Макросъёмка с естественным звуком.",
    "sources": [{"title": "Источник", "url": "https://example.org/reel", "evidence": "План и свет"}],
}
VARIANT = {
    "label": "Макроплан", "prompt": "Film a glass of iced coffee in warm side light.",
    "caption": "Утро начинается с прохлады.", "overlay": "Смотри внимательно, пока лёд не растаял",
    "seconds": 8, "audio": True, "trim_start": 0.1, "trim_end": 0.1,
}
MODELS = [{"key": "grok", "reason": "Нативный звук."}, {"key": "kling", "reason": "Движение камеры."}]
VOICE_PLAN = {"scene": 2, "segments": [{"text": "[whispers] Кресло пустое.", "voice": "George"}],
              "stability": 0.4, "similarity_boost": 0.8, "filter_preset_id": "", "background_noise_id": "",
              "environment_id": "", "distance": None, "send_level": None, "pan": None}


class Workflow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "test.sqlite3"
        self.store = Storage(self.db_path)
        self.addCleanup(lambda: self.store.db.close())
        self.session = aiohttp.ClientSession()
        self.addAsyncCleanup(self.session.close)
        self.codex = SimpleNamespace(
            research=AsyncMock(return_value=[IDEA, {**IDEA, "title": "Холодный кофе крупным планом"}]),
            prompts=AsyncMock(return_value=([VARIANT, {**VARIANT, "label": "Верхняя камера"}], MODELS, "hook")),
            plan_voice=AsyncMock(return_value={"tracks": []}),
        )
        self.kie = SimpleNamespace(
            credits=AsyncMock(return_value=50), submit=AsyncMock(return_value="test-task"),
            record=AsyncMock(return_value={"state": "success", "resultJson":
                                          '{"resultUrls":["https://example.org/video.mp4"]}'}),
            result_url=Kie.result_url,
        )
        self.telegram = SimpleNamespace(send=AsyncMock(), call=AsyncMock())
        self.config = SimpleNamespace(
            data=self.root, kie_models=("kling", "grok", "seedance", "wan"), manager_ids={22},
            kie_min_credits=1, kie_timeout_minutes=90, public_url="https://studio.example.com",
            telegram_base="https://api.telegram.org",
        )
        self.pipeline = Pipeline(self.config, self.store, self.codex, self.telegram, self.kie, self.session, None)
        self.bot = Bot(self.config, self.store, self.telegram, self.kie)

    async def step(self, job_id, stage):
        job = self.store.get(job_id)
        self.assertEqual(job["stage"], stage)
        await getattr(self.pipeline, stage)(job)

    async def test_guided_persists_every_choice_and_submits_only_once(self):
        await self.bot.update({"update_id": 1, "message": {
            "from": {"id": 22}, "chat": {"id": 11}, "text": "/guided Кофе",
        }})
        job = self.store.recent(11, 22)[0]
        job_id = job["id"]
        self.assertEqual(self.store.setting("offset"), 2)
        await self.step(job_id, "research")

        for index, stage in enumerate(("pick_idea", "pick_prompt", "pick_model", "pick_edit", "confirm"), 2):
            job = self.store.get(job_id)
            self.assertEqual(job["stage"], stage)
            action = "run" if stage == "confirm" else "0"
            await self.bot.callback({"id": str(index), "from": {"id": 22}, "message": {
                "message_id": index, "chat": {"id": 11},
            }, "data": choice(job, action)}, index)
            self.assertNotEqual(self.store.get(job_id)["stage"], stage)
            self.assertIn("уже пройден", self.bot.select(self.store.get(job_id), stage, action))
            if stage == "pick_idea":
                await self.step(job_id, "prompts")
        self.kie.submit.assert_not_awaited()
        await self.step(job_id, "generate")
        self.kie.submit.assert_awaited_once()
        self.store.db.close()
        self.store = Storage(self.db_path)
        self.store.recover()
        self.assertEqual(self.store.get(job_id)["data"]["task_id"], "test-task")
        self.assertEqual(self.store.get(job_id)["stage"], "poll")

    async def test_auto_and_report_playback(self):
        if not which("ffmpeg") or not which("ffprobe"):
            self.skipTest("Установите FFmpeg для проверки монтажа.")
        self.pipeline.font = font_path("")
        job = self.store.create(11, 22, "auto", {"text": "Кофе <script>alert(1)</script>"})
        job_id = job["id"]
        for stage in ("research", "prompts", "generate", "poll"):
            await self.step(job_id, stage)
        workspace = self.pipeline.workspace(job)
        await ffmpeg(workspace, "-f", "lavfi", "-i", "testsrc2=s=320x480:r=24:d=3",
                     "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                     "-c:v", "libx264", "-c:a", "aac", "-shortest", "generated.mp4")
        prepared, frames = await prepare_reference(workspace, workspace / "generated.mp4", "video")
        self.assertEqual(len(frames), 4)
        ref = (await probe(workspace, prepared.name))["streams"][0]
        self.assertEqual((ref["width"], ref["height"]), (540, 960))

        self.store.move(self.store.get(job_id), "failed", error="Сбой на этапе монтажа")
        self.assertEqual(self.bot.select(self.store.get(job_id), "failed", "resume"), "Выбор сохранён")
        await self.step(job_id, "poll")
        await self.step(job_id, "finish")
        self.kie.submit.assert_awaited_once()
        job = self.store.get(job_id)
        self.assertEqual(job["stage"], "done")
        self.assertTrue(job["data"]["video"]["audio"])
        final = self.root / "results" / job_id
        info = await probe(final, "video.mp4")
        self.assertEqual((info["streams"][0]["width"], info["streams"][0]["height"]), (1080, 1920))
        server = TestServer(application(self.store, self.root))
        async with TestClient(server) as client:
            response = await client.get(f"/r/{job_id}/")
            self.assertEqual(response.status, 200)
            html = await response.text()
            self.assertIn("Лёд в солнечном луче", html)
            self.assertIn("&lt;script&gt;", html)
            self.assertNotIn("<script>", html)
            response = await client.get(f"/r/{job_id}/video.mp4", headers={"Range": "bytes=0-63"})
            self.assertEqual(response.status, 206)
            self.assertEqual(len(await response.read()), 64)
            response = await client.get(f"/r/{job_id}/video.mp4?download=1")
            self.assertIn("attachment", response.headers["Content-Disposition"])
            response = await client.get(f"/r/{job_id}/generated.mp4")
            self.assertEqual(response.status, 404)
        await self.bot.show(job)
        self.assertIn(f"https://studio.example.com/r/{job_id}/", self.telegram.send.await_args.args[1])

    async def test_localized_video_polls_voice_once_and_finishes_with_audio(self):
        if not which("ffmpeg") or not which("ffprobe"):
            self.skipTest("Установите FFmpeg для проверки озвучки.")
        self.pipeline.font = font_path("")
        self.config.kie_models = DEFAULT_MODELS
        variant = {**VARIANT, "style": "dynamic", "payoff": "Сделайте глоток", "voiceover": "Вот так звучит утро."}
        self.codex.prompts.return_value = ([variant, variant], [{"key": "kling4", "reason": "Детали в 1080p"}], "hook")
        self.kie.submit.side_effect = ["video-task", "voice-task"]
        self.kie.record.side_effect = [
            {"state": "success", "resultJson": '{"resultUrls":["https://example.org/video.mp4"]}'},
            {"state": "generating"},
            {"state": "success", "resultJson": '{"resultUrls":["https://example.org/voice.mp3"]}'},
        ]
        job = self.store.create(11, 22, "auto", {"text": "Кофе"})
        job_id = job["id"]
        for stage in ("research", "prompts", "generate", "poll"):
            await self.step(job_id, stage)

        workspace = self.pipeline.workspace(job)
        await ffmpeg(workspace, "-f", "lavfi", "-i", "testsrc2=s=320x480:r=24:d=3",
                     "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                     "-c:v", "libx264", "-c:a", "aac", "-shortest", "generated.mp4")
        await ffmpeg(workspace, "-f", "lavfi", "-i", "sine=frequency=660:duration=2",
                     "-c:a", "libmp3lame", "sample.mp3")

        async def sample_download(_session, _url, target, _maximum):
            shutil.copyfile(workspace / "sample.mp3", target)

        with patch("smm.pipeline.download", side_effect=sample_download):
            for _ in range(4):
                await self.step(job_id, "finish")
        job = self.store.get(job_id)
        self.assertEqual(job["stage"], "done")
        self.assertTrue(job["data"]["video"]["voiceover"])
        self.assertEqual(job["data"]["voice_task_id"], "voice-task")
        self.assertEqual(self.kie.submit.await_count, 2)
        requests = [call.args[0] for call in self.kie.submit.await_args_list]
        self.assertEqual(requests[0]["input"]["resolution"], "1080p")
        self.assertEqual(requests[1]["input"]["language_code"], "ru")
        report = (self.root / "results" / job_id / "index.html").read_text()
        self.assertIn("Русская озвучка", report)
        self.assertIn(variant["payoff"], report)

    async def test_story_continuity_and_prompt_revision_preserve_originals(self):
        if not which("ffmpeg") or not which("ffprobe"):
            self.skipTest("Установите FFmpeg для проверки сборки истории.")
        self.pipeline.font = font_path("")
        self.config.kie_models = DEFAULT_MODELS
        shots = [
            {"title": "Начало", "prompt": "The camera opens on a glass of coffee.", "join": "cut",
             "model": "kling4", "seconds": 4},
            {"title": "Продолжение", "prompt": "Continue from the same glass as the ice moves.", "join": "match",
             "model": "seedance25", "seconds": 4},
        ]
        variant = {**VARIANT, "style": "natural", "payoff": "Готово", "voiceover": "", "shots": shots}
        self.codex.prompts.return_value = ([variant, variant], [{"key": "kling4", "reason": "Кадр"}], "hook")
        self.kie.submit.side_effect = ["first", "second"]
        self.kie.record.side_effect = [
            {"state": "success", "resultJson": '{"resultUrls":["https://example.org/1.mp4"]}'},
            {"state": "success", "resultJson": '{"resultUrls":["https://example.org/2.mp4"]}'},
        ]
        self.kie.upload = AsyncMock(return_value="https://example.org/last.jpg")
        for number, size in enumerate(("320x480", "640x360"), 1):
            audio_input = ("-f", "lavfi", "-i", "sine=frequency=440:duration=1.5", "-shortest") if number == 1 else ()
            await ffmpeg(self.root, "-f", "lavfi", "-i", f"testsrc2=s={size}:r=24:d=1.5",
                         *audio_input, "-c:v", "libx264", f"{number}.mp4")

        async def sample_download(_session, url, target, _maximum):
            shutil.copyfile(self.root / url.rsplit("/", 1)[-1], target)

        await self.bot.update({"update_id": 1, "message": {
            "from": {"id": 22}, "chat": {"id": 11}, "text": "/story 2 Холодный кофе",
        }})
        [job] = self.store.recent(11, 22)
        job_id = job["id"]
        self.assertEqual(job["data"]["requested_scenes"], 2)
        with patch("smm.pipeline.download", side_effect=sample_download):
            for stage in ("research", "prompts", "generate", "poll", "collect", "generate"):
                await self.step(job_id, stage)
            self.store.recover()
            for stage in ("poll", "collect", "assemble", "finish"):
                await self.step(job_id, stage)
        job = self.store.get(job_id)
        self.assertEqual(job["stage"], "done")
        self.assertGreater(job["data"]["video"]["seconds"], 2.7)
        self.assertEqual([shot["task_id"] for shot in job["data"]["scenes"]], ["first", "second"])
        self.assertTrue(self.kie.upload.await_args.args[0].is_file())
        second_request = self.kie.submit.await_args_list[1].args[0]
        self.assertEqual(second_request["input"]["first_frame_url"], "https://example.org/last.jpg")
        first_source = shot_path(self.config.data, job_id, 1)
        second_source = shot_path(self.config.data, job_id, 2)
        self.assertTrue(first_source.is_file())
        self.assertTrue(second_source.is_file())

        self.codex.revision = AsyncMock(return_value={
            "shots": [{**shots[1], "source": 2, "action": "keep", "trim_in": 0.1, "trim_out": 0.2}],
            "overlay": "", "payoff": "", "caption": "Холодный кофе", "voiceover": "",
            "style": "natural", "edit": "hook", "audio": True, "muted": True,
            "cards": [{"text": "Только кофе", "start": 0.1, "end": 0.9, "position": "center"}],
            "note": "Сократила, убрала старые плашки и добавила новую.",
        })
        await self.bot.update({"update_id": 2, "message": {
            "from": {"id": 22}, "chat": {"id": 11}, "text": f"/edit {job_id[:8]} Оставь вторую сцену, добавь надпись Только кофе, выключи звук",
        }})
        revision = next(item for item in self.store.recent(11, 22) if item["id"] != job_id)
        revision_id = revision["id"]
        for stage in ("revise", "generate", "assemble", "finish"):
            await self.step(revision_id, stage)
        revised = self.store.get(revision_id)
        self.assertEqual(revised["stage"], "done")
        self.assertLess(revised["data"]["video"]["seconds"], 1.4)
        self.assertEqual(self.kie.submit.await_count, 2)
        self.assertEqual(shot_path(self.config.data, revision_id, 1).read_bytes(), second_source.read_bytes())
        self.assertTrue(first_source.is_file())
        async with TestClient(TestServer(application(self.store, self.root))) as client:
            response = await client.get(f"/r/{revision_id}/")
            html = await response.text()
            self.assertIn("Предыдущая версия", html)
            self.assertIn("Только кофе", html)
            self.assertNotIn(VARIANT["overlay"], html)
            response = await client.get(f"/r/{revision_id}/scene-01.mp4")
            self.assertEqual(await response.read(), second_source.read_bytes())

    async def test_visual_revision_uses_saved_video_as_edit_reference(self):
        if not which("ffmpeg") or not which("ffprobe"):
            self.skipTest("Установите FFmpeg для проверки референса.")
        self.config.kie_models = DEFAULT_MODELS
        parent = self.store.create(11, 22, "auto", {"text": "Ролик"})
        source = shot_path(self.config.data, parent["id"], 1)
        source.parent.mkdir(parents=True)
        await ffmpeg(source.parent, "-f", "lavfi", "-i", "color=c=red:s=360x640:d=4.2",
                     "-c:v", "libx264", source.name)
        job = self.store.create(11, 22, "auto", {
            "parent_id": parent["id"], "variant": VARIANT, "model": {"key": "kling4"},
        })
        shot = {"title": "Убрать текст", "prompt": "Remove the lettering and keep subject and camera motion.",
                "join": "cut", "model": "seedance25", "seconds": 5, "source": 1, "action": "edit"}
        self.kie.upload = AsyncMock(return_value="https://example.org/ref.mp4")
        model, request = await self.pipeline.scene_request(job, shot, 1)
        self.assertEqual(model, "seedance25")
        self.assertEqual(request["input"]["omni_reference_task_type"], "edit")
        self.assertEqual(request["input"]["reference_video_urls"], ["https://example.org/ref.mp4"])
        self.assertEqual(request["input"]["aspect_ratio"], "adaptive")
        self.assertEqual(request["input"]["duration"], -1)
        self.assertTrue(source.is_file())

    async def test_kie_validation_error_gets_corrected_and_retried(self):
        job = self.store.create(11, 22, "auto", {"text": "Кофе"})
        job_id = job["id"]
        self.kie.submit.side_effect = [
            ProviderRejected("Kie AI отклонил запрос (422). Invalid prompt https://example.org/signed", 422),
            "repaired-task",
        ]
        fixed_prompt = "Show a clear close-up of espresso pouring over ice."
        self.codex.repair_kie = AsyncMock(return_value={"prompt": fixed_prompt, "duration": "9"})
        for stage in ("research", "prompts", "generate", "repair"):
            await self.step(job_id, stage)
        job = self.store.get(job_id)
        self.assertEqual(job["stage"], "poll")
        self.assertEqual(job["data"]["task_id"], "repaired-task")
        self.codex.repair_kie.assert_awaited_once()
        self.assertNotIn("https://example.org/signed", self.codex.repair_kie.await_args.args[0])
        sent = self.kie.submit.await_args.args[0]
        self.assertEqual(sent["input"]["prompt"], fixed_prompt)
        self.assertEqual(sent["input"]["duration"], 9)

    async def test_seedance_adaptive_repair_and_legacy_resume(self):
        reference = "https://example.org/previous.jpg"
        request = payload("seedance25", VARIANT, "image", reference)
        self.assertEqual(request["input"]["aspect_ratio"], "adaptive")
        request["input"]["aspect_ratio"] = "9:16"
        error = ("Kie AI отклонил запрос (422). Seedance 2.5 first-frame and first-last-frame "
                 "tasks only support adaptive aspect ratio")
        job = self.store.create(11, 22, "auto", {"text": "Кофе"})
        self.store.move(job, "failed", error=error, request=request, active_model="seedance25",
                        model={"key": "seedance25"}, scene_index=2, scenes=[{"task_id": "first"}])
        job = self.store.get(job["id"])
        await self.bot.show(job)
        self.assertEqual(self.telegram.send.await_args.args[2][0][0]["text"], "Продолжить обработку")
        self.assertEqual(self.bot.select(job, "failed", "resume"), "Выбор сохранён")
        job = self.store.get(job["id"])
        self.assertEqual(job["stage"], "generate")
        self.assertEqual(job["data"]["scene_index"], 2)

        self.store.move(job, "repair", repair_error=error)
        self.codex.repair_kie = AsyncMock()
        await self.step(job["id"], "repair")
        self.codex.repair_kie.assert_not_awaited()
        sent = self.kie.submit.await_args.args[0]
        self.assertEqual(sent["input"]["first_frame_url"], reference)
        self.assertEqual(sent["input"]["aspect_ratio"], "adaptive")
        self.assertEqual(self.store.get(job["id"])["data"]["scenes"], [{"task_id": "first"}])

    async def test_story_review_places_narration_after_the_visible_event(self):
        if not which("ffmpeg") or not which("ffprobe"):
            self.skipTest("Установите FFmpeg для проверки синхронизации.")
        self.pipeline.font = font_path("")
        variant = {**VARIANT, "timed_narration": True, "audio": False, "trim_start": 0, "trim_end": 0,
                   "voiceover": "Этот старый общий голос не должен звучать."}
        shots = [
            {"title": "Две чашки", "prompt": "The child sets two mugs on a quiet wooden table.", "model": "kling4",
             "join": "cut", "beat": "Внук ставит две чашки.", "narration": "Дедушки больше нет.", "after": 0.1},
            {"title": "Кресло", "prompt": "The camera reveals an empty chair beside the second mug.", "model": "kling4",
             "join": "cut", "beat": "Внук замечает пустое кресло.", "narration": "Кресло пустое.", "after": 0.2},
        ]
        job = self.store.create(11, 22, "auto", {"text": "Грустная история про дедушку"})
        self.store.move(job, "assemble", variant=variant, idea=IDEA, scenes=shots, edit="hook",
                        model={"key": "kling4", "reason": "Детали"})
        job_id = job["id"]
        for number, color in enumerate(("red", "blue"), 1):
            source = shot_path(self.config.data, job_id, number)
            source.parent.mkdir(parents=True, exist_ok=True)
            await ffmpeg(source.parent, "-f", "lavfi", "-i", f"color=c={color}:s=360x640:d=2.5:r=30",
                         "-c:v", "libx264", source.name)
        await ffmpeg(self.root, "-f", "lavfi", "-i", "sine=frequency=660:duration=0.45",
                     "-c:a", "libmp3lame", "sample.mp3")
        self.codex.review_footage = AsyncMock(return_value={
            "shots": [{"scene": 1, "evidence_frame": 0, "narration": ""},
                      {"scene": 2, "evidence_frame": 2, "narration": "Кресло пустое."}],
            "overlay": "Две чашки", "payoff": "", "notes": ["Вступительная реплика раскрывала финал."],
        })
        self.codex.plan_voice.return_value = {"tracks": [VOICE_PLAN]}
        self.kie.submit.return_value = "voice-by-scene"
        self.kie.record.return_value = {"state": "success", "resultJson":
                                       '{"resultUrls":["https://example.org/voice.mp3"]}'}

        async def sample_download(_session, _url, target, _maximum):
            shutil.copyfile(self.root / "sample.mp3", target)

        with patch("smm.pipeline.download", side_effect=sample_download):
            for stage in ("assemble", "check_story", "story_voice", "story_voice", "story_voice", "finish"):
                await self.step(job_id, stage)
        job = self.store.get(job_id)
        self.assertEqual(job["stage"], "done")
        self.assertEqual(len(self.codex.review_footage.await_args.args[1]), 2)
        self.kie.submit.assert_awaited_once()
        request = self.kie.submit.await_args.args[0]
        self.assertEqual(request["model"], VOICE_MODEL)
        self.assertEqual(request["input"]["text"], "[whispers] Кресло пустое.")
        self.assertEqual(request["input"]["voice"], "George")
        self.assertEqual(request["input"]["language_code"], "ru")
        self.assertNotIn("speed", request["input"])
        [line] = job["data"]["video"]["voice_cues"]
        self.assertEqual(line["scene"], 2)
        self.assertGreater(line["start"], 3.75)
        final = self.root / "results" / job_id
        await ffmpeg(final, "-i", "video.mp4", "-vn", "-ac", "1", "-ar", "8000", str(self.root / "check.wav"))
        with wave.open(str(self.root / "check.wav")) as audio:
            samples = array("h", audio.readframes(audio.getnframes()))
        self.assertLess(max(map(abs, samples[:int(3.65 * 8000)])), 60)
        self.assertGreater(max(map(abs, samples[int(3.92 * 8000):int(4.2 * 8000)])), 500)

    async def test_voice_retries_validation_rejection_with_corrected_dialogue(self):
        track = {"scene": 2, "text": "Кресло пустое. Я вижу.", "start": 2, "end": 5}
        job = self.store.create(11, 22, "auto", {"text": "Тихий разговор"})
        self.store.move(job, "story_voice", idea=IDEA)
        request = voice_payload(track["text"])
        self.kie.submit.side_effect = [ProviderRejected("Invalid voice", 422), "corrected"]
        segments = [{"text": "[whispers] Кресло пустое.", "voice": "George"},
                    {"text": "Я вижу.", "voice": "Alice"}]
        self.codex.plan_voice.return_value = {"tracks": [
            {**VOICE_PLAN, "segments": segments, "environment_id": "small_room", "send_level": 0.2},
        ]}
        task, corrected = await self.pipeline.submit_voice(self.store.get(job["id"]), track, request)
        self.assertEqual(task, "corrected")
        self.assertEqual(corrected["input"]["dialogue"], segments)
        self.assertEqual(corrected["input"]["audio_effects"], {"environment_id": "small_room", "send_level": 0.2})
        self.assertNotIn("text", corrected["input"])
        self.assertNotIn("voice", corrected["input"])
        self.assertEqual(self.kie.submit.await_count, 2)
        self.assertEqual(self.codex.plan_voice.await_args.args[0]["kie_error"], "Invalid voice")
        with self.assertRaises(ValueError):
            voice_payload("Дедушка здесь.", VOICE_PLAN)

    async def test_limits_command_shows_remaining_five_hour_usage(self):
        self.bot.codex = SimpleNamespace(limits=AsyncMock(return_value={
            "usedPercent": 37, "windowDurationMins": 300, "resetsAt": 1796300000,
        }))
        await self.bot.update({"update_id": 1, "message": {
            "from": {"id": 22}, "chat": {"id": 11}, "text": "/limits",
        }})
        message = self.telegram.send.await_args.args[1]
        self.assertIn("использовано 37%", message)
        self.assertIn("осталось 63%", message)
        self.assertIn("(ЕКБ)", message)

    async def studio_update(self, update_id, **message):
        await self.bot.update({"update_id": update_id, "message": {
            "from": {"id": 22}, "chat": {"id": 11}, **message,
        }})

    async def studio_press(self, update_id, label):
        rows = self.telegram.send.await_args.args[2]
        selected = next(button for row in rows for button in row if button["text"].startswith(label))
        await self.bot.update({"update_id": update_id, "callback_query": {
            "id": str(update_id), "from": {"id": 22}, "message": {"chat": {"id": 11}},
            "data": selected["callback_data"],
        }})

    async def test_video_studio_buttons_keep_exact_duration_and_frame(self):
        await self.studio_update(1, text="/video kling4 Камера приближается к герою")
        await self.studio_update(2, photo=[{"file_id": "frame", "file_size": 1024}])
        await self.studio_update(3, text="/params")
        await self.studio_press(4, "Длительность")
        await self.studio_press(5, "Другое число")
        await self.studio_press(6, "1")
        await self.studio_press(7, "2")
        await self.studio_press(8, "Сохранить число")
        await self.studio_press(9, "Материалы и кадры")
        await self.studio_press(10, "Начальный кадр")
        await self.studio_press(11, "image.jpg")
        await self.studio_update(12, text="Герой поднимает руку")
        await self.studio_press(13, "Проверить и запустить")
        [job] = self.store.recent(11, 22)
        self.assertEqual(job["data"]["studio_inputs"]["duration"], 12)
        self.assertEqual(job["data"]["studio_inputs"]["first_frame_url"], "@file1")
        self.assertEqual(job["data"]["studio_inputs"]["prompt"], "Герой поднимает руку\nИспользуй материалы: @first_frame")
        self.assertIn("Начальный кадр · image.jpg", self.telegram.send.await_args.args[1])
        self.kie.submit.assert_not_awaited()

    async def test_audio_studio_buttons_build_dialogue_from_text_and_voice_selection(self):
        await self.studio_update(1, text="/audio")
        await self.studio_update(2, text="/params")
        await self.studio_press(3, "Реплики диалога")
        await self.studio_press(4, "Добавить")
        await self.studio_press(5, "Текст озвучки")
        await self.studio_press(6, "Отправить текст")
        await self.studio_update(7, text="Привет!")
        await self.studio_press(8, "Голос")
        await self.studio_press(9, "Alice")
        await self.studio_press(10, "Назад")
        await self.studio_press(11, "Добавить")
        await self.studio_press(12, "Голос")
        await self.studio_press(13, "Adam")
        await self.studio_press(14, "Текст озвучки")
        await self.studio_press(15, "Отправить текст")
        await self.studio_update(16, text="Как дела?")
        await self.studio_update(17, text="/render")
        [job] = self.store.recent(11, 22)
        self.assertEqual(job["data"]["studio_inputs"], {"language_code": "ru", "dialogue": [
            {"text": "Привет!", "voice": "Alice"}, {"text": "Как дела?", "voice": "Adam"},
        ]})

    async def test_kie_studio_rejects_library_voices_before_submission(self):
        unknown = "NOpBlnGInO9m6vDvFkFC"
        for model in ("eleven4", "eleven4turbo"):
            for inputs in ({"text": "Привет!", "voice": unknown},
                           {"dialogue": [{"text": "Привет!", "voice": unknown}]}):
                with self.assertRaisesRegex(ServiceError, "20 встроенных голосов"):
                    request_for(model, inputs, [])
            inputs = {"text": "Привет!", "voice": "EXAVITQu4vr4xnSDxMaL"}
            self.assertEqual(request_for(model, inputs, [])["input"], inputs)
        await self.studio_update(1, text="/audio")
        await self.studio_update(2, text=f'{{"text":"Привет!","voice":"{unknown}"}}')
        await self.studio_update(3, text="/render")
        self.assertIn("20 встроенных голосов", self.telegram.send.await_args.args[1])
        self.assertEqual(self.store.recent(11, 22), [])
        self.kie.submit.assert_not_awaited()

    async def test_audio_studio_preserves_settings_and_suno_downloads_all_tracks(self):
        await self.studio_update(1, text="/audio suno")
        await self.studio_update(2, text='{"model":"V6","custom_mode":true,"instrumental":false,'
                                         '"title":"Короткий трек","style":"lo-fi","vocal_gender":"f",'
                                         '"lyrics":"Наш текст","duration":25,"weirdness_constraint":0.29}')
        await self.studio_update(3, text="/render")
        [job] = self.store.recent(11, 22)
        self.assertEqual(job["stage"], "media_confirm")
        self.kie.submit.assert_not_awaited()
        self.assertEqual(self.bot.select(job, "media_confirm", "run"), "Выбор сохранён")
        self.assertNotEqual(self.bot.select(self.store.get(job["id"]), "media_confirm", "run"), "Выбор сохранён")
        await self.step(job["id"], "media_submit")
        request = self.kie.submit.await_args.args[0]
        self.assertEqual(request["model"], "ai-music-api/generate")
        self.assertEqual(request["input"], job["data"]["studio_inputs"])
        self.kie.record.return_value = {"state": "success", "response": {"data": [
            {"audio_url": "https://example.org/one.wav"}, {"audio_url": "https://example.org/two.wav"},
        ]}}
        await self.step(job["id"], "media_poll")
        with wave.open(str(self.root / "source.wav"), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x00\x00" * 8000)

        async def sample_download(_session, _url, target, _maximum):
            shutil.copyfile(self.root / "source.wav", target)

        with patch("smm.pipeline.download", side_effect=sample_download):
            await self.step(job["id"], "media_collect")
        async with TestClient(TestServer(application(self.store, self.root))) as client:
            url = f'/r/{job["id"]}/'
            async with client.get(url) as page:
                self.assertEqual(page.status, 200)
                self.assertIn("asset-02.wav", await page.text())
            async with client.get(url + "asset-02.wav?download=1") as file:
                self.assertEqual(file.status, 200)
                self.assertIn("attachment", file.headers["Content-Disposition"])
                self.assertEqual((await file.read())[:4], b"RIFF")
            async with client.get(url + "asset-03.wav") as missing:
                self.assertEqual(missing.status, 404)

    async def test_video_studio_submits_advanced_parameters_and_uploaded_reference(self):
        await self.studio_update(1, text="/video kling4")
        await self.studio_update(2, photo=[{"file_id": "frame", "file_size": 1024}])
        await self.studio_update(3, text='{"prompt":"Start at @first_frame","first_frame_url":"@file1",'
                                         '"duration":10,"resolution":"4k","dynamic_range":"hdr","aspect_ratio":"16:9"}')
        await self.studio_update(4, text="/render")
        [job] = self.store.recent(11, 22)
        self.bot.select(job, "media_confirm", "run")
        self.telegram.file = AsyncMock(side_effect=lambda _, target: target.write_bytes(b"fixture"))
        self.kie.upload = AsyncMock(return_value="https://example.org/frame.jpg")
        await self.step(job["id"], "media_submit")
        request = self.kie.submit.await_args.args[0]
        self.assertEqual(request["input"]["first_frame_url"], "https://example.org/frame.jpg")
        self.assertEqual(request["input"]["dynamic_range"], "hdr")
        self.assertEqual(request["input"]["aspect_ratio"], "16:9")
        self.assertEqual(request["input"]["prompt"], "Start at @first_frame")
        self.assertEqual(self.kie.upload.await_args.kwargs["content_type"], "image/jpeg")
        with self.assertRaisesRegex(ServiceError, "adaptive"):
            request_for("seedance25", {"first_frame_url": "https://example.org/a.png", "aspect_ratio": "9:16"}, [])
        self.assertEqual(request_for("seedance25", {"first_frame_url": "https://example.org/a.png"}, [])["input"]["aspect_ratio"],
                         "adaptive")

    async def test_studio_montage_edits_uploaded_photo_video_and_audio(self):
        if not which("ffmpeg") or not which("ffprobe"):
            self.skipTest("Установите FFmpeg для проверки сборки.")
        self.pipeline.font = font_path("")
        await ffmpeg(self.root, "-f", "lavfi", "-i", "color=c=red:s=360x200:d=2:r=30",
                     "-c:v", "libx264", "clip.mp4")
        Image.new("RGB", (380, 240), "#2244ee").save(self.root / "photo.jpg")
        await ffmpeg(self.root, "-f", "lavfi", "-i", "sine=frequency=600:duration=2", "track.wav")
        sources = {"video": "clip.mp4", "photo": "photo.jpg", "audio": "track.wav"}
        self.telegram.file = AsyncMock(side_effect=lambda identifier, path: shutil.copyfile(self.root / sources[identifier], path))
        await self.studio_update(1, text="/montage Сначала фото, затем видео, добавь музыку и титр.")
        await self.studio_update(2, video={"file_id": "video"})
        await self.studio_update(3, photo=[{"file_id": "photo"}])
        await self.studio_update(4, audio={"file_id": "audio", "mime_type": "audio/wav"})
        await self.studio_update(5, text="/render")
        [job] = self.store.recent(11, 22)
        style = {"speed": 1, "fit": "contain", "volume": 0, "grade": "none", "transition": "cut"}
        self.codex.montage = AsyncMock(return_value={
            "aspect": "1:1", "note": "Собрано из предоставленных файлов",
            "clips": [{**style, "source": 2, "start": 0, "end": 0.6},
                      {**style, "source": 1, "start": 0.4, "end": 1.6, "speed": 1.5, "transition": "fade"}],
            "tracks": [{"source": 3, "start": 0.2, "end": 1.6, "at": 0, "volume": 0.45, "fade": 0.15}],
            "cards": [{"text": "Русский титр", "start": 0.1, "end": 0.5, "position": "top"}],
        })
        await self.step(job["id"], "montage")
        self.kie.submit.assert_not_awaited()
        result = self.store.get(job["id"])
        self.assertEqual(result["stage"], "done")
        self.assertEqual(len(self.codex.montage.await_args.args[1]), 2)
        public = self.root / "results" / job["id"]
        info = await probe(public, "video.mp4")
        self.assertAlmostEqual(float(info["format"]["duration"]), 1.4, delta=0.1)
        self.assertTrue(any(stream["codec_type"] == "audio" for stream in info["streams"]))
        stream = next(stream for stream in info["streams"] if stream["codec_type"] == "video")
        self.assertEqual((stream["width"], stream["height"]), (1080, 1080))
        self.assertIn("Русский титр", (public / "index.html").read_text())

    async def test_missing_video_duration_has_actionable_error(self):
        for duration in (None, "N/A", "NaN"):
            with self.subTest(duration=duration):
                info = {"format": {"duration": duration}, "streams": [{"codec_type": "video"}]}
                with patch("smm.media.probe", new=AsyncMock(return_value=info)):
                    with self.assertRaisesRegex(ServiceError, "определить длительность"):
                        await edit_video(self.root, self.root, VARIANT, "hook", None)

    async def test_invalid_video_logs_ffprobe_diagnostics(self):
        if not which("ffprobe"):
            self.skipTest("Установите FFprobe для проверки диагностики.")
        (self.root / "generated.mp4").write_bytes(b"invalid mp4")
        with self.assertLogs("smm.process", level="WARNING") as logs:
            with self.assertRaisesRegex(ServiceError, "ffprobe"):
                await probe(self.root, "generated.mp4")
        self.assertIn(self.root.name, logs.output[0])
        self.assertIn("generated.mp4", logs.output[0])

    async def test_schedule_and_ambiguous_submission(self):
        self.store.put("schedules", {"11:22:3": {"chat": 11, "owner": 22, "thread": 3, "hours": 6,
                                                "next": time.time() - 3, "brief": {"text": "Кофе", "thread": 3}}})
        self.store.due(self.config.manager_ids)
        self.store.due(self.config.manager_ids)
        [job] = self.store.recent(11, 22, 3)
        self.assertEqual(job["data"]["thread"], 3)
        self.store.move(job, "submitting")
        self.store.recover()
        self.assertEqual(self.store.get(job["id"])["stage"], "failed")
        self.assertIsNone(self.store.next_job())
        self.kie.submit.assert_not_awaited()

    def test_reference_parameter_contracts(self):
        ref = "https://example.org/reference.mp4"
        seed = payload("seedance", VARIANT, "video", ref)["input"]
        self.assertEqual(seed["reference_video_urls"], [ref])
        self.assertNotIn("first_frame_url", seed)
        self.assertIs(type(seed["duration"]), int)
        wan = payload("wan", VARIANT, "video", ref)["input"]
        self.assertEqual(wan["video_urls"], [ref])
        self.assertEqual(wan["duration"], "10")
        self.assertEqual(payload("kling", VARIANT, "image", ref)["input"]["image_urls"], [ref])
        self.assertEqual(compatible(DEFAULT_MODELS, "video"), ["seedance25", "kling4ref"])
        seed25 = payload("seedance25", VARIANT, "video", ref)["input"]
        self.assertEqual(seed25["omni_reference_task_type"], "reference")
        self.assertEqual(seed25["resolution"], "1080p")
        kling = payload("kling4", VARIANT, "image", ref)["input"]
        self.assertEqual(kling["first_frame_url"], ref)
        self.assertIn("@first_frame", kling["prompt"])
        kling_ref = payload("kling4ref", VARIANT, "video", ref)["input"]
        self.assertEqual(kling_ref["video_urls"], [ref])
        self.assertIn("@video_1", kling_ref["prompt"])
