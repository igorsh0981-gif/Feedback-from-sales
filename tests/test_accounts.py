"""Учётные записи: приглашение → пароль → вход; роли; сброс; удаление; ограничение попыток."""
import re

from app.config import Config
from app.pipeline.analyzer import Analyzer
from app.pipeline.classifier import HeuristicClassifier
from app.storage.backends import MemoryBackend
from app.storage.repo import Repo
from app.web.server import BUILD, AppContext, create_app

H = {"X-Requested-With": "fetch", "X-FP-Build": BUILD}
OWNER = 42


async def make(aiohttp_client):
    from app.bot.handlers import LoginTokens
    repo = Repo(MemoryBackend())
    await repo.init()
    tokens = LoginTokens("s")
    cfg = Config(session_secret="s", view_token="abc", open_edit=False, admin_ids={OWNER},
                 dashboard_url="https://fp.example")
    ctx = AppContext(repo=repo, cfg=cfg, analyzer=Analyzer(repo, HeuristicClassifier()), tokens=tokens,
                     is_admin=lambda uid: uid == OWNER, bot_username="FeedbackM3_bot", classifier_name="h")
    app = create_app(ctx)
    owner = await aiohttp_client(app)
    t = tokens.issue(OWNER, "Igor")
    assert (await owner.post("/auth/link", data={"t": t}, allow_redirects=False)).status == 302
    return app, owner, repo, ctx


def token_of(url):
    return re.search(r"/invite\?t=(.+)$", url).group(1)


async def test_invite_password_login_roles(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    state = await (await owner.get("/api/state", headers=H)).json()
    assert state["me"]["owner"] and state["users"] == [] and state["me"]["share"]["path"] == "/?k=abc"

    r = await owner.post("/api/users", json={"login": "Aziz", "name": "Азиз", "role": "admin"}, headers=H)
    body = await r.json()
    assert r.status == 200 and body["invite_url"].startswith("https://fp.example/invite?t=")
    assert body["user"]["login"] == "aziz" and body["user"]["status"] == "invited"
    assert "password_hash" not in body["user"] and "invite_hash" not in body["user"]
    r = await owner.post("/api/users", json={"login": "aziz", "name": "Дубль", "role": "user"}, headers=H)
    assert r.status == 422 and "занят" in (await r.json())["errors"][0]

    # приглашённый: GET не расходует ссылку, короткий пароль не принимается
    guest = await aiohttp_client(app)
    tok = token_of(body["invite_url"])
    for _ in range(2):
        r = await guest.get(f"/invite?t={tok}")
        assert r.status == 200 and "aziz" in await r.text()
    r = await guest.post("/invite", data={"t": tok, "password": "short", "confirm": "short"})
    assert r.status == 422 and "не короче" in await r.text()
    r = await guest.post("/invite", data={"t": tok, "password": "Str0ngPass!", "confirm": "Str0ngPass!"}, allow_redirects=False)
    assert r.status == 302
    rec = repo.get("Users", "U-001")
    assert rec["status"] == "active" and rec["password_hash"].startswith("scrypt$") and "Str0ng" not in rec["password_hash"]
    # вошёл: видит дашборд без ?k, как админ может править; ссылка-приглашение больше не работает
    st = await (await guest.get("/api/state", headers=H)).json()
    assert st["me"]["admin"] and st["me"]["account"]["role"] == "admin" and not st["me"]["owner"] and "users" not in st
    assert st["me"]["share"] is None
    assert (await guest.get(f"/invite?t={tok}")).status == 403
    # управление пользователями — только владельцу
    assert (await guest.post("/api/users", json={"login": "x1", "name": "X", "role": "user"}, headers=H)).status == 403

    # роль «Пользователь» — только просмотр
    await owner.post("/api/users/U-001/role", json={"role": "user"}, headers=H)
    st = await (await guest.get("/api/state", headers=H)).json()
    assert not st["me"]["admin"] and st["me"]["account"]["role"] == "user"
    r = await guest.post("/api/run", json={}, headers=H)
    assert r.status == 401

    # вход по логину и паролю в новом браузере
    other = await aiohttp_client(app)
    assert (await other.get("/")).status == 401
    r = await other.post("/login", data={"login": "AZIZ", "password": "wrong-pass"}, allow_redirects=False)
    assert r.status == 401 and "Неверный логин или пароль" in await r.text()
    r = await other.post("/login", data={"login": "AZIZ", "password": "Str0ngPass!"}, allow_redirects=False)
    assert r.status == 302
    assert (await other.get("/api/state", headers=H)).status == 200

    # сброс пароля: все сессии закрыты, старый пароль не подходит, новая ссылка работает
    r = await owner.post("/api/users/U-001/reset", json={}, headers=H)
    new_tok = token_of((await r.json())["invite_url"])
    assert (await other.get("/api/state", headers=H)).status == 403  # и общий ключ просмотра не остался
    third = await aiohttp_client(app)
    r = await third.post("/login", data={"login": "aziz", "password": "Str0ngPass!"}, allow_redirects=False)
    assert r.status == 401
    r = await third.post("/invite", data={"t": new_tok, "password": "An0therPass", "confirm": "An0therPass"}, allow_redirects=False)
    assert r.status == 302 and (await third.get("/api/state", headers=H)).status == 200

    # удаление: доступ пропадает сразу
    assert (await owner.post("/api/users/U-001/delete", json={}, headers=H)).status == 200
    assert repo.get("Users", "U-001") is None
    assert (await third.get("/api/state", headers=H)).status == 403
    assert any(a["field"] == "Удалён" for a in repo.rows("Audit"))


async def test_login_rate_limit(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    await owner.post("/api/users", json={"login": "bek", "name": "Бек", "role": "user"}, headers=H)
    c = await aiohttp_client(app)
    for _ in range(5):
        await c.post("/login", data={"login": "bek", "password": "nope-nope"})
    r = await c.post("/login", data={"login": "bek", "password": "nope-nope"})
    assert r.status == 429 and "Подождите" in await r.text()
