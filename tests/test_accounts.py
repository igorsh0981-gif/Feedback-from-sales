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
                 dashboard_url="http://fp.example")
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
    assert r.status == 200 and body["invite_url"].startswith("http://fp.example/invite?t=")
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


async def test_user_history(aiohttp_client):
    from app.demo import seed_demo
    app, owner, repo, ctx = await make(aiohttp_client)
    seed_demo(repo)
    await repo.commit()
    r = await owner.post("/api/users", json={"login": "aziz", "name": "Азиз", "role": "admin"}, headers=H)
    tok = token_of((await r.json())["invite_url"])
    u = await aiohttp_client(app)
    await u.post("/invite", data={"t": tok, "password": "Str0ngPass!", "confirm": "Str0ngPass!"})
    iid = next(i["issue_id"] for i in repo.rows("Issues") if i["type"] == "Пожелание" and not i.get("merged_into"))
    r = await u.post(f"/api/issues/{iid}/save", json={"fields": {"owner": "iOS"}}, headers=H)
    assert r.status == 200
    h = await (await owner.get("/api/users/U-001/history", headers=H)).json()
    fields = [(a["object_id"], a["field"]) for a in h["rows"]]
    assert (iid, "Ответственный") in fields and ("Пользователь U-001", "Создан") in fields
    assert h["user"]["summary"]["issues"] == 1 and h["user"]["summary"]["actions"] >= 2
    own = await (await owner.get("/api/users/owner/history", headers=H)).json()
    assert any(a["field"] == "Создан" for a in own["rows"])
    # группировка по основной задаче: влитое обращение попадает в группу той, куда его объединили
    other = next(i["issue_id"] for i in repo.rows("Issues") if i["issue_id"] != iid and not i.get("merged_into"))
    r = await u.post(f"/api/issues/{other}/merge", json={"target": iid}, headers=H)
    assert r.status == 200
    h = await (await owner.get("/api/users/U-001/history", headers=H)).json()
    g = h["groups"][0]
    assert g["key"] == iid and g["kind"] == "issue" and other in g["objects"] and g["title"]
    assert all(a["group"] == iid for a in h["rows"] if a["object_id"] in (iid, other))
    assert any(x["key"] == "Пользователи" and x["kind"] == "other" for x in h["groups"])
    assert sum(x["count"] for x in h["groups"]) == len(h["rows"]) and h["user"]["summary"]["issues"] == 1
    # не владельцу история недоступна
    assert (await u.get("/api/users/U-001/history", headers=H)).status == 403


