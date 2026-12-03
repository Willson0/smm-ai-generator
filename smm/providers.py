import asyncio
import json
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp


class ServiceError(Exception):
    pass


class ProviderRejected(ServiceError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def https_url(value):
    try:
        if isinstance(value, str) and not any(ord(ch) < 33 for ch in value):
            url = urlsplit(value)
            if url.scheme == "https" and url.hostname and not url.username and url.port in (None, 443):
                return value
    except ValueError:
        pass
    return None


async def download(session, url, target, maximum, *, redirects=False):
    temporary = target.with_suffix(".part")
    try:
        async with session.get(url, allow_redirects=redirects, timeout=aiohttp.ClientTimeout(total=150)) as response:
            if response.status != 200:
                raise ServiceError(f"Файл недоступен (HTTP {response.status}).")
            size = 0
            with temporary.open("wb") as stream:
                async for chunk in response.content.iter_chunked(256 * 1024):
                    size += len(chunk)
                    if size > maximum:
                        raise ServiceError("Файл превышает лимит загрузки.")
                    stream.write(chunk)
        if not size:
            raise ServiceError("Получен пустой файл.")
        temporary.replace(target)
    except (aiohttp.ClientError, TimeoutError):
        raise ServiceError("Не удалось скачать файл. Попробуйте позже.") from None
    finally:
        temporary.unlink(missing_ok=True)


class Telegram:
    def __init__(self, session, config):
        self.session = session
        self.config = config

    async def call(self, method, **values):
        try:
            async with self.session.post(
                f"{self.config.telegram_base}/bot{self.config.telegram_token}/{method}",
                json=values, timeout=aiohttp.ClientTimeout(total=40), allow_redirects=False,
            ) as response:
                body = await response.json(content_type=None)
        except (aiohttp.ClientError, ValueError, TimeoutError):
            raise ServiceError(f"Telegram недоступен ({method}).") from None
        if not body.get("ok"):
            error_code = body.get("error_code", response.status)
            descriptions = {
                400: "проверьте параметры бота и размер файла",
                401: "проверьте токен бота",
                403: "проверьте доступ бота к чату",
                409: "уберите webhook или остановите другой экземпляр бота",
                429: "Telegram ограничил частоту запросов",
            }
            raise ProviderRejected(f"Telegram {method} ({error_code}) — {descriptions.get(error_code, 'запрос отклонён')}.", error_code)
        return body["result"]

    async def send(self, chat, text, rows=None, thread=None):
        values = {"chat_id": chat, "text": text[:4096], "link_preview_options": {"is_disabled": True}}
        if rows:
            values["reply_markup"] = {"inline_keyboard": rows}
        if thread:
            values["message_thread_id"] = thread
        return await self.call("sendMessage", **values)

    async def file(self, file_id, target):
        path = (await self.call("getFile", file_id=file_id))["file_path"]
        local = self.config.telegram_base != "https://api.telegram.org"
        maximum = (100 if local else 20) * 1024 * 1024
        if path.startswith("/"):
            src = Path(path).resolve()
            root = self.config.telegram_local_root
            if root is None or not src.is_relative_to(root) or not src.is_file():
                raise ServiceError("Настройте TELEGRAM_LOCAL_FILES_ROOT для локального Telegram Bot API.")
            if src.stat().st_size > maximum:
                raise ServiceError("Референс слишком большой. Лимит проекта с локальным Bot API — 100 МБ.")
            await asyncio.to_thread(shutil.copyfile, src, target)
            return
        await download(self.session, f"{self.config.telegram_base}/file/bot{self.config.telegram_token}/{path}",
                       target, maximum)


class Kie:
    BASE = "https://api.kie.ai/api/v1"
    UPLOAD = "https://kieai.redpandaai.co/api/file-stream-upload"

    def __init__(self, session, key):
        self.session = session
        self.headers = {"Authorization": f"Bearer {key}"}

    async def request(self, method, url, **kwargs):
        try:
            async with self.session.request(
                method, url, headers=self.headers, allow_redirects=False, **kwargs
            ) as response:
                body = await response.json(content_type=None)
                status = response.status
        except (aiohttp.ClientError, ValueError, TimeoutError):
            raise ServiceError("Kie AI не вернул подтверждённый ответ.") from None
        code = body.get("code", status)
        if status != 200 or code != 200:
            reason = str(body.get("msg") or body.get("message") or "")[:300]
            raise ProviderRejected(f"Kie AI отклонил запрос ({code}). {reason}", code)
        return body.get("data")

    async def credits(self):
        return int(await self.request("GET", f"{self.BASE}/chat/credit"))

    async def upload(self, path, job_id, *, content_type=None):
        data = aiohttp.FormData()
        data.add_field("uploadPath", "smm-references")
        data.add_field("fileName", f"{job_id}{path.suffix}")
        with path.open("rb") as stream:
            media_type = content_type or ("video/mp4" if path.suffix == ".mp4" else "image/jpeg")
            data.add_field("file", stream, filename=path.name, content_type=media_type)
            result = await self.request("POST", self.UPLOAD, data=data)
        url = https_url(result.get("downloadUrl"))
        if not url:
            raise ServiceError("Kie AI не вернул ссылку на загруженный референс.")
        return url

    async def submit(self, values):
        result = await self.request("POST", f"{self.BASE}/jobs/createTask", json=values)
        if not isinstance(result, dict) or not result.get("taskId"):
            raise ServiceError("Kie AI не сообщил ID задачи.")
        return result["taskId"]

    async def record(self, task_id):
        return await self.request("GET", f"{self.BASE}/jobs/recordInfo", params={"taskId": task_id})

    @staticmethod
    def result_url(record):
        try:
            result = record["resultJson"]
            value = (json.loads(result) if isinstance(result, str) else result)["resultUrls"][0]
            if https_url(value):
                return value
        except (KeyError, IndexError, ValueError, TypeError):
            pass
        raise ServiceError("Kie AI завершил задачу без ссылки на результат.")
