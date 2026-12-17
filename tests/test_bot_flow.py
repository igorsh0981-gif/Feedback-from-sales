"""Сквозной прогон обработчиков бота через Dispatcher с подменённой сессией Telegram."""
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Chat, Message, Update

from app.bot.collector import Collector
from app.bot.handlers import LoginTokens, build_router
from app.config import Config
from app.pipeline.analyzer import Analyzer
from app.pipeline.classifier import HeuristicClassifier
from app.storage.backends import MemoryBackend
from app.storage.repo import Repo

ADMIN = 1
USER = 2


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent: list = []

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        if isinstance(method, SendMessage):
            return Message(message_id=999, date=datetime.now(timezone.utc),
                           chat=Chat(id=method.chat_id, type="private"), text=method.text)
        if isinstance(method, AnswerCallbackQuery):
            return True
        return True

    async def stream_content(self, *a, **k):
        yield b""

    async def close(self):
        pass


def upd(n, chat_id, chat_type, user, text=None, data=None):
    chat = {"id": chat_id, "type": chat_type, "title": "Android · Ташкент"} if chat_type != "private" else {"id": chat_id, "type": "private"}
    frm = {"id": user, "is_bot": False, "first_name": "Игорь" if user == ADMIN else "Азиз"}
    if data:
        return Update.model_validate({"update_id": n, "callback_query": {
            "id": str(n), "from": frm, "chat_instance": "c", "data": data,
            "message": {"message_id": 5, "date": datetime.now(timezone.utc), "chat": chat, "text": "x"}}})
    return Update.model_validate({"update_id": n, "message": {
        "message_id": n, "date": datetime.now(timezone.utc), "chat": chat, "from": frm, "text": text}})


async def test_connect_collect_register_login():
    repo = Repo(MemoryBackend())
    await repo.init()
    cfg = Config(admin_ids={ADMIN}, dashboard_url="https://fp.example")
    tokens = LoginTokens()
    session = FakeSession()
    bot = Bot("42:TEST", session=session)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(build_router(repo, cfg, Collector(repo, "eng", None, None), Analyzer(repo, HeuristicClassifier()), tokens))

    # не-админ не может подключить чат; сообщения неподключённого чата не собираются
    await dp.feed_update(bot, upd(1, -100500, "supergroup", USER, "/connect"))
    await dp.feed_update(bot, upd(2, -100500, "supergroup", USER, "Не проходит перевод"))
    assert not repo.get("Chats", "-100500") and not repo.rows("Messages")

    await dp.feed_update(bot, upd(3, -100500, "supergroup", ADMIN, "/connect"))
    assert repo.get("Chats", "-100500")["active"] == "1"
    await dp.feed_update(bot, upd(4, -100500, "supergroup", USER, "Не проходит перевод, тел +998 90 123 45 67"))
    rec = repo.get("Messages", "-100500:4")
    assert rec and "123 45" not in rec["text_masked"] and rec["state"] == "В очереди"

    # участникам бот не отвечает: команды только у администратора
    before = len(session.sent)
    for n, text in enumerate(["/start", "/help", "/version 4.2.1", "/profile", "/run", "/login"], 100):
        await dp.feed_update(bot, upd(n, USER, "private", USER, text))
    assert len(session.sent) == before
    assert not repo.get("Participants", str(USER))["app_version"]

    # профиль по желанию — у администратора
    await dp.feed_update(bot, upd(5, ADMIN, "private", ADMIN, "/start"))
    await dp.feed_update(bot, upd(6, ADMIN, "private", ADMIN, data="reg:Android"))
    await dp.feed_update(bot, upd(7, ADMIN, "private", ADMIN, "Samsung A54"))
    await dp.feed_update(bot, upd(8, ADMIN, "private", ADMIN, "четыре"))
    await dp.feed_update(bot, upd(9, ADMIN, "private", ADMIN, "4.2.0"))
    p = repo.get("Participants", str(ADMIN))
    assert (p["platform"], p["device"], p["app_version"]) == ("Android", "Samsung A54", "4.2.0")
    await dp.feed_update(bot, upd(10, ADMIN, "private", ADMIN, "/version 4.2.1"))
    assert repo.get("Participants", str(ADMIN))["app_version"] == "4.2.1"
    await dp.feed_update(bot, upd(11, -100500, "supergroup", ADMIN, "Опять не проходит"))
    assert repo.get("Messages", "-100500:11")["app_version"] == "4.2.1"

    # вход админа по одноразовой ссылке
    await dp.feed_update(bot, upd(13, ADMIN, "private", ADMIN, "/login"))
    texts = [m.text for m in session.sent if isinstance(m, SendMessage)]
    link = next(t for t in texts if "/auth/link?t=" in t)
    token = link.split("t=")[1].strip()
    assert tokens.consume(token) == (ADMIN, "Игорь")
    assert tokens.consume(token) is None
    # кнопка «Войти как администратор» на дашборде: /start login сразу присылает ссылку
    await dp.feed_update(bot, upd(14, ADMIN, "private", ADMIN, "/start login"))
    texts = [m.text for m in session.sent if isinstance(m, SendMessage)]
    assert sum("/auth/link?t=" in t for t in texts) == 2
    # токен подписан: другой экземпляр с тем же секретом (перезапуск сервиса) его принимает
    from app.bot.handlers import LoginTokens as LT
    a, b = LT("secret"), LT("secret")
    t2 = a.issue(ADMIN, "Игорь")
    assert b.peek(t2) == (ADMIN, "Игорь") and b.consume(t2) and not b.consume(t2)
    assert LT("other").peek(t2) is None and a.peek(t2[:-2] + "xx") is None
    assert any("Не похоже на номер версии" in t for t in texts)


