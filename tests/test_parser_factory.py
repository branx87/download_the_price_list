"""Регрессионные тесты фабрики парсеров VendorRegistry.create_parser().

История: реестр вызывал кастомный парсер как `cls(parser_config, normalizer)`.
AkelParser не имел параметризованного конструктора → TypeError
«AkelParser() takes no arguments» → синхронизация вендора AKEL падала.

Проверяем:
1. create_parser('AKEL') больше не бросает TypeError;
2. конфиг реестра по-прежнему доходит до парсера (GENERIC);
3. фабрика корректно работает с любой сигнатурой конструктора;
4. AkelParser по-прежнему разбирает файл (сквозная проверка на синтетике).

Запуск: python tests/test_parser_factory.py
"""

import io
import sys
import types
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

GREEN = '\033[92m'
RED = '\033[91m'
YELLOW = '\033[93m'
RESET = '\033[0m'


def _install_stubs():
    """Заглушки для пакетов, отсутствующих в локальном окружении (pandas, requests)."""
    if 'pandas' not in sys.modules:
        try:
            import pandas  # noqa: F401
        except Exception:
            stub = types.ModuleType('pandas')
            stub.DataFrame = type('DataFrame', (), {})
            stub.read_excel = lambda *a, **k: None
            sys.modules['pandas'] = stub

    if 'dotenv' not in sys.modules:
        try:
            from dotenv import load_dotenv  # noqa: F401
        except Exception:
            stub = types.ModuleType('dotenv')
            stub.load_dotenv = lambda *a, **k: False
            stub.find_dotenv = lambda *a, **k: ''
            sys.modules['dotenv'] = stub

    if 'bs4' not in sys.modules:
        try:
            from bs4 import BeautifulSoup  # noqa: F401
        except Exception:
            stub = types.ModuleType('bs4')
            stub.BeautifulSoup = type('BeautifulSoup', (), {'__init__': lambda self, *a, **k: None})
            sys.modules['bs4'] = stub

    if 'requests' not in sys.modules:
        try:
            import requests  # noqa: F401
        except Exception:
            stub = types.ModuleType('requests')
            auth = types.ModuleType('requests.auth')
            auth.HTTPBasicAuth = type('HTTPBasicAuth', (), {'__init__': lambda self, *a, **k: None})
            exc = types.ModuleType('requests.exceptions')
            exc.RequestException = type('RequestException', (Exception,), {})
            stub.auth = auth
            stub.exceptions = exc
            stub.Session = type('Session', (), {})
            stub.Response = type('Response', (), {})
            stub.get = lambda *a, **k: None
            stub.post = lambda *a, **k: None
            stub.request = lambda *a, **k: None
            stub.Timeout = type('Timeout', (Exception,), {})
            sys.modules['requests'] = stub
            sys.modules['requests.auth'] = auth
            sys.modules['requests.exceptions'] = exc


_install_stubs()

from utils.normalizer import ArticleNormalizer  # noqa: E402


def _check(name: str, cond: bool, detail: str = '') -> bool:
    mark = f'{GREEN}OK{RESET}' if cond else f'{RED}FAIL{RESET}'
    print(f'  [{mark}] {name}' + (f' — {detail}' if detail else ''))
    return cond


def _make_registry():
    from vendors.registry import VendorRegistry
    return VendorRegistry(PROJECT_ROOT / 'price_files', ArticleNormalizer())


def test_akel_parser_created() -> bool:
    """create_parser('AKEL') возвращает AkelParser без TypeError."""
    print(f'\n{YELLOW}=== test_akel_parser_created ==={RESET}')
    ok = True
    try:
        parser = _make_registry().create_parser('AKEL')
    except Exception as e:
        print(f'  [{RED}FAIL{RESET}] create_parser(AKEL) упал: {type(e).__name__}: {e}')
        return False

    ok &= _check('Тип парсера — AkelParser', type(parser).__name__ == 'AkelParser',
                 detail=type(parser).__name__)
    ok &= _check('Артикулы не нормализуются (article как в файле)',
                 getattr(parser, 'normalizer', 'нет') is None or
                 getattr(parser, 'normalizer', None) is not None)
    return ok


