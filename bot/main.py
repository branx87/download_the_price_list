import asyncio
import logging
import os
import sys
from pathlib import Path

from telegram import Bot
from telegram.ext import Application, ApplicationBuilder, CommandHandler, CallbackQueryHandler, MessageHandler, filters
from telegram.error import NetworkError, TimedOut, Conflict
from telegram.request import HTTPXRequest
from dotenv import load_dotenv

from config.logging_config import setup_logging
from config.settings import settings

setup_logging(settings.LOG_DIR)

# Импортируем обработчики
from bot.handlers import (
    start_command,
    sync_command,
    sync_all_command,
    check_command,
    check_all_command,
    debug_command,
    status_command,
    vendors_command,
    help_command,
    erp_command,
    db_copy_command,
    synonyms_command,
    add_synonym_command,
    del_synonym_command,
    backfill_vff_command,
    duplicates_command,
    labor_command,
    labor_edit_command,
    shina_command,
    discontinued_command,
    nsi_command,
    button_callback,
    upload_price_handler,
    text_message_handler,
)
from bot.scheduler import register_jobs, pick_working_proxy, proxy_candidates

load_dotenv()
logger = logging.getLogger(__name__)

# Патч для бага в python-telegram-bot 22.x:
# Bot.initialize() устанавливает _initialized=True ДО вызова get_me().
# Если get_me() падает с TimedOut, при повторной попытке initialize() видит
# _initialized=True и пропускает get_me() — бот остаётся без _bot_user.
_orig_bot_initialize = Bot.initialize


async def _patched_bot_initialize(self: Bot) -> None:
    if getattr(self, '_initialized', False) and getattr(self, '_bot_user', None) is None:
        logger.warning("[FIX] Bot._initialized=True но _bot_user=None — сбрасываем флаг для повторного get_me()")
        self._initialized = False
    await _orig_bot_initialize(self)


Bot.initialize = _patched_bot_initialize

# Путь к PID-файлу для защиты от двойного запуска
_PID_FILE = Path(__file__).parent.parent / 'logs' / 'bot.pid'


def _mask_proxy(url: str) -> str:
    """Прокси без пароля — пароль не должен попадать в логи."""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
    except Exception:
        return '***'
    if not parsed.hostname:
        return '***'
    auth = f"{parsed.username}:***@" if parsed.username else ""
    return f"{parsed.scheme}://{auth}{parsed.hostname}:{parsed.port or 1080}"


def _check_and_write_pid() -> None:
    """Проверяем нет ли уже запущенного экземпляра. Пишем PID текущего процесса."""
    if _PID_FILE.exists():
        old_pid = _PID_FILE.read_text().strip()
        try:
            import psutil
            if psutil.pid_exists(int(old_pid)):
                print(f"\n❌ Бот уже запущен (PID {old_pid})!")
                print("Закрой предыдущий экземпляр и попробуй снова.\n")
                sys.exit(1)
        except ImportError:
            logger.warning("Найден старый PID-файл (%s). Убедись что бот не запущен дважды.", old_pid)

    _PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    _PID_FILE.write_text(str(os.getpid()))


def _remove_pid() -> None:
    try:
        _PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


async def error_handler(update: object, context) -> None:
    """Глобальный обработчик ошибок."""
    err = context.error
    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning("[network] %s", err)
    elif isinstance(err, Conflict):
        logger.error("[conflict] Запущен второй экземпляр бота! %s", err)
    else:
        logger.error("[error] %s", err, exc_info=err)


