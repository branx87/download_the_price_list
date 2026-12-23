"""Планировщик задач: ERP-синхронизация, обновление прайсов, backfill VFF."""

import asyncio
import logging
import os
import time
from zoneinfo import ZoneInfo

from telegram.ext import Application

from config.settings import settings

_TZ = ZoneInfo(os.getenv('TZ', 'Europe/Moscow'))

logger = logging.getLogger(__name__)


# ─── Надёжная доставка уведомлений ───────────────────────────────────────────
# Telegram-запросы идут через httpx (внутри python-telegram-bot) и иногда
# рвутся на прокси/сети: httpx.ReadError, httpx.ConnectError, httpx.RemoteProtocolError.
# Это НЕ ошибка бизнес-логики — это обрыв транспорта. Поэтому уведомления
# отправляем с ретраями и backoff, а ошибку доставки отделяем от ошибки
# самой синхронизации (иначе в Telegram прилетает вводящее в заблуждение
# «Ошибка авто-ERP», хотя данные в БД уже обновились).

_NOTIFY_MAX_ATTEMPTS = 3
_NOTIFY_BACKOFF_BASE = 2.0  # секунды: 2, 4, 8
# Жёсткий дедлайн на ОДНУ попытку отправки.
# Нужен потому, что httpx read_timeout НЕ применяется к SOCKS5-handshake
# (httpcore/_async/socks_proxy.py: _init_socks5_connection) — при недоступном
# прокси соединение висит до TCP-таймаута ОС (~15-17 мин на Linux) и блокирует
# event loop, т.е. весь бот. wait_for ставит свою границу поверх этого.
_NOTIFY_HARD_TIMEOUT = 45.0