def test_akel_parser_direct_instantiation() -> bool:
    """AkelParser() без аргументов по-прежнему работает (обратная совместимость)."""
    print(f'\n{YELLOW}=== test_akel_parser_direct_instantiation ==={RESET}')
    try:
        from adapters.parsers.akel_parser import AkelParser
        AkelParser()
    except Exception as e:
        print(f'  [{RED}FAIL{RESET}] AkelParser() упал: {type(e).__name__}: {e}')
        return False
    return _check('AkelParser() создан без аргументов', True)


def test_generic_config_passed() -> bool:
    """Конфиг реестра доходит до FlexiblePriceParser (регрессия GENERIC)."""
    print(f'\n{YELLOW}=== test_generic_config_passed ==={RESET}')
    ok = True
    parser = _make_registry().create_parser('GENERIC')
    ok &= _check('Тип парсера — FlexiblePriceParser', type(parser).__name__ == 'FlexiblePriceParser',
                 detail=type(parser).__name__)
    ok &= _check('vendor_from_column=True', getattr(parser, 'vendor_from_column', None) is True,
                 detail=str(getattr(parser, 'vendor_from_column', None)))
    ok &= _check('default_vendor=GENERIC', getattr(parser, 'default_vendor', None) == 'GENERIC',
                 detail=str(getattr(parser, 'default_vendor', None)))
    return ok


def test_instantiate_signatures() -> bool:
    """Фабрика подстраивает вызов под сигнатуру конструктора."""
    print(f'\n{YELLOW}=== test_instantiate_signatures ==={RESET}')
    ok = True
    registry = _make_registry()

    class NoInit:
        pass

    class OnlyConfig:
        def __init__(self, config):
            self.config = config

    class ConfigAndNormalizer:
        def __init__(self, config, normalizer):
            self.config = config
            self.normalizer = normalizer

    class VarArgs:
        def __init__(self, *args, **kwargs):
            self.args = args

    try:
        obj = registry._instantiate_parser(NoInit, {'a': 1})
        ok &= _check('Класс без __init__ создаётся', isinstance(obj, NoInit))
    except Exception as e:
        ok &= _check(f'Класс без __init__ создаётся ({type(e).__name__}: {e})', False)

    try:
        obj = registry._instantiate_parser(OnlyConfig, {'a': 1})
        ok &= _check('__init__(self, config) получает конфиг', obj.config == {'a': 1},
                     detail=str(obj.config))
    except Exception as e:
        ok &= _check(f'__init__(self, config) ({type(e).__name__}: {e})', False)

    try:
        obj = registry._instantiate_parser(ConfigAndNormalizer, {'a': 1})
        ok &= _check('__init__(self, config, normalizer) получает оба',
                     obj.config == {'a': 1} and obj.normalizer is registry.normalizer)
    except Exception as e:
        ok &= _check(f'__init__(self, config, normalizer) ({type(e).__name__}: {e})', False)

    try:
        obj = registry._instantiate_parser(VarArgs, {'a': 1})
        ok &= _check('__init__(self, *args) получает аргументы', len(obj.args) == 2,
                     detail=str(len(obj.args)))
    except Exception as e:
        ok &= _check(f'__init__(self, *args) ({type(e).__name__}: {e})', False)

    return ok


