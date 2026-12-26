"""
main.py — Точка входа. Запускает бота и планировщик.
"""
import asyncio
import sys
import os
import atexit

# Добавляем корень проекта в PYTHONPATH
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Lock-файл для защиты от повторного запуска
LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".trading_bot.lock")


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс. На Windows os.kill(pid, 0) убивает процесс
    (TerminateProcess), поэтому там проверяем через WinAPI."""
    if sys.platform.startswith("win"):
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # процесс есть, но принадлежит другому пользователю
    except OSError:
        return False


def acquire_lock():
    # O_EXCL: два одновременных старта не должны оба пройти проверку lock'а
    # (раньше второй инстанс "проверял" os.kill(pid, 0) и убивал первый).
    for _ in range(2):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            atexit.register(release_lock)
            return
        except FileExistsError:
            try:
                with open(LOCK_FILE) as f:
                    old_pid = f.read().strip()
                if old_pid.isdigit() and _pid_alive(int(old_pid)):
                    print(f"Bot already running (PID {old_pid}). Exiting.")
                    sys.exit(1)
            except OSError:
                pass
            try:
                os.remove(LOCK_FILE)
            except OSError:
                pass
    print("Could not acquire bot lock (another instance is starting). Exiting.")
    sys.exit(1)


def release_lock():
    try:
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass

from loguru import logger
import config.logger  # noqa — инициализирует логгер

# T3.4 — Prometheus metrics HTTP-сервер (opt-in через METRICS_ENABLED=true)
from monitoring.metrics import _start_metrics_server
_start_metrics_server()

from telegram.ext import Application
from config.settings import config, refresh_runtime_symbols
from data.exchange_client import exchange_client
from storage.database import db
from bot.handlers import register_handlers
from bot.notifier import send_signal, send_error_alert
from scheduler.tasks import TaskScheduler
from context.fetcher import context_fetcher
from web.server import start_web_server
from web.signal_events import dual_notify


async def main():
    acquire_lock()

    logger.info("=" * 60)
    logger.info("  Trading Signal Bot starting...")
    logger.info("=" * 60)

    # Проверяем обязательные переменные
    if not config.telegram.token:
        logger.error("TELEGRAM_BOT_TOKEN is not set! Check .env file.")
        sys.exit(1)

    # Инициализируем БД
    await db.init()
    await refresh_runtime_symbols()
    from config.settings import reload_filter_toggles
    await reload_filter_toggles()

    # Подключаемся к бирже
    await exchange_client.connect()

    # Запускаем веб-сервер (дашборд)
    web_runner = None
    if config.web.enabled:
        try:
            web_runner = await start_web_server()
        except Exception as e:
            logger.warning(f"Web server failed to start: {e}")

    # Создаём Telegram Application с устойчивой к сетевым ошибкам конфигурацией
    from telegram.request import HTTPXRequest
    request = HTTPXRequest(
        connection_pool_size=32,
        connect_timeout=30.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=30.0,
    )
    app = Application.builder().token(config.telegram.token).request(request).build()

    # T3.3 — мониторинг ошибок хендлеров
    from telegram.error import NetworkError, TimedOut

    async def _handle_app_error(_, context):
        if isinstance(context.error, (NetworkError, TimedOut)):
            logger.warning(f"Telegram network issue: {context.error}")
            return
        logger.error(f"Unhandled app error: {context.error}")

    app.add_error_handler(_handle_app_error)
    register_handlers(app)

    # T3.2 — Telegram error sink для ERROR+ логов
    from config.logger import setup_error_sink
    setup_error_sink(app.bot)

    # Настраиваем планировщик
    scheduler = TaskScheduler(notify_callback=dual_notify)
    scheduler.setup()
    scheduler.start()

    logger.info(f"Bot configured:")
    logger.info(f"  Exchange: {config.exchange.name}")
    logger.info(f"  Symbols: {', '.join(config.trading.symbols)}")
    logger.info(f"  Timeframes: {', '.join(config.trading.primary_timeframes)}")
    logger.info(f"  Confirmation TF: {config.trading.confirm_timeframe}")
    logger.info(f"  Channel: {config.telegram.channel_id}")
    if config.web.enabled:
        logger.info(f"  Web Dashboard: http://{config.web.host}:{config.web.port}")

    # F1: запустить фоновый трекинг outcome'ов
    from scheduler.outcome_tracker import outcome_tracker_loop
    asyncio.create_task(outcome_tracker_loop())

    try:
        # Запускаем бота в режиме polling
        logger.info("Starting Telegram bot (polling mode)...")

        async def _teardown_app() -> None:
            """Best-effort сброс Application перед повторной попыткой запуска."""
            for stop in (
                lambda: app.updater.stop() if app.updater else None,
                app.stop,
                app.shutdown,
            ):
                try:
                    await stop()
                except Exception:
                    pass

        attempt = 0
        conflicts = 0
        # Сетевые сбои Telegram при старте (ConnectError/TimedOut) не должны
        # убивать бота: сканер и outcome-tracker уже запущены, ждём восстановления.
        while True:
            attempt += 1
            try:
                await app.initialize()
                await app.start()
                await app.updater.start_polling(
                    drop_pending_updates=True,
                    allowed_updates=["message", "callback_query"],
                )
                break
            except Exception as e:
                await _teardown_app()
                err = str(e)
                if "Unauthorized" in err or "InvalidToken" in err:
                    raise  # плохой токен — повторные бессмысленны
                if "Conflict" in err:
                    conflicts += 1
                    if conflicts >= 5:
                        raise
                    delay = min(conflicts * 5, 60)
                    logger.warning(
                        f"Telegram conflict on attempt {conflicts}, retrying in {delay}s..."
                    )
                else:
                    delay = min(5 * attempt, 60)
                    logger.warning(
                        f"Telegram startup failed (attempt {attempt}): {e} — retrying in {delay}s"
                    )
                await asyncio.sleep(delay)

        logger.info("✅ Bot is running. Press Ctrl+C to stop.")

        # Держим event loop живым
        while True:
            await asyncio.sleep(3600)

    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutdown signal received")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        await send_error_alert(str(e))
    finally:
        logger.info("Shutting down...")
        scheduler.stop()
        await exchange_client.close()
        await context_fetcher.close()
        if web_runner:
            await web_runner.cleanup()
        try:
            if app.updater and app.updater.running:
                await app.updater.stop()
            if app.running:
                await app.stop()
            await app.shutdown()
        except Exception as e:
            logger.warning(f"Telegram teardown error: {e}")
        release_lock()
        logger.info("Bot stopped.")


if __name__ == "__main__":
    # FIX N3: Windows asyncio compatibility
    if sys.platform.startswith("win"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
    except Exception as e:
        logger.error(f"Fatal: {e}", exc_info=True)
        sys.exit(1)
