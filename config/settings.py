import os
import sys
from datetime import time
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

class Settings:
    """Настройки приложения"""
    PROJECT_ROOT = Path(__file__).parent.parent
    PRICE_FILES_DIR = PROJECT_ROOT / "price_files"
    LOG_DIR = PROJECT_ROOT / "logs"

    @property
    def DATABASE_URL(self):
        """Строит connection string для MSSQL из настроек, или берёт из env"""
        url = os.getenv('DATABASE_URL', '')
        if url:
            return url
        if not self.MSSQL_SERVER:
            return 'sqlite:///./prices.db'  # fallback для локальной разработки
        from urllib.parse import quote_plus
        driver = "ODBC Driver 18 for SQL Server"
        trust = "yes" if self.MSSQL_TRUST_CERT == "yes" else "no"
        params = quote_plus(
            f"DRIVER={{{driver}}};SERVER={self.MSSQL_SERVER};"
            f"DATABASE={self.MSSQL_DATABASE};UID={self.MSSQL_USERNAME};"
            f"PWD={self.MSSQL_PASSWORD};TrustServerCertificate={trust}"
        )
        return f"mssql+pyodbc:///?odbc_connect={params}"

    BOT_TOKEN = os.getenv('BOT_TOKEN', '')
    DKC_LOGIN = os.getenv('DKC_LOGIN', 'branx')
    DKC_PASSWORD = os.getenv('DKC_PASSWORD', '11051987')
    PRICE_CHANGE_THRESHOLD = 0.01

    # MSSQL настройки
    MSSQL_SERVER = os.getenv('MSSQL_SERVER', '')
    MSSQL_DATABASE = os.getenv('MSSQL_DATABASE', 'Total_Price')
    MSSQL_USERNAME = os.getenv('MSSQL_USERNAME', 'sa')
    MSSQL_PASSWORD = os.getenv('MSSQL_PASSWORD', '')
    MSSQL_TRUST_CERT = os.getenv('MSSQL_TRUST_CERT', 'yes')

    # 1C-ERP интеграция
    ONE_C_LOGIN = os.getenv('ONE_C_LOGIN', '')
    ONE_C_PASSWORD = os.getenv('ONE_C_PASSWORD', '')
    ERP_BASE_URL = os.getenv('ERP_BASE_URL', '')

    # Лента отзывов: номенклатура, помеченная в 1С как «мусор»
    # (ПометкаУдаления, ## в наименовании/артикуле, ДУБЛЬ).
    # Основная выгрузка Nomenklatura такие позиции молча выбрасывает,
    # поэтому потребитель не знает, что позиция была у него, а потом исчезла.
    # Если не задан — строится из ERP_BASE_URL (соседний метод NomenklaturaDeleted).
    ERP_DELETED_URL = os.getenv('ERP_DELETED_URL', '')

    # Общие характеристики номенклатуры (эндпоинт 1С отдаёт словарь
    # { "<GUID вида номенклатуры>": {"name": "...", "characteristics": [...]} }).
    # Если не задан — пробуются соседние методы от ERP_BASE_URL:
    # Characteristics, NomenklaturaCharacteristics, GeneralCharacteristics.
    # Индивидуальные характеристики приходят в самой позиции
    # (characteristics_mode = "individual", characteristics = [...]).
    ERP_CHARACTERISTICS_URL = os.getenv('ERP_CHARACTERISTICS_URL', '')

    # Файл с метками отзывов: какие позиции помечены именно по данным 1С.
    # По нему понимаем, что именно можно вернуть в активные, когда метку в 1С сняли.
    ERP_TOMBSTONE_FILE = PROJECT_ROOT / "data" / "erp_tombstones.json"

    # Векторная БД (Qdrant): помнит номенклатуру, которую 1С уже не отдаёт.
    # Нужна, чтобы найти второй код той же позиции (в 1С у позиции бывает
    # два кода: рабочий и помеченный) и перепривязать строку прайса.
    QDRANT_URL = os.getenv('QDRANT_URL', 'http://192.168.10.19:6333')
    QDRANT_COLLECTION = os.getenv('QDRANT_COLLECTION', 'nomenklatura')

    # Прокси для Telegram (опционально). Нужен планировщику для быстрой
    # проверки доступности прокси перед отправкой уведомлений.
    PROXY_URL = os.getenv('PROXY_URL', '') or ''

    # PROXY_URLS — список прокси-кандидатов через запятую (socks5://... или
    # http://...). Нужен, когда основной прокси периодически отваливается:
    # бот на старте выбирает первый РАБОЧИЙ, а не висит на мёртвом.
    # Порядок задаёт PROXY_URLS; PROXY_URL, если его нет в списке, добавляется
    # первым.
    PROXY_URLS = os.getenv('PROXY_URLS', '') or ''

    # Сторож прокси: если прокси не отвечает N проверок подряд — бот сам
    # перезапускается (os._exit), docker поднимает контейнер заново, и бот
    # пересоздаёт пул соединений и выбирает живой прокси.
    PROXY_WATCHDOG_INTERVAL = int(os.getenv('PROXY_WATCHDOG_INTERVAL', '60') or '60')
    PROXY_WATCHDOG_FAILS = int(os.getenv('PROXY_WATCHDOG_FAILS', '3') or '3')
    # Первые N секунд после старта рестарт запрещён — иначе при мёртвом прокси
    # получится цикл перезапусков контейнера.
    PROXY_WATCHDOG_MIN_UPTIME = int(os.getenv('PROXY_WATCHDOG_MIN_UPTIME', '300') or '300')

    # NSI (engineering-assistant) — векторная БД номенклатуры 1С
    # Поиск: GET {NSI_API_URL}/search?article=...&name=...&top_k=10
    # Источник: engineering-assistant/backend/app/routers/nsi.py:345
    NSI_API_URL = os.getenv('NSI_API_URL', 'http://192.168.10.19:8000/api/nsi')
    NSI_REQUEST_TIMEOUT = int(os.getenv('NSI_REQUEST_TIMEOUT', '30') or '30')

    # Типы номенклатуры из 1C, которые НЕ нужно заносить в БД.
    # Пример: ERP_SKIP_ITEM_TYPES=Товары на складах (41),Прочие материалы (10.06)
    @property
    def ERP_SKIP_ITEM_TYPES(self) -> set[str]:
        raw = os.getenv('ERP_SKIP_ITEM_TYPES', '')
        if not raw:
            return set()
        return {t.strip() for t in raw.split(',') if t.strip()}

    # Типы номенклатуры из 1C, которые НУЖНО заносить в БД (allow list).
    # Если задан — пропускаются ТОЛЬКО перечисленные виды, остальные отсекаются.
    # Приоритет: ERP_ALLOWED_ITEM_TYPES > ERP_SKIP_ITEM_TYPES
    # Пример: ERP_ALLOWED_ITEM_TYPES=Сырье и материалы (10.01),Лакокрасочные материалы (ЛКМ) (10.06)
    @property
    def ERP_ALLOWED_ITEM_TYPES(self) -> set[str]:
        raw = os.getenv('ERP_ALLOWED_ITEM_TYPES', '')
        if not raw:
            return set()
        return {t.strip() for t in raw.split(',') if t.strip()}

    # Производители из 1C, которых НЕ нужно заносить в БД.
    # Пример: ERP_SKIP_MANUFACTURERS=ШИНА,RSVET,МЕКО,MEKO,ООО "ЕРС-КОМПЛЕКТ"
    @property
    def ERP_SKIP_MANUFACTURERS(self) -> set[str]:
        raw = os.getenv('ERP_SKIP_MANUFACTURERS', '')
        if not raw:
            return set()
        return {m.strip().lower() for m in raw.split(',') if m.strip()}

    # Доступ: список Telegram user ID через запятую
    @property
    def ADMIN_IDS(self) -> set[int]:
        raw = os.getenv('ADMIN_IDS', '')
        if not raw:
            return set()
        return {int(x.strip()) for x in raw.split(',') if x.strip().isdigit()}

    # --- Планировщик ---
    # Chat ID для уведомлений (узнать: отправь /start боту, посмотри в логах)
    NOTIFY_CHAT_ID = int(os.getenv('NOTIFY_CHAT_ID', '0')) or None

    # ERP: расписание (часы через запятую, например "8,13,18")
    @property
    def ERP_SYNC_TIMES(self) -> list[time]:
        raw = os.getenv('ERP_SYNC_TIMES', '')
        if not raw:
            return []
        times = []
        for part in raw.split(','):
            part = part.strip()
            if ':' in part:
                h, m = part.split(':')
                times.append(time(int(h), int(m)))
            elif part.isdigit():
                times.append(time(int(part), 0))
        return times

    # Sync all: день(и) недели (0=пн, 6=вс) и время
    # Примеры: "0" — только пн, "0,1,2,3,4,5,6" — каждый день
    @property
    def SYNC_ALL_DAYS(self) -> tuple[int, ...]:
        raw = os.getenv('SYNC_ALL_DAY', '0')
        return tuple(int(d.strip()) for d in raw.split(',') if d.strip().isdigit())

    @property
    def SYNC_ALL_TIME(self) -> time | None:
        raw = os.getenv('SYNC_ALL_TIME', '').strip().split(',')[0].strip()
        if not raw:
            return None
        if ':' in raw:
            h, m = raw.split(':', 1)
            return time(int(h), int(m))
        if raw.isdigit():
            return time(int(raw), 0)
        return None

    # --- Bitrix24 Bot ---
    # REST webhook URL (https://your.bitrix24.ru/rest/<user_id>/<token>/)
    BITRIX_REST_URL = os.getenv('BITRIX_REST_URL', '')
    # ID бота (из imbot.register или настроек)
    BITRIX_BOT_ID = int(os.getenv('BITRIX_BOT_ID', '0') or '0')
    # Порт FastAPI-сервера для приёма webhook от PHP-relay
    B24_BOT_PORT = int(os.getenv('B24_BOT_PORT', '7778') or '7778')
    # Токен для исходящих запросов Python→PHP bot_message_sender.php
    B24_WEBHOOK_TOKEN = os.getenv('B24_WEBHOOK_TOKEN', '') or os.getenv('FASTAPI_WEBHOOK_TOKEN', '')
    # ID группового чата для отправки алертов (например: chat22191)
    BITRIX_ALERT_CHAT_ID = os.getenv('BITRIX_ALERT_CHAT_ID', '')
    # PHP-эндпоинт для отправки сообщений от имени бота (обходит 403 у imbot.message.add)
    # Пример: http://192.168.10.12/local/ajax/bot_message_sender.php
    BITRIX_BOT_SENDER_URL = os.getenv('BITRIX_BOT_SENDER_URL', '')

    # Список Bitrix24 user ID, которым разрешено использовать бота
    @property
    def B24_ADMIN_IDS(self) -> set[int]:
        raw = os.getenv('B24_ADMIN_IDS', '')
        if not raw:
            return set()
        return {int(x.strip()) for x in raw.split(',') if x.strip().isdigit()}

    # Путь к Python из виртуального окружения
    @property
    def PYTHON_PATH(self):
        """Возвращает путь к Python интерпретатору"""
        if hasattr(sys, 'real_prefix') or (hasattr(sys, 'base_prefix') and sys.base_prefix != sys.prefix):
            return sys.executable

        venv_python = self.PROJECT_ROOT / "venv" / "Scripts" / "python.exe"
        if venv_python.exists():
            return str(venv_python)

        return 'python'

    def __init__(self):
        self.PRICE_FILES_DIR.mkdir(exist_ok=True, parents=True)
        self.LOG_DIR.mkdir(exist_ok=True, parents=True)

settings = Settings()
