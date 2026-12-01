from pathlib import Path
from typing import Dict, Any, Optional
from dataclasses import dataclass, field
import inspect

from adapters.downloaders.simple_http import SimpleHttpDownloader
from adapters.downloaders.auth_http import AuthHttpDownloader
from adapters.downloaders.iek_downloader import IekDownloader
from adapters.downloaders.chint_downloader import ChintDownloader
from adapters.downloaders.ekf_downloader import EkfDownloader
from adapters.downloaders.owen_downloader import OwenDownloader
from adapters.downloaders.upload_downloader import UploadDownloader
from adapters.parsers.excel_parser import ExcelParser
from adapters.parsers.akel_parser import AkelParser
from adapters.parsers.flexible_price_parser import FlexiblePriceParser
from utils.normalizer import ArticleNormalizer
from adapters.downloaders.dkc_downloader import DkcDownloader

from datetime import datetime

@dataclass
class VendorConfig:
    """Конфигурация одного вендора"""
    name: str
    downloader_class: type
    downloader_params: Dict[str, Any]
    parser_config: Dict[str, Any]
    # Если задан — create_parser() вернёт экземпляр этого класса вместо ExcelParser
    parser_class: Optional[type] = None


class VendorRegistry:
    """Реестр всех вендоров"""

    def __init__(self, download_dir: Path, normalizer: ArticleNormalizer):
        self.download_dir = download_dir
        self.normalizer = normalizer
        self._vendors = self._init_vendors()

    def _init_vendors(self) -> Dict[str, VendorConfig]:
        """Инициализация конфигураций всех вендоров"""
        return {
            'KEAZ': VendorConfig(
                name='KEAZ',
                downloader_class=SimpleHttpDownloader,
                downloader_params={
                    'download_dir': self.download_dir,
                    'url': 'https://files.keaz.ru/ftp/keaz.xls'
                },
                parser_config={
                    'engine': 'xlrd',
                    'columns': {
                        'article': 'Артикул',
                        'description': 'Номенклатура',
                        'price': 'Цена (с НДС) руб.',
                        'units': 'Ед.',
                        'storage': 'Складской статус в Курске'
                    }
                }
            ),

            'ОВЕН': VendorConfig(
                name='ОВЕН',
                downloader_class=OwenDownloader,
                downloader_params={
                    'download_dir': self.download_dir,
                    'url': 'https://owen.ru/downloads/price_owen.xlsx'
                },
                parser_config={
                    'engine': 'openpyxl',
                    'concat_article_to_description': True,
                    'columns': {
                        'article': 'Артикул',
                        'description': 'Наименование полное',
                        'price': 'Цена с НДС',
                        'units': 'шт',
                        'storage': 'Срок поставки'
                    }
                }
            ),

            'EKF': VendorConfig(
                name='EKF',
                downloader_class=EkfDownloader,
                downloader_params={
                    'download_dir': self.download_dir
                },
                parser_config={
                    'engine': 'openpyxl',
                    'columns': {
                        'article': 'Артикул',
                        'description': 'Номенклатура',
                        'price': 'Базовая цена,                   с НДС',
                        'units': 'Ед.'
                    }
                }
            ),

            # ========== ИСПРАВЛЕННЫЙ IEK ==========
            'IEK': VendorConfig(
                name='IEK',
                downloader_class=IekDownloader,
                downloader_params={'download_dir': self.download_dir},
                parser_config={
                    'engine': 'openpyxl',
                    # Строки 5 и 6 (0-based) объединяются в заголовок, данные с строки 7
                    'header_rows_combine': [5, 6],
                    'data_start_row': 7,
                    'columns': {
                        'article': 'Артикул',
                        'description': 'Наименование',
                        'price': 'Базовая цена с НДС (22%)',
                        'units': 'Ед.'
                    }
                }
            ),

            'DKC': VendorConfig(
                name='DKC',
                downloader_class=DkcDownloader,
                downloader_params={'download_dir': self.download_dir},
                parser_config={
                    'engine': 'openpyxl',
                    'columns': {
                        'article': 'Код',
                        'description': 'Описание',
                        'price': 'Цена с НДС, руб./м(шт)',  # или 'Price' - проверь в файле
                        'units': 'Ед. Изм.'
                    }
                }
            ),

            # ========== ИСПРАВЛЕННЫЙ CHINT ==========
            'CHINT': VendorConfig(
                name='CHINT',
                downloader_class=ChintDownloader,  # ← Специальный downloader
                downloader_params={
                    'download_dir': self.download_dir
                    # URL не нужен - они внутри ChintDownloader
                },
                parser_config={
                    'engine': 'openpyxl',
                    'columns': {
                        'article': 'Артикул',
                        'description': 'Наименование',
                        'price': 'Тариф с НДС, руб',
                        'units': 'Ед.'
                    }
                }
            ),

            # ========== МЕКО (загрузка файла вручную через бота) ==========
            'МЕКО': VendorConfig(
                name='МЕКО',
                downloader_class=UploadDownloader,
                downloader_params={},
                parser_config={
                    'engine': 'openpyxl',
                    'sheet_name_pattern': 'Прайс',
                    'header_row': 0,
                    'columns': {
                        'article': 'Артикул',
                        'description': 'Наименование',
                        'price': 'Цена с НДС, руб.',
                    }
                }
            ),

            # ========== SE / Систем Электрик (загрузка файла вручную через бота) ==========
            'SE': VendorConfig(
                name='SE',
                downloader_class=UploadDownloader,
                downloader_params={},
                parser_config={
                    'engine': 'openpyxl',
                    'sheet_name_pattern': 'Тариф Москва',
                    'header_row': 2,
                    'columns': {
                        'article': 'Референс',
                        'description': 'Описание референса',
                        # поиск по подстроке — дата в названии меняется каждый прайс
                        'price': 'без НДС',
                        'units': 'Единица измерения',
                        'storage': 'со склада\nМосква',
                    }
                }
            ),

            # ========== AKEL (загрузка файла вручную через бота) ==========
            'AKEL': VendorConfig(
                name='AKEL',
                # UploadDownloader не используется через registry — хендлер создаёт его напрямую.
                # Указываем класс только для полноты записи в реестре.
                downloader_class=UploadDownloader,
                downloader_params={},
                parser_config={},
                parser_class=AkelParser,
            ),

            # ========== GENERIC (универсальный парсер для прайсов с произвольными колонками) ==========
            # Триггер: ключевое слово 'generic' в имени файла (см. _FILENAME_VENDOR_MAP в bot/handlers.py).
            # Вендор берётся из колонки 'Производитель' (vendor_from_column=True).
            # Если колонки нет — используется default_vendor из конфига.
            'GENERIC': VendorConfig(
                name='GENERIC',
                downloader_class=UploadDownloader,
                downloader_params={},
                parser_config={
                    'vendor_from_column': True,
                    'default_vendor': 'GENERIC',
                    # column_aliases можно переопределить здесь, но дефолт из FlexiblePriceParser
                    # уже покрывает оба формата, описанных в задаче.
                },
                parser_class=FlexiblePriceParser,
            ),
        }

    def get_vendor_names(self) -> list:
        """Получить список всех вендоров"""
        return list(self._vendors.keys())

    def create_downloader(self, vendor: str):
        """Создать загрузчик для вендора"""
        config = self._vendors.get(vendor)
        if not config:
            raise ValueError(f"Неизвестный вендор: {vendor}")

        return config.downloader_class(**config.downloader_params)

    def create_parser(self, vendor: str):
        """Создать парсер для вендора.

        Для кастомных парсеров (parser_class) прокидывает parser_config и
        normalizer в конструктор: `parser_class(parser_config, normalizer)`.
        Без этого parser_config из реестра теряется и парсер работает
        с дефолтными настройками (например, vendor_from_column=False вместо
        ожидаемого True для GENERIC — vendor всегда «GENERIC» в БД).

        Сигнатуры конструкторов у кастомных парсеров разные, поэтому набор
        аргументов подбирается по сигнатуре (см. _instantiate_parser):
        раньше реестр всегда звал `cls(config, normalizer)` — парсер без
        параметризованного конструктора падал с «AkelParser() takes no arguments».
        """
        config = self._vendors.get(vendor)
        if not config:
            raise ValueError(f"Неизвестный вендор: {vendor}")

        if config.parser_class is not None:
            return self._instantiate_parser(config.parser_class, config.parser_config)

        return ExcelParser(config.parser_config, self.normalizer)

    def _instantiate_parser(self, cls, parser_config):
        """Создать экземпляр кастомного парсера, подстроив вызов под его сигнатуру.

        Поддерживаются варианты:
        - `__init__` отсутствует (наследуется object.__init__) → вызов без аргументов;
        - `__init__(self, config)` → передаём parser_config;
        - `__init__(self, config, normalizer)` → передаём оба;
        - `__init__(self, *args, ...)` → передаём оба.

        При несовпадении ожиданий делается каскадная попытка с меньшим
        числом аргументов, чтобы реестр не ронял вендора из-за чужой сигнатуры.
        """
        init = getattr(cls, '__init__', None)
        if init is None or init is object.__init__:
            return cls()

        try:
            params = list(inspect.signature(init).parameters.values())
        except (TypeError, ValueError):
            params = []

        positional = [
            p for p in params
            if p.name != 'self'
            and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
        ]
        has_varargs = any(p.kind is p.VAR_POSITIONAL for p in positional)
        named = [p for p in positional if p.kind is not p.VAR_POSITIONAL]

        # Собираем кандидаты: от максимально полного к минимальному.
        attempts = []
        if has_varargs or len(named) >= 2:
            attempts.append((parser_config, self.normalizer))
        if len(named) >= 1:
            # Если единственный параметр похож на нормализатор — отдаём его.
            if 'normalizer' in named[0].name.lower():
                attempts.append((self.normalizer,))
            else:
                attempts.append((parser_config,))
        attempts.append(())

        last_exc = None
        for args in attempts:
            try:
                return cls(*args)
            except TypeError as e:
                msg = str(e)
                if 'takes no arguments' in msg or 'positional argument' in msg:
                    last_exc = e
                    continue
                raise
        raise last_exc
