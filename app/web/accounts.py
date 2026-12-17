"""Учётные записи дашборда: логин и пароль, приглашение по ссылке, сброс пароля, удаление.

- Пользователей заводит только владелец (админ из ADMIN_IDS, вошедший через Telegram).
- Роль «admin» меняет обращения, роль «user» только смотрит.
- Пароль человек задаёт сам по ссылке-приглашению (одноразовая, 7 дней). В таблице хранится
  только хэш пароля (scrypt) и хэш токена приглашения — сами пароль и ссылку не восстановить.
- Сброс пароля и удаление сразу закрывают все открытые сессии: в сессии записана «версия пароля» pv.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from datetime import timedelta

from ..storage.repo import Repo
from ..util import iso, now, parse_dt

ROLES = {"admin": "Админ", "user": "Пользователь"}
INVITE_TTL = timedelta(days=7)
MIN_PASSWORD = 8
_LOGIN_RE = re.compile(r"^[a-z0-9._@-]{3,40}$")


def norm_login(login: str) -> str:
    return (login or "").strip().lower()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$14$8$1$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=2 ** int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(digest)))
        return hmac.compare_digest(got, base64.b64decode(digest))
    except Exception:
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def by_login(repo: Repo, login: str) -> dict | None:
    login = norm_login(login)
    return next((u for u in repo.rows("Users") if norm_login(u.get("login", "")) == login), None)


def _next_id(repo: Repo) -> str:
    nums = [int(u["user_id"][2:]) for u in repo.rows("Users") if u.get("user_id", "").startswith("U-")
            and u["user_id"][2:].isdigit()]
    return f"U-{(max(nums) + 1) if nums else 1:03d}"


def _new_invite(repo: Repo, user_id: str, pv: int, changes: dict) -> str:
    token = secrets.token_urlsafe(24)
    repo.update("Users", user_id, {**changes, "invite_hash": _token_hash(token),
                                   "invite_expires": iso(now() + INVITE_TTL), "pv": str(pv)})
    return token


def create_user(repo: Repo, login: str, name: str, role: str, actor: str) -> tuple[dict, str]:
    """Новый пользователь со статусом «приглашён». Возвращает запись и токен приглашения (показать один раз)."""
    login = norm_login(login)
    name = (name or "").strip()[:80]
    errors = []
    if not _LOGIN_RE.match(login):
        errors.append("Логин: 3–40 символов, латиница, цифры, точка, дефис, подчёркивание или @")
    elif by_login(repo, login):
        errors.append(f"Логин «{login}» уже занят")
    if not name:
        errors.append("Укажите имя пользователя")
    if role not in ROLES:
        errors.append("Выберите роль: Админ или Пользователь")
    if errors:
        raise ValueError(errors)
    uid = _next_id(repo)
    repo.insert("Users", {"user_id": uid, "login": login, "name": name, "role": role, "status": "invited",
                          "password_hash": "", "pv": "1", "created_at": iso(), "created_by": actor})
    token = _new_invite(repo, uid, 1, {})
    return repo.get("Users", uid), token


def reset_user(repo: Repo, user_id: str) -> str:
    """Сброс пароля: старый пароль и все сессии перестают действовать, выдаётся новое приглашение."""
    rec = repo.get("Users", user_id)
    if not rec:
        raise ValueError(["Пользователь не найден"])
    pv = int(rec.get("pv") or 1) + 1
    return _new_invite(repo, user_id, pv, {"password_hash": "", "status": "invited"})


def set_role(repo: Repo, user_id: str, role: str) -> dict:
    if role not in ROLES:
        raise ValueError(["Выберите роль: Админ или Пользователь"])
    if not repo.get("Users", user_id):
        raise ValueError(["Пользователь не найден"])
    repo.update("Users", user_id, {"role": role})
    return repo.get("Users", user_id)


def find_invite(repo: Repo, token: str) -> dict | None:
    if not token:
        return None
    h = _token_hash(token)
    for u in repo.rows("Users"):
        if u.get("invite_hash") and hmac.compare_digest(u["invite_hash"], h):
            exp = parse_dt(u.get("invite_expires", ""))
            return u if exp and exp > now() else None
    return None


def accept_invite(repo: Repo, token: str, password: str, confirm: str) -> dict:
    rec = find_invite(repo, token)
    if not rec:
        raise ValueError(["Ссылка-приглашение недействительна или устарела. Попросите администратора прислать новую."])
    errors = []
    if len(password) < MIN_PASSWORD:
        errors.append(f"Пароль — не короче {MIN_PASSWORD} символов")
    if password != confirm:
        errors.append("Пароли не совпадают")
    if password and norm_login(password) == norm_login(rec.get("login", "")):
        errors.append("Пароль не должен совпадать с логином")
    if errors:
        raise ValueError(errors)
    repo.update("Users", rec["user_id"], {"password_hash": hash_password(password), "status": "active",
                                          "invite_hash": "", "invite_expires": "", "last_login_at": iso()})
    return repo.get("Users", rec["user_id"])


_DUMMY_HASH = "scrypt$14$8$1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def check_login(repo: Repo, login: str, password: str) -> dict | None:
    rec = by_login(repo, login)
    ok = verify_password(password, _login_hash(rec))
    return _finish_login(repo, rec, ok)


async def check_login_async(repo: Repo, login: str, password: str) -> dict | None:
    """То же, но scrypt считается в отдельном потоке — сервер не замирает на время проверки пароля."""
    import asyncio
    rec = by_login(repo, login)
    ok = await asyncio.to_thread(verify_password, password, _login_hash(rec))
    return _finish_login(repo, rec, ok)


def _login_hash(rec: dict | None) -> str:
    # Для несуществующего логина считаем фиктивный хэш: то же время ответа, что и при неверном пароле.
    if not rec or rec.get("status") != "active" or not rec.get("password_hash"):
        return _DUMMY_HASH
    return rec["password_hash"]


def _finish_login(repo: Repo, rec: dict | None, ok: bool) -> dict | None:
    if not ok or not rec or _login_hash(rec) == _DUMMY_HASH:
        return None
    repo.update("Users", rec["user_id"], {"last_login_at": iso()})
    return rec


def public_view(u: dict) -> dict:
    """Для списка в настройках — без хэшей."""
    return {k: u.get(k, "") for k in ("user_id", "login", "name", "role", "status", "created_at", "created_by",
                                      "last_login_at", "invite_expires")}


class LoginLimiter:
    """Не больше 5 неудачных попыток за 15 минут на пару «логин + IP» и 20 — на IP."""

    LIMIT, WINDOW = 5, 15 * 60

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}

    def _recent(self, key: str) -> list[float]:
        t = time.time()
        self._fails[key] = [x for x in self._fails.get(key, []) if t - x < self.WINDOW]
        return self._fails[key]

    IP_LIMIT = 20  # с одного адреса — не больше 20 ошибок за окно по всем логинам

    def blocked(self, *keys: str) -> bool:
        return any(len(self._recent(k)) >= self.LIMIT for k in keys if k)

    def blocked_ip(self, key: str) -> bool:
        return len(self._recent(key)) >= self.IP_LIMIT

    def fail(self, *keys: str) -> None:
        for k in keys:
            if k:
                self._recent(k).append(time.time())

    def clear(self, *keys: str) -> None:
        for k in keys:
            self._fails.pop(k, None)
