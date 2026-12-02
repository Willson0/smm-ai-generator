import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from .models import DEFAULT_MODELS
from .story import DEFAULT_SCENES, MAX_SCENES


def integer(name, default, minimum=1):
    value = int(os.getenv(name, default))
    if value < minimum:
        raise ValueError(f"{name} должен быть не меньше {minimum}")
    return value


@dataclass(frozen=True)
class Config:
    telegram_token: str
    kie_key: str
    manager_ids: frozenset[int]
    public_url: str
    host: str
    port: int
    data: Path
    codex: str
    codex_model: str
    kie_min_credits: int
    kie_timeout_minutes: int
    kie_models: tuple[str, ...]
    telegram_base: str
    telegram_local_root: Path | None
    edit_font: str
    max_scenes: int = DEFAULT_SCENES

    @classmethod
    def load(cls):
        load_dotenv()
        telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        kie_key = os.getenv("KIE_API_KEY", "").strip()
        if not telegram_token or not kie_key:
            raise ValueError("Заполните TELEGRAM_BOT_TOKEN и KIE_API_KEY в .env")
        public_url = os.getenv("PUBLIC_BASE_URL", "http://localhost:8080").rstrip("/")
        url = urlsplit(public_url)
        if url.scheme not in {"https", "http"} or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError("PUBLIC_BASE_URL должен быть HTTP(S)-адресом сервера")
        managers = frozenset(int(value) for value in os.getenv("MANAGER_IDS", "").split(",") if value.strip())
        if any(user_id <= 0 for user_id in managers):
            raise ValueError("MANAGER_IDS должен содержать числовые ID пользователей Telegram")
        local_root = os.getenv("TELEGRAM_LOCAL_FILES_ROOT")
        max_scenes = integer("KIE_MAX_SCENES", DEFAULT_SCENES)
        if max_scenes > MAX_SCENES:
            raise ValueError(f"KIE_MAX_SCENES должен быть не больше {MAX_SCENES}")
        return cls(
            telegram_token, kie_key, managers, public_url, os.getenv("HOST", "127.0.0.1"),
            integer("PORT", 8080), Path(os.getenv("DATA_DIR", "data")).resolve(),
            os.getenv("CODEX_BIN", "codex"), os.getenv("CODEX_MODEL", ""),
            integer("KIE_MIN_CREDITS", 1, 0), integer("KIE_TIMEOUT_MINUTES", 90),
            tuple(dict.fromkeys(value.strip() for value in os.getenv("KIE_MODELS", ",".join(DEFAULT_MODELS)).split(","))),
            os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/"),
            Path(local_root).resolve() if local_root else None, os.getenv("EDIT_FONT", ""), max_scenes,
        )
