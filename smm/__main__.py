import argparse
import asyncio
import fcntl
import logging
import os
import signal
from shutil import which

import aiohttp
from aiohttp import web

from .agent import Codex
from .bot import Bot
from .config import Config
from .media import font_path
from .models import MODELS, compatible
from .pipeline import Pipeline
from .process import run
from .providers import Kie, ServiceError, Telegram
from .report import application
from .storage import Storage


LOG = logging.getLogger("smm")


async def preflight(config, codex):
    if any(key not in MODELS for key in config.kie_models):
        raise ServiceError(f"Неизвестный ключ KIE_MODELS. Допустимые ключи: {', '.join(MODELS)}.")
    if not compatible(config.kie_models, "text"):
        raise ServiceError("В KIE_MODELS нужна хотя бы одна модель для генерации из текста.")
    for binary in ("ffmpeg", "ffprobe"):
        if not which(binary):
            raise ServiceError(f"Установите {binary} и добавьте его в PATH.")
    encoders = await run(["ffmpeg", "-hide_banner", "-encoders"], timeout=15)
    if "libx264" not in encoders:
        raise ServiceError("Нужна сборка FFmpeg с libx264.")
    font = font_path(config.edit_font)
    await codex.verify()
    return font


async def serve(config, check):
    codex = Codex(config)
    font = await preflight(config, codex)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=70)) as session:
        telegram = Telegram(session, config)
        kie = Kie(session, config.kie_key)
        if check:
            identity, credits = await asyncio.gather(telegram.call("getMe"), kie.credits())
            print(f'Telegram @{identity["username"]} · Kie AI {credits} кредитов · Codex ChatGPT · FFmpeg OK')
            return
        config.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (config.data / "bot.lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ServiceError("Для этого DATA_DIR бот уже запущен.") from None
            storage = Storage(config.data / "studio.sqlite3")
            try:
                await run_services(config, storage, codex, telegram, kie, session, font)
            finally:
                storage.db.close()


async def run_services(config, storage, codex, telegram, kie, session, font):
    storage.recover()
    bot = Bot(config, storage, telegram, kie, codex)
    await bot.start()
    runner = web.AppRunner(application(storage, config.data), access_log=None)
    await runner.setup()
    tasks = set()
    try:
        await web.TCPSite(runner, config.host, config.port).start()
        LOG.info("Сайт результатов %s, long polling запущен.", config.public_url)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        pipeline = Pipeline(config, storage, codex, telegram, kie, session, font)
        tasks = {asyncio.create_task(task) for task in (bot.poll(), bot.notify(), pipeline.serve(), stop.wait())}
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description="Telegram-бот для генерации вертикальных роликов")
    parser.add_argument("--check", action="store_true", help="проверить авторизацию и баланс без генерации")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    try:
        asyncio.run(serve(Config.load(), args.check))
    except (ValueError, ServiceError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