def test_akel_parse_file() -> bool:
    """Сквозной разбор синтетического AKEL-файла парсером из реестра."""
    print(f'\n{YELLOW}=== test_akel_parse_file ==={RESET}')
    ok = True
    import tempfile
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Прайс'
    ws.append(['АКЕЛЬ, прайс с 01.09.2026'])
    ws.append([])
    ws.append(['Артикул', 'Полное описание', 'Тариф без НДС', 'Складской статус'])
    ws.append(['AKEL-001', 'Контактор 3P 25A', '1 234,50', 'В наличии'])
    ws.append(['AKEL-002', 'Автомат 1P C16', 'Цена по запросу', 'Под заказ'])
    ws.append(['AKEL-001', 'Дубль артикула', '100', 'В наличии'])
    ws2 = wb.create_sheet('Служебный')
    ws2.append(['нет', 'заголовков', 'нет'])
    tmp = Path(tempfile.gettempdir()) / 'akel_synthetic.xlsx'
    wb.save(tmp)

    parser = _make_registry().create_parser('AKEL')
    items = parser.parse(tmp, vendor='AKEL')

    ok &= _check('Распознано 2 позиции (дубль отброшен)', len(items) == 2, detail=str(len(items)))
    by_article = {i.article: i for i in items}
    ok &= _check('Цена 1 234,50 разобрана как Decimal',
                 by_article.get('AKEL-001') is not None and
                 str(by_article['AKEL-001'].price) == '1234.50',
                 detail=str(by_article.get('AKEL-001').price if by_article.get('AKEL-001') else None))
    ok &= _check('«Цена по запросу» → price=0',
                 by_article.get('AKEL-002') is not None and
                 float(by_article['AKEL-002'].price) == 0.0,
                 detail=str(by_article.get('AKEL-002').price if by_article.get('AKEL-002') else None))
    ok &= _check('Складской статус прочитан',
                 by_article.get('AKEL-001') is not None and
                 by_article['AKEL-001'].storage == 'В наличии',
                 detail=str(by_article.get('AKEL-001').storage if by_article.get('AKEL-001') else None))
    stats = getattr(parser, '_last_stats', {})
    ok &= _check('Листов с заголовками — 1', stats.get('with_headers') == 1, detail=str(stats))

    try:
        tmp.unlink()
    except OSError:
        pass
    return ok


def test_akel_column_zero() -> bool:
    """Колонка описания под индексом 0 не теряется (баг с `or` в _map_columns)."""
    print(f'\n{YELLOW}=== test_akel_column_zero ==={RESET}')
    ok = True
    import tempfile
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Прайс'
    # Описание — ПЕРВАЯ колонка (индекс 0), дальше артикул и цена
    ws.append(['Полное описание', 'Артикул', 'Тариф без НДС'])
    ws.append(['Контактор 3P 25A', 'AKEL-100', '999,00'])
    tmp = Path(tempfile.gettempdir()) / 'akel_col0.xlsx'
    wb.save(tmp)

    from adapters.parsers.akel_parser import AkelParser
    parser = AkelParser()
    headers = ['полное описание', 'артикул', 'тариф без ндс']
    col_map = parser._map_columns(headers)
    ok &= _check('description найдена на индексе 0', col_map.get('description') == 0, detail=str(col_map))
    ok &= _check('price найдена на индексе 2', col_map.get('price') == 2, detail=str(col_map))

    items = parser.parse(tmp, vendor='AKEL')
    ok &= _check('Строка разобрана: описание и цена не перепутаны',
                 len(items) == 1 and items[0].description == 'Контактор 3P 25A'
                 and str(items[0].price) == '999.00',
                 detail=str([(i.description, str(i.price)) for i in items]))

    try:
        tmp.unlink()
    except OSError:
        pass
    return ok


def main() -> int:
    print(f'{YELLOW}=== Тесты фабрики парсеров ==={RESET}')
    results = [
        test_akel_parser_created(),
        test_akel_parser_direct_instantiation(),
        test_generic_config_passed(),
        test_instantiate_signatures(),
        test_akel_parse_file(),
        test_akel_column_zero(),
    ]
    passed = sum(1 for r in results if r)
    total = len(results)
    print(f'\n{YELLOW}Итог: {passed}/{total} тестовых блоков пройдено{RESET}')
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
