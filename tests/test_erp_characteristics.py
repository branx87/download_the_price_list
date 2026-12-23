"""Тесты синхронизации характеристик номенклатуры 1С (на SQLite).

Проверяют:
  * авто-создание Total_Price.CharSetId и таблицы ERP_Characteristic;
  * разбор общих (по виду номенклатуры) и индивидуальных характеристик;
  * актуальность: новые добавляются, пропавшие скрываются (IsActive=0),
    вернувшиеся — активируются, повторный синк без изменений ничего не пишет;
  * перенос характеристик при перепривязке кода 1С и очистку сирот.

Запуск:
    python tests/test_erp_characteristics.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text

from adapters.database.sql_repository import SqlRepository
from domain.entities.erp_sync_result import ErpSyncResult
from domain.services.erp_sync_service import ErpSyncService, _clean_char_values

GUID_GENERAL = '4e931fd2-a0fe-11ef-8388-2cea7fcbf627'
TYPE_GENERAL = 'Сырье и материалы (10.01) с ОБЩИМ хар'
TYPE_INDIVIDUAL = 'Сырье и материалы (10.01) с ИНДИВИДУАЛЬНЫМИ хар'

CODE_CABLE = 'УП-00598818'
CODE_IND = 'УП-00577629'
CODE_PLAIN = 'УП-00000001'
CODE_OLD = 'УП-77777777'
CODE_SCRATCH = 'УП-55555555'
CODE_NEW = 'УП-00000099'


class _FakeErpClient:
    """Заглушка ErpClient: только эндпоинт общих характеристик."""

    def __init__(self, general=None, fail=False):
        self._general = general
        self._fail = fail

    def fetch_general_characteristics(self):
        if self._fail:
            raise RuntimeError('1C-ERP недоступен')
        return self._general


def _create_db(tmp_dir: str) -> str:
    url = f"sqlite:///{Path(tmp_dir) / 'test.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE Total_Price (
                Vendor TEXT, Part_Num TEXT, Descr TEXT, Units TEXT, Price REAL,
                Storage TEXT, Currency TEXT, URL TEXT, Labor REAL, LaborCategory TEXT,
                ArticlePC TEXT, Discount REAL, PriceText TEXT, Alt_Part_Num TEXT,
                Status TEXT, updated_at TEXT, VendorForFilter TEXT
            )
        """))
        conn.execute(text("""
            INSERT INTO Total_Price (Vendor, Part_Num, Descr, ArticlePC, Status) VALUES
              ('Прочие ПР', 'КПСЭнг(А)-FRLSLTx осн', 'Кабель пожарной сигнализации', :c1, 'active'),
              ('Прочие ПР', 'КПСнг(А)-FRLS осн',     'Кабель огнестойкий',          :c2, 'active'),
              ('Прочие ПР', 'Без характеристик',      'Позиция без характеристик',   :c3, 'active'),
              ('Прочие ПР', 'Старый формат',          'Позиция старого формата',     :c4, 'active'),
              ('Прочие ПР', 'Черновик',               'Позиция для черновиков',      :c5, 'active')
        """), {'c1': CODE_CABLE, 'c2': CODE_IND, 'c3': CODE_PLAIN, 'c4': CODE_OLD,
               'c5': CODE_SCRATCH})
    engine.dispose()
    return url


def test_clean_char_values():
    raw = ['## 5x0,8x13', '.', '0.25-8', '0.25-8', ' 10 мм ', '1 л', 'не использовать',
           'ДУБЛЬ', '', None, '   ', '3*2.5']
    assert _clean_char_values(raw) == ['0.25-8', '10 мм', '1 л', '3*2.5'], _clean_char_values(raw)
    assert _clean_char_values(None) == []
    assert _clean_char_values('строка, а не список') == []


def test_match_type_guid():
    """Сопоставление вида номенклатуры с GUID набора общих характеристик."""
    from domain.services.erp_sync_service import _match_type_guid

    guid_by_name = {'сырье и материалы (10.01) с общим хар': GUID_GENERAL}
    guid_by_norm = {'сырье и материалы (10.01) с общим хар': GUID_GENERAL}

    # точное совпадение (как в выгрузке 1С)
    assert _match_type_guid('Сырье и материалы (10.01) с ОБЩИМ хар',
                            guid_by_name, guid_by_norm) == GUID_GENERAL
    # «Сырье и материалы (10.01)» — ДРУГОЙ вид, набор ему не принадлежит
    assert _match_type_guid('Сырье и материалы (10.01)',
                            guid_by_name, guid_by_norm) == ''
    # чужой вид — без набора
    assert _match_type_guid('Прочее', guid_by_name, guid_by_norm) == ''
    assert _match_type_guid('', guid_by_name, guid_by_norm) == ''


