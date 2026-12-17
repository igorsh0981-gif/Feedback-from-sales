"""Настройки из переменных окружения (Railway → Variables)."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _ids(raw: str) -> set[int]:
    out: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


@dataclass
class Config:
    telegram_token: str = ""
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5-5"
    sheet_id: str = ""
    google_service_account_json: str = ""
    admin_ids: set[int] = field(default_factory=set)
    admin_usernames: set[str] = field(default_factory=set)
    open_edit: bool = False
    service_channel_id: int | None = None
    dashboard_url: str = ""
    analysis_interval_min: int = 20
    episode_pause_min: int = 10
    claude_daily_limit: int = 2000
    port: int = 8080
    session_secret: str = ""
    view_token: str = ""
    demo_mode: bool = False
    tz: str = "Asia/Tashkent"
    tesseract_langs: str = "rus+uzb+uzb_cyrl+eng"
    low_confidence: float = 0.6

    @property
    def bot_enabled(self) -> bool:
        return bool(self.telegram_token)

    @property
    def claude_enabled(self) -> bool:
        return bool(self.anthropic_api_key)


def _persistent_secret() -> str:
    """Случайный секрет подписи сессий на постоянном диске (/data). Не выводится из токена бота:
    утечка токена не должна позволять подделать вход владельца."""
    path = os.getenv("SESSION_SECRET_FILE", "/data/.session_secret")
    if not os.path.isdir(os.path.dirname(path)):
        return ""
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                value = f.read().strip()
            if len(value) >= 32:
                return value
        import secrets
        value = secrets.token_hex(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value)
        return value
    except OSError:
        return ""


def load_config() -> Config:
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    channel = os.getenv("SERVICE_CHANNEL_ID", "").strip()
    secret = os.getenv("SESSION_SECRET", "").strip() or _persistent_secret()
    demo = os.getenv("DEMO_MODE", "").strip().lower() in {"1", "true", "yes"} or not token
    if not secret:
        if demo:
            # Демо без диска: стабильный секрет, чтобы вход переживал перезапуск.
            secret = hashlib.sha256(("focus-pulse:" + (token or "demo")).encode()).hexdigest()
        else:
            # Нет ни SESSION_SECRET, ни диска /data: случайный секрет на время работы процесса.
            # Входы сбросятся при перезапуске, зато подпись нельзя вычислить по токену бота.
            import logging
            import secrets as _secrets
            logging.getLogger(__name__).warning("SESSION_SECRET не задан и нет диска /data — входы сбросятся при перезапуске")
            secret = _secrets.token_hex(32)
    return Config(
        telegram_token=token,
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
        claude_model=os.getenv("CLAUDE_MODEL", "").strip() or "claude-sonnet-5-5",
        sheet_id=os.getenv("SHEET_ID", "").strip(),
        google_service_account_json=(os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "") or os.getenv("GOOGLE_TOKEN_JSON", "")).strip(),
        admin_ids=_ids(os.getenv("ADMIN_IDS", "")),
        admin_usernames={u.strip().lstrip("@").lower() for u in os.getenv("ADMIN_USERNAMES", "").split(",") if u.strip()},
        open_edit=os.getenv("DASHBOARD_OPEN_EDIT", "").strip().lower() in {"1", "true", "yes"},
        service_channel_id=int(channel) if channel.lstrip("-").isdigit() else None,
        dashboard_url=os.getenv("DASHBOARD_URL", "").strip().rstrip("/"),
        analysis_interval_min=max(1, _int("ANALYSIS_INTERVAL_MIN", 20)),
        episode_pause_min=max(0, _int("EPISODE_PAUSE_MIN", 10)),
        claude_daily_limit=max(1, _int("CLAUDE_DAILY_LIMIT", 2000)),
        port=_int("PORT", 8080),
        session_secret=secret,
        view_token=os.getenv("VIEW_TOKEN", "").strip(),
        demo_mode=os.getenv("DEMO_MODE", "").strip().lower() in {"1", "true", "yes"},
        tesseract_langs=os.getenv("TESSERACT_LANGS", "").strip() or "rus+uzb+uzb_cyrl+eng",
    )
