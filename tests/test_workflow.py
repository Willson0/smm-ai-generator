import shutil
import time
import unittest
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from smm.bot import Bot, choice
from smm.media import edit_video, ffmpeg, font_path, prepare_reference, probe
from smm.models import DEFAULT_MODELS, compatible, payload
from smm.pipeline import Pipeline
from smm.providers import Kie, ServiceError
from smm.report import application
from smm.storage import Storage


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