def test_price_file_item_type():
    """Вид номенклатуры из прайс-файла → CharSetId позиции."""
    import openpyxl

    from adapters.parsers.flexible_price_parser import FlexiblePriceParser

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # 1. Прайс-файл с колонкой «Вид номенклатуры»
        xlsx = Path(tmp) / 'price.xlsx'
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Артикул', 'Наименование', 'Цена', 'Вид номенклатуры'])
        ws.append(['КПСЭнг(А)-FRLSLTx осн', 'Кабель пожарной сигнализации', '100', TYPE_GENERAL])
        ws.append(['КПСнг(А)-FRLS осн', 'Кабель огнестойкий', '200', 'Сырье и материалы (10.01)'])
        wb.save(xlsx)

        parser = FlexiblePriceParser({'vendor_from_column': False}, normalizer=None)
        items = parser.parse(xlsx, vendor='Прочие ПР')
        assert len(items) == 2, items
        # статья нормализуется парсером (верхний регистр), вид номенклатуры — нет
        item_general = [i for i in items if i.item_type == TYPE_GENERAL][0]
        item_other = [i for i in items if i.item_type == 'Сырье и материалы (10.01)'][0]
        assert item_general.item_type == TYPE_GENERAL, item_general.item_type
        assert item_other.item_type == 'Сырье и материалы (10.01)', item_other.item_type

        # 2. Проставляем CharSetId тем видом, который знаем
        SqlRepository._schema_initialized = False
        repo = SqlRepository(_create_db(tmp))
        repo.upsert_characteristic_sets({GUID_GENERAL: TYPE_GENERAL})

        updated = repo.apply_item_type_charset([
            {'vendor': 'Прочие ПР', 'part_num': 'КПСЭнг(А)-FRLSLTx осн',
             'item_type': item_general.item_type, 'code_1c': CODE_CABLE},
            {'vendor': 'Прочие ПР', 'part_num': 'КПСнг(А)-FRLS осн',
             'item_type': item_other.item_type, 'code_1c': CODE_IND},
        ])
        assert updated == 1, updated

        def q(sql, params=None):
            with repo.engine.connect() as conn:
                return conn.execute(text(sql), params or {}).fetchall()

        rows = q("SELECT ArticlePC, CharSetId FROM Total_Price "
                 "WHERE ArticlePC IN (:a, :b)", {'a': CODE_CABLE, 'b': CODE_IND})
        links = dict(rows)
        assert links[CODE_CABLE] == GUID_GENERAL, links
        # другой вид номенклатуры набору не соответствует — ссылка не ставится
        assert links[CODE_IND] is None, links

        repo.engine.dispose()

    print('OK: test_price_file_item_type')