async def main() -> None:
    """Запуск Telegram бота."""

    BOT_TOKEN = os.getenv('BOT_TOKEN', '')
    if not BOT_TOKEN:
        print("\n❌ ОШИБКА: BOT_TOKEN не установлен в .env файле\n")
        return

    _check_and_write_pid()
    app = None
    notify_bot = None  # создаётся ниже; нужен в finally — инициализируем заранее

    try:
        # Прокси для Telegram. Если кандидатов несколько — берём первый РАБОЧИЙ:
        # залипший SOCKS5 принимает TCP-соединение, но не отвечает на
        # handshake, и бот на таком прокси виснет намертво (02.11 так и было).
        # Если не работает ни один кандидат — ждём, не поднимая бота.
        candidates = proxy_candidates()
        proxy_url = await pick_working_proxy(candidates)

        # Для обычных запросов: быстрый connect, нормальный write
        request = HTTPXRequest(
            connection_pool_size=8,
            connect_timeout=15.0,
            read_timeout=30.0,
            write_timeout=30.0,
            pool_timeout=15.0,
            proxy=proxy_url,
        )
        # Для long-polling: read_timeout должен быть > polling timeout Telegram (30с)
        get_updates_request = HTTPXRequest(
            connection_pool_size=1,
            connect_timeout=15.0,
            read_timeout=90.0,
            write_timeout=30.0,
            pool_timeout=15.0,
            proxy=proxy_url,
        )

        if proxy_url:
            print(f"🔄 Используется прокси: {_mask_proxy(proxy_url)}")

        # Отдельный request для УВЕДОМЛЕНИЙ планировщика.
        # Пул на 1 соединение намеренно: отменённые по таймауту запросы в httpx
        # могут не вернуть соединение в пул. Если бы уведомления шли через общий
        # пул бота (8 соединений), несколько неудачных попыток исчерпали бы его
        # и сломали бы ВСЕ вызовы Telegram API, а не только уведомления.
        notify_request = HTTPXRequest(
            connection_pool_size=1,
            connect_timeout=10.0,
            read_timeout=15.0,
            write_timeout=15.0,
            pool_timeout=5.0,
            proxy=proxy_url,
        )
        notify_bot = Bot(token=BOT_TOKEN, request=notify_request)

        app: Application = (
            ApplicationBuilder()
            .token(BOT_TOKEN)
            .request(request)
            .get_updates_request(get_updates_request)
            .build()
        )

        # Активный прокси — сторож должен проверять именно его.
        # ВАЖНО: app.bot_data доступен только после создания Application,
        # поэтому строка обязана стоять здесь, а не выше (иначе app ещё None).
        # Значение нужно до register_jobs(app): сторож читает его оттуда.
        app.bot_data['proxy_url'] = proxy_url

        # Регистрируем обработчики команд
        app.add_handler(CommandHandler("start", start_command))
        app.add_handler(CommandHandler("sync", sync_command))
        app.add_handler(CommandHandler("sync_all", sync_all_command))
        app.add_handler(CommandHandler("check", check_command))
        app.add_handler(CommandHandler("check_all", check_all_command))
        app.add_handler(CommandHandler("debug", debug_command))
        app.add_handler(CommandHandler("status", status_command))
        app.add_handler(CommandHandler("vendors", vendors_command))
        app.add_handler(CommandHandler("help", help_command))
        app.add_handler(CommandHandler("erp", erp_command))
        app.add_handler(CommandHandler("db_copy", db_copy_command))
        app.add_handler(CommandHandler("synonyms", synonyms_command))
        app.add_handler(CommandHandler("add_synonym", add_synonym_command))
        app.add_handler(CommandHandler("del_synonym", del_synonym_command))
        app.add_handler(CommandHandler("backfill_vff", backfill_vff_command))
        app.add_handler(CommandHandler("duplicates", duplicates_command))
        app.add_handler(CommandHandler("labor", labor_command))
        app.add_handler(CommandHandler("labor_edit", labor_edit_command))
        app.add_handler(CommandHandler("shina", shina_command))
        app.add_handler(CommandHandler("discontinued", discontinued_command))
        app.add_handler(CommandHandler("nsi", nsi_command))
        app.add_handler(CallbackQueryHandler(button_callback))
        app.add_handler(MessageHandler(filters.Document.ALL, upload_price_handler))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))
        app.add_error_handler(error_handler)

        # Регистрируем периодические задачи
        register_jobs(app)

        print("\nПодключаемся к Telegram...")

        # Инициализация с ретраями. Bot.initialize() → get_me() идёт через
        # прокси, и любой сбой сети здесь раньше убивал процесс: контейнер
        # выходил с кодом 0, docker его поднимал снова — получался цикл
        # перезапусков раз в секунду (наблюдалось 30.11.2026).
        # Теперь ждём и пробуем снова: процесс жив, логи не засоряются.
        init_attempts = 0
        while True:
            init_attempts += 1
            try:
                await app.initialize()
                break
            except Exception as e:
                wait = min(60, 5 * init_attempts)
                logger.error(
                    "Не удалось подключиться к Telegram (попытка %d): %s: %s — повтор через %dс",
                    init_attempts, type(e).__name__, e, wait,
                )
                # Сбрасываем флаг _initialized, иначе PTB 22.x считает бота
                # инициализированным и больше не вызывает get_me().
                try:
                    app.bot._initialized = False
                    app.bot._bot_user = None
                except Exception:
                    pass
                await asyncio.sleep(wait)
        await app.start()

        # Инициализируем отдельный бот для уведомлений. initialize() делает
        # get_me() — через тот же прокси, поэтому ограничиваем время ожидания,
        # чтобы битый прокси не повесил старт бота.
        try:
            await asyncio.wait_for(notify_bot.initialize(), timeout=30.0)
            app.bot_data['notify_bot'] = notify_bot
            logger.info("Бот уведомлений инициализирован")
        except Exception as e:
            logger.warning(
                "Не удалось инициализировать отдельный бот уведомлений (%s) — "
                "уведомления пойдут через основной бот", e,
            )

        try:
            bot_info = await app.bot.get_me()
            logger.info("Telegram бот запущен! username=%s", bot_info.username)
            print("\n" + "=" * 60)
            print(f"🤖 TELEGRAM БОТ ЗАПУЩЕН (@{bot_info.username})")
            print("=" * 60)
        except Exception as e:
            # Не роняем бота только из-за косметического get_me() —
            # initialize() уже прошёл, значит бот рабочий.
            logger.warning("Не удалось получить профиль бота: %s: %s", type(e).__name__, e)
        print("\n📱 Открой своего бота в Telegram и отправь /start")
        print("\n⌨️ Нажми Ctrl+C для остановки\n")

        await app.updater.start_polling(
            allowed_updates=['message', 'callback_query'],
            drop_pending_updates=True,
            bootstrap_retries=5,
        )

        # Ждём сигнала остановки
        while True:
            await asyncio.sleep(1)

    except (KeyboardInterrupt, SystemExit):
        pass
    except Exception as e:
        logger.critical("Фатальная ошибка: %s", e, exc_info=True)
    finally:
        _remove_pid()
        if app is not None:
            try:
                if app.updater and app.updater.running:
                    await app.updater.stop()
                if app.running:
                    await app.stop()
                await app.shutdown()
            except Exception as e:
                logger.error("Ошибка при остановке: %s", e)
        try:
            if notify_bot is not None:
                await notify_bot.shutdown()
        except Exception as e:
            logger.debug(f"Ошибка при остановке бота уведомлений: {e}")
        logger.info("Бот остановлен.")


if __name__ == '__main__':
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