async def test_security_headers_origin_and_secure_cookies(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    r = await owner.get("/api/state", headers=H)
    for h in ("Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy"):
        assert h in r.headers
    assert r.headers["Cache-Control"] == "no-store" and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    # запрос с чужого сайта отклонён (и форма входа, и API)
    c = await aiohttp_client(app)
    r = await c.post("/login", data={"login": "x", "password": "y"}, headers={"Origin": "https://evil.example"})
    assert r.status == 403
    r = await owner.post("/api/run", json={}, headers={**H, "Origin": "https://evil.example"})
    assert r.status == 403
    # за прокси с HTTPS cookie ставятся с флагом Secure
    await owner.post("/api/users", json={"login": "bek", "name": "Бек", "role": "user"}, headers=H)
    t = __import__("app.bot.handlers", fromlist=["LoginTokens"])
    tok = ctx.tokens.issue(OWNER, "Igor")
    r = await c.post("/auth/link", data={"t": tok}, headers={"X-Forwarded-Proto": "https"}, allow_redirects=False)
    assert "Secure" in r.headers.get("Set-Cookie", "") and "HttpOnly" in r.headers["Set-Cookie"]


async def test_ip_limiter_not_bypassed_by_spoofed_xff(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    c = await aiohttp_client(app)
    # клиент подставляет свой X-Forwarded-For, прокси дописывает реальный IP последним
    for i in range(20):
        await c.post("/login", data={"login": f"user{i}", "password": "nope-nope"},
                     headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.7"})
    r = await c.post("/login", data={"login": "another", "password": "nope-nope"},
                     headers={"X-Forwarded-For": "10.9.9.9, 203.0.113.7"})
    assert r.status == 429


def test_session_secret_not_derived_from_bot_token(tmp_path, monkeypatch):
    from app.config import load_config
    monkeypatch.setenv("TELEGRAM_TOKEN", "123:abc")
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    monkeypatch.setenv("SESSION_SECRET_FILE", str(tmp_path / ".session_secret"))
    a, b = load_config().session_secret, load_config().session_secret
    import hashlib
    assert a == b and len(a) == 64 and a != hashlib.sha256(b"focus-pulse:123:abc").hexdigest()
    assert oct((tmp_path / ".session_secret").stat().st_mode)[-3:] == "600"


async def test_cross_site_form_without_origin_rejected(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    c = await aiohttp_client(app)
    r = await c.post("/login", data={"login": "x", "password": "y"}, headers={"Sec-Fetch-Site": "cross-site", "Origin": "null"})
    assert r.status == 403


async def _account(aiohttp_client, app, owner, login, role):
    body = await (await owner.post("/api/users", json={"login": login, "name": login.title(), "role": role}, headers=H)).json()
    c = await aiohttp_client(app)
    tok = token_of(body["invite_url"])
    await c.post("/invite", data={"t": tok, "password": "Str0ngPass!", "confirm": "Str0ngPass!"}, allow_redirects=False)
    return c


async def test_lockout_is_per_login_and_ip(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    await _account(aiohttp_client, app, owner, "aziz", "user")
    attacker, victim = await aiohttp_client(app), await aiohttp_client(app)
    for _ in range(6):
        await attacker.post("/login", data={"login": "aziz", "password": "wrong-wrong"}, headers={"X-Forwarded-For": "198.51.100.1"})
    r = await attacker.post("/login", data={"login": "aziz", "password": "Str0ngPass!"}, headers={"X-Forwarded-For": "198.51.100.1"})
    assert r.status == 429
    # настоящий владелец логина с другого адреса входит
    r = await victim.post("/login", data={"login": "aziz", "password": "Str0ngPass!"},
                          headers={"X-Forwarded-For": "203.0.113.9"}, allow_redirects=False)
    assert r.status == 302


async def test_revoke_sessions_and_rotate_link(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    user = await _account(aiohttp_client, app, owner, "bek", "admin")
    viewer = await aiohttp_client(app)
    assert (await viewer.get("/?k=abc", allow_redirects=False)).status == 302
    assert (await viewer.get("/api/state", headers=H)).status == 200
    assert (await user.get("/api/state", headers=H)).status == 200
    # не владелец не может ни то, ни другое
    assert (await user.post("/api/sessions/revoke", json={}, headers=H)).status == 403
    assert (await user.post("/api/link/rotate", json={}, headers=H)).status == 403
    # завершить все сеансы: пользователь вылетает, владелец остаётся
    assert (await owner.post("/api/sessions/revoke", json={}, headers=H)).status == 200
    assert (await user.get("/api/state", headers=H)).status == 403
    st = await (await owner.get("/api/state", headers=H)).json()
    assert st["me"]["owner"] and "sess_epoch" not in st["settings"]
    # перевыпуск ссылки: старая ссылка и cookie по ней больше не открывают дашборд
    body = await (await owner.post("/api/link/rotate", json={}, headers=H)).json()
    new_path = body["share"]["path"]
    assert new_path != "/?k=abc"
    assert (await viewer.get("/api/state", headers=H)).status == 403
    fresh = await aiohttp_client(app)
    assert (await fresh.get("/?k=abc")).status == 401
    assert (await fresh.get(new_path, allow_redirects=False)).status == 302
    st = await (await fresh.get("/api/state", headers=H)).json()
    assert "view_token" not in st["settings"] and st["admins"] == []


async def test_forged_demo_uid_and_logins_hidden(aiohttp_client):
    from app.web.auth import sign_session
    app, owner, repo, ctx = await make(aiohttp_client)
    await _account(aiohttp_client, app, owner, "dilnoza", "user")
    c = await aiohttp_client(app)
    c.session.cookie_jar.update_cookies({"fp_session": sign_session("s", -1, "x", extra={"ep": "0"})})
    assert (await c.post("/api/settings", json={"auto_analysis": "0"}, headers=H)).status in (401, 403)
    # логины в журнале видит только владелец
    viewer = await aiohttp_client(app)
    await viewer.get("/?k=abc")
    st = await (await viewer.get("/api/state", headers=H)).json()
    assert not any("(dilnoza)" in a.get("actor", "") for a in st["audit"])
    st = await (await owner.get("/api/state", headers=H)).json()
    assert any("(dilnoza)" in a.get("actor", "") for a in st["audit"])


async def test_no_open_redirect(aiohttp_client):
    app, owner, repo, ctx = await make(aiohttp_client)
    c = await aiohttp_client(app)
    r = await c.session.get(f"http://{c.host}:{c.port}//evil.example/x?k=abc", allow_redirects=False)
    assert r.status == 302 and not r.headers["Location"].startswith("//")


def test_secret_masked_in_logs(monkeypatch, caplog):
    import logging
    from app.main import _SecretMask
    m = _SecretMask(["123456:SECRET-TOKEN"])
    rec = logging.LogRecord("x", logging.WARNING, "", 0, "fail %s", ("https://api.telegram.org/file/bot123456:SECRET-TOKEN/a.jpg",), None)
    m.filter(rec)
    assert "SECRET-TOKEN" not in rec.getMessage() and "***" in rec.getMessage()