def test_mapping_file_item_type():
    """Файл маппинга с колонкой «Вид номенклатуры» → CharSetId по коду 1С."""
    import openpyxl

    from adapters.parsers.mapping_parser import MappingParser

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # 1. Файл маппинга из 1С: Артикул + Код + Производитель + Вид номенклатуры
        xlsx = Path(tmp) / 'mapping.xlsx'
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Артикул', 'Код', 'Производитель', 'Вид номенклатуры'])
        ws.append(['КПСЭнг(А)-FRLSLTx осн', CODE_CABLE, 'Прочие ПР', TYPE_GENERAL])
        ws.append(['КПСнг(А)-FRLS осн', CODE_IND, 'Прочие ПР', TYPE_INDIVIDUAL])
        ws.append(['Без характеристик', CODE_PLAIN, 'Прочие ПР', 'Прочее'])
        wb.save(xlsx)

        parser = MappingParser()
        items = parser.parse(xlsx)
        assert len(items) == 3, items
        assert items[0]['item_type'] == TYPE_GENERAL, items[0]
        assert items[1]['item_type'] == TYPE_INDIVIDUAL, items[1]
        assert items[2]['item_type'] == 'Прочее', items[2]
        # вид номенклатуры не должен ломать разбор обязательных ролей
        assert items[0]['code'] == CODE_CABLE, items[0]
        assert items[0]['manufacturer'] == 'ПРОЧИЕ ПР', items[0]

        # 2. Проставляем CharSetId по коду 1С
        SqlRepository._schema_initialized = False
        repo = SqlRepository(_create_db(tmp))
        repo.upsert_characteristic_sets({GUID_GENERAL: TYPE_GENERAL})

        stats = repo.apply_charset_by_codes([
            {'code': CODE_CABLE, 'manufacturer': 'Прочие ПР',
             'article': 'КПСЭнг(А)-FRLSLTx осн', 'item_type': TYPE_GENERAL},
            {'code': CODE_IND, 'manufacturer': 'Прочие ПР',
             'article': 'КПСнг(А)-FRLS осн', 'item_type': TYPE_INDIVIDUAL},
            {'code': CODE_PLAIN, 'manufacturer': 'Прочие ПР',
             'article': 'Без характеристик', 'item_type': 'Прочее'},
        ])
        assert stats['by_code'] == 1, stats
        # «с ИНДИВИДУАЛЬНЫМИ хар» и «Прочее» набора не имеют — ссылка не ставится
        assert stats['unknown_types'], stats
        assert stats['no_match'] == [], stats

        def q(sql, params=None):
            with repo.engine.connect() as conn:
                return conn.execute(text(sql), params or {}).fetchall()

        links = dict(q("SELECT ArticlePC, CharSetId FROM Total_Price "
                       "WHERE ArticlePC IN (:a, :b, :c)",
                       {'a': CODE_CABLE, 'b': CODE_IND, 'c': CODE_PLAIN}))
        assert links[CODE_CABLE] == GUID_GENERAL, links
        assert links[CODE_IND] is None and links[CODE_PLAIN] is None, links

        # 3. Повторный запуск того же файла — идемпотентно, ничего не портим
        stats2 = repo.apply_charset_by_codes([
            {'code': CODE_CABLE, 'manufacturer': 'Прочие ПР',
             'article': 'КПСЭнг(А)-FRLSLTx осн', 'item_type': TYPE_GENERAL},
        ])
        assert stats2['by_code'] == 0, stats2
        assert stats2['linked'] == 1, stats2
        links2 = dict(q("SELECT ArticlePC, CharSetId FROM Total_Price "
                        "WHERE ArticlePC = :a", {'a': CODE_CABLE}))
        assert links2[CODE_CABLE] == GUID_GENERAL, links2

        # 4. Позиция без кода 1С — привязка по паре «производитель + артикул»
        with repo.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO Total_Price (Vendor, Part_Num, Descr, Status) "
                "VALUES ('Прочие ПР', 'Новый артикул', 'Позиция из прайса', 'active')"
            ))
        stats3 = repo.apply_charset_by_codes([
            {'code': CODE_NEW, 'manufacturer': 'Прочие ПР',
             'article': 'Новый артикул', 'item_type': TYPE_GENERAL},
        ])
        assert stats3['by_pair'] == 1, stats3
        assert stats3['linked'] == 1, stats3
        rows = q("SELECT ArticlePC, CharSetId FROM Total_Price WHERE Part_Num = :p",
                 {'p': 'Новый артикул'})
        assert rows == [(CODE_NEW, GUID_GENERAL)], rows

        repo.engine.dispose()

    print('OK: test_mapping_file_item_type')