def _is_transport_error(exc: Exception) -> bool:
    """True, если исключение — обрыв транспорта (повторять имеет смысл).

    Иерархия httpx: TransportError → {TimeoutException, NetworkError, ProtocolError}
    TimeoutException и NetworkError — РАЗНЫЕ ветки, поэтому берём корневой
    TransportError как catch-all, а конкретные классы — для читаемости.

    Классы собираем через getattr + фильтр None: набор имён в httpx менялся
    между версиями, и обращение к отсутствующему атрибуту не должно ронять
    проверку (иначе потеряется и ретрай, и диагностика).
    """
    # asyncio.TimeoutError — наш жёсткий дедлайн (Python 3.11+: это же TimeoutError)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    # httpx/requests импортируем лениво — чтобы модуль грузился и без них
    transport_types: list = []
    try:
        import httpx
        for name in (
            'TransportError',   # catch-all: Read/Connect/Timeout/Protocol
            'ReadError',
            'ConnectError',
            'ConnectTimeout',
            'ReadTimeout',
            'WriteTimeout',
            'PoolTimeout',
            'RemoteProtocolError',
            'NetworkError',
            'TimeoutException',
        ):
            cls = getattr(httpx, name, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                transport_types.append(cls)
    except ImportError:
        pass
    try:
        import requests
        for name in ('ConnectionError', 'Timeout'):
            cls = getattr(requests.exceptions, name, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                transport_types.append(cls)
    except (ImportError, AttributeError):
        pass
    return bool(transport_types) and isinstance(exc, tuple(transport_types))


def _is_erp_transport_error(exc: Exception) -> bool:
    """True, если ошибка — обрыв связи именно с 1С-ERP (requests-уровень)."""
    try:
        import requests
    except ImportError:
        return False
    return isinstance(exc, (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
    ))


async def _recv_exact(reader, n: int, buf: bytearray, timeout: float) -> bytes:
    """Читает ровно n байт из сокета. Остаток кладёт в buf.

    Нужно потому, что прокси может прислать несколько ответов одним
    сегментом (например, method-selection и auth-reply вместе) — читать
    «как придёт» нельзя, иначе распарсим мусор.
    """
    while len(buf) < n:
        chunk = await asyncio.wait_for(reader.read(n - len(buf)), timeout=timeout)
        if not chunk:
            raise ConnectionError(
                f'прокси закрыл соединение, не дослал {n - len(buf)} байт'
            )
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


async def _socks5_connect_test(host, port, reader, writer, buf: bytearray,
                               timeout: float, target: str = 'api.telegram.org',
                               target_port: int = 443) -> tuple[bool, str]:
    """SOCKS5 CONNECT к цели — проверяет, что туннель реально живой.

    Проверка авторизации недостаточна: прокси может принять логин/пароль,
    но не пускать трафик. CONNECT отвечает только если прокси реально
    довёл соединение до адресата.
    """
    name = target.encode('ascii')
    writer.write(
        b'\x05\x01\x00\x03' + bytes([len(name)]) + name + target_port.to_bytes(2, 'big')
    )
    await asyncio.wait_for(writer.drain(), timeout=timeout)
    head = await _recv_exact(reader, 4, buf, timeout)
    if head[0] != 0x05:
        return False, f'туннель: неверный ver={head[0]} в ответе CONNECT (ожидался 5)'
    rep = head[1]
    if rep != 0x00:
        return False, f'туннель: CONNECT отклонён (код {rep})'
    atyp = head[3]
    if atyp == 0x01:      # IPv4
        await _recv_exact(reader, 4 + 2, buf, timeout)
    elif atyp == 0x03:    # домен
        ln = (await _recv_exact(reader, 1, buf, timeout))[0]
        await _recv_exact(reader, ln + 2, buf, timeout)
    elif atyp == 0x04:    # IPv6
        await _recv_exact(reader, 16 + 2, buf, timeout)
    return True, f'CONNECT {target}:{target_port} — ок'


async def _probe_proxy(proxy_url: str, timeout: float = 5.0) -> tuple[bool, str]:
    """Проверяет, что прокси РЕАЛЬНО рабочий: полный SOCKS5-handshake с
    авторизацией + CONNECT-тест туннеля.

    Почему именно так (важно!):
    Раньше проба предлагала серверу ТОЛЬКО метод «без авторизации»
    (`\\x05\\x01\\x00`). Прокси отвечал `\\x05\\x02` («давай логин/пароль»),
    и проба радостно возвращала True — хотя httpx/socksio потом падал на
    обмене логин/пароль с «Malformed reply». Итог: failover выбирал
    сломанный прокси, а watchdog не срабатывал.

    Теперь проверяем ровно тот путь, который пройдёт httpx:
      1. Приветствие с методами no-auth + user/pass
      2. Авторизация (если сервер её требует)
      3. CONNECT к api.telegram.org — туннель живой?

    Проба не использует пул httpx — поэтому мёртвый прокси не оставляет
    «занятых» соединений и не исчерпывает connection pool.

    Возвращает (ok, описание).
    """
    if not proxy_url:
        return True, 'прямое соединение (прокси не задан)'

    from urllib.parse import urlparse
    parsed = urlparse(proxy_url)
    scheme = (parsed.scheme or '').lower()
    host = parsed.hostname
    port = parsed.port or (1080 if scheme.startswith('socks') else 8080)
    if not host:
        return True, f'не удалось разобрать PROXY_URL ({proxy_url}), проверка пропущена'

    username = parsed.username or ''
    password = parsed.password or ''

    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
    except asyncio.TimeoutError:
        return False, (
            f'прокси {host}:{port}: TCP-соединение не устанавливается за {timeout:.0f}с'
        )
    except Exception as e:
        return False, f'прокси {host}:{port}: {type(e).__name__}: {e}'

    buf = bytearray()
    try:
        if not scheme.startswith('socks'):
            # HTTP-прокси: достаточно TCP-коннекта
            return True, f'прокси {host}:{port} доступен (TCP-коннект установлен)'

        # 1. Приветствие: предлагаем no-auth И user/pass
        writer.write(b'\x05\x02\x00\x02')
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        reply = await _recv_exact(reader, 2, buf, timeout)

        if reply[0] != 0x05:
            return False, (
                f'прокси {host}:{port}: в ответе на приветствие ver={reply[0]} '
                f'(ожидался 5), байты {reply.hex()}'
            )
        method = reply[1]

        if method == 0xFF:
            return False, (
                f'прокси {host}:{port}: не поддерживает ни no-auth, ни логин/пароль'
            )

        if method == 0x00:
            auth_desc = 'без авторизации'

        elif method == 0x02:
            if not username:
                return False, (
                    f'прокси {host}:{port}: требует логин/пароль, '
                    f'а в PROXY_URL нет credentials'
                )
            u = username.encode('utf-8')
            p = password.encode('utf-8')
            # RFC 1929: VER=1, ULEN, UNAME, PLEN, PASSWD
            writer.write(bytes([0x01, len(u)]) + u + bytes([len(p)]) + p)
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            auth = await _recv_exact(reader, 2, buf, timeout)

            # socksio требует ровно ver==0x01, иначе «Malformed reply»
            if auth[0] != 0x01:
                return False, (
                    f'прокси {host}:{port}: НЕВЕРНЫЙ ответ на авторизацию: {auth.hex()} '
                    f'(ver={auth[0]}, ожидался 1) — socksio выдаст «Malformed reply», '
                    f'бот не поднимется'
                )
            if auth[1] != 0x00:
                return False, (
                    f'прокси {host}:{port}: авторизация отклонена (статус {auth[1]}) — '
                    f'проверьте логин/пароль'
                )
            auth_desc = 'логин/пароль принят'

        else:
            return False, (
                f'прокси {host}:{port}: неподдерживаемый метод авторизации {method}'
            )

        # 3. CONNECT — туннель должен реально работать
        tunnel_ok, tunnel_desc = await _socks5_connect_test(
            host, port, reader, writer, buf, timeout
        )
        if not tunnel_ok:
            return False, f'прокси {host}:{port}: {tunnel_desc}'

        return True, (
            f'SOCKS5-прокси {host}:{port} работает ({auth_desc}, {tunnel_desc})'
        )

    except asyncio.TimeoutError:
        return False, (
            f'прокси {host}:{port}: принял TCP, но не ответил за {timeout:.0f}с '
            f'— вероятно, SOCKS5-сервис завис'
        )
    except ConnectionError as e:
        return False, f'прокси {host}:{port}: {e}'
    except Exception as e:
        return False, f'прокси {host}:{port}: ошибка проверки {type(e).__name__}: {e}'
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass


def proxy_candidates() -> list[str]:
    """Список прокси-кандидатов: PROXY_URLS (через запятую) + PROXY_URL.

    Один прокси — единая точка отказа: 02.11 он «залип» (принимал TCP, но не
    отвечал на SOCKS5-handshake), и оба бота на этом хосте замолчали.
    """
    candidates = [u.strip() for u in (settings.PROXY_URLS or '').split(',') if u.strip()]
    primary = (settings.PROXY_URL or '').strip()
    if primary and primary not in candidates:
        candidates.insert(0, primary)
    return candidates


async def pick_working_proxy(candidates: list[str], interval: float = 60.0) -> str | None:
    """Выбирает первый РАБОЧИЙ прокси; если ни один не работает — ждёт.

    Проверка настоящая (SOCKS5-handshake), а не «порт открыт»: прокси может
    принимать TCP-соединение и при этом не доводить туннель до Telegram.
    """
    if not candidates:
        return None

    while True:
        for url in candidates:
            ok, desc = await _probe_proxy(url)
            if ok:
                logger.info("[SCHEDULER] Прокси выбран: %s", desc)
                return url
            logger.warning("[SCHEDULER] %s", desc)
        logger.error(
            "[SCHEDULER] Ни один прокси-кандидат не работает — жду %.0fс и пробую снова",
            interval,
        )
        await asyncio.sleep(interval)


_PROXY_WATCHDOG_FAILS = 0
_PROXY_START_TIME = time.monotonic()


async def _job_proxy_watchdog(context) -> None:
    """Сторож прокси: мёртвый прокси → перезапуск бота.

    Зависший запрос к Telegram держит слот пула соединений: процесс жив,
    но бот молчит, и docker его не перезапускает. Сторож ловит это по
    результату пробы и перезапускает контейнер — при старте бот заново
    создаёт пул соединений и выбирает рабочий прокси.
    """
    global _PROXY_WATCHDOG_FAILS

    bot_data = getattr(context.application, 'bot_data', None) or {}
    proxy_url = bot_data.get('proxy_url') or settings.PROXY_URL
    if not proxy_url:
        return

    ok, desc = await _probe_proxy(proxy_url)
    if ok:
        if _PROXY_WATCHDOG_FAILS:
            logger.info("[SCHEDULER] Прокси ожил: %s", desc)
        _PROXY_WATCHDOG_FAILS = 0
        return

    _PROXY_WATCHDOG_FAILS += 1
    fails = _PROXY_WATCHDOG_FAILS
    logger.warning(
        "[SCHEDULER] Прокси не отвечает (%d/%d): %s",
        fails, settings.PROXY_WATCHDOG_FAILS, desc,
    )
    if fails < settings.PROXY_WATCHDOG_FAILS:
        return

    uptime = time.monotonic() - _PROXY_START_TIME
    if uptime < settings.PROXY_WATCHDOG_MIN_UPTIME:
        logger.error(
            "[SCHEDULER] Прокси мёртв, но бот работает всего %.0fс — не перезапускаюсь "
            "(иначе получится цикл перезапусков контейнера)", uptime,
        )
        _PROXY_WATCHDOG_FAILS = 0
        return

    logger.critical(
        "[SCHEDULER] Прокси не отвечает %d раз подряд — перезапускаю бота, "
        "docker поднимет контейнер заново", fails,
    )
    os._exit(1)


def _get_notify_bot(context):
    """Бот для уведомлений планировщика.

    Используем ОТДЕЛЬНЫЙ экземпляр с собственным HTTPXRequest (пул на 1
    соединение). Причина: отменённые по таймауту запросы в httpx могут
    не вернуть соединение в пул. Если уведомления шли бы через общий пул
    бота (8 соединений), несколько неудачных попыток исчерпали бы его и
    сломали бы ВСЕ вызовы Telegram API, а не только уведомления.
    """
    try:
        notify_bot = context.bot_data.get('notify_bot')
        if notify_bot is not None:
            return notify_bot
    except Exception:
        pass
    return context.bot


async def _send_telegram_safe(
    bot,
    chat_id,
    text: str,
    attempts: int = _NOTIFY_MAX_ATTEMPTS,
    hard_timeout: float = _NOTIFY_HARD_TIMEOUT,
    probe: bool = True,
) -> bool:
    """Отправляет сообщение в Telegram с ретраями на транспортных ошибках.

    Порядок действий:
      1. Проба прокси (если задан PROXY_URL) — если прокси не отвечает,
         сразу выходим: не тратим время на httpx и не засоряем пул.
      2. Отправка под жёстким дедлайном asyncio.wait_for — ограничивает
         зависание на SOCKS5-handshake, где httpx read_timeout не работает.
      3. Ретраи с backoff только на транспортных ошибках.

    Возвращает True, если сообщение доставлено, False — если все попытки исчерпаны.
    """
    if probe:
        proxy_ok, proxy_desc = await _probe_proxy(settings.PROXY_URL)
        if not proxy_ok:
            logger.error("[SCHEDULER] Прокси недоступен, уведомление не отправлено: %s", proxy_desc)
            return False
        logger.debug("[SCHEDULER] Прокси доступен: %s", proxy_desc)

    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await asyncio.wait_for(
                bot.send_message(chat_id=chat_id, text=text),
                timeout=hard_timeout,
            )
            if attempt > 1:
                logger.info("[SCHEDULER] Уведомление доставлено с %d-й попытки", attempt)
            return True
        except asyncio.TimeoutError:
            last_exc = asyncio.TimeoutError(
                f"превышен дедлайн {hard_timeout:.0f}с на отправку (вероятно, завис SOCKS5-handshake)"
            )
            logger.warning(
                "[SCHEDULER] Таймаут доставки уведомления (%.0fс), попытка %d/%d",
                hard_timeout, attempt, attempts,
            )
            if attempt == attempts:
                break
            await asyncio.sleep(_NOTIFY_BACKOFF_BASE * (2 ** (attempt - 1)))
            continue
        except Exception as e:
            last_exc = e
            if not _is_transport_error(e) or attempt == attempts:
                break
            delay = _NOTIFY_BACKOFF_BASE * (2 ** (attempt - 1))
            logger.warning(
                "[SCHEDULER] Ошибка доставки уведомления (%s), попытка %d/%d, повтор через %.0fс",
                type(e).__name__, attempt, attempts, delay,
            )
            await asyncio.sleep(delay)

    logger.error("[SCHEDULER] Уведомление не доставлено после %d попыток: %s",
                 attempts, last_exc, exc_info=True)
    return False


def register_jobs(app: Application) -> None:
    """Регистрирует все периодические задачи в JobQueue бота."""
    jq = app.job_queue
    if jq is None:
        logger.warning("JobQueue недоступен — задачи не запланированы")
        return

    chat_id = settings.NOTIFY_CHAT_ID

    # --- Сторож прокси ---
    # Регистрируется всегда (даже без чата для уведомлений): он защищает не
    # только уведомления, но и весь бот — при залипшем прокси запросы к
    # Telegram висят и держат слоты пула, бот перестаёт отвечать, а процесс
    # жив и docker его не перезапускает.
    if proxy_candidates():
        jq.run_repeating(
            _job_proxy_watchdog,
            interval=settings.PROXY_WATCHDOG_INTERVAL,
            first=settings.PROXY_WATCHDOG_INTERVAL,
            name='proxy_watchdog',
        )
        logger.info(
            "[SCHEDULER] Сторож прокси включён: проверка раз в %dс, рестарт после %d неудач",
            settings.PROXY_WATCHDOG_INTERVAL, settings.PROXY_WATCHDOG_FAILS,
        )

    if not chat_id:
        logger.warning("NOTIFY_CHAT_ID не задан — автоматические задачи не будут отправлять уведомления")
        return

    # --- ERP: несколько раз в день ---
    erp_times = settings.ERP_SYNC_TIMES  # список datetime.time
    if settings.ERP_BASE_URL and erp_times:
        for t in erp_times:
            t_aware = t.replace(tzinfo=_TZ)
            jq.run_daily(
                _job_erp_sync,
                time=t_aware,
                chat_id=chat_id,
                name=f"erp_sync_{t.strftime('%H%M')}",
            )
        times_str = ", ".join(t.strftime("%H:%M") for t in erp_times)
        logger.info(f"[SCHEDULER] ERP-синхронизация запланирована на: {times_str}")
    else:
        logger.info("[SCHEDULER] ERP-синхронизация не запланирована (нет ERP_BASE_URL или ERP_SYNC_TIMES)")

    # --- Синхронизация прайсов ---
    sync_days = settings.SYNC_ALL_DAYS     # tuple[int, ...], 0=пн (Python-стиль)
    sync_time = settings.SYNC_ALL_TIME     # datetime.time
    if sync_time is not None and sync_days:
        sync_time_aware = sync_time.replace(tzinfo=_TZ)
        # PTB 20+: days 0-6 = Sun-Sat. settings использует 0=Пн (Python-стиль).
        # Конвертируем: ptb_day = (python_weekday + 1) % 7
        ptb_days = tuple((d + 1) % 7 for d in sync_days)
        jq.run_daily(
            _job_sync_all,
            time=sync_time_aware,
            days=ptb_days,
            chat_id=chat_id,
            name="sync_all_weekly",
        )
        day_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        days_str = ",".join(day_names[d] for d in sync_days)
        logger.info(f"[SCHEDULER] sync_all запланирован на {days_str} {sync_time.strftime('%H:%M')}")


# ---------------------------------------------------------------------------
# Задачи
# ---------------------------------------------------------------------------

async def _job_erp_sync(context) -> None:
    """Периодическая синхронизация ERP с уведомлением в Telegram.

    Разделены две независимые фазы:
      1. Сама синхронизация (запись в БД) — тут ловим ошибки бизнес-логики/1С.
      2. Доставка отчёта в Telegram — тут ловим обрывы транспорта (httpx.*).
    Раньше всё было в одном try, из-за чего обрыв сети до Telegram
    выглядел как «Ошибка авто-ERP», хотя данные уже записались в БД.
    """
    chat_id = context.job.chat_id
    logger.info("[SCHEDULER] Запуск ERP-синхронизации...")

    # ── Фаза 1: сама синхронизация ─────────────────────────────────────────
    try:
        from adapters.erp.erp_client import ErpClient
        from adapters.database.sql_repository import SqlRepository
        from domain.services.erp_sync_service import ErpSyncService
        from adapters.qdrant.qdrant_nomenclature import QdrantNomenclature

        erp_client = ErpClient(
            base_url=settings.ERP_BASE_URL,
            login=settings.ONE_C_LOGIN,
            password=settings.ONE_C_PASSWORD,
            deleted_url=settings.ERP_DELETED_URL or None,
            characteristics_url=settings.ERP_CHARACTERISTICS_URL or None,
        )
        repository = SqlRepository(settings.DATABASE_URL)
        qdrant = QdrantNomenclature(settings.QDRANT_URL, settings.QDRANT_COLLECTION)
        service = ErpSyncService(erp_client, repository, qdrant=qdrant)

        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, service.sync_from_erp)

        logger.info("[FIX] ERP-синхронизация завершена: added=%s, updated=%s, skipped=%s, удалено_мусора=%s, перепривязано=%s",
                    result.added, result.updated, result.skipped_existing,
                    result.deleted_from_pricelist, result.rebound)

        has_changes = (result.added > 0 or result.updated > 0
                       or result.deleted_from_pricelist > 0
                       or result.rebound > 0
                       or result.char_added > 0 or result.char_reactivated > 0
                       or result.char_deactivated > 0
                       or result.char_renamed > 0 or result.char_deleted > 0)
        logger.info("[FIX] Есть изменения: %s", has_changes)

        if not has_changes:
            logger.info("[SCHEDULER] Нет изменений в ERP — отчёт не отправлен")
            return

        lines = [
            "📊 Автоматическая ERP-синхронизация:",
            f"📥 Получено: {result.total_received}",
            f"➕ Добавлено: {result.added}",
            f"🔗 Привязано: {result.updated}",
            f"⏭ Пропущено: {result.skipped_existing}",
        ]
        if result.deleted_from_pricelist:
            lines.append(f"🚫 Удалено из прайса (мусор из 1С): {result.deleted_from_pricelist}")
        if result.rebound:
            lines.append(f"♻️ Перепривязано на живой код 1С: {result.rebound}")
        if (result.char_added or result.char_reactivated or result.char_deactivated
                or result.char_renamed or result.char_deleted):
            lines.append(
                f"🧬 Характеристики: +{result.char_added + result.char_reactivated}, "
                f"заменено {result.char_renamed}, скрыто {result.char_deactivated}"
            )
        if result.char_types_linked or result.char_types_unmatched:
            lines.append(
                f"🧬 Общие характеристики: привязано {result.char_types_linked} позиций, "
                f"без вида {result.char_types_unmatched}"
            )
        if result.errors:
            lines.append(f"❌ Ошибок: {result.errors}")

        # Нормализуем все варианты 'по запросу' → 'Цена по запросу' по всей таблице
        if hasattr(repository, 'normalize_price_on_request_text'):
            normalized = repository.normalize_price_on_request_text()
            if normalized:
                lines.append(f"🔤 Нормализовано 'Цена по запросу': {normalized}")

        report = "\n".join(lines)

    except Exception as e:
        # Фаза 1 упала — тут честно говорим, что именно сломалось.
        logger.error("[SCHEDULER] Ошибка ERP-синхронизации: %s", e, exc_info=True)
        err_type = type(e).__name__
        detail = str(e)[:250] or 'без описания'
        if _is_erp_transport_error(e):
            detail = (
                f"Нет связи с 1С-ERP ({settings.ERP_BASE_URL}). "
                f"Проверьте ERP_BASE_URL и доступность сервиса."
            )
        await _send_telegram_safe(
            _get_notify_bot(context), chat_id,
            f"❌ <b>Ошибка ERP-синхронизации</b>\n\n"
            f"<b>{err_type}</b>\n{detail}",
        )
        return

    # ── Фаза 2: доставка отчёта ────────────────────────────────────────────
    notify_bot = _get_notify_bot(context)
    delivered = await _send_telegram_safe(notify_bot, chat_id, report)
    if delivered:
        logger.info("[SCHEDULER] Отчёт отправлен: added=%s, linked=%s", result.added, result.updated)
    else:
        # Отчёт не доехал, но данные в БД обновились — сообщаем об этом отдельно
        # и обязательно логируем содержимое, чтобы ничего не потерялось.
        logger.error("[SCHEDULER] Отчёт НЕ доставлен. Содержимое:\n%s", report)
        proxy_ok, proxy_desc = await _probe_proxy(settings.PROXY_URL)
        reason = proxy_desc if not proxy_ok else "обрыв связи с Telegram API"
        await _send_telegram_safe(
            notify_bot, chat_id,
            "⚠️ <b>ERP-синхронизация выполнена, но отчёт не доставлен</b>\n\n"
            f"Причина: {reason}\n"
            "Данные в БД обновлены.\n"
            f"Добавлено: {result.added}, привязано: {result.updated}.\n"
            "Подробности — в logs/sync.log",
            probe=False,  # прокси уже проверен, второй раз не тратим время
        )


async def _job_sync_all(context) -> None:
    """Еженедельная синхронизация всех прайсов с backfill VFF."""
    chat_id = context.job.chat_id
    logger.info("[SCHEDULER] Запуск еженедельной синхронизации прайсов...")

    await _send_telegram_safe(
        _get_notify_bot(context), chat_id,
        "🔄 Запуск еженедельной синхронизации прайсов...",
    )

    vendors = ['KEAZ', 'ОВЕН', 'EKF', 'IEK', 'DKC', 'CHINT']
    results_lines = []

    for vendor in vendors:
        try:
            from utils.normalizer import ArticleNormalizer
            from vendors.registry import VendorRegistry
            from adapters.database.sql_repository import SqlRepository
            from domain.services.sync_service import SyncService
            from domain.services.report_service import ReportService

            normalizer = ArticleNormalizer()
            registry = VendorRegistry(settings.PRICE_FILES_DIR, normalizer)
            repository = SqlRepository(settings.DATABASE_URL)
            report_service = ReportService(settings.PROJECT_ROOT / "reports")

            downloader = registry.create_downloader(vendor)
            parser = registry.create_parser(vendor)

            service = SyncService(
                downloader=downloader,
                parser=parser,
                repository=repository,
                price_change_threshold=settings.PRICE_CHANGE_THRESHOLD,
                report_service=report_service,
            )

            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, service.sync_vendor, vendor)

            if result.success:
                parts = [f"✅ {vendor}: {result.total_items}"]
                if result.new_items:
                    parts.append(f"➕{result.new_items}")
                if result.updated_items:
                    parts.append(f"🔄{result.updated_items}")
                if result.restored_items:
                    parts.append(f"♻️{result.restored_items}")
                if result.disappeared_items:
                    parts.append(f"👻{result.disappeared_items}")
                results_lines.append(" | ".join(parts))
            else:
                results_lines.append(f"❌ {vendor}: {result.error_message[:80]}")

        except Exception as e:
            logger.error("[SCHEDULER] Ошибка синхронизации %s: %s", vendor, e, exc_info=True)
            results_lines.append(f"❌ {vendor}: {str(e)[:80]}")

    # Backfill VendorForFilter после обновления прайсов
    backfill_count = 0
    try:
        repository = SqlRepository(settings.DATABASE_URL)
        synonyms_map = repository.get_synonyms_map()
        backfill_count = repository.backfill_vendor_for_filter(synonyms_map)
        if backfill_count:
            results_lines.append(f"\n🏷 VendorForFilter заполнен для {backfill_count} записей")
    except Exception as e:
        logger.error("[SCHEDULER] Ошибка backfill VFF: %s", e)

    report = "📊 Еженедельная синхронизация:\n\n" + "\n".join(results_lines)
    if len(report) > 4000:
        report = report[:3900] + "\n\n... (обрезано)"

    delivered = await _send_telegram_safe(_get_notify_bot(context), chat_id, report)
    if delivered:
        logger.info("[SCHEDULER] Еженедельная синхронизация завершена")
    else:
        logger.error("[SCHEDULER] Еженедельный отчёт НЕ доставлен. Содержимое:\n%s", report)
