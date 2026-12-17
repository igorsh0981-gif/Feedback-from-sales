"""Точка входа: бот (polling) + дашборд + планировщик анализа + heartbeat в одном процессе."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import signal
import sys

from aiohttp import web

from .config import Config, load_config
from .constants import DEFAULT_OPERATIONS
from .pipeline.analyzer import Analyzer
from .pipeline.classifier import ClaudeClassifier, HeuristicClassifier
from .storage.backends import MemoryBackend, SheetsBackend
from .storage.repo import Repo
from .util import iso, now
from .web.server import AppContext, Health, create_app

log = logging.getLogger("focus_pulse")
FLUSH_EVERY = 5
WRITE_ALERT_AFTER = 120  # секунд непрерывного сбоя записи до тревоги админу
HEARTBEAT_EVERY = 3600
ALERT_AFTER = 3


async def seed_operations(repo: Repo) -> None:
    if repo.rows("Operations"):
        return
    for sec, op, kw in DEFAULT_OPERATIONS:
        repo.insert("Operations", {"section": sec, "operation": op, "keywords": kw, "status": "Утверждена",
                                   "created_at": iso()})
    await repo.commit()


class Runtime:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.stop = asyncio.Event()
        self.bot = None
        self.health = Health()
        self.failures = {"sheets": 0, "claude": 0, "telegram": 0}
        self.alerted: set[str] = set()

    async def notify_admins(self, text: str) -> None:
        if not self.bot:
            log.info("notify: %s", text)
            return
        from .bot.handlers import admin_ids

        for uid in admin_ids(self.repo, self.cfg):
            try:
                await self.bot.send_message(uid, text)
            except Exception:
                log.info("Не удалось отправить уведомление админу %s", uid)

    async def download(self, file_id: str) -> bytes:
        buf = io.BytesIO()
        await self.bot.download(file_id, destination=buf)
        return buf.getvalue()

    async def upload_screen(self, data: bytes, caption: str) -> str:
        from aiogram.types import BufferedInputFile

        msg = await self.bot.send_photo(self.screen_chat, BufferedInputFile(data, "screen.jpg"),
                                        caption=f"Обезличено · {caption}"[:200], disable_notification=True)
        return msg.photo[-1].file_id

    async def setup_commands(self) -> None:
        """Меню команд видно только администраторам; остальным бот команды не показывает и не отвечает."""
        from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

        commands = [
            BotCommand(command="login", description="Ссылка на дашборд"),
            BotCommand(command="run", description="Запустить анализ"),
            BotCommand(command="help", description="Что умеет бот"),
        ]
        try:
            await self.bot.delete_my_commands(scope=BotCommandScopeDefault())
            for uid in self.cfg.admin_ids:
                await self.bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=uid))
        except Exception:
            log.warning("Не удалось настроить меню команд", exc_info=True)

    def log_state(self) -> None:
        """Сводка для диагностики: только идентификаторы и статусы, без текстов сообщений."""
        from collections import Counter

        for r in self.repo.rows("Issues"):
            log.info("state issue %s type=%s status=%s accepted=%s merged=%s chats=%s msgs=%s created=%s",
                     r.get("issue_id"), r.get("type"), r.get("status"), "yes" if r.get("accepted_by") else "no",
                     r.get("merged_into") or "-", r.get("chats") or "-", r.get("msg_count") or "0", r.get("created_at"))
        cnt = Counter((m.get("chat_id"), m.get("state"), m.get("issue_id") or "-", m.get("also_issues") or "-")
                      for m in self.repo.rows("Messages"))
        for (chat, state, iid, also), n in sorted(cnt.items()):
            log.info("state messages chat=%s state=%s issue=%s also=%s n=%s", chat, state, iid, also, n)
        for c in self.repo.rows("Chats"):
            log.info("state chat %s active=%s", c.get("chat_id"), c.get("active"))

    # ------------------------------------------------------------ фоновые циклы
    async def scheduler(self) -> None:
        an = self.analyzer
        an.next_run_at = now()
        while not self.stop.is_set():
            wait = max(5.0, (an.next_run_at - now()).total_seconds()) if an.next_run_at else 60.0
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=wait)
                return
            except asyncio.TimeoutError:
                pass
            if self.repo.setting_on("auto_analysis"):
                try:
                    await self.repo.commit()
                except Exception:
                    log.warning("commit before run failed", exc_info=True)
                res = await an.run("schedule")
                if res is None:
                    an.next_run_at = now()
                    await asyncio.sleep(30)
            else:
                from datetime import timedelta

                an.next_run_at = now() + timedelta(minutes=an.interval_min)

    async def flusher(self) -> None:
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=FLUSH_EVERY)
            except asyncio.TimeoutError:
                pass
            if self.repo.pending_changes:
                pending = self.repo.pending_changes
                try:
                    await self.repo.commit()
                except Exception:
                    log.warning("Отложенная запись не удалась — повтор через %s с", FLUSH_EVERY)
                else:
                    if self.write_alerted:
                        self.write_alerted = False
                        await self.notify_admins(f"✅ Focus Pulse: запись в Google Sheets восстановлена, дописано изменений: {pending}.")
            await self.check_write_alert()

    async def check_write_alert(self) -> None:
        r = self.repo
        if r.write_ok or self.write_alerted or not r.failing_since:
            return
        if (now() - r.failing_since).total_seconds() < WRITE_ALERT_AFTER:
            return
        self.write_alerted = True
        since = r.failing_since.astimezone(now().tzinfo).strftime("%d.%m %H:%M")
        where = "сохраняются на диск и будут дописаны после восстановления" if r.journal_path else \
            "держатся только в памяти — перезапуск сервиса их сотрёт"
        await self.notify_admins(
            f"⚠️ Focus Pulse: запись в Google Sheets не проходит с {since}. Несохранённых изменений: {r.pending_changes}, "
            f"они {where}.\nОшибка: {r.last_error}")

    async def heartbeat(self) -> None:
        while not self.stop.is_set():
            await self.check_health()
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=HEARTBEAT_EVERY)
            except asyncio.TimeoutError:
                pass

    async def check_health(self) -> None:
        checks = {"sheets": lambda: asyncio.to_thread(self.repo.backend.ping)}
        if self.cfg.claude_enabled:
            checks["claude"] = self.classifier.ping
        if self.bot:
            checks["telegram"] = self.bot.get_me
        for name, fn in checks.items():
            try:
                await fn()
                self.health.status[name] = "ok"
                self.failures[name] = 0
                self.alerted.discard(name)
            except Exception as exc:
                self.failures[name] += 1
                self.health.status[name] = f"ошибка: {type(exc).__name__}"
                log.warning("heartbeat %s failed (%s): %s", name, self.failures[name], exc)
                if self.failures[name] >= ALERT_AFTER and name not in self.alerted:
                    self.alerted.add(name)
                    await self.notify_admins(f"⚠️ Focus Pulse: {name} недоступен {self.failures[name]} проверки подряд: {exc}")
        if not self.cfg.claude_enabled:
            self.health.status["claude"] = "не подключён (правила по словам)"
        if not self.bot:
            self.health.status["telegram"] = "не подключён"
        self.health.checked_at = iso()

    # ------------------------------------------------------------ запуск
    async def run(self) -> None:
        cfg = self.cfg
        if cfg.demo_mode:
            backend = MemoryBackend()
        else:
            if not cfg.sheet_id or not cfg.google_service_account_json:
                raise SystemExit("Нужны SHEET_ID и GOOGLE_SERVICE_ACCOUNT_JSON (или DEMO_MODE=1)")
            backend = await asyncio.to_thread(SheetsBackend, cfg.sheet_id, cfg.google_service_account_json)
        import os

        journal = os.getenv("JOURNAL_PATH", "").strip() or ("/data/focus_pulse_journal.json" if os.path.isdir("/data") else "")
        if not cfg.demo_mode and not journal:
            log.warning("Журнал несохранённых изменений выключен: нет диска /data и не задан JOURNAL_PATH")
        self.repo = Repo(backend, "" if cfg.demo_mode else journal)
        await self.repo.init()
        self.write_alerted = False
        if cfg.demo_mode:
            from .demo import seed_demo

            seed_demo(self.repo)
            await self.repo.commit()
        await seed_operations(self.repo)
        # Разовая очистка тестовых чатов: PURGE_CHAT_IDS=-100…,-100… (после запуска переменную убрать).
        import os

        from .maintenance import purge_chat

        for cid in [c.strip() for c in os.getenv("PURGE_CHAT_IDS", "").split(",") if c.strip()]:
            try:
                await purge_chat(self.repo, cid)
            except Exception:
                log.exception("Очистка чата %s не удалась", cid)
        self.log_state()

        if cfg.claude_enabled:
            self.classifier = ClaudeClassifier(cfg.anthropic_api_key, cfg.claude_model)
        else:
            log.warning("ANTHROPIC_API_KEY не задан — классификация по правилам (только для демо)")
            self.classifier = HeuristicClassifier()

        bot_username = ""
        if cfg.bot_enabled:
            from aiogram import Bot

            self.bot = Bot(cfg.telegram_token)
            me = await self.bot.get_me()
            bot_username = me.username or ""
        # Куда складывать обезличенные скрины: служебный канал, иначе личка первого админа (без звука).
        self.screen_chat = cfg.service_channel_id or (min(cfg.admin_ids) if cfg.admin_ids else None)
        if self.bot and not cfg.service_channel_id:
            log.warning("SERVICE_CHANNEL_ID не задан — обезличенные скрины хранятся в личке админа %s", self.screen_chat)

        self.analyzer = Analyzer(
            self.repo, self.classifier, pause_min=cfg.episode_pause_min, daily_limit=cfg.claude_daily_limit,
            image_loader=self.download if self.bot else None, notifier=self.notify_admins,
            interval_min=cfg.analysis_interval_min,
        )
        from .bot.handlers import LoginTokens, is_admin

        tokens = LoginTokens(cfg.session_secret)
        ctx = AppContext(
            repo=self.repo, cfg=cfg, analyzer=self.analyzer, tokens=tokens,
            image_fetcher=self.download if self.bot else None,
            is_admin=lambda uid: is_admin(self.repo, cfg, uid) or (cfg.demo_mode and uid == -1),
            bot_username=bot_username, health=self.health, classifier_name=self.classifier.name,
        )
        if self.bot:
            from .bot.handlers import notify_release

            ctx.release_notifier = lambda v, p: notify_release(self.bot, self.repo, v, p)

        app = create_app(ctx)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", cfg.port)
        await site.start()
        log.info("Дашборд слушает порт %s", cfg.port)

        tasks = [
            asyncio.create_task(self.scheduler(), name="scheduler"),
            asyncio.create_task(self.flusher(), name="flusher"),
            asyncio.create_task(self.heartbeat(), name="heartbeat"),
        ]
        dp = None
        if self.bot:
            from aiogram import Dispatcher
            from aiogram.fsm.storage.memory import MemoryStorage

            from .bot.collector import Collector
            from .bot.handlers import build_router

            collector = Collector(self.repo, cfg.tesseract_langs, self.download,
                                  self.upload_screen if self.screen_chat else None)
            resumed = collector.resume_pending()
            if resumed:
                log.info("Дообработка %s скриншотов после перезапуска", resumed)
            dp = Dispatcher(storage=MemoryStorage())
            dp.include_router(build_router(self.repo, cfg, collector, self.analyzer, tokens))
            await self.bot.delete_webhook(drop_pending_updates=False)
            await self.setup_commands()
            from .bot.handlers import sync_chats

            try:
                await sync_chats(self.bot, self.repo)
            except Exception:
                log.warning("Сверка чатов не удалась", exc_info=True)
            tasks.append(asyncio.create_task(dp.start_polling(
                self.bot, handle_signals=False, close_bot_session=False,
                allowed_updates=["message", "edited_message", "channel_post", "edited_channel_post",
                                 "callback_query", "my_chat_member"],
            ), name="polling"))
            log.info("Бот @%s запущен", bot_username)
            if self.repo.replayed:
                await self.notify_admins(f"Focus Pulse: после перезапуска из журнала дописано изменений: {self.repo.replayed}.")

        await self.stop.wait()
        log.info("Остановка: сохраняю несохранённые изменения")
        if dp:
            await dp.stop_polling()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self.repo.commit()
        except Exception:
            log.exception("Не удалось сохранить изменения при остановке")
        await runner.cleanup()
        if self.bot:
            await self.bot.session.close()


class _SecretMask(logging.Filter):
    """Токен бота и ключи не попадают в логи: ошибки загрузки файлов из Telegram содержат токен в адресе."""

    def __init__(self, secrets_: list[str]) -> None:
        super().__init__()
        self.secrets = [x for x in secrets_ if len(x) >= 8]

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        hit = False
        for sec in self.secrets:
            if sec in text or (record.exc_text and sec in record.exc_text):
                hit = True
                text = text.replace(sec, "***")
                if record.exc_text:
                    record.exc_text = record.exc_text.replace(sec, "***")
        if hit:
            record.msg, record.args = text, None
        return True


def install_secret_mask() -> None:
    names = ("TELEGRAM_TOKEN", "ANTHROPIC_API_KEY", "SESSION_SECRET", "VIEW_TOKEN", "JIRA_TOKEN")
    mask = _SecretMask([os.getenv(n, "").strip() for n in names])
    for handler in logging.getLogger().handlers:
        handler.addFilter(mask)


def main() -> None:
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_secret_mask()
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    cfg = load_config()
    rt = Runtime(cfg)

    async def _main():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, rt.stop.set)
            except NotImplementedError:
                pass
        await rt.run()

    asyncio.run(_main())


if __name__ == "__main__":
    main()