def test_sync_characteristics():
    # ignore_cleanup_errors: Windows держит файл БД, пока открыт хотя бы один
    # пул соединений — чистим каталог «мягко»
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        SqlRepository._schema_initialized = False
        repo = SqlRepository(_create_db(tmp))

        rows = repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '3*4', '5*10']},
            individual={CODE_IND: ['1x2x0.5', '1x2x1']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None},
        )
        assert rows['added'] == 5, rows
        assert rows['deactivated'] == 0, rows
        assert rows['links_updated'] == 1, rows

        def q(sql, params=None):
            with repo.engine.connect() as conn:
                return conn.execute(text(sql), params or {}).fetchall()

        # ссылки на набор общих характеристик
        links = dict(q("SELECT ArticlePC, CharSetId FROM Total_Price WHERE ArticlePC IN (:a, :b, :c)",
                       {'a': CODE_CABLE, 'b': CODE_IND, 'c': CODE_PLAIN}))
        assert links[CODE_CABLE] == GUID_GENERAL, links
        assert links[CODE_IND] is None and links[CODE_PLAIN] is None, links

        # порядок сохраняется
        ind = q("SELECT CharName, SortOrder, IsActive FROM ERP_Characteristic "
                "WHERE ArticlePC = :c ORDER BY SortOrder", {'c': CODE_IND})
        assert ind == [('1x2x0.5', 0, 1), ('1x2x1', 1, 1)], ind

        # 2. Повторный синк без изменений — ничего не пишем
        rows = repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '3*4', '5*10']},
            individual={CODE_IND: ['1x2x0.5', '1x2x1']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None},
        )
        assert rows['added'] == 0 and rows['reactivated'] == 0, rows
        assert rows['deactivated'] == 0 and rows['links_updated'] == 0, rows

        # 3. Актуальность: «3*4» пропала у набора, у индивид. позиции список опустел
        rows = repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '5*10']},
            individual={CODE_IND: []},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None},
        )
        assert rows['added'] == 0, rows
        assert rows['deactivated'] == 3, rows  # 3*4 + 1x2x0.5 + 1x2x1

        active = q("SELECT ArticlePC, SetId, CharName FROM ERP_Characteristic "
                   "WHERE IsActive = 1 ORDER BY CharName")
        assert active == [(None, GUID_GENERAL, '3*2.5'), (None, GUID_GENERAL, '5*10')], active

        # 4. Вернувшееся значение активируется (Labor при этом сохраняется)
        repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '5*10']},
            individual={CODE_IND: ['1x2x1']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None},
        )
        rows = q("SELECT IsActive FROM ERP_Characteristic "
                 "WHERE ArticlePC = :c AND CharName = '1x2x1'", {'c': CODE_IND})
        assert rows == [(1,)], rows
        rows = q("SELECT IsActive FROM ERP_Characteristic "
                 "WHERE ArticlePC = :c AND CharName = '1x2x0.5'", {'c': CODE_IND})
        assert rows == [(0,)], rows

        # 4a. Значение переименовали в 1С — замена на месте, а не новая строка
        repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '5*10']},
            individual={CODE_IND: ['1x2x1'], CODE_PLAIN: ['A', 'B']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None},
        )
        row_b = q("SELECT Id FROM ERP_Characteristic "
                  "WHERE ArticlePC = :c AND CharName = 'B'", {'c': CODE_PLAIN})
        rows = repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '5*10']},
            individual={CODE_IND: ['1x2x1'], CODE_PLAIN: ['A', 'B2']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None},
        )
        assert rows['renamed'] == 1, rows
        assert rows['added'] == 0 and rows['deactivated'] == 0, rows
        renamed_row = q("SELECT Id FROM ERP_Characteristic "
                        "WHERE ArticlePC = :c AND CharName = 'B2'", {'c': CODE_PLAIN})
        assert renamed_row == row_b, (renamed_row, row_b)

        # 4b. Легаси-мусор прошлых версий: скрытая строка, совпадающая с активной
        #      по сути (то же значение, другой текст) — удаляется
        with repo.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO ERP_Characteristic "
                "(ArticlePC, SetId, CharName, SortOrder, IsActive, UpdatedAt) "
                "VALUES (:c, NULL, 'B 2', 1, 0, '2026-01-01 00:00:00')"
            ), {'c': CODE_PLAIN})
        rows = repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '5*10']},
            individual={CODE_IND: ['1x2x1'], CODE_PLAIN: ['A', 'B2']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None},
        )
        assert rows['deleted'] == 1, rows
        assert q("SELECT COUNT(*) FROM ERP_Characteristic WHERE CharName = 'B 2'") == [(0,)]

        # 4в. Переименование с изменением пунктуации — тоже замена на месте
        repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '5*10']},
            individual={CODE_IND: ['1x2x1'], CODE_PLAIN: ['A', 'B2'],
                        CODE_SCRATCH: ['CND13812LN, серебристый']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN, CODE_SCRATCH},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None,
                            CODE_SCRATCH: None},
        )
        row_v = q("SELECT Id FROM ERP_Characteristic "
                  "WHERE ArticlePC = :c AND CharName = 'CND13812LN, серебристый'",
                  {'c': CODE_SCRATCH})
        assert row_v, row_v
        rows = repo.sync_erp_characteristics(
            general_sets={GUID_GENERAL: ['3*2.5', '5*10']},
            individual={CODE_IND: ['1x2x1'], CODE_PLAIN: ['A', 'B2'],
                        CODE_SCRATCH: ['CND13812LN серебристый']},
            processed_codes={CODE_CABLE, CODE_IND, CODE_PLAIN, CODE_SCRATCH},
            charset_assign={CODE_CABLE: GUID_GENERAL, CODE_IND: None, CODE_PLAIN: None,
                            CODE_SCRATCH: None},
        )
        assert rows['renamed'] == 1, rows
        assert rows['added'] == 0 and rows['deactivated'] == 0, rows
        renamed = q("SELECT Id FROM ERP_Characteristic "
                    "WHERE ArticlePC = :c AND CharName = 'CND13812LN серебристый'",
                    {'c': CODE_SCRATCH})
        assert renamed == row_v, (renamed, row_v)

        # 5. Перепривязка кода 1С переносит характеристики (и активные, и скрытые)
        moved_to = 'УП-00999999'
        moved = repo.rebind_characteristics(CODE_IND, moved_to)
        assert moved == 2, moved
        assert q("SELECT ArticlePC FROM ERP_Characteristic WHERE CharName = '1x2x1'") == [(moved_to,)]

        # 6. Код исчез из Total_Price → сиротские характеристики удаляются
        assert q("SELECT COUNT(*) FROM ERP_Characteristic WHERE ArticlePC = :c",
                 {'c': moved_to}) == [(2,)]
        purged = repo.purge_orphan_characteristics()
        assert purged == 2, purged
        assert q("SELECT COUNT(*) FROM ERP_Characteristic WHERE ArticlePC = :c",
                 {'c': moved_to}) == [(0,)]

        # 7. Сервис: разбор позиций 1С (общие / индивидуальные / без характеристик)
        service = ErpSyncService(
            _FakeErpClient({
                GUID_GENERAL: {
                    'name': TYPE_GENERAL,
                    'characteristics': ['.', '3*2.5', '## мусор', '3*4'],
                },
            }),
            repo,
        )
        result = ErpSyncResult()
        items = [
            {'code': CODE_CABLE, 'item_type': TYPE_GENERAL, 'characteristics_mode': 'general'},
            {'code': CODE_IND, 'item_type': TYPE_INDIVIDUAL, 'characteristics_mode': 'individual',
             'characteristics': ['## 5x0,8x13', '.', '1x2x0.5', '1x2x1', '1x2x0.5']},
            {'code': CODE_PLAIN, 'item_type': 'Прочее', 'characteristics_mode': 'general'},
            {'code': CODE_OLD, 'item_type': TYPE_GENERAL},  # без mode — старый формат
        ]
        service._sync_characteristics(result, items)
        assert result.errors == 0, result.error_details
        assert result.char_general_sets == 1, result.char_general_sets
        assert result.char_individual_items == 1, result.char_individual_items
        # GUID набора общих характеристик: у CODE_CABLE и CODE_OLD вид совпал,
        # у CODE_PLAIN вид «Прочее» в наборе нет — остаётся без ссылки
        assert result.char_types_linked == 2, result.char_types_linked
        assert result.char_types_unmatched == 1, result.char_types_unmatched
        # 5*10 скрылась (её нет в списке набора), 3*4 вернулась (reactivated=1),
        # индивидуальные 1x2x0.5 и 1x2x1 добавлены заново, а прежние
        # индивидуальные значения CODE_PLAIN скрыты: позиция стала общей
        assert result.char_added == 2, result
        assert result.char_reactivated == 1, result
        assert result.char_deactivated == 3, result
        old_set = q("SELECT CharSetId FROM Total_Price WHERE ArticlePC = :c", {'c': CODE_OLD})
        assert old_set == [(GUID_GENERAL,)], old_set

        # 8. Эндпоинт общих недоступен — общие строки и ссылки не трогаем
        service_broken = ErpSyncService(_FakeErpClient(fail=True), repo)
        result2 = ErpSyncResult()
        service_broken._sync_characteristics(result2, items)
        assert result2.errors == 1, result2.errors
        active_general = q("SELECT COUNT(*) FROM ERP_Characteristic "
                           "WHERE SetId = :s AND IsActive = 1", {'s': GUID_GENERAL})
        assert active_general == [(2,)], active_general

        # закрываем пул соединений, иначе Windows не даст удалить временный файл БД
        repo.engine.dispose()

    print('OK: test_clean_char_values, test_sync_characteristics')


if __name__ == '__main__':
    test_clean_char_values()
    test_match_type_guid()
    test_price_file_item_type()
    test_mapping_file_item_type()
    test_sync_characteristics()
    print('ALL TESTS PASSED')