async def test_chat_auto_connected_when_admin_adds_bot():
    repo = Repo(MemoryBackend())
    await repo.init()
    cfg = Config(admin_ids={ADMIN})
    bot = Bot("42:TEST", session=FakeSession())
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(build_router(repo, cfg, Collector(repo, "eng", None, None), Analyzer(repo, HeuristicClassifier()), LoginTokens()))

    def added(n, chat_id, by):
        return Update.model_validate({"update_id": n, "my_chat_member": {
            "chat": {"id": chat_id, "type": "supergroup", "title": "Пилот"},
            "from": {"id": by, "is_bot": False, "first_name": "X"}, "date": datetime.now(timezone.utc),
            "old_chat_member": {"status": "left", "user": {"id": 42, "is_bot": True, "first_name": "bot"}},
            "new_chat_member": {"status": "member", "user": {"id": 42, "is_bot": True, "first_name": "bot"}}}})

    await dp.feed_update(bot, added(1, -100777, ADMIN))
    await dp.feed_update(bot, added(2, -100888, USER))
    assert repo.get("Chats", "-100777")["active"] == "1"
    assert repo.get("Chats", "-100888") is None  # добавил не админ — чат не появляется, админам ничего не шлётся
    await dp.feed_update(bot, upd(3, -100777, "supergroup", USER, "Не открывается вклад"))
    assert repo.get("Messages", "-100777:3")


async def test_channel_posts_collected():
    repo = Repo(MemoryBackend())
    await repo.init()
    cfg = Config(admin_ids={ADMIN})
    bot = Bot("42:TEST", session=FakeSession())
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(build_router(repo, cfg, Collector(repo, "eng", None, None), Analyzer(repo, HeuristicClassifier()), LoginTokens()))
    chat = {"id": -100999, "type": "channel", "title": "Канал фокус-группы"}
    await dp.feed_update(bot, Update.model_validate({"update_id": 1, "my_chat_member": {
        "chat": chat, "from": {"id": ADMIN, "is_bot": False, "first_name": "Игорь"}, "date": datetime.now(timezone.utc),
        "old_chat_member": {"status": "left", "user": {"id": 42, "is_bot": True, "first_name": "bot"}},
        "new_chat_member": {"status": "administrator", "user": {"id": 42, "is_bot": True, "first_name": "bot"},
                            "can_be_edited": False, "can_manage_chat": True, "can_change_info": False,
                            "can_delete_messages": False, "can_invite_users": False, "can_restrict_members": False,
                            "can_promote_members": False, "can_post_messages": True, "is_anonymous": False,
                            "can_manage_video_chats": False, "can_post_stories": False, "can_edit_stories": False,
                            "can_delete_stories": False, "can_send_welcome_messages": False}}}))
    assert repo.get("Chats", "-100999")["active"] == "1"
    await dp.feed_update(bot, Update.model_validate({"update_id": 2, "channel_post": {
        "message_id": 5, "date": datetime.now(timezone.utc), "chat": chat, "sender_chat": chat,
        "author_signature": "Дилноза", "text": "Не приходит код подтверждения, номер +998 91 222 33 44"}}))
    rec = repo.get("Messages", "-100999:5")
    assert rec["author_name"] == "Дилноза" and "222 33" not in rec["text_masked"]


async def test_admin_by_username():
    repo = Repo(MemoryBackend())
    await repo.init()
    cfg = Config(admin_usernames={"igorsh_uz"})
    from app.bot.handlers import user_is_admin
    from aiogram.types import User
    assert user_is_admin(repo, cfg, User(id=5, is_bot=False, first_name="I", username="IgorSh_Uz"))
    assert not user_is_admin(repo, cfg, User(id=6, is_bot=False, first_name="X", username="other"))


async def test_bot_removed_hides_or_deletes_chat():
    from app.bot.handlers import mark_chat_removed
    from app.storage.backends import MemoryBackend
    from app.storage.repo import Repo

    repo = Repo(MemoryBackend())
    await repo.init()
    repo.insert("Chats", {"chat_id": "-1", "title": "пустой тест", "active": "1"})
    repo.insert("Chats", {"chat_id": "-2", "title": "с данными", "active": "1"})
    repo.insert("Messages", {"msg_id": "-2:1", "chat_id": "-2", "state": "Учтено", "issue_id": "FP-001"})
    await repo.commit()
    await mark_chat_removed(repo, "-1", "Админ")
    await mark_chat_removed(repo, "-2", "Админ")
    assert repo.get("Chats", "-1") is None and all(r[0] != "-1" for r in repo.backend.sheets["Chats"][1:])
    rec = repo.get("Chats", "-2")
    assert rec["removed_at"] and rec["active"] == "0"
