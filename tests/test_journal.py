import json
import os

import pytest

from app.storage.backends import MemoryBackend
from app.storage.repo import Repo


async def test_failed_writes_survive_restart_via_journal(tmp_path):
    path = str(tmp_path / "journal.json")
    backend = MemoryBackend()
    repo = Repo(backend, path)
    await repo.init()
    repo.insert("Chats", {"chat_id": "-1", "title": "A", "active": "1"})
    await repo.commit()
    assert not os.path.exists(path) and repo.write_ok

    # Google перестал принимать запись
    backend.fail_next = 10**6
    repo.insert("Messages", {"msg_id": "-1:1", "chat_id": "-1", "text_masked": "баг", "state": "В очереди"})
    repo.update("Chats", "-1", {"title": "B"})
    repo.insert("Audit", {"ts": "1", "actor": "Игорь", "object_id": "FP-001", "field": "Статус"})
    with pytest.raises(Exception):
        await repo.commit()
    assert not repo.write_ok and repo.failing_since and "simulated" in repo.last_error
    saved = json.load(open(path, encoding="utf-8"))["rows"]
    assert {(r["tab"], r["op"]) for r in saved} == {("Messages", "new"), ("Chats", "dirty"), ("Audit", "new")}

    # «Перезапуск» сервиса: память потеряна, Google снова доступен
    backend.fail_next = 0
    repo2 = Repo(backend, path)
    await repo2.init()
    assert repo2.replayed == 3
    await repo2.commit()
    assert not os.path.exists(path) and repo2.write_ok
    assert repo2.get("Messages", "-1:1")["text_masked"] == "баг"
    assert backend.sheets["Chats"][1][1] == "B"
    assert any(r and r[2] == "FP-001" for r in backend.sheets["Audit"][1:])


async def test_journal_replay_is_idempotent(tmp_path):
    path = str(tmp_path / "j.json")
    backend = MemoryBackend()
    repo = Repo(backend, path)
    await repo.init()
    repo.insert("Chats", {"chat_id": "-1", "title": "A", "active": "1"})
    await repo.commit()
    # журнал остался от падения сразу после успешной записи — повтор не плодит дубли
    json.dump({"rows": [{"tab": "Chats", "key": "-1", "op": "new", "rec": {"chat_id": "-1", "title": "A", "active": "1"}}]},
              open(path, "w", encoding="utf-8"))
    repo2 = Repo(backend, path)
    await repo2.init()
    await repo2.commit()
    assert sum(1 for r in backend.sheets["Chats"][1:] if r[0] == "-1") == 1


async def test_write_failure_alert_once_and_recovery(tmp_path):
    from datetime import timedelta

    from app.config import Config
    from app.main import Runtime
    from app.util import now

    rt = Runtime(Config(session_secret="s"))
    sent = []

    async def notify(text):
        sent.append(text)
    rt.notify_admins = notify
    backend = MemoryBackend()
    rt.repo = Repo(backend, str(tmp_path / "j.json"))
    await rt.repo.init()
    rt.write_alerted = False
    backend.fail_next = 10**6
    rt.repo.insert("Chats", {"chat_id": "-1", "title": "A", "active": "1"})
    with pytest.raises(Exception):
        await rt.repo.commit()
    await rt.check_write_alert()
    assert not sent  # меньше 2 минут — не тревожим
    rt.repo.failing_since = now() - timedelta(minutes=3)
    await rt.check_write_alert()
    await rt.check_write_alert()
    assert len(sent) == 1 and "не проходит" in sent[0] and "на диск" in sent[0]
    # восстановление: flusher дописывает и сообщает
    backend.fail_next = 0
    rt.stop.set()
    pending = rt.repo.pending_changes
    await rt.repo.commit()
    assert rt.repo.write_ok and pending == 1
