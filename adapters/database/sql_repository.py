import logging
import re
import time
from typing import List, Set, Optional
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql import bindparam

from domain.interfaces.repository import IRepository
from domain.entities.price_item import PriceItem
from domain.services.data_normalizer import DataNormalizer


logger = logging.getLogger(__name__)


def _norm_char_name(name: str) -> str:
    """Имя характеристики без пробелов и пунктуации, в нижнем регистре.

    Нужно, чтобы отличить «то же самое значение, другой текст»
    ("CND13812LN, серебристый" → "CND13812LN серебристый") от действительно
    другой характеристики.
    """
    return re.sub(r'[^0-9a-zA-Zа-яА-ЯёЁ]+', '', name or '').casefold()


def _norm_type_name(name: str) -> str:
    """Название вида номенклатуры: схлопнутые пробелы, нижний регистр.

    Пунктуацию НЕ убираем: «Сырье и материалы (10.01)» и
    «Сырье и материалы (10.01) с ОБЩИМ хар» — разные виды.
    """
    return re.sub(r'\s+', ' ', name or '').strip().casefold()


class SqlRepository(IRepository):
    """Репозиторий для работы с SQL БД через SQLAlchemy"""

    _schema_initialized: bool = False

    def __init__(self, database_url: str):
        self.is_sqlite = 'sqlite' in database_url.lower()
        self.engine = create_engine(database_url)
        self.SessionLocal = sessionmaker(bind=self.engine)
        self.data_normalizer = DataNormalizer()
        self._synonyms_cache = None
        if not SqlRepository._schema_initialized:
            if self.is_sqlite:
                self._apply_sqlite_pragmas()
            self._ensure_indexes()
            self._ensure_selectric_tables()
            self._ensure_erp_characteristics_schema()
            SqlRepository._schema_initialized = True

    def _apply_sqlite_pragmas(self):
        """Оптимизация SQLite для быстрой записи"""
        try:
            with self.SessionLocal() as session:
                session.execute(text("PRAGMA journal_mode = WAL"))
                session.execute(text("PRAGMA synchronous = NORMAL"))
                session.execute(text("PRAGMA cache_size = -64000"))  # 64MB
                session.execute(text("PRAGMA temp_store = MEMORY"))
                session.commit()
                logger.info("[FIX] SQLite PRAGMA оптимизации применены (WAL, cache 64MB)")
        except Exception as e:
            logger.warning(f"Не удалось применить SQLite PRAGMA: {e}")

    def _ensure_indexes(self):
        """Создает индексы для ускорения работы с БД (SQLite и MSSQL)"""
        indexes = [
            ('idx_vendor_article', 'Total_Price(Vendor, Part_Num)'),
            ('idx_vendor', 'Total_Price(Vendor)'),
            ('idx_article_pc', 'Total_Price(ArticlePC)'),
            ('idx_status', 'Total_Price(Status)'),
            ('idx_vendor_status', 'Total_Price(Vendor, Status)'),
        ]

        try:
            with self.SessionLocal() as session:
                created = []
                for idx_name, idx_columns in indexes:
                    try:
                        if self.is_sqlite:
                            session.execute(text(
                                f"CREATE INDEX IF NOT EXISTS {idx_name} ON {idx_columns}"
                            ))
                        else:
                            # MSSQL: проверяем через sys.indexes
                            exists = session.execute(text(
                                "SELECT 1 FROM sys.indexes WHERE name = :idx_name "
                                "AND object_id = OBJECT_ID('Total_Price')"
                            ), {'idx_name': idx_name}).fetchone()
                            if not exists:
                                session.execute(text(
                                    f"CREATE INDEX {idx_name} ON {idx_columns}"
                                ))
                                created.append(idx_name)
                    except Exception as e:
                        logger.debug(f"Индекс {idx_name}: {e}")

                session.commit()
                if created:
                    logger.info(f"[FIX] Созданы индексы: {', '.join(created)}")
                logger.info(f"Индексы БД проверены/созданы ({len(indexes)} шт)")
        except Exception as e:
            logger.warning(f"Не удалось создать индексы: {e}")

    def _ensure_selectric_tables(self):
        """Создаёт selectric_mccb_config и selectric_acb_config если не существуют."""
        try:
            with self.SessionLocal() as session:
                if self.is_sqlite:
                    session.execute(text("""
                        CREATE TABLE IF NOT EXISTS selectric_mccb_config (
                            part_num     TEXT NOT NULL PRIMARY KEY,
                            base_price   REAL,
                            price_z      REAL, price_p      REAL, price_release REAL,
                            price_aux    REAL, price_alm    REAL, price_shunt   REAL,
                            price_uv     REAL, price_h      REAL, price_r       REAL,
                            price_c      REAL,
                            updated_at   TEXT
                        )
                    """))
                    session.execute(text("""
                        CREATE TABLE IF NOT EXISTS selectric_acb_config (
                            part_num         TEXT NOT NULL PRIMARY KEY,
                            base_price       REAL,
                            price_basic      REAL, price_with_ctrl  REAL,
                            price_sw3_a4     REAL, price_sw3_hp     REAL,
                            price_sw3_hq     REAL, price_sw3_hg     REAL,
                            price_horiz_2s   REAL, price_horiz_3s   REAL,
                            price_vert_2l    REAL, price_vert_3l    REAL,
                            price_lock1      REAL, price_lock2      REAL,
                            price_lock3      REAL, price_lock5      REAL,
                            price_modbus     REAL,
                            updated_at       TEXT
                        )
                    """))
                else:
                    for table, ddl in [
                        ('selectric_mccb_config', """
                            CREATE TABLE selectric_mccb_config (
                                part_num     NVARCHAR(150) NOT NULL PRIMARY KEY,
                                base_price   FLOAT,
                                price_z      FLOAT, price_p      FLOAT, price_release FLOAT,
                                price_aux    FLOAT, price_alm    FLOAT, price_shunt   FLOAT,
                                price_uv     FLOAT, price_h      FLOAT, price_r       FLOAT,
                                price_c      FLOAT,
                                updated_at   DATETIME
                            )
                        """),
                        ('selectric_acb_config', """
                            CREATE TABLE selectric_acb_config (
                                part_num         NVARCHAR(150) NOT NULL PRIMARY KEY,
                                base_price       FLOAT,
                                price_basic      FLOAT, price_with_ctrl  FLOAT,
                                price_sw3_a4     FLOAT, price_sw3_hp     FLOAT,
                                price_sw3_hq     FLOAT, price_sw3_hg     FLOAT,
                                price_horiz_2s   FLOAT, price_horiz_3s   FLOAT,
                                price_vert_2l    FLOAT, price_vert_3l    FLOAT,
                                price_lock1      FLOAT, price_lock2      FLOAT,
                                price_lock3      FLOAT, price_lock5      FLOAT,
                                price_modbus     FLOAT,
                                updated_at       DATETIME
                            )
                        """),
                    ]:
                        exists = session.execute(text(
                            "SELECT 1 FROM sys.objects WHERE type='U' AND name=:t"
                        ), {'t': table}).fetchone()
                        if not exists:
                            session.execute(text(ddl))
                session.commit()
                logger.info("[SELECTRIC] таблицы проверены/созданы")
        except Exception as e:
            logger.warning("[SELECTRIC] Ошибка _ensure_selectric_tables: %s", e)

    def _ensure_erp_characteristics_schema(self):
        """Создаёт Total_Price.CharSetId и таблицу ERP_Characteristic, если их нет.

        Идемпотентно; ручной скрипт для SSMS — sql/ERP_Characteristic.sql
        (в папке надстройки VBA).
        """
        try:
            with self.SessionLocal() as session:
                if self.is_sqlite:
                    cols = [r[1] for r in session.execute(
                        text("PRAGMA table_info(Total_Price)")
                    ).fetchall()]
                    if cols and 'CharSetId' not in cols:
                        session.execute(text(
                            "ALTER TABLE Total_Price ADD COLUMN CharSetId TEXT NULL"
                        ))
                    session.execute(text("""
                        CREATE TABLE IF NOT EXISTS ERP_Characteristic (
                            Id        INTEGER PRIMARY KEY AUTOINCREMENT,
                            ArticlePC TEXT NULL,
                            SetId     TEXT NULL,
                            CharName  TEXT NOT NULL,
                            Labor     REAL NULL,
                            Labor_PNR REAL NULL,
                            SortOrder INTEGER NOT NULL DEFAULT 0,
                            IsActive  INTEGER NOT NULL DEFAULT 1,
                            UpdatedAt TEXT NOT NULL,
                            CHECK ((ArticlePC IS NOT NULL AND SetId IS NULL)
                                OR (ArticlePC IS NULL AND SetId IS NOT NULL))
                        )
                    """))
                    session.execute(text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS UX_ERP_Characteristic_Article "
                        "ON ERP_Characteristic (ArticlePC, CharName) "
                        "WHERE ArticlePC IS NOT NULL"
                    ))
                    session.execute(text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS UX_ERP_Characteristic_Set "
                        "ON ERP_Characteristic (SetId, CharName) WHERE SetId IS NOT NULL"
                    ))
                    session.execute(text("""
                        CREATE TABLE IF NOT EXISTS ERP_CharacteristicSet (
                            SetId     TEXT NOT NULL PRIMARY KEY,
                            Name      TEXT NOT NULL,
                            UpdatedAt TEXT NOT NULL
                        )
                    """))
                else:
                    has_col = session.execute(
                        text("SELECT COL_LENGTH('dbo.Total_Price', 'CharSetId')")
                    ).scalar()
                    if not has_col:
                        session.execute(text(
                            "ALTER TABLE dbo.Total_Price ADD CharSetId NVARCHAR(64) NULL"
                        ))
                    exists = session.execute(
                        text("SELECT OBJECT_ID('dbo.ERP_Characteristic', 'U')")
                    ).scalar()
                    if not exists:
                        session.execute(text("""
                            CREATE TABLE dbo.ERP_Characteristic (
                                Id        INT IDENTITY(1,1) NOT NULL CONSTRAINT PK_ERP_Characteristic PRIMARY KEY,
                                ArticlePC NVARCHAR(64)  NULL,
                                SetId     NVARCHAR(64)  NULL,
                                CharName  NVARCHAR(255) NOT NULL,
                                Labor     DECIMAL(18,3) NULL,
                                Labor_PNR DECIMAL(18,3) NULL,
                                SortOrder INT NOT NULL CONSTRAINT DF_ERP_Characteristic_Sort DEFAULT (0),
                                IsActive  BIT NOT NULL CONSTRAINT DF_ERP_Characteristic_Active DEFAULT (1),
                                UpdatedAt DATETIME2 NOT NULL CONSTRAINT DF_ERP_Characteristic_Updated DEFAULT (SYSDATETIME()),
                                CONSTRAINT CK_ERP_Characteristic_Scope CHECK (
                                    (ArticlePC IS NOT NULL AND SetId IS NULL) OR
                                    (ArticlePC IS NULL AND SetId IS NOT NULL))
                            )
                        """))
                    for idx_name, ddl in (
                        ('UX_ERP_Characteristic_Article',
                         "CREATE UNIQUE INDEX UX_ERP_Characteristic_Article "
                         "ON dbo.ERP_Characteristic (ArticlePC, CharName) "
                         "WHERE ArticlePC IS NOT NULL"),
                        ('UX_ERP_Characteristic_Set',
                         "CREATE UNIQUE INDEX UX_ERP_Characteristic_Set "
                         "ON dbo.ERP_Characteristic (SetId, CharName) "
                         "WHERE SetId IS NOT NULL"),
                    ):
                        found = session.execute(text(
                            "SELECT 1 FROM sys.indexes WHERE name = :n "
                            "AND object_id = OBJECT_ID('dbo.ERP_Characteristic')"
                        ), {'n': idx_name}).fetchone()
                        if not found:
                            session.execute(text(ddl))

                    # Справочник «вид номенклатуры → GUID набора общих характеристик».
                    # Наполняется из общего эндпоинта 1С; по нему прайс-импорт
                    # проставляет Total_Price.CharSetId.
                    set_exists = session.execute(
                        text("SELECT OBJECT_ID('dbo.ERP_CharacteristicSet', 'U')")
                    ).scalar()
                    if not set_exists:
                        session.execute(text("""
                            CREATE TABLE dbo.ERP_CharacteristicSet (
                                SetId     NVARCHAR(64) NOT NULL CONSTRAINT PK_ERP_CharacteristicSet PRIMARY KEY,
                                Name      NVARCHAR(255) NOT NULL,
                                UpdatedAt DATETIME2 NOT NULL CONSTRAINT DF_ERP_CharSet_Updated DEFAULT (SYSDATETIME())
                            )
                        """))
                        session.execute(text(
                            "CREATE INDEX IX_ERP_CharacteristicSet_Name "
                            "ON dbo.ERP_CharacteristicSet (Name)"
                        ))
                session.commit()
                logger.info("[ERP] Схема характеристик проверена/создана (ERP_Characteristic)")
        except Exception as e:
            logger.error("[ERP] Ошибка создания схемы ERP_Characteristic: %s", e)

    def sync_erp_characteristics(self, general_sets=None, individual=None,
                                 processed_codes=None, charset_assign=None) -> dict:
        """Синхронизирует характеристики 1С и их актуальность.

        general_sets    — {SetId: [CharName, ...]} — полный снимок общих
                          характеристик (None — эндпоинт не получен, общие
                          строки не трогаем).
        individual      — {ArticlePC: [CharName, ...]} — индивидуальные
                          характеристики позиций текущей выгрузки.
        processed_codes — коды позиций текущей выгрузки: если у кода больше нет
                          индивидуальных характеристик (нет в individual),
                          его старые строки скрываются (IsActive=0).
        charset_assign  — {ArticlePC: SetId | None} — что записать в
                          Total_Price.CharSetId (None — снять ссылку).

        Строки не удаляются, а скрываются (IsActive=0): если характеристика
        вернётся в 1С — она снова станет активной со своим Labor.

        Если значение в 1С переименовали (например, убрали запятую), новая
        строка не создаётся — существующая обновляется на месте (CharName),
        чтобы Id и Labor остались прежними.
        """
        counts = {
            'added': 0, 'reactivated': 0, 'deactivated': 0,
            'renamed': 0, 'deleted': 0,
            'sets': len(general_sets) if general_sets else 0,
            'individual_items': len(individual) if individual else 0,
            'links_updated': 0,
        }
        individual = individual or {}
        processed_cf = {
            str(c).strip().casefold() for c in (processed_codes or ()) if str(c).strip()
        }
        charset_assign = {
            str(k).strip(): v for k, v in (charset_assign or {}).items() if str(k).strip()
        }
        now = datetime.now()

        # ── Раскладываем входящие значения по «областям» ─────────────────────
        # Область = набор общих характеристик (SetId) либо код позиции (ArticlePC).
        incoming_scopes = {}
        scope_ids = {}
        if general_sets is not None:
            for set_id, names in general_sets.items():
                sid = str(set_id).strip()
                if not sid:
                    continue
                scope_ids[('G', sid.casefold())] = sid
                incoming_scopes[('G', sid.casefold())] = [
                    (index, str(name).strip())
                    for index, name in enumerate(names or []) if str(name).strip()
                ]
        for code, names in individual.items():
            code = str(code).strip()
            if not code:
                continue
            scope_ids[('I', code.casefold())] = code
            incoming_scopes[('I', code.casefold())] = [
                (index, str(name).strip())
                for index, name in enumerate(names or []) if str(name).strip()
            ]

        with self.SessionLocal() as session:
            rows = session.execute(text(
                "SELECT Id, ArticlePC, SetId, CharName, IsActive, SortOrder "
                "FROM ERP_Characteristic"
            )).fetchall()

            existing_scopes = {}
            for rid, apc, set_id, name, active, sort_order in rows:
                if apc is not None:
                    scope = ('I', str(apc).strip().casefold())
                elif set_id is not None:
                    scope = ('G', str(set_id).strip().casefold())
                else:
                    continue
                existing_scopes.setdefault(scope, []).append({
                    'id': rid,
                    'name': str(name).strip(),
                    'sort': sort_order or 0,
                    'active': bool(active),
                })

            to_insert = []
            to_activate = []   # реактивация / новый SortOrder
            to_rename = []     # замена значения на месте (значение переименовали в 1С)
            to_deactivate = []
            to_delete = []     # легаси-мусор прошлых версий синка

            for scope in set(incoming_scopes) | set(existing_scopes):
                kind, scope_key = scope
                # позиции, которых нет в текущей выгрузке, не трогаем
                if kind == 'I' and scope_key not in processed_cf:
                    continue
                # общие — только при полном снимке с эндпоинта
                if kind == 'G' and general_sets is None:
                    continue

                inc = incoming_scopes.get(scope, [])
                exc = existing_scopes.get(scope, [])

                # 1. Совпадение по названию — обычный случай
                by_name = {}
                for row in exc:
                    by_name.setdefault(row['name'].casefold(), row)
                touched = set()
                for index, name in inc:
                    row = by_name.get(name.casefold())
                    if row is None or row['id'] in touched:
                        continue
                    touched.add(row['id'])
                    if not row['active']:
                        counts['reactivated'] += 1
                        to_activate.append({'id': row['id'], 'so': index, 'now': now})
                    elif row['sort'] != index:
                        to_activate.append({'id': row['id'], 'so': index, 'now': now})

                leftover_inc = [(index, name) for index, name in inc
                                if name.casefold() not in by_name]
                leftover_exc = [row for row in exc if row['id'] not in touched]

                # 2. Замена на месте — новая строка не создаётся:
                #    2a. то же значение, другой текст
                #        ("CND13812LN, серебристый" → "CND13812LN серебристый");
                #    2b. значение осталось на своей позиции в списке 1С.
                #    Так сохраняются Id и Labor.
                by_norm = {}
                for row in leftover_exc:
                    by_norm.setdefault(_norm_char_name(row['name']), row)
                renamed_ids = set()
                renamed_indexes = set()
                rest_inc = []
                for index, name in leftover_inc:
                    row = by_norm.get(_norm_char_name(name))
                    if row is None or row['id'] in renamed_ids:
                        rest_inc.append((index, name))
                        continue
                    renamed_ids.add(row['id'])
                    renamed_indexes.add(index)
                    touched.add(row['id'])
                    to_rename.append({
                        'id': row['id'], 'name': name, 'so': index, 'now': now,
                    })
                    if not row['active']:
                        counts['reactivated'] += 1

                leftover_exc_rest = [row for row in leftover_exc if row['id'] not in renamed_ids]
                by_sort = {row['sort']: row for row in leftover_exc_rest}
                for index, name in rest_inc:
                    row = by_sort.get(index)
                    if row is None or row['id'] in renamed_ids:
                        continue
                    renamed_ids.add(row['id'])
                    renamed_indexes.add(index)
                    touched.add(row['id'])
                    to_rename.append({
                        'id': row['id'], 'name': name, 'so': index, 'now': now,
                    })
                    if not row['active']:
                        counts['reactivated'] += 1

                # 3. Новые значения — добавляем
                scope_id = scope_ids.get(scope)
                for index, name in rest_inc:
                    if index in renamed_indexes:
                        continue
                    to_insert.append({
                        'ArticlePC': scope_id if kind == 'I' else None,
                        'SetId': scope_id if kind == 'G' else None,
                        'CharName': name,
                        'SortOrder': index,
                        'UpdatedAt': now,
                    })

                # 4. Пропавшие значения — скрываем (Labor сохраняем)
                for row in leftover_exc_rest:
                    if row['id'] in renamed_ids:
                        continue
                    if row['active']:
                        to_deactivate.append({'id': row['id'], 'now': now})
                        counts['deactivated'] += 1

                # 5. Легаси-мусор: строка, скрытая прошлым синком, но совпадающая
                #    с активной по сути (то же значение, другой текст) — удаляем
                active_norm = {_norm_char_name(row['name']) for row in exc if row['active']}
                for row in exc:
                    if row['active'] or row['id'] in touched:
                        continue
                    if _norm_char_name(row['name']) in active_norm:
                        to_delete.append({'id': row['id']})

            if to_insert:
                insert_sql = text(
                    "INSERT INTO ERP_Characteristic "
                    "(ArticlePC, SetId, CharName, SortOrder, IsActive, UpdatedAt) "
                    "VALUES (:ArticlePC, :SetId, :CharName, :SortOrder, 1, :UpdatedAt)"
                )
                for i in range(0, len(to_insert), 500):
                    session.execute(insert_sql, to_insert[i:i + 500])
                counts['added'] = len(to_insert)

            if to_activate:
                session.execute(text(
                    "UPDATE ERP_Characteristic "
                    "SET IsActive = 1, SortOrder = :so, UpdatedAt = :now WHERE Id = :id"
                ), to_activate)
            if to_rename:
                session.execute(text(
                    "UPDATE ERP_Characteristic SET CharName = :name, IsActive = 1, "
                    "SortOrder = :so, UpdatedAt = :now WHERE Id = :id"
                ), to_rename)
                counts['renamed'] = len(to_rename)
            if to_deactivate:
                session.execute(text(
                    "UPDATE ERP_Characteristic SET IsActive = 0, UpdatedAt = :now WHERE Id = :id"
                ), to_deactivate)
            if to_delete:
                session.execute(text(
                    "DELETE FROM ERP_Characteristic WHERE Id = :id"
                ), to_delete)
                counts['deleted'] = len(to_delete)

            # Ссылки позиций на наборы общих характеристик (Total_Price.CharSetId)
            if charset_assign:
                current_rows = session.execute(text(
                    "SELECT DISTINCT ArticlePC, CharSetId FROM Total_Price "
                    "WHERE CharSetId IS NOT NULL"
                )).fetchall()
                current = {}
                for apc, sid in current_rows:
                    if apc:
                        current[str(apc).strip().casefold()] = (str(apc), str(sid or ''))
                to_set = {}
                to_clear = set()
                for code, set_id in charset_assign.items():
                    cur = current.get(code.casefold())
                    if set_id:
                        if not cur or cur[1] != set_id:
                            to_set[cur[0] if cur else code] = set_id
                    elif cur:
                        to_clear.add(cur[0])
                if to_set:
                    session.execute(text(
                        "UPDATE Total_Price SET CharSetId = :sid WHERE ArticlePC = :code"
                    ), [{'code': c, 'sid': s} for c, s in to_set.items()])
                if to_clear:
                    session.execute(text(
                        "UPDATE Total_Price SET CharSetId = NULL WHERE ArticlePC = :code"
                    ), [{'code': c} for c in to_clear])
                counts['links_updated'] = len(to_set) + len(to_clear)

            session.commit()

        logger.info(
            "[ERP] ERP_Characteristic: наборов=%d, индивид.позиций=%d, "
            "добавлено=%d, заменено=%d, возвращено=%d, скрыто=%d, удалено=%d, "
            "ссылок обновлено=%d",
            counts['sets'], counts['individual_items'], counts['added'],
            counts['renamed'], counts['reactivated'], counts['deactivated'],
            counts['deleted'], counts['links_updated'],
        )
        return counts

    def upsert_characteristic_sets(self, sets: dict) -> int:
        """Обновляет справочник «вид номенклатуры → GUID набора общих характеристик».

        sets — {SetId: название вида номенклатуры}, полный снимок с общего
        эндпоинта 1С. Наборы, которых больше нет в снимке, удаляются.
        """
        if not sets:
            return 0
        now = datetime.now()
        incoming = {
            str(set_id).strip(): (name or '').strip()
            for set_id, name in sets.items() if str(set_id).strip()
        }
        with self.SessionLocal() as session:
            current = {
                str(row[0]).strip(): str(row[1] or '')
                for row in session.execute(text(
                    "SELECT SetId, Name FROM ERP_CharacteristicSet"
                )).fetchall()
            }
            to_insert = [
                {'set_id': set_id, 'name': name, 'now': now}
                for set_id, name in incoming.items() if set_id not in current
            ]
            to_update = [
                {'set_id': set_id, 'name': name, 'now': now}
                for set_id, name in incoming.items()
                if set_id in current and current[set_id] != name
            ]
            to_delete = [set_id for set_id in current if set_id not in incoming]

            if to_insert:
                session.execute(text(
                    "INSERT INTO ERP_CharacteristicSet (SetId, Name, UpdatedAt) "
                    "VALUES (:set_id, :name, :now)"
                ), to_insert)
            if to_update:
                session.execute(text(
                    "UPDATE ERP_CharacteristicSet SET Name = :name, UpdatedAt = :now "
                    "WHERE SetId = :set_id"
                ), to_update)
            if to_delete:
                session.execute(text(
                    "DELETE FROM ERP_CharacteristicSet WHERE SetId = :set_id"
                ), [{'set_id': set_id} for set_id in to_delete])
            session.commit()

        logger.info(
            "[ERP] Справочник наборов общих характеристик: +%d, обновлено %d, удалено %d",
            len(to_insert), len(to_update), len(to_delete),
        )
        return len(to_insert) + len(to_update)

    def get_characteristic_set_guids(self) -> dict:
        """Карта «нормализованное название вида номенклатуры → GUID набора»."""
        try:
            with self.SessionLocal() as session:
                rows = session.execute(text(
                    "SELECT SetId, Name FROM ERP_CharacteristicSet"
                )).fetchall()
        except Exception as e:
            logger.error("[ERP] Ошибка чтения ERP_CharacteristicSet: %s", e)
            return {}
        result = {}
        for set_id, name in rows:
            key = _norm_type_name(name or '')
            if key:
                result[key] = str(set_id).strip()
        return result

    def resolve_charset_guids_by_type(self) -> dict:
        """Карта «вид номенклатуры → GUID набора» из справочника ERP_CharacteristicSet.

        Два ключа на один вид:
          * нормализованное название (пробелы схлопнуты, регистр не важен);
          * название без пунктуации (запасной вариант, если 1С написала его
            иначе: «Сырье и материалы (10.01) с ОБЩИМ хар» / «...с общим хар»).

        Возвращает {normalized_name: guid} — оба варианта в одном словаре.
        """
        try:
            with self.SessionLocal() as session:
                rows = session.execute(text(
                    "SELECT SetId, Name FROM ERP_CharacteristicSet"
                )).fetchall()
        except Exception as e:
            logger.error("[ERP] Ошибка чтения ERP_CharacteristicSet: %s", e)
            return {}
        result: dict = {}
        for set_id, name in rows:
            key = _norm_type_name(name or '')
            if key and key not in result:
                result[key] = str(set_id).strip()
            loose = _norm_char_name(name or '')
            if loose and loose not in result:
                result[loose] = str(set_id).strip()
        return result

    def apply_charset_by_codes(self, items: List[dict]) -> dict:
        """Проставляет Total_Price.CharSetId по кодам 1С из загруженного файла.

        Файл маппинга может содержать колонку «Вид номенклатуры» — тогда по
        ней проставляется ссылка на набор общих характеристик 1С.

        items — список dict: code, item_type, vendor (производитель), part_num.
        GUID набора берётся из dbo.ERP_CharacteristicSet (наполняется ERP-синком
        из общего эндпоинта 1С) — по полному названию вида, без подстрочных.

        Порядок поиска строки позиции:
          1. по коду 1С (ArticlePC) — самая точная привязка;
          2. по паре «производитель + артикул» — для строк, у которых код 1С
             ещё не проставлен (приехали из прайс-файла).

        Возвращает статистику:
          {'by_code': N, 'by_pair': M, 'unknown_types': {...}, 'no_match': [...]}
        """
        stats = {
            'by_code': 0,
            'by_pair': 0,
            'linked': 0,
            'unknown_types': {},
            'no_match': [],
        }
        if not items:
            return stats

        guid_by_type = self.resolve_charset_guids_by_type()
        if not guid_by_type:
            logger.info(
                "[MAPPING] Справочник наборов общих характеристик пуст — "
                "CharSetId не проставляем"
            )
            return stats

        payload = []
        for item in items:
            type_name = (item.get('item_type') or '').strip()
            if not type_name:
                continue
            guid = guid_by_type.get(_norm_type_name(type_name))
            if not guid:
                guid = guid_by_type.get(_norm_char_name(type_name))
            if not guid:
                stats['unknown_types'][type_name] = stats['unknown_types'].get(type_name, 0) + 1
                continue
            payload.append({
                'code': (item.get('code') or '').strip(),
                'vendor': (item.get('vendor') or item.get('manufacturer') or '').strip(),
                'part_num': (item.get('part_num') or item.get('article') or '').strip(),
                'guid': guid,
            })

        if stats['unknown_types']:
            logger.warning(
                "[MAPPING] Виды номенклатуры без набора общих характеристик: %s",
                '; '.join(
                    f'{name!r} — {cnt}'
                    for name, cnt in sorted(stats['unknown_types'].items(),
                                            key=lambda x: -x[1])[:10]
                ),
            )
        if not payload:
            return stats

        now = datetime.now()
        codes = [r['code'].upper() for r in payload if r['code']]
        if not codes:
            return stats

        with self.SessionLocal() as session:
            # Текущее состояние по кодам файла (не по всей таблице).
            before = {}
            if codes:
                rows = session.execute(
                    text("SELECT UPPER(ArticlePC), CharSetId FROM Total_Price "
                         "WHERE UPPER(ArticlePC) IN :codes")
                    .bindparams(bindparam('codes', expanding=True)),
                    {'codes': codes},
                ).fetchall()
                before = {r[0]: (r[1] or '') for r in rows}

            # Проход 1: по коду 1С (ArticlePC) — самая точная привязка.
            session.execute(text(
                "UPDATE Total_Price SET CharSetId = :guid, updated_at = :now "
                "WHERE UPPER(ArticlePC) = :code "
                "AND (CharSetId IS NULL OR CharSetId <> :guid)"
            ), [{'guid': r['guid'], 'now': now, 'code': r['code'].upper()}
                for r in payload if r['code']])

            # Какие коды есть в БД по ArticlePC.
            known_codes = set(before.keys())

            # Проход 2: по паре «производитель + артикул» — для кодов, которых
            # нет в БД по ArticlePC (строки прайс-файла без кода 1С).
            # Сопоставление делаем в Python: SQL UPPER() не работает с кириллицей
            # в SQLite, а нормализация должна совпадать с DataNormalizer
            # (как при загрузке маппинга).
            pair_candidates = [r for r in payload
                               if r['code'] and r['code'].upper() not in known_codes]
            if pair_candidates:
                rows = session.execute(text(
                    "SELECT Vendor, Part_Num FROM Total_Price "
                    "WHERE ArticlePC IS NULL OR ArticlePC = ''"
                )).fetchall()
                lookup = {}
                for vendor_raw, part_num_raw in rows:
                    key = (DataNormalizer.normalize_vendor_name(vendor_raw or ''),
                           DataNormalizer.normalize_article(part_num_raw or ''))
                    if not key[0] or not key[1]:
                        continue
                    lookup.setdefault(key, []).append((vendor_raw, part_num_raw))

                for row in pair_candidates:
                    key = (DataNormalizer.normalize_vendor_name(row['vendor']),
                           DataNormalizer.normalize_article(row['part_num']))
                    matches = lookup.get(key) or []
                    if not matches:
                        continue
                    for vendor_raw, part_num_raw in matches:
                        res = session.execute(text(
                            "UPDATE Total_Price SET CharSetId = :guid, ArticlePC = :code, "
                            "updated_at = :now "
                            "WHERE Vendor = :vendor AND Part_Num = :part_num "
                            "AND (ArticlePC IS NULL OR ArticlePC = '') "
                            "AND (CharSetId IS NULL OR CharSetId <> :guid)"
                        ), {
                            'guid': row['guid'],
                            'now': now,
                            'code': row['code'],
                            'vendor': vendor_raw,
                            'part_num': part_num_raw,
                        })
                        if res.rowcount:
                            stats['by_pair'] += res.rowcount
                            known_codes.add(row['code'].upper())
            session.commit()

            # Итог: у скольких позиций набор проставлен (новых и уже бывших).
            after = {}
            if codes:
                rows = session.execute(
                    text("SELECT UPPER(ArticlePC), CharSetId FROM Total_Price "
                         "WHERE UPPER(ArticlePC) IN :codes")
                    .bindparams(bindparam('codes', expanding=True)),
                    {'codes': codes},
                ).fetchall()
                after = {r[0]: (r[1] or '') for r in rows}

            for row in payload:
                code = row['code'].upper()
                if not code:
                    continue
                if after.get(code) == row['guid']:
                    stats['linked'] += 1
                    # новый набор (раньше его не было) — засчитываем по коду
                    if before.get(code) != row['guid']:
                        stats['by_code'] += 1
                elif code not in known_codes:
                    stats['no_match'].append(row['code'])

        logger.info(
            "[MAPPING] CharSetId по виду номенклатуры: по коду=%d, по паре=%d, "
            "без набора=%d, не найдено=%d",
            stats['by_code'], stats['by_pair'],
            sum(stats['unknown_types'].values()), len(stats['no_match']),
        )
        return stats

    def apply_item_type_charset(self, items: List[dict]) -> int:
        """Проставляет Total_Price.CharSetId по виду номенклатуры из прайс-файла.

        items — список dict: vendor, part_num, item_type, code_1c.
        Название вида ищется в dbo.ERP_CharacteristicSet (наполняется ERP-синком
        из общего эндпоинта 1С) — строгое совпадение, без подстрочных:
        «Сырье и материалы (10.01)» и «… с ОБЩИМ хар» — разные виды.
        """
        if not items:
            return 0
        guid_by_name = self.get_characteristic_set_guids()
        if not guid_by_name:
            logger.info(
                "[PRICE] Справочник наборов общих характеристик пуст — CharSetId не проставляем"
            )
            return 0

        payload = []
        unknown = {}
        for item in items:
            type_name = (item.get('item_type') or '').strip()
            if not type_name:
                continue
            guid = guid_by_name.get(_norm_type_name(type_name))
            if not guid:
                unknown[type_name] = unknown.get(type_name, 0) + 1
                continue
            payload.append({
                'vendor': (item.get('vendor') or '').strip(),
                'part_num': (item.get('part_num') or '').strip(),
                'code_1c': (item.get('code_1c') or '').strip(),
                'set_id': guid,
            })
        if unknown:
            logger.warning(
                "[PRICE] Виды номенклатуры без набора общих характеристик: %s",
                '; '.join(
                    f'{name!r} — {cnt}'
                    for name, cnt in sorted(unknown.items(), key=lambda x: -x[1])[:10]
                ),
            )
        if not payload:
            return 0

        updated = 0
        with self.SessionLocal() as session:
            if self.is_sqlite:
                for row in payload:
                    res = session.execute(text(
                        "UPDATE Total_Price SET CharSetId = :set_id "
                        "WHERE (Vendor = :vendor AND Part_Num = :part_num) "
                        "OR (:code_1c <> '' AND ArticlePC = :code_1c)"
                    ), row)
                    updated += res.rowcount
            else:
                session.execute(text("""
                    CREATE TABLE #tmp_charset (
                        Vendor NVARCHAR(255),
                        Part_Num NVARCHAR(255),
                        Code1C NVARCHAR(255),
                        CharSetId NVARCHAR(64)
                    )
                """))
                try:
                    for i in range(0, len(payload), 1000):
                        session.execute(text(
                            "INSERT INTO #tmp_charset (Vendor, Part_Num, Code1C, CharSetId) "
                            "VALUES (:vendor, :part_num, :code_1c, :set_id)"
                        ), payload[i:i + 1000])

                    # 1. По коду 1С — самая точная привязка
                    res = session.execute(text("""
                        UPDATE tp
                        SET tp.CharSetId = t.CharSetId
                        FROM Total_Price tp
                        INNER JOIN #tmp_charset t ON t.Code1C = tp.ArticlePC
                        WHERE t.Code1C <> ''
                          AND (tp.CharSetId IS NULL OR tp.CharSetId <> t.CharSetId)
                    """))
                    updated += res.rowcount

                    # 2. По вендору + артикулу (как в bulk_set_article_pc)
                    res = session.execute(text("""
                        UPDATE tp
                        SET tp.CharSetId = t.CharSetId
                        FROM Total_Price tp
                        INNER JOIN #tmp_charset t
                            ON tp.Vendor = t.Vendor
                           AND UPPER(REPLACE(REPLACE(tp.Part_Num, ' ', ''), CHAR(9), ''))
                             = UPPER(REPLACE(REPLACE(t.Part_Num, ' ', ''), CHAR(9), ''))
                        WHERE (tp.CharSetId IS NULL OR tp.CharSetId <> t.CharSetId)
                    """))
                    updated += res.rowcount
                finally:
                    session.execute(text("DROP TABLE #tmp_charset"))
            session.commit()

        logger.info(
            "[PRICE] CharSetId проставлен по виду номенклатуры: %d строк (%d позиций)",
            updated, len(payload),
        )
        return updated

    def rebind_characteristics(self, old_code: str, new_code: str) -> int:
        """Переносит индивидуальные характеристики с устаревшего кода 1С на живой.

        Дубли (та же характеристика уже есть у нового кода) удаляются,
        остальные строки переезжают на новый код.
        """
        old_code = (old_code or '').strip()
        new_code = (new_code or '').strip()
        if not old_code or not new_code or old_code == new_code:
            return 0
        with self.SessionLocal() as session:
            session.execute(text("""
                DELETE FROM ERP_Characteristic
                WHERE Id IN (
                    SELECT c1.Id
                    FROM ERP_Characteristic c1
                    INNER JOIN ERP_Characteristic c2
                        ON c2.ArticlePC = :new_code
                       AND UPPER(c2.CharName) = UPPER(c1.CharName)
                    WHERE c1.ArticlePC = :old_code
                )
            """), {'old_code': old_code, 'new_code': new_code})
            result = session.execute(text("""
                UPDATE ERP_Characteristic
                SET ArticlePC = :new_code, UpdatedAt = :now
                WHERE ArticlePC = :old_code
            """), {'old_code': old_code, 'new_code': new_code, 'now': datetime.now()})
            session.commit()
            return result.rowcount

    def purge_orphan_characteristics(self) -> int:
        """Удаляет индивидуальные характеристики, чей код 1С исчез из Total_Price."""
        try:
            with self.SessionLocal() as session:
                result = session.execute(text("""
                    DELETE FROM ERP_Characteristic
                    WHERE ArticlePC IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM Total_Price tp
                          WHERE tp.ArticlePC = ERP_Characteristic.ArticlePC
                      )
                """))
                session.commit()
                return result.rowcount
        except Exception as e:
            logger.error("[ERP] Ошибка purge_orphan_characteristics: %s", e)
            return 0

    def cleanup_none_strings(self):
        """Заменяет строки 'None' на пустые строки во всех текстовых полях.
        Каждая колонка — отдельная транзакция, чтобы не блокировать таблицу надолго."""
        # Discount, Labor исключены — числовые поля FLOAT, не могут содержать 'None'
        columns = ['Storage', 'Currency', 'URL', 'LaborCategory',
                   'ArticlePC', 'PriceText', 'Alt_Part_Num']
        total_fixed = 0
        for col in columns:
            try:
                with self.SessionLocal() as session:
                    result = session.execute(
                        text(f"UPDATE Total_Price SET {col} = '' WHERE {col} = 'None'")
                    )
                    session.commit()
                    if result.rowcount > 0:
                        logger.info(f"[FIX] Очищено {result.rowcount} значений 'None' в колонке {col}")
                        total_fixed += result.rowcount
            except Exception as e:
                logger.error(f"Ошибка очистки 'None' в колонке {col}: {e}")
        if total_fixed > 0:
            logger.info(f"[FIX] Итого очищено {total_fixed} значений 'None' в БД")
        else:
            logger.debug("[FIX] Строк 'None' в БД не обнаружено")

    def cleanup_whitespace(self):
        """Обрезает пробелы в ключевых полях Vendor, Part_Num, ArticlePC.
        Актуально для MSSQL — данные из 1C часто содержат пробелы в начале/конце."""
        if self.is_sqlite:
            trim = lambda col: f"TRIM({col})"
            not_trimmed = lambda col: f"{col} != TRIM({col})"
        else:
            trim = lambda col: f"LTRIM(RTRIM({col}))"
            not_trimmed = lambda col: f"{col} != LTRIM(RTRIM({col}))"

        fields = ['Vendor', 'Part_Num', 'ArticlePC']
        total_fixed = 0
        for col in fields:
            try:
                with self.SessionLocal() as session:
                    result = session.execute(text(
                        f"UPDATE Total_Price SET {col} = {trim(col)} "
                        f"WHERE {col} IS NOT NULL AND {col} != '' "
                        f"AND {not_trimmed(col)}"
                    ))
                    session.commit()
                    if result.rowcount > 0:
                        logger.info(f"[FIX] Обрезаны пробелы в {col}: {result.rowcount} записей")
                        total_fixed += result.rowcount
            except Exception as e:
                logger.error(f"Ошибка обрезки пробелов в {col}: {e}")
        if total_fixed > 0:
            logger.info(f"[FIX] Итого обрезано пробелов: {total_fixed} записей")
        else:
            logger.debug("[FIX] Лишних пробелов в ключевых полях не обнаружено")

    @property
    def _nolock(self) -> str:
        """Возвращает WITH (NOLOCK) для MSSQL, пустую строку для SQLite"""
        return '' if self.is_sqlite else 'WITH (NOLOCK)'

    @staticmethod
    def _safe_str(value, default: str = "") -> str:
        """Преобразует значение в строку, заменяя None и 'None' на default"""
        if value is None:
            return default
        s = str(value).strip()
        if s in ('None', 'none', 'NONE', 'null', 'NULL'):
            return default
        return s

    def fix_null_statuses(self) -> int:
        """Проставляет Status='active' для записей с NULL Status (после db_copy)"""
        try:
            with self.SessionLocal() as session:
                result = session.execute(
                    text("UPDATE Total_Price SET Status = 'active' WHERE Status IS NULL")
                )
                session.commit()
                count = result.rowcount
                if count > 0:
                    logger.info(f"[FIX] Проставлен Status='active' для {count} записей с NULL Status")
                return count
        except Exception as e:
            logger.error(f"[FIX] Ошибка fix_null_statuses: {e}")
            return 0

    def get_current_articles(self, vendor: str) -> Set[str]:
        """Получить все текущие артикулы вендора"""
        with self.SessionLocal() as session:
            query = text(f"""
                SELECT Part_Num
                FROM Total_Price {self._nolock}
                WHERE Vendor = :vendor
            """)
            result = session.execute(query, {"vendor": vendor})
            return {row[0] for row in result}

    def get_items_by_vendor(self, vendor: str) -> List[PriceItem]:
        """Получить все позиции вендора"""
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)

        with self.SessionLocal() as session:
            query = text(f"""
                SELECT Vendor, Part_Num, Descr, Price, Units, Storage
                FROM Total_Price {self._nolock}
                WHERE Vendor = :vendor AND (Status IS NULL OR Status != 'disappeared')
            """)

            t0 = time.time()
            result = session.execute(query, {'vendor': vendor_normalized})
            rows = result.fetchall()
            t1 = time.time()
            logger.info("[PERF] get_items_by_vendor SQL: vendor=%s rows=%d time=%.2fs", vendor_normalized, len(rows), t1 - t0)

            items = []
            for row in rows:
                try:
                    article_normalized = self.data_normalizer.normalize_article(row[1], vendor_normalized)
                    unit_normalized = self.data_normalizer.normalize_unit(row[4] if row[4] else 'шт')

                    item = PriceItem(
                        vendor=vendor_normalized,
                        article=article_normalized,
                        description=row[2] or "",
                        price=Decimal(str(row[3])) if row[3] else Decimal('0'),
                        units=unit_normalized,
                        storage=row[5] or ""
                    )
                    items.append(item)
                except Exception as e:
                    logger.warning(f"Пропущена запись: {e}")

            t2 = time.time()
            logger.info("[PERF] get_items_by_vendor normalize: vendor=%s items=%d time=%.2fs", vendor_normalized, len(items), t2 - t1)

            return items

    def add_items(self, items: List[PriceItem], synonyms_map: dict = None) -> int:
        """Добавить новые позиции (батчами по 500 с промежуточным commit)"""
        if not items:
            return 0

        synonyms_map = synonyms_map or {}

        query = text("""
            INSERT INTO Total_Price
            (Vendor, Part_Num, Descr, Price, Units, Storage, VendorForFilter, PriceText, ArticlePC, Status, updated_at)
            VALUES (:vendor, :article, :descr, :price, :units, :storage, :vendor_for_filter, :price_text, :article_pc, 'new', :updated_at)
        """)

        current_time = datetime.now()
        all_data = [
            {
                "vendor": self._safe_str(item.vendor),
                "article": self._safe_str(item.article),
                "descr": self._safe_str(item.description),
                "price": float(item.price),
                "units": self._safe_str(item.units, "шт"),
                "storage": self._safe_str(item.storage),
                "vendor_for_filter": self.resolve_vendor_for_filter(
                    self._safe_str(item.vendor), synonyms_map
                ),
                "price_text": 'Цена по запросу' if float(item.price) == 0 else None,
                "article_pc": self._safe_str(getattr(item, 'code_1c', '') or ''),
                "updated_at": current_time
            }
            for item in items
        ]

        batch_size = 500
        total = 0
        for i in range(0, len(all_data), batch_size):
            batch = all_data[i:i + batch_size]
            with self.SessionLocal() as session:
                connection = session.connection()
                connection.execute(query, batch)
                session.commit()
                total += len(batch)

        return total

    def update_items(self, items: List[PriceItem], synonyms_map: dict = None) -> int:
        """
        Обновить существующие позиции.

        MSSQL: временная таблица + один JOIN UPDATE (вместо N построчных UPDATE).
        SQLite: executemany батчами по 500.
        """
        if not items:
            return 0

        synonyms_map = synonyms_map or {}
        current_time = datetime.now()
        all_data = [
            {
                "price": float(item.price),
                "descr": self._safe_str(item.description),
                "units": self._safe_str(item.units, "шт"),
                "storage": self._safe_str(item.storage),
                "vendor": self._safe_str(item.vendor),
                "article": self._safe_str(item.article),
                "vendor_for_filter": self.resolve_vendor_for_filter(
                    self._safe_str(item.vendor), synonyms_map
                ),
                "updated_at": current_time
            }
            for item in items
        ]

        if not self.is_sqlite:
            # MSSQL: временная таблица + один JOIN UPDATE
            start_time = time.time()
            with self.SessionLocal() as session:
                try:
                    connection = session.connection()
                    connection.execute(text("""
                        CREATE TABLE #tmp_price_upd (
                            Vendor NVARCHAR(255),
                            Part_Num NVARCHAR(255),
                            Price FLOAT,
                            Descr NVARCHAR(MAX),
                            Units NVARCHAR(255),
                            Storage NVARCHAR(255),
                            VendorForFilter NVARCHAR(255),
                            updated_at DATETIME
                        )
                    """))
                    batch_size = 1000
                    for i in range(0, len(all_data), batch_size):
                        connection.execute(text("""
                            INSERT INTO #tmp_price_upd
                                (Vendor, Part_Num, Price, Descr, Units, Storage, VendorForFilter, updated_at)
                            VALUES
                                (:vendor, :article, :price, :descr, :units, :storage, :vendor_for_filter, :updated_at)
                        """), all_data[i:i + batch_size])
                    result = connection.execute(text("""
                        UPDATE tp
                        SET tp.Price = t.Price,
                            tp.Descr = t.Descr,
                            tp.Units = t.Units,
                            tp.Storage = t.Storage,
                            tp.VendorForFilter = t.VendorForFilter,
                            tp.Status = 'price_changed',
                            tp.updated_at = t.updated_at
                        FROM Total_Price tp
                        INNER JOIN #tmp_price_upd t
                            ON tp.Vendor = t.Vendor
                            -- Сравниваем нормализованные Part_Num: UPPER + без пробелов/табов.
                            -- В БД могут лежать записи с пробелами (до введения normalize_article),
                            -- а в tmp_price_upd — нормализованные значения. Простое '=' даст 0 матчей.
                            AND UPPER(REPLACE(REPLACE(tp.Part_Num, ' ', ''), CHAR(9), ''))
                              = t.Part_Num
                        WHERE (tp.Status IS NULL OR tp.Status != 'discontinued')
                    """))
                    affected = result.rowcount
                    connection.execute(text("DROP TABLE #tmp_price_upd"))
                    session.commit()
                except Exception as e:
                    logger.error(f"[FIX] Ошибка update_items: {e}", exc_info=True)
                    session.rollback()
                    raise
            elapsed = time.time() - start_time
            logger.info(
                f"[FIX] update_items (temp table): {affected}/{len(items)} обновлено "
                f"за {elapsed:.1f}с ({affected / elapsed:.0f} rec/s)"
            )
            return affected
        else:
            # SQLite: executemany батчами
            query = text("""
                UPDATE Total_Price
                SET Price = :price,
                    Descr = :descr,
                    Units = :units,
                    Storage = :storage,
                    VendorForFilter = :vendor_for_filter,
                    Status = 'price_changed',
                    updated_at = :updated_at
                WHERE Vendor = :vendor AND Part_Num = :article AND (Status IS NULL OR Status != 'discontinued')
            """)
            updated_count = 0
            batch_size = 500
            for i in range(0, len(all_data), batch_size):
                with self.SessionLocal() as session:
                    connection = session.connection()
                    connection.execute(query, all_data[i:i + batch_size])
                    session.commit()
                    updated_count += len(all_data[i:i + batch_size])
            return updated_count

    def mark_price_on_request(self, vendor: str, articles: List[str]) -> int:
        """Обновить PriceText='Цена по запросу' и Price=0 для существующих позиций (батчами по 500)."""
        if not articles:
            return 0

        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)
        current_time = datetime.now()
        updated_count = 0

        for i in range(0, len(articles), 500):
            batch = articles[i:i + 500]
            placeholders = ', '.join([f':art{j}' for j in range(len(batch))])
            params = {'vendor': vendor_normalized, 'updated_at': current_time}
            params.update({f'art{j}': art for j, art in enumerate(batch)})

            query = text(f"""
                UPDATE Total_Price
                SET PriceText = 'Цена по запросу',
                    Price = 0,
                    updated_at = :updated_at
                WHERE Vendor = :vendor
                AND Part_Num IN ({placeholders})
            """)

            with self.SessionLocal() as session:
                result = session.execute(query, params)
                session.commit()
                updated_count += result.rowcount

        logger.info("[FIX] mark_price_on_request: vendor=%s, обновлено %d/%d", vendor, updated_count, len(articles))
        return updated_count

    def mark_as_disappeared(self, vendor: str, articles: List[str]) -> int:
        """Пометить позиции как исчезнувшие (батчами по 500 с промежуточным commit)"""
        if not articles:
            return 0

        # Нормализуем vendor name
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)
        current_time = datetime.now()

        batch_size = 500
        updated_count = 0

        for i in range(0, len(articles), batch_size):
            batch = articles[i:i + batch_size]

            # Формируем плейсхолдеры для IN clause (артикулы)
            article_placeholders = ', '.join([f':article{j}' for j in range(len(batch))])

            query = text(f"""
                UPDATE Total_Price
                SET Status = 'disappeared',
                    updated_at = :updated_at
                WHERE Vendor = :vendor
                AND Part_Num IN ({article_placeholders})
            """)

            # Формируем параметры
            params = {'vendor': vendor_normalized}
            params.update({f'article{j}': art for j, art in enumerate(batch)})
            params['updated_at'] = current_time

            with self.SessionLocal() as session:
                result = session.execute(query, params)
                session.commit()
                updated_count += result.rowcount

        # Debug: логируем если обновлено меньше чем ожидалось
        if updated_count < len(articles):
            logger.warning(f"⚠️ Обновлено {updated_count} из {len(articles)} исчезнувших позиций")

        return updated_count

    def restore_disappeared(self, vendor: str, articles: List[str] = None) -> int:
        """Восстановить позиции со статусом 'disappeared' обратно в активные.

        Если articles не указан — восстанавливает все disappeared для vendor.
        Если articles указан — восстанавливает только указанные артикулы.
        """
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)
        current_time = datetime.now()

        if articles:
            batch_size = 500
            updated_count = 0
            for i in range(0, len(articles), batch_size):
                batch = articles[i:i + batch_size]
                article_placeholders = ', '.join([f':art{j}' for j in range(len(batch))])
                params = {'vendor': vendor_normalized, 'updated_at': current_time}
                params.update({f'art{j}': art for j, art in enumerate(batch)})

                query = text(f"""
                    UPDATE Total_Price
                    SET Status = 'active',
                        updated_at = :updated_at
                    WHERE Vendor = :vendor
                    AND Status = 'disappeared'
                    AND Part_Num IN ({article_placeholders})
                """)

                with self.SessionLocal() as session:
                    result = session.execute(query, params)
                    session.commit()
                    updated_count += result.rowcount

            if updated_count > 0:
                logger.info(f"[FIX] Восстановлено {updated_count} позиций (disappeared → active) для {vendor}")
            return updated_count
        else:
            query = text("""
                UPDATE Total_Price
                SET Status = 'active',
                    updated_at = :updated_at
                WHERE Vendor = :vendor
                AND Status = 'disappeared'
            """)

            with self.SessionLocal() as session:
                result = session.execute(query, {
                    'vendor': vendor_normalized,
                    'updated_at': current_time
                })
                session.commit()
                count = result.rowcount
                if count > 0:
                    logger.info(f"[FIX] Восстановлено {count} позиций (disappeared → active) для {vendor}")
                return count

    # ========== отзывы номенклатуры из 1С ==========

    def delete_erp_positions(self, pairs: List[tuple]) -> int:
        """Удалить из прайса позиции, которые 1С отозвал (мусор).

        pairs — список (код 1С, артикул позиции) из ленты отзывов.

        Удаляем строку только если совпали ОБА признака: ArticlePC строки равен
        коду отозванной позиции И артикул строки равен артикулу этой позиции.
        Одного кода мало: в базе у позиции может лежать устаревший код (когда
        одна позиция имела два кода в 1С, новый не перезаписывается — защита
        от «пинг-понга»), и удаление по одному коду снесло бы живую, нормальную
        позицию.

        Если метку в 1С сняли, позиция вернётся при следующей синхронизации:
        по ArticlePC её уже не найти → найдём по вендору и паре → добавим заново.

        Перед удалением пишем в лог, что именно уходит (код, вендор, артикул,
        прежний статус) — операция необратимая, её надо видеть.
        """
        if not pairs:
            return 0

        batch_size = 500
        deleted_count = 0

        for i in range(0, len(pairs), batch_size):
            batch = pairs[i:i + batch_size]

            with self.SessionLocal() as session:
                session.execute(text("""
                    CREATE TABLE #tmp_garbage (
                        code NVARCHAR(64),
                        article NVARCHAR(300)
                    )
                """))
                session.execute(
                    text("INSERT INTO #tmp_garbage (code, article) VALUES (:code, :article)"),
                    [{"code": code, "article": article} for code, article in batch],
                )

                match = """
                    UPPER(REPLACE(REPLACE(tp.Part_Num, ' ', ''), CHAR(9), ''))
                        = UPPER(REPLACE(REPLACE(g.article, ' ', ''), CHAR(9), ''))
                """

                rows = session.execute(text(f"""
                    SELECT tp.Vendor, tp.Part_Num, tp.ArticlePC, tp.Status
                    FROM Total_Price tp
                    INNER JOIN #tmp_garbage g ON tp.ArticlePC = g.code
                    WHERE {match}
                """)).fetchall()

                for vendor, part_num, article_pc, status in rows[:20]:
                    logger.info("[ERP] Удаляем мусор из 1С: код %s | %s | %s | был %s",
                                article_pc, vendor, part_num, status)
                if len(rows) > 20:
                    logger.info("[ERP] ... и ещё %d позиций", len(rows) - 20)

                result = session.execute(text(f"""
                    DELETE tp FROM Total_Price tp
                    INNER JOIN #tmp_garbage g ON tp.ArticlePC = g.code
                    WHERE {match}
                """))
                session.commit()
                deleted_count += result.rowcount

        logger.info("[ERP] Удалено из прайса позиций-мусора: %d", deleted_count)
        return deleted_count

    def find_rows_by_article_pcs(self, codes: List[str]) -> List[tuple]:
        """Строки прайса по списку кодов 1С: (ArticlePC, Vendor, Part_Num, Status).

        Нужно, чтобы понять, какие именно позиции прайса перепривязать на
        другой код 1С (или удалить, если другого кода нет). Коды идут
        пачками по 500 — иначе на каждую позицию из ленты отзывов был бы
        отдельный запрос.
        """
        if not codes:
            return []

        batch_size = 500
        found = []
        for i in range(0, len(codes), batch_size):
            batch = codes[i:i + batch_size]
            placeholders = ', '.join([f':code{j}' for j in range(len(batch))])
            params = {f'code{j}': c for j, c in enumerate(batch)}
            with self.SessionLocal() as session:
                found.extend(session.execute(text(f"""
                    SELECT ArticlePC, Vendor, Part_Num, Status
                    FROM Total_Price
                    WHERE ArticlePC IN ({placeholders})
                """), params).fetchall())
        return [(r[0], r[1], r[2], r[3]) for r in found]

    def rebind_article_pc(self, old_code: str, new_code: str,
                          vendor: str = None, part_num: str = None) -> int:
        """Перепривязать строку на другой код 1С той же позиции.

        Код в базе устарел (позиция с двумя кодами в 1С), а сама позиция жива —
        меняем только ArticlePC, остальные поля строки не трогаем.
        """
        params = {'old_code': old_code, 'new_code': new_code, 'updated_at': datetime.now()}
        where = "ArticlePC = :old_code"
        if vendor is not None:
            where += " AND Vendor = :vendor"
            params['vendor'] = vendor
        if part_num is not None:
            where += " AND Part_Num = :part_num"
            params['part_num'] = part_num

        with self.SessionLocal() as session:
            result = session.execute(text(f"""
                UPDATE Total_Price
                SET ArticlePC = :new_code,
                    updated_at = :updated_at
                WHERE {where}
            """), params)
            session.commit()
            return result.rowcount

    def apply_saved_binding(self, vendor: str, part_num: str,
                            new_code: str, old_code: str) -> int:
        """Вернуть привязку к живому коду 1С после вендорского импорта.

        Вендорский прайс-файл мог заново создать позицию уже без ArticlePC —
        тогда возвращаем ей код живой позиции из 1С, чтобы она не потеряла
        связь с 1С (и не превратилась в «неизвестную»).
        """
        with self.SessionLocal() as session:
            result = session.execute(text("""
                UPDATE Total_Price
                SET ArticlePC = :new_code,
                    updated_at = :updated_at
                WHERE Vendor = :vendor
                  AND Part_Num = :part_num
                  AND (ArticlePC IS NULL OR ArticlePC = '' OR ArticlePC = :old_code)
            """), {
                'vendor': vendor,
                'part_num': part_num,
                'new_code': new_code,
                'old_code': old_code,
                'updated_at': datetime.now(),
            })
            session.commit()
            return result.rowcount

    def get_disappeared_articles(self, vendor: str) -> Set[str]:
        """Получить артикулы со статусом disappeared."""

        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)

        with self.SessionLocal() as session:
            query = text(f"""
                SELECT Part_Num
                FROM Total_Price {self._nolock}
                WHERE Vendor = :vendor AND Status = 'disappeared'
            """)
            result = session.execute(query, {'vendor': vendor_normalized})
            return {row[0] for row in result}

    def get_disappeared_items(self, vendor: str) -> List[PriceItem]:
        """Получить позиции со статусом disappeared."""
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)

        with self.SessionLocal() as session:
            query = text(f"""
                SELECT Vendor, Part_Num, Descr, Price, Units, Storage
                FROM Total_Price {self._nolock}
                WHERE Vendor = :vendor AND Status = 'disappeared'
            """)
            result = session.execute(query, {'vendor': vendor_normalized})
            rows = result.fetchall()

            items = []
            for row in rows:
                try:
                    article_normalized = self.data_normalizer.normalize_article(row[1], vendor_normalized)
                    unit_normalized = self.data_normalizer.normalize_unit(row[4] if row[4] else 'шт')
                    item = PriceItem(
                        vendor=vendor_normalized,
                        article=article_normalized,
                        description=row[2] or "",
                        price=Decimal(str(row[3])) if row[3] else Decimal('0'),
                        units=unit_normalized,
                        storage=row[5] or ""
                    )
                    items.append(item)
                except Exception as e:
                    logger.warning(f"Пропущена disappeared запись: {e}")

            return items

    def delete_old_disappeared(self, vendor: str, days: int = 30):
        """Ставит 'Цена по запросу' старым исчезнувшим позициям вместо удаления."""
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)
        cutoff_date = datetime.now() - timedelta(days=days)

        query = text("""
            UPDATE Total_Price
            SET Price = 0,
                PriceText = 'Цена по запросу',
                Status = 'price_on_request',
                updated_at = :updated_at
            WHERE Vendor = :vendor
            AND Status = 'disappeared'
            AND updated_at < :cutoff_date
        """)

        with self.SessionLocal() as session:
            result = session.execute(query, {
                'vendor': vendor_normalized,
                'cutoff_date': cutoff_date,
                'updated_at': datetime.now()
            })
            session.commit()
            if result.rowcount > 0:
                logger.info(
                    f"📋 {result.rowcount} позиций переведено в 'Цена по запросу' (>{days} дней disappeared)"
                )
            count = result.rowcount
            if count > 0:
                logger.info(f"[FIX] Восстановлено {count} позиций (disappeared → active) для {vendor}")
            return count

    def delete_old_disappeared(self, vendor: str, days: int = 30):
        # Нормализуем vendor name
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)

        cutoff_date = datetime.now() - timedelta(days=days)

        query = text("""
            DELETE FROM Total_Price
            WHERE Vendor = :vendor
            AND Status = 'disappeared'
            AND updated_at < :cutoff_date
        """)

        with self.SessionLocal() as session:
            session.execute(query, {'vendor': vendor_normalized, 'cutoff_date': cutoff_date})
            session.commit()

    def get_vendor_last_update(self, vendor: str) -> Optional[datetime]:
        """Получить дату последнего обновления вендора"""
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)

        with self.SessionLocal() as session:
            query = text(f"""
                SELECT MAX(updated_at)
                FROM Total_Price {self._nolock}
                WHERE Vendor = :vendor
            """)

            result = session.execute(query, {'vendor': vendor_normalized}).fetchone()

            if result and result[0]:
                # Преобразуем строку в datetime, если нужно
                if isinstance(result[0], str):
                    return datetime.fromisoformat(result[0])
                return result[0]
            return None

    def get_vendor_total_count(self, vendor: str) -> int:
        """Получить общее количество позиций вендора (включая исчезнувшие)"""
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)

        with self.SessionLocal() as session:
            query = text(f"""
                SELECT COUNT(*)
                FROM Total_Price {self._nolock}
                WHERE Vendor = :vendor
            """)

            result = session.execute(query, {'vendor': vendor_normalized}).fetchone()
            return result[0] if result else 0

    def get_vendors_status(self, vendors: list) -> dict:
        """Получить дату последнего обновления и количество позиций для списка вендоров.
        Один запрос вместо N×2."""
        normalized = [self.data_normalizer.normalize_vendor_name(v) for v in vendors]
        placeholders = ', '.join([f':v{i}' for i in range(len(normalized))])
        params = {f'v{i}': v for i, v in enumerate(normalized)}

        with self.SessionLocal() as session:
            result = session.execute(text(f"""
                SELECT Vendor, MAX(updated_at), COUNT(*)
                FROM Total_Price {self._nolock}
                WHERE Vendor IN ({placeholders})
                GROUP BY Vendor
            """), params)
            return {row[0]: (row[1], row[2]) for row in result}

    # ========== Методы для 1C-ERP ==========

    def find_by_article_pc(self, article_pc: str) -> bool:
        """Проверяет, существует ли запись с данным ArticlePC"""
        with self.SessionLocal() as session:
            query = text(f"""
                SELECT 1 FROM Total_Price {self._nolock}
                WHERE ArticlePC = :article_pc
            """)
            result = session.execute(query, {'article_pc': article_pc}).fetchone()
            return result is not None

    def find_by_vendor_part_num(self, vendor: str, part_num: str) -> bool:
        """Проверяет, существует ли запись по Vendor + Part_Num"""
        with self.SessionLocal() as session:
            query = text(f"""
                SELECT 1 FROM Total_Price {self._nolock}
                WHERE Vendor = :vendor AND Part_Num = :part_num
            """)
            result = session.execute(query, {'vendor': vendor, 'part_num': part_num}).fetchone()
            return result is not None

    def set_article_pc(self, vendor: str, part_num: str, article_pc: str) -> int:
        """Устанавливает ArticlePC для существующей записи по Vendor+Part_Num"""
        with self.SessionLocal() as session:
            query = text("""
                UPDATE Total_Price
                SET ArticlePC = :article_pc,
                    updated_at = :updated_at
                WHERE Vendor = :vendor AND Part_Num = :part_num
            """)
            result = session.execute(query, {
                'article_pc': article_pc,
                'vendor': vendor,
                'part_num': part_num,
                'updated_at': datetime.now()
            })
            session.commit()
            return result.rowcount

    def add_erp_items(self, items: list) -> int:
        """
        Безопасный batch INSERT позиций из 1C-ERP.

        Если запись уже существует (Vendor+Part_Num) — обновляет ТОЛЬКО ArticlePC,
        не трогая Price, LaborCategory и другие поля.
        Операции разбиты на мелкие транзакции для снижения блокировок MSSQL.

        Каждый элемент items — dict с ключами:
        vendor, part_num, descr, units, article_pc, vendor_for_filter
        """
        if not items:
            return 0

        current_time = datetime.now()

        # Шаг 1: Подготовка данных
        items_prepared = [
            {
                'vendor': self._safe_str(item['vendor']),
                'part_num': self._safe_str(item['part_num']),
                'descr': self._safe_str(item['descr']),
                'units': self._safe_str(item['units'], 'шт'),
                'article_pc': self._safe_str(item['article_pc']),
                'vendor_for_filter': self._safe_str(item.get('vendor_for_filter', '1C-ERP')),
            }
            for item in items
        ]

        # Шаг 2: Pre-check — какие записи уже есть в БД (отдельная транзакция, NOLOCK)
        # Используем нормализованный vendor для поиска — защита от расхождений регистра
        # (напр. '1C шлёт 'Овен', а в БД хранится 'ОВЕН')
        vendors_in_batch = set(i['vendor'] for i in items_prepared)
        # norm_vendor → set of part_nums
        existing_in_db: dict = {}  # (norm_vendor, part_num) → True

        with self.SessionLocal() as session:
            for vendor in vendors_in_batch:
                vendor_norm = DataNormalizer.normalize_vendor_name(vendor)
                parts_for_vendor = [i['part_num'] for i in items_prepared if i['vendor'] == vendor]
                for j in range(0, len(parts_for_vendor), 500):
                    batch_parts = parts_for_vendor[j:j + 500]
                    placeholders = ', '.join([f':p{k}' for k in range(len(batch_parts))])
                    params = {'vendor': vendor_norm}
                    params.update({f'p{k}': p for k, p in enumerate(batch_parts)})

                    result = session.execute(text(f"""
                        SELECT Part_Num FROM Total_Price {self._nolock}
                        WHERE Vendor = :vendor AND Part_Num IN ({placeholders})
                    """), params)
                    for row in result:
                        existing_in_db[(vendor_norm, row[0])] = True

        # Шаг 3: Разделяем — новые vs уже существующие
        # Для UPDATE используем нормализованный vendor — гарантируем что JOIN найдёт строку
        # даже при расхождении регистра между 1C и прайс-файлом
        to_insert = []
        to_update_pc = []
        for item in items_prepared:
            vendor_norm = DataNormalizer.normalize_vendor_name(item['vendor'])
            key = (vendor_norm, item['part_num'])
            if key in existing_in_db:
                # Нормализуем vendor для SQL UPDATE: чтобы JOIN сработал даже при case-sensitive collation
                item_for_update = dict(item)
                item_for_update['vendor'] = vendor_norm
                to_update_pc.append(item_for_update)
            else:
                to_insert.append(item)

        # Шаг 4: UPDATE ArticlePC для существующих (не трогаем Price/LaborCategory)
        # MSSQL: временная таблица + один JOIN UPDATE; SQLite: executemany батчами
        if to_update_pc:
            start_time = time.time()
            update_data = [
                {
                    'article_pc': item['article_pc'],
                    'vendor': item['vendor'],
                    'part_num': item['part_num'],
                    'updated_at': current_time
                }
                for item in to_update_pc
            ]

            if not self.is_sqlite:
                # MSSQL: временная таблица + один JOIN UPDATE
                with self.SessionLocal() as session:
                    try:
                        connection = session.connection()
                        connection.execute(text("""
                            CREATE TABLE #tmp_erp_upd (
                                Vendor NVARCHAR(255),
                                Part_Num NVARCHAR(255),
                                ArticlePC NVARCHAR(255),
                                updated_at DATETIME
                            )
                        """))
                        batch_size = 1000
                        for i in range(0, len(update_data), batch_size):
                            connection.execute(text("""
                                INSERT INTO #tmp_erp_upd (Vendor, Part_Num, ArticlePC, updated_at)
                                VALUES (:vendor, :part_num, :article_pc, :updated_at)
                            """), update_data[i:i + batch_size])
                        result = connection.execute(text("""
                            UPDATE tp
                            SET tp.ArticlePC = t.ArticlePC,
                                tp.updated_at = t.updated_at
                            FROM Total_Price tp
                            INNER JOIN #tmp_erp_upd t
                                ON tp.Vendor = t.Vendor AND tp.Part_Num = t.Part_Num
                            WHERE tp.ArticlePC IS NULL OR tp.ArticlePC = ''
                        """))
                        updated_total = result.rowcount
                        connection.execute(text("DROP TABLE #tmp_erp_upd"))
                        session.commit()
                    except Exception as e:
                        logger.error(f"[FIX] Ошибка в add_erp_items UPDATE: {e}", exc_info=True)
                        session.rollback()
                        raise
            else:
                # SQLite: executemany батчами
                update_query = text("""
                    UPDATE Total_Price
                    SET ArticlePC = :article_pc,
                        updated_at = :updated_at
                    WHERE Vendor = :vendor AND Part_Num = :part_num
                    AND (ArticlePC IS NULL OR ArticlePC = '')
                """)
                updated_total = 0
                with self.SessionLocal() as session:
                    try:
                        for i in range(0, len(update_data), 1000):
                            connection = session.connection()
                            connection.execute(update_query, update_data[i:i + 1000])
                            session.commit()
                            updated_total += len(update_data[i:i + 1000])
                    except Exception as e:
                        logger.error(f"[FIX] Ошибка в add_erp_items UPDATE: {e}", exc_info=True)
                        session.rollback()
                        raise

            elapsed_total = time.time() - start_time
            method = 'temp table' if not self.is_sqlite else 'executemany'
            logger.info(
                f"[FIX] ERP ({method}): {updated_total}/{len(to_update_pc)} ArticlePC обновлено "
                f"за {elapsed_total:.1f}с ({len(to_update_pc) / elapsed_total:.0f} rec/s)"
            )

        # Шаг 5: INSERT только реально новых записей (батчами по 1000)
        inserted = 0
        if to_insert:
            start_time = time.time()
            insert_query = text("""
                INSERT INTO Total_Price
                (Vendor, Part_Num, Descr, Price, Units, PriceText, ArticlePC, VendorForFilter, Status, updated_at)
                VALUES (:vendor, :part_num, :descr, 0, :units, :price_text, :article_pc, :vendor_for_filter, 'active', :updated_at)
            """)
            batch_size = 1000
            num_batches = (len(to_insert) + batch_size - 1) // batch_size

            # Используем ОДНУ сессию для всех INSERT батчей
            with self.SessionLocal() as session:
                try:
                    for batch_idx in range(0, len(to_insert), batch_size):
                        batch = to_insert[batch_idx:batch_idx + batch_size]
                        batch_num = batch_idx // batch_size + 1
                        insert_data = [
                            {
                                'vendor': item['vendor'],
                                'part_num': item['part_num'],
                                'descr': item['descr'],
                                'units': item['units'],
                                'price_text': 'Цена по запросу',
                                'article_pc': item['article_pc'],
                                'vendor_for_filter': item['vendor_for_filter'],
                                'updated_at': current_time
                            }
                            for item in batch
                        ]
                        # Получаем connection на каждую итерацию — после commit() он возвращается в пул
                        connection = session.connection()
                        connection.execute(insert_query, insert_data)
                        session.commit()
                        inserted += len(batch)

                        # Пауза между батчами чтобы не блокировать БД
                        if batch_num < num_batches:
                            time.sleep(0.05)

                        # Прогресс-лог каждые 10000 записей или для последнего батча
                        if inserted % 10000 < batch_size or batch_num == num_batches:
                            elapsed = time.time() - start_time
                            logger.info(
                                f"[FIX] add_erp_items INSERT: {inserted}/{len(to_insert)} обработано, "
                                f"батч {batch_num}/{num_batches}, время: {elapsed:.1f}с"
                            )

                except Exception as e:
                    logger.error(f"[FIX] Ошибка в add_erp_items INSERT на батче {batch_num}/{num_batches}: {e}", exc_info=True)
                    session.rollback()
                    raise

            elapsed_total = time.time() - start_time
            logger.info(
                f"[FIX] ERP: {inserted} новых записей добавлено за {elapsed_total:.1f}с "
                f"({inserted / elapsed_total:.0f} rec/s)"
            )

        return inserted

    def bulk_set_article_pc(self, items: list) -> int:
        """
        Batch UPDATE ArticlePC для записей найденных по Vendor+Part_Num.

        MSSQL: временная таблица + один JOIN UPDATE (вместо N построчных UPDATE).
        SQLite: executemany батчами по 1000.

        Каждый элемент items — dict с ключами: vendor, part_num, article_pc
        """
        if not items:
            return 0

        start_time = time.time()
        current_time = datetime.now()
        all_data = [
            {
                'article_pc': self._safe_str(item['article_pc']),
                'vendor': self._safe_str(item['vendor']),
                'part_num': self._safe_str(item['part_num']),
                'updated_at': current_time
            }
            for item in items
        ]

        if not self.is_sqlite:
            # MSSQL: временная таблица + один JOIN UPDATE
            with self.SessionLocal() as session:
                try:
                    connection = session.connection()
                    connection.execute(text("""
                        CREATE TABLE #tmp_apc (
                            Vendor NVARCHAR(255),
                            Part_Num NVARCHAR(255),
                            ArticlePC NVARCHAR(255),
                            updated_at DATETIME
                        )
                    """))
                    batch_size = 1000
                    for i in range(0, len(all_data), batch_size):
                        connection.execute(text("""
                            INSERT INTO #tmp_apc (Vendor, Part_Num, ArticlePC, updated_at)
                            VALUES (:vendor, :part_num, :article_pc, :updated_at)
                        """), all_data[i:i + batch_size])
                    result = connection.execute(text("""
                        UPDATE tp
                        SET tp.ArticlePC = t.ArticlePC,
                            tp.updated_at = t.updated_at
                        FROM Total_Price tp
                        INNER JOIN #tmp_apc t
                            ON tp.Vendor = t.Vendor
                            -- Нормализованное сравнение Part_Num (см. update_items).
                            AND UPPER(REPLACE(REPLACE(tp.Part_Num, ' ', ''), CHAR(9), ''))
                              = t.Part_Num
                        WHERE tp.ArticlePC IS NULL OR tp.ArticlePC = ''
                    """))
                    affected = result.rowcount
                    connection.execute(text("DROP TABLE #tmp_apc"))
                    session.commit()
                except Exception as e:
                    logger.error(f"[FIX] Ошибка bulk_set_article_pc: {e}", exc_info=True)
                    session.rollback()
                    raise
        else:
            # SQLite: executemany батчами
            query = text("""
                UPDATE Total_Price
                SET ArticlePC = :article_pc,
                    updated_at = :updated_at
                WHERE Vendor = :vendor AND Part_Num = :part_num
                AND (ArticlePC IS NULL OR ArticlePC = '')
            """)
            affected = 0
            batch_size = 1000
            with self.SessionLocal() as session:
                try:
                    for i in range(0, len(all_data), batch_size):
                        connection = session.connection()
                        result = connection.execute(query, all_data[i:i + batch_size])
                        session.commit()
                        affected += result.rowcount
                except Exception as e:
                    logger.error(f"[FIX] Ошибка bulk_set_article_pc: {e}", exc_info=True)
                    session.rollback()
                    raise

        elapsed = time.time() - start_time
        method = 'temp table' if not self.is_sqlite else 'executemany'
        logger.info(
            f"[FIX] bulk_set_article_pc ({method}): {affected}/{len(all_data)} обновлено "
            f"за {elapsed:.1f}с ({affected / elapsed:.0f} rec/s)"
        )
        if affected < len(all_data):
            if affected == 0:
                logger.warning(
                    f"[FIX] bulk_set_article_pc: 0 строк обновлено при {len(all_data)} входных записях — "
                    f"несоответствие Vendor/Part_Num между кодом и БД"
                )
            else:
                logger.warning(
                    f"[FIX] bulk_set_article_pc: {affected}/{len(all_data)} строк обновлено — "
                    f"часть записей не найдена по Vendor/Part_Num"
                )
            for item in all_data[:5]:
                logger.warning(
                    f"[FIX] Пример необновлённого: vendor={item['vendor']!r} "
                    f"part_num={item['part_num']!r} article_pc={item['article_pc']!r}"
                )
        return affected

    def bulk_update_article_pc_from_mapping(self, items: list) -> tuple[int, list[dict]]:
        """
        Batch UPDATE ArticlePC по маппингу артикул+производитель -> код 1С.

        Оптимизировано: загружает все Vendor+Part_Num в память, ищет без запросов к БД.
        Производитель сверяется через VendorSynonyms (как в ERP-sync): файл может
        прийти под canonical-именем («НПЦ МЕТАЛЛУРГ ООО»), а в БД вендор лежать
        под синонимом («Металлург») — и наоборот.

        items: list of {article, manufacturer, code}

        Returns:
            (updated_count, not_found) где not_found — список {article, manufacturer, code}
        """
        if not items:
            return 0, []

        from domain.services.data_normalizer import DataNormalizer
        start_time = time.time()
        current_time = datetime.now()

        # Синонимы: нормализованный alias -> нормализованный canonical (VendorForFilter)
        synonyms_map = {
            DataNormalizer.normalize_vendor_name(k): DataNormalizer.normalize_vendor_name(v)
            for k, v in self.get_synonyms_map().items()
            if k and v
        }

        # 1. Загружаем все Vendor+Part_Num+ArticlePC из БД в память
        logger.info("[MAPPING] Загрузка данных из БД...")
        with self.SessionLocal() as session:
            result = session.execute(text(
                "SELECT Vendor, Part_Num, ArticlePC FROM Total_Price"
            ))
            # Строим lookup: (norm_vendor, norm_part_num) -> {(vendor_raw, part_num_raw): article_pc_raw}
            # Под одним ключом может лежать несколько строк: вендор-синоним и canonical
            # — обе должны обновляться от одного артикула из маппинга.
            db_lookup: dict = {}
            synonyms_resolved = 0
            for row in result:
                vendor_raw, part_num_raw, article_pc_raw = row
                vendor_norm = DataNormalizer.normalize_vendor_name(vendor_raw or '')
                part_num_norm = DataNormalizer.normalize_article(part_num_raw or '')
                if not vendor_norm or not part_num_norm:
                    continue
                record_key = (vendor_raw, part_num_raw)
                article_pc = (article_pc_raw or '').strip()
                db_lookup.setdefault((vendor_norm, part_num_norm), {})[record_key] = article_pc
                # Ключ по canonical-имени синонима: маппинг может прийти под VendorForFilter,
                # а в БД храниться под именем-синонимом (напр. 'Металлург' <-> 'НПЦ МЕТАЛЛУРГ ООО')
                canon_norm = synonyms_map.get(vendor_norm)
                if canon_norm and canon_norm != vendor_norm:
                    db_lookup.setdefault((canon_norm, part_num_norm), {})[record_key] = article_pc
                    synonyms_resolved += 1
            logger.info(
                f"[MAPPING] Загружено {len(db_lookup)} ключей из БД за {time.time() - start_time:.1f}с"
                + (f" (+{synonyms_resolved} через синонимы)" if synonyms_resolved else "")
            )

        # 2. Ищем совпадения и собираем UPDATE
        to_update = []
        not_found = []
        seen_updates = set()
        found_via_synonym = 0
        for item in items:
            article_norm = DataNormalizer.normalize_article(item['article'])
            manufacturer_norm = DataNormalizer.normalize_vendor_name(item['manufacturer'])
            code = item['code']

            if not article_norm or not manufacturer_norm or not code:
                continue

            # Производитель из файла может быть именем-синонимом или canonical-именем
            canon_norm = synonyms_map.get(manufacturer_norm)
            search_norm = canon_norm if canon_norm else manufacturer_norm

            matches = db_lookup.get((search_norm, article_norm))
            if not matches:
                not_found.append(item)
                continue

            if search_norm != manufacturer_norm:
                found_via_synonym += 1

            for record_key, db_article_pc in matches.items():
                if db_article_pc == code or record_key in seen_updates:
                    continue
                seen_updates.add(record_key)
                db_vendor, db_part_num = record_key
                to_update.append({
                    'code': code,
                    'vendor': db_vendor,
                    'part_num': db_part_num,
                    'updated_at': current_time,
                })
                # Обновляем кэш чтобы не обновлять дважды
                matches[record_key] = code

        if found_via_synonym:
            logger.info(f"[MAPPING] Найдено через синонимы вендора: {found_via_synonym}")
        logger.info(f"[MAPPING] Поиск завершён: совпадений={len(to_update)}, не_найдено={len(not_found)}, время={time.time() - start_time:.1f}с")

        # 3. Bulk UPDATE через temp table
        if to_update:
            update_start = time.time()
            with self.SessionLocal() as session:
                if self.is_sqlite:
                    session.execute(text(
                        "CREATE TEMPORARY TABLE IF NOT EXISTS tmp_mapping_update "
                        "(code TEXT, vendor TEXT, part_num TEXT, updated_at TEXT)"
                    ))
                    session.execute(text("DELETE FROM tmp_mapping_update"))
                    # SQLAlchemy 2.x: session.executemany удалён, делаем
                    # executemany под капотом через session.execute(text, list_of_dicts).
                    session.execute(
                        text("INSERT INTO tmp_mapping_update VALUES (:code, :vendor, :part_num, :updated_at)"),
                        to_update,
                    )
                    session.execute(text("""
                        UPDATE Total_Price
                        SET ArticlePC = tmp.code, updated_at = tmp.updated_at
                        FROM tmp_mapping_update tmp
                        WHERE Total_Price.Vendor = tmp.vendor
                          AND Total_Price.Part_Num = tmp.part_num
                    """))
                else:
                    session.execute(text(
                        "CREATE TABLE #mapping_update "
                        "(code NVARCHAR(50), vendor NVARCHAR(250), part_num NVARCHAR(250), updated_at DATETIME)"
                    ))
                    session.execute(
                        text("INSERT INTO #mapping_update VALUES (:code, :vendor, :part_num, :updated_at)"),
                        to_update,
                    )
                    session.execute(text("""
                        UPDATE tp
                        SET tp.ArticlePC = tmp.code, tp.updated_at = tmp.updated_at
                        FROM Total_Price tp
                        JOIN #mapping_update tmp ON tp.Vendor = tmp.vendor AND tp.Part_Num = tmp.part_num
                    """))
                    session.execute(text("DROP TABLE #mapping_update"))
                session.commit()
            logger.info(f"[MAPPING] bulk_update: {len(to_update)} обновлено за {time.time() - update_start:.1f}с")

        elapsed = time.time() - start_time
        logger.info(
            "[MAPPING] bulk_update_article_pc_from_mapping: "
            "обновлено=%d, не_найдено=%d, время=%.1fс",
            len(to_update), len(not_found), elapsed,
        )
        return len(to_update), not_found

    def get_all_article_pcs(self) -> set:
        """
        Получить все существующие ArticlePC из БД с нормализацией.

        Применяем .strip() и .upper() для консистентности с ERP sync.
        """
        with self.SessionLocal() as session:
            query = text(f"""
                SELECT ArticlePC FROM Total_Price {self._nolock}
                WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
            """)
            result = session.execute(query)
            return {row[0].strip().upper() for row in result if row[0]}

    def get_all_vendor_part_num_pairs(self) -> list:
        """
        Получить все существующие пары Vendor+Part_Num+ArticlePC из БД — БЕЗ нормализации.

        Возвращает кортежи (vendor_raw, part_num_raw, article_pc_upper, article_pc_raw) где:
        - vendor_raw, part_num_raw — оригинальные значения из БД (для UPDATE)
        - article_pc_upper — .strip().upper() от ArticlePC (для сравнения с 1C кодом)
        - article_pc_raw — .strip() от ArticlePC (реально хранимое значение, для WHERE в UPDATE)
        """
        with self.SessionLocal() as session:
            query = text(f"""
                SELECT Vendor, Part_Num, ArticlePC FROM Total_Price {self._nolock}
                WHERE Part_Num IS NOT NULL AND Part_Num != ''
            """)
            result = session.execute(query)
            return [
                (row[0] or '', row[1] or '', (row[2] or '').strip().upper(), (row[2] or '').strip())
                for row in result
            ]

    def bulk_update_raw_values(self, items: list) -> int:
        """
        Обновляет Vendor, Part_Num, (опционально) Descr и (опционально) ArticlePC до оригинальных значений из 1C.
        Поиск по ArticlePC (WHERE) — уникальному идентификатору.

        items: list of {vendor, part_num, article_pc, descr?, new_article_pc?}
        - article_pc     — WHERE ключ (реально хранимое значение в БД, может быть в неверном регистре)
        - new_article_pc — новое значение ArticlePC (если задан, обновит колонку; иначе не меняется)
        """
        if not items:
            return 0

        has_descr = any('descr' in item for item in items)
        has_new_apc = any('new_article_pc' in item for item in items)
        current_time = datetime.now()
        all_data = [
            {
                'vendor': self._safe_str(item['vendor']),
                'part_num': self._safe_str(item['part_num']),
                'article_pc': self._safe_str(item['article_pc']),
                'new_article_pc': self._safe_str(item.get('new_article_pc', item['article_pc'])),
                'descr': self._safe_str(item.get('descr', '')),
                'updated_at': current_time
            }
            for item in items
        ]

        if not self.is_sqlite:
            with self.SessionLocal() as session:
                try:
                    connection = session.connection()
                    connection.execute(text("""
                        CREATE TABLE #tmp_raw_upd (
                            ArticlePC NVARCHAR(255),
                            NewArticlePC NVARCHAR(255),
                            Vendor NVARCHAR(255),
                            Part_Num NVARCHAR(255),
                            Descr NVARCHAR(512),
                            updated_at DATETIME
                        )
                    """))
                    for i in range(0, len(all_data), 1000):
                        connection.execute(text("""
                            INSERT INTO #tmp_raw_upd (ArticlePC, NewArticlePC, Vendor, Part_Num, Descr, updated_at)
                            VALUES (:article_pc, :new_article_pc, :vendor, :part_num, :descr, :updated_at)
                        """), all_data[i:i + 1000])
                    set_clause = "tp.Vendor = t.Vendor, tp.Part_Num = t.Part_Num, tp.updated_at = t.updated_at"
                    if has_new_apc:
                        set_clause = "tp.ArticlePC = t.NewArticlePC, " + set_clause
                    if has_descr:
                        set_clause += ", tp.Descr = t.Descr"
                    result = connection.execute(text(f"""
                        UPDATE tp
                        SET {set_clause}
                        FROM Total_Price tp
                        INNER JOIN #tmp_raw_upd t ON tp.ArticlePC = t.ArticlePC
                    """))
                    affected = result.rowcount
                    connection.execute(text("DROP TABLE #tmp_raw_upd"))
                    session.commit()
                except Exception as e:
                    logger.error(f"[FIX] Ошибка bulk_update_raw_values: {e}", exc_info=True)
                    session.rollback()
                    raise
        else:
            set_clause = "Vendor = :vendor, Part_Num = :part_num, updated_at = :updated_at"
            if has_new_apc:
                set_clause = "ArticlePC = :new_article_pc, " + set_clause
            if has_descr:
                set_clause += ", Descr = :descr"
            query = text(f"""
                UPDATE Total_Price
                SET {set_clause}
                WHERE ArticlePC = :article_pc
            """)
            affected = 0
            with self.SessionLocal() as session:
                try:
                    for i in range(0, len(all_data), 1000):
                        connection = session.connection()
                        result = connection.execute(query, all_data[i:i + 1000])
                        session.commit()
                        affected += result.rowcount
                except Exception as e:
                    logger.error(f"[FIX] Ошибка bulk_update_raw_values: {e}", exc_info=True)
                    session.rollback()
                    raise

        fields_updated = "vendor/part_num" + ("/article_pc" if has_new_apc else "") + ("/descr" if has_descr else "")
        logger.info(f"[FIX] bulk_update_raw_values: {affected}/{len(items)} [{fields_updated}] обновлено до raw значений из 1C")
        return affected

    def reset_changed_status(self, vendor: str) -> int:
        """Сбросить статус price_changed/new/NULL на active после синхронизации"""
        vendor_normalized = self.data_normalizer.normalize_vendor_name(vendor)

        with self.SessionLocal() as session:
            query = text("""
                UPDATE Total_Price
                SET Status = 'active'
                WHERE Vendor = :vendor
                AND (Status = 'price_changed' OR Status = 'new' OR Status IS NULL OR Status = 'updated')
                AND Status != 'disappeared'
            """)

            result = session.execute(query, {'vendor': vendor_normalized})
            session.commit()
            return result.rowcount

    def normalize_price_on_request_text(self) -> int:
        """Привести все варианты 'по запросу' к единому тексту 'Цена по запросу' по всей таблице."""
        with self.SessionLocal() as session:
            query = text("""
                UPDATE Total_Price
                SET PriceText = 'Цена по запросу'
                WHERE LOWER(PriceText) LIKE '%запрос%'
                  AND PriceText <> 'Цена по запросу'
            """)
            result = session.execute(query)
            session.commit()
            count = result.rowcount
            if count:
                logger.info("[FIX] normalize_price_on_request_text: нормализовано %d записей", count)
            return count

    # ========== VendorSynonyms ==========

    def get_all_synonyms(self) -> list:
        """Получить все синонимы из VendorSynonyms"""
        with self.SessionLocal() as session:
            query = text(
                "SELECT ID, Vendor, VendorForFilter, CreatedAt, UpdatedAt "
                "FROM VendorSynonyms ORDER BY VendorForFilter, Vendor"
            )
            result = session.execute(query)
            return [
                {'id': row[0], 'vendor': row[1], 'vendor_for_filter': row[2],
                 'created_at': row[3], 'updated_at': row[4]}
                for row in result
            ]

    def get_synonyms_map(self) -> dict:
        """Получить словарь Vendor -> VendorForFilter"""
        with self.SessionLocal() as session:
            query = text("SELECT Vendor, VendorForFilter FROM VendorSynonyms")
            result = session.execute(query)
            return {row[0]: row[1] for row in result}

    def get_synonyms_cached(self) -> dict:
        """Получить кэшированный маппинг синонимов"""
        if self._synonyms_cache is None:
            self._synonyms_cache = self.get_synonyms_map()
        return self._synonyms_cache

    def invalidate_synonyms_cache(self):
        """Сбросить кэш синонимов"""
        self._synonyms_cache = None

    def add_synonym(self, vendor: str, vendor_for_filter: str) -> int:
        """Добавить синоним вендора"""
        with self.SessionLocal() as session:
            query = text("""
                INSERT INTO VendorSynonyms (Vendor, VendorForFilter, CreatedAt, UpdatedAt)
                VALUES (:vendor, :vendor_for_filter, :now, :now)
            """)
            result = session.execute(query, {
                'vendor': vendor,
                'vendor_for_filter': vendor_for_filter,
                'now': datetime.now()
            })
            session.commit()
            self.invalidate_synonyms_cache()
            return result.rowcount

    def delete_synonym(self, synonym_id: int) -> int:
        """Удалить синоним по ID"""
        with self.SessionLocal() as session:
            query = text("DELETE FROM VendorSynonyms WHERE ID = :id")
            result = session.execute(query, {'id': synonym_id})
            session.commit()
            self.invalidate_synonyms_cache()
            return result.rowcount

    @staticmethod
    def resolve_vendor_for_filter(vendor: str, synonyms_map: dict, default: str = None) -> str:
        """Определить VendorForFilter по имени вендора.

        Если default=None — возвращает сам vendor (для sync прайсов).
        Если default задан (напр. '1C-ERP') — возвращает default (для ERP).
        """
        if vendor in synonyms_map:
            return synonyms_map[vendor]
        return default if default is not None else vendor

    @staticmethod
    def resolve_db_vendor_name(manufacturer: str, synonyms_map: dict = None) -> str:
        """Имя Vendor для записи в БД: производитель из файла приводится к
        «родному» имени вендора (как уже хранится в Total_Price).

        Синоним Vendor -> VendorForFilter (напр. Металлург -> НПЦ МЕТАЛЛУРГ ООО):
        - пришёл alias ('Металлург') — оставляем его (в исходном написании);
        - пришёл canonical ('НПЦ МЕТАЛЛУРГ ООО') — возвращаем alias ('Металлург'),
          чтобы не плодить нового производителя.
        """
        if not manufacturer:
            return manufacturer
        synonyms_map = synonyms_map or {}
        m_norm = DataNormalizer.normalize_vendor_name(manufacturer)

        # manufacturer уже alias — возвращаем его исходное написание из таблицы
        for alias in synonyms_map:
            if DataNormalizer.normalize_vendor_name(alias) == m_norm:
                return alias

        # manufacturer — canonical (VendorForFilter): берём alias
        aliases = sorted(
            alias for alias, canon in synonyms_map.items()
            if DataNormalizer.normalize_vendor_name(canon or '') == m_norm
        )
        return aliases[0] if aliases else manufacturer

    # ========== Duplicates ==========

    def get_duplicates_info(self) -> dict:
        """Возвращает количество групп дублей и лишних строк в Total_Price"""
        try:
            with self.SessionLocal() as session:
                result = session.execute(text(f"""
                    SELECT COUNT(*) AS dup_groups, SUM(cnt - 1) AS excess_rows
                    FROM (
                        SELECT Vendor, Part_Num, COUNT(*) AS cnt
                        FROM Total_Price {self._nolock}
                        GROUP BY Vendor, Part_Num
                        HAVING COUNT(*) > 1
                    ) t
                """))
                row = result.fetchone()
                if row and row[0]:
                    return {'groups': int(row[0]), 'excess_rows': int(row[1])}
                return {'groups': 0, 'excess_rows': 0}
        except Exception as e:
            logger.error(f"[DUPLICATES] Ошибка получения статистики дублей: {e}")
            return {'groups': 0, 'excess_rows': 0}

    def get_duplicates_sample(self) -> list:
        """Возвращает до 10 групп-дублей для предпросмотра"""
        try:
            with self.SessionLocal() as session:
                if self.is_sqlite:
                    query = text(f"""
                        SELECT Vendor, Part_Num, COUNT(*) AS cnt
                        FROM Total_Price
                        GROUP BY Vendor, Part_Num
                        HAVING COUNT(*) > 1
                        ORDER BY cnt DESC
                        LIMIT 10
                    """)
                else:
                    query = text(f"""
                        SELECT TOP 10 Vendor, Part_Num, COUNT(*) AS cnt
                        FROM Total_Price {self._nolock}
                        GROUP BY Vendor, Part_Num
                        HAVING COUNT(*) > 1
                        ORDER BY cnt DESC
                    """)
                result = session.execute(query)
                return [
                    {'vendor': row[0], 'part_num': row[1], 'count': int(row[2])}
                    for row in result
                ]
        except Exception as e:
            logger.error(f"[DUPLICATES] Ошибка получения примеров дублей: {e}")
            return []

    def delete_duplicates(self) -> tuple:
        """Удаляет дубли по ключу Vendor+Part_Num.

        Приоритет оставляемой строки:
        1. Строка с заполненным ArticlePC (код 1С-ERP)
        2. При равенстве — самая свежая по updated_at

        Returns:
            (deleted_count, deleted_items) где deleted_items — список dict {vendor, part_num, article_pc}
        """
        try:
            with self.SessionLocal() as session:
                # Сначала получаем строки, которые будут удалены (до 50 для отчёта)
                if self.is_sqlite:
                    preview_query = text("""
                        SELECT Vendor, Part_Num, ArticlePC
                        FROM Total_Price
                        WHERE rowid NOT IN (
                            SELECT rowid FROM (
                                SELECT rowid,
                                    ROW_NUMBER() OVER (
                                        PARTITION BY Vendor, Part_Num
                                        ORDER BY
                                            CASE WHEN ArticlePC IS NOT NULL AND TRIM(ArticlePC) != '' THEN 0 ELSE 1 END ASC,
                                            updated_at DESC
                                    ) AS rn
                                FROM Total_Price
                            ) t WHERE rn = 1
                        )
                        LIMIT 50
                    """)
                else:
                    preview_query = text(f"""
                        SELECT TOP 50 Vendor, Part_Num, ArticlePC
                        FROM (
                            SELECT *,
                                ROW_NUMBER() OVER (
                                    PARTITION BY Vendor, Part_Num
                                    ORDER BY
                                        CASE WHEN ArticlePC IS NOT NULL AND LTRIM(RTRIM(ArticlePC)) != '' THEN 0 ELSE 1 END ASC,
                                        updated_at DESC
                                ) AS rn
                            FROM Total_Price {self._nolock}
                        ) t WHERE rn > 1
                    """)
                preview_rows = session.execute(preview_query).fetchall()
                deleted_items = [
                    {'vendor': row[0], 'part_num': row[1], 'article_pc': row[2] or ''}
                    for row in preview_rows
                ]

                # Удаляем дубли
                if self.is_sqlite:
                    result = session.execute(text("""
                        DELETE FROM Total_Price
                        WHERE rowid NOT IN (
                            SELECT rowid FROM (
                                SELECT rowid,
                                    ROW_NUMBER() OVER (
                                        PARTITION BY Vendor, Part_Num
                                        ORDER BY
                                            CASE WHEN ArticlePC IS NOT NULL AND TRIM(ArticlePC) != '' THEN 0 ELSE 1 END ASC,
                                            updated_at DESC
                                    ) AS rn
                                FROM Total_Price
                            ) t WHERE rn = 1
                        )
                    """))
                else:
                    result = session.execute(text("""
                        WITH CTE AS (
                            SELECT *,
                                ROW_NUMBER() OVER (
                                    PARTITION BY Vendor, Part_Num
                                    ORDER BY
                                        CASE WHEN ArticlePC IS NOT NULL AND LTRIM(RTRIM(ArticlePC)) != '' THEN 0 ELSE 1 END ASC,
                                        updated_at DESC
                                ) AS rn
                            FROM Total_Price
                        )
                        DELETE FROM CTE WHERE rn > 1
                    """))
                session.commit()
                deleted = result.rowcount
                logger.info(f"[DUPLICATES] Удалено {deleted} дублей из Total_Price")
                return deleted, deleted_items
        except Exception as e:
            logger.error(f"[DUPLICATES] Ошибка удаления дублей: {e}", exc_info=True)
            raise

    def get_duplicates_info_by_article_pc(self) -> dict:
        """Возвращает количество групп дублей по ArticlePC и лишних строк"""
        try:
            with self.SessionLocal() as session:
                result = session.execute(text(f"""
                    SELECT COUNT(*) AS dup_groups, SUM(cnt - 1) AS excess_rows
                    FROM (
                        SELECT ArticlePC, COUNT(*) AS cnt
                        FROM Total_Price {self._nolock}
                        WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                        GROUP BY ArticlePC
                        HAVING COUNT(*) > 1
                    ) t
                """))
                row = result.fetchone()
                if row and row[0]:
                    return {'groups': int(row[0]), 'excess_rows': int(row[1])}
                return {'groups': 0, 'excess_rows': 0}
        except Exception as e:
            logger.error(f"[DUPLICATES] Ошибка получения статистики дублей по ArticlePC: {e}")
            return {'groups': 0, 'excess_rows': 0}

    def get_duplicates_sample_by_article_pc(self) -> list:
        """Возвращает до 10 групп-дублей по ArticlePC для предпросмотра"""
        try:
            with self.SessionLocal() as session:
                if self.is_sqlite:
                    query = text("""
                        SELECT ArticlePC, COUNT(*) AS cnt
                        FROM Total_Price
                        WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                        GROUP BY ArticlePC
                        HAVING COUNT(*) > 1
                        ORDER BY cnt DESC
                        LIMIT 10
                    """)
                else:
                    query = text(f"""
                        SELECT TOP 10 ArticlePC, COUNT(*) AS cnt
                        FROM Total_Price {self._nolock}
                        WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                        GROUP BY ArticlePC
                        HAVING COUNT(*) > 1
                        ORDER BY cnt DESC
                    """)
                result = session.execute(query)
                return [
                    {'article_pc': row[0], 'count': int(row[1])}
                    for row in result
                ]
        except Exception as e:
            logger.error(f"[DUPLICATES] Ошибка получения примеров дублей по ArticlePC: {e}")
            return []

    def delete_duplicates_by_article_pc(self) -> tuple:
        """Удаляет дубли по ArticlePC (несколько записей с одинаковым кодом 1С).

        Приоритет оставляемой строки:
        1. Строка с заполненным Vendor (данные из прайс-листа)
        2. При равенстве — самая свежая по updated_at

        Returns:
            (deleted_count, deleted_items) где deleted_items — список dict {vendor, part_num, article_pc}
        """
        try:
            with self.SessionLocal() as session:
                # Сначала получаем строки, которые будут удалены (до 50 для отчёта)
                if self.is_sqlite:
                    preview_query = text("""
                        SELECT Vendor, Part_Num, ArticlePC
                        FROM Total_Price
                        WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                        AND rowid NOT IN (
                            SELECT rowid FROM (
                                SELECT rowid,
                                    ROW_NUMBER() OVER (
                                        PARTITION BY ArticlePC
                                        ORDER BY
                                            CASE WHEN Vendor IS NOT NULL AND TRIM(Vendor) != '' THEN 0 ELSE 1 END ASC,
                                            updated_at DESC
                                    ) AS rn
                                FROM Total_Price
                                WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                            ) t WHERE rn = 1
                        )
                        LIMIT 50
                    """)
                else:
                    preview_query = text(f"""
                        SELECT TOP 50 Vendor, Part_Num, ArticlePC
                        FROM (
                            SELECT *,
                                ROW_NUMBER() OVER (
                                    PARTITION BY ArticlePC
                                    ORDER BY
                                        CASE WHEN Vendor IS NOT NULL AND LTRIM(RTRIM(Vendor)) != '' THEN 0 ELSE 1 END ASC,
                                        updated_at DESC
                                ) AS rn
                            FROM Total_Price {self._nolock}
                            WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                        ) t WHERE rn > 1
                    """)
                preview_rows = session.execute(preview_query).fetchall()
                deleted_items = [
                    {'vendor': row[0], 'part_num': row[1], 'article_pc': row[2] or ''}
                    for row in preview_rows
                ]

                # Удаляем дубли
                if self.is_sqlite:
                    result = session.execute(text("""
                        DELETE FROM Total_Price
                        WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                        AND rowid NOT IN (
                            SELECT rowid FROM (
                                SELECT rowid,
                                    ROW_NUMBER() OVER (
                                        PARTITION BY ArticlePC
                                        ORDER BY
                                            CASE WHEN Vendor IS NOT NULL AND TRIM(Vendor) != '' THEN 0 ELSE 1 END ASC,
                                            updated_at DESC
                                    ) AS rn
                                FROM Total_Price
                                WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                            ) t WHERE rn = 1
                        )
                    """))
                else:
                    result = session.execute(text("""
                        WITH CTE AS (
                            SELECT *,
                                ROW_NUMBER() OVER (
                                    PARTITION BY ArticlePC
                                    ORDER BY
                                        CASE WHEN Vendor IS NOT NULL AND LTRIM(RTRIM(Vendor)) != '' THEN 0 ELSE 1 END ASC,
                                        updated_at DESC
                                ) AS rn
                            FROM Total_Price
                            WHERE ArticlePC IS NOT NULL AND ArticlePC != ''
                        )
                        DELETE FROM CTE WHERE rn > 1
                    """))
                session.commit()
                deleted = result.rowcount
                logger.info(f"[DUPLICATES] Удалено {deleted} дублей по ArticlePC из Total_Price")
                return deleted, deleted_items
        except Exception as e:
            logger.error(f"[DUPLICATES] Ошибка удаления дублей по ArticlePC: {e}", exc_info=True)
            raise

    # ========== Total_Labor ==========

    def get_labor_items(self) -> list:
        """Получить все записи из Total_Labor"""
        try:
            with self.SessionLocal() as session:
                result = session.execute(text(
                    "SELECT Category, Labor FROM Total_Labor ORDER BY Category"
                ))
                return [{'category': row[0] or '', 'labor': row[1]} for row in result]
        except Exception as e:
            logger.error(f"[LABOR] Ошибка получения трудозатрат: {e}")
            return []

    def delete_labor_item(self, category: str) -> int:
        """Удалить запись из Total_Labor по Category (поддерживает пустую строку)"""
        with self.SessionLocal() as session:
            if self.is_sqlite:
                query = text("DELETE FROM Total_Labor WHERE COALESCE(Category, '') = :category")
            else:
                query = text("DELETE FROM Total_Labor WHERE ISNULL(Category, '') = :category")
            result = session.execute(query, {'category': category})
            session.commit()
            deleted = result.rowcount
            logger.info(f"[LABOR] Удалена категория: {category!r} ({deleted} строк)")
            return deleted

    def update_labor_item(self, category: str, new_value: float) -> int:
        """Обновить значение Labor для категории в Total_Labor"""
        with self.SessionLocal() as session:
            result = session.execute(
                text("UPDATE Total_Labor SET Labor = :value WHERE Category = :category"),
                {'value': new_value, 'category': category}
            )
            session.commit()
            updated = result.rowcount
            if updated:
                logger.info(f"[LABOR] Обновлено: {category!r} = {new_value}")
            return updated

    # ========== shina_config ==========

    def upsert_shina_config(self, items: list) -> int:
        """Batch upsert в таблицу shina_config."""
        if not items:
            return 0

        if not self.is_sqlite:
            with self.SessionLocal() as session:
                try:
                    for item in items:
                        session.execute(text("""
                            MERGE shina_config AS target
                            USING (SELECT :part_num     AS part_num,
                                          :descr        AS descr,
                                          :weight_per_m AS weight_per_m,
                                          :material     AS material,
                                          :price_per_kg AS price_per_kg) AS source
                                ON target.part_num = source.part_num
                            WHEN MATCHED THEN
                                UPDATE SET target.descr        = source.descr,
                                           target.weight_per_m = source.weight_per_m,
                                           target.material     = source.material,
                                           target.price_per_kg = source.price_per_kg
                            WHEN NOT MATCHED THEN
                                INSERT (part_num, descr, weight_per_m, material, price_per_kg)
                                VALUES (source.part_num, source.descr, source.weight_per_m,
                                        source.material, source.price_per_kg);
                        """), item)
                    session.commit()
                except Exception as e:
                    logger.error("[SHINA] upsert_shina_config: %s", e, exc_info=True)
                    session.rollback()
                    raise
        else:
            with self.SessionLocal() as session:
                for item in items:
                    session.execute(text("""
                        INSERT OR REPLACE INTO shina_config
                            (part_num, descr, weight_per_m, material, price_per_kg)
                        VALUES (:part_num, :descr, :weight_per_m, :material, :price_per_kg)
                    """), item)
                session.commit()

        logger.info("[SHINA] upsert_shina_config: %d записей", len(items))
        return len(items)

    def update_shina_price_per_kg(self, material: str, price_per_kg: float) -> int:
        """Обновляет price_per_kg для всех позиций материала в shina_config."""
        with self.SessionLocal() as session:
            result = session.execute(text("""
                UPDATE shina_config SET price_per_kg = :price_per_kg WHERE material = :material
            """), {'price_per_kg': price_per_kg, 'material': material})
            session.commit()
            count = result.rowcount
            logger.info("[SHINA] update_shina_price_per_kg: material=%r price=%.2f rows=%d",
                        material, price_per_kg, count)
            return count

    def get_shina_prices(self) -> dict:
        """Возвращает {material: price_per_kg} из shina_config."""
        with self.SessionLocal() as session:
            result = session.execute(text(
                "SELECT DISTINCT material, price_per_kg FROM shina_config"
            ))
            return {row[0]: row[1] for row in result}

    def get_shina_config_count(self) -> int:
        with self.SessionLocal() as session:
            row = session.execute(text("SELECT COUNT(*) FROM shina_config")).fetchone()
            return row[0] if row else 0

    def recalculate_shina_to_total_price(self, material: str = None) -> int:
        """Пересчитывает weight_per_m * price_per_kg и делает upsert в Total_Price.

        material — если задан, пересчитываются только позиции этого материала.
        """
        current_time = datetime.now()

        with self.SessionLocal() as session:
            if material:
                rows = session.execute(text(
                    "SELECT part_num, descr, weight_per_m, price_per_kg FROM shina_config"
                    " WHERE material = :material"
                ), {'material': material}).fetchall()
            else:
                rows = session.execute(text(
                    "SELECT part_num, descr, weight_per_m, price_per_kg FROM shina_config"
                )).fetchall()

        if not rows:
            return 0

        items = [
            {
                'part_num':   row[0],
                'descr':      row[1],
                'price':      round(row[2] * row[3], 2),
                'units':      'м',
                'updated_at': current_time,
            }
            for row in rows
        ]

        if not self.is_sqlite:
            with self.SessionLocal() as session:
                try:
                    affected = 0
                    for item in items:
                        result = session.execute(text("""
                            MERGE Total_Price AS target
                            USING (SELECT N'ШИНА'    AS Vendor,
                                          :part_num  AS Part_Num,
                                          :descr     AS Descr,
                                          :price     AS Price,
                                          :units     AS Units,
                                          :updated_at AS upd_at) AS source
                                ON target.Vendor = source.Vendor
                               AND target.Part_Num = source.Part_Num
                            WHEN MATCHED THEN
                                UPDATE SET target.Price      = source.Price,
                                           target.Descr      = source.Descr,
                                           target.Status     = 'price_changed',
                                           target.updated_at = source.upd_at
                            WHEN NOT MATCHED THEN
                                INSERT (Vendor, Part_Num, Descr, Price, Units,
                                        VendorForFilter, Status, updated_at)
                                VALUES (source.Vendor, source.Part_Num, source.Descr,
                                        source.Price, source.Units,
                                        N'ШИНА', 'new', source.upd_at);
                        """), item)
                        affected += result.rowcount
                    session.commit()
                    if affected != len(items):
                        logger.warning(
                            "[SHINA] MERGE: ожидалось %d, затронуто %d — проверьте Vendor/Part_Num в Total_Price",
                            len(items), affected
                        )
                    else:
                        logger.info(
                            "[SHINA] recalculate_shina MSSQL: MERGE %d позиций — все затронуты",
                            affected
                        )
                    return affected
                except Exception as e:
                    logger.error("[SHINA] recalculate_shina_to_total_price: %s", e, exc_info=True)
                    session.rollback()
                    raise
        else:
            with self.SessionLocal() as session:
                for item in items:
                    session.execute(text("""
                        INSERT OR REPLACE INTO Total_Price
                            (Vendor, Part_Num, Descr, Price, Units,
                             VendorForFilter, Status, updated_at)
                        VALUES ('ШИНА', :part_num, :descr, :price, :units,
                                'ШИНА', 'price_changed', :updated_at)
                    """), item)
                session.commit()

        logger.info("[SHINA] recalculate_shina_to_total_price (sqlite): %d позиций", len(items))
        return len(items)

    # ========== selectric_config ==========

    def upsert_selectric_mccb(self, items: list) -> int:
        """Batch upsert в selectric_mccb_config."""
        if not items:
            return 0
        now = datetime.now()
        cols = [
            'part_num', 'base_price',
            'price_z', 'price_p', 'price_release',
            'price_aux', 'price_alm', 'price_shunt',
            'price_uv', 'price_h', 'price_r', 'price_c',
            'updated_at',
        ]
        data = [{**item, 'updated_at': now} for item in items]
        self._upsert_selectric_table('selectric_mccb_config', cols, data)
        logger.info("[SELECTRIC] upsert_mccb: %d записей", len(items))
        return len(items)

    def upsert_selectric_acb(self, items: list) -> int:
        """Batch upsert в selectric_acb_config."""
        if not items:
            return 0
        now = datetime.now()
        cols = [
            'part_num', 'base_price',
            'price_basic', 'price_with_ctrl',
            'price_sw3_a4', 'price_sw3_hp', 'price_sw3_hq', 'price_sw3_hg',
            'price_horiz_2s', 'price_horiz_3s',
            'price_vert_2l', 'price_vert_3l',
            'price_lock1', 'price_lock2', 'price_lock3', 'price_lock5',
            'price_modbus',
            'updated_at',
        ]
        data = [{**item, 'updated_at': now} for item in items]
        self._upsert_selectric_table('selectric_acb_config', cols, data)
        logger.info("[SELECTRIC] upsert_acb: %d записей", len(items))
        return len(items)

    def _upsert_selectric_table(self, table: str, cols: list, data: list):
        col_list = ', '.join(cols)
        val_list = ', '.join(f":{c}" for c in cols)
        if not self.is_sqlite:
            non_pk = [c for c in cols if c != 'part_num']
            src_cols = ', '.join(f":{c} AS {c}" for c in cols)
            set_clause = ', '.join(f"target.{c} = source.{c}" for c in non_pk)
            ins_vals = ', '.join(f"source.{c}" for c in cols)
            with self.SessionLocal() as session:
                try:
                    for item in data:
                        session.execute(text(f"""
                            MERGE {table} AS target
                            USING (SELECT {src_cols}) AS source ON target.part_num = source.part_num
                            WHEN MATCHED THEN UPDATE SET {set_clause}
                            WHEN NOT MATCHED THEN INSERT ({col_list}) VALUES ({ins_vals});
                        """), item)
                    session.commit()
                except Exception as e:
                    logger.error("[SELECTRIC] upsert %s: %s", table, e, exc_info=True)
                    session.rollback()
                    raise
        else:
            with self.SessionLocal() as session:
                for item in data:
                    session.execute(text(
                        f"INSERT OR REPLACE INTO {table} ({col_list}) VALUES ({val_list})"
                    ), item)
                session.commit()

    def get_selectric_mccb_count(self) -> int:
        with self.SessionLocal() as session:
            row = session.execute(text("SELECT COUNT(*) FROM selectric_mccb_config")).fetchone()
            return row[0] if row else 0

    def get_selectric_acb_count(self) -> int:
        with self.SessionLocal() as session:
            row = session.execute(text("SELECT COUNT(*) FROM selectric_acb_config")).fetchone()
            return row[0] if row else 0

    # ========== discontinued ==========

    def mark_as_discontinued(self, vendor: str, article: str, replacement: str = None) -> bool:
        """Помечает позицию как снятую с производства. Возвращает True если запись найдена."""
        params = {
            'vendor': vendor,
            'article': article,
            'updated_at': datetime.now(),
        }
        if replacement:
            query = text("""
                UPDATE Total_Price
                SET Status = 'discontinued', Storage = :replacement,
                    Price = 0, PriceText = 'Снят с производства', updated_at = :updated_at
                WHERE Vendor = :vendor AND Part_Num = :article
            """)
            params['replacement'] = replacement
        else:
            query = text("""
                UPDATE Total_Price
                SET Status = 'discontinued', Price = 0, PriceText = 'Снят с производства',
                    updated_at = :updated_at
                WHERE Vendor = :vendor AND Part_Num = :article
            """)
        with self.SessionLocal() as session:
            result = session.execute(query, params)
            session.commit()
            ok = result.rowcount > 0
        logger.info("[DISCONTINUED] mark: vendor=%s article=%s replacement=%s ok=%s",
                    vendor, article, replacement, ok)
        return ok

    def unmark_discontinued(self, vendor: str, article: str) -> bool:
        """Снимает пометку discontinued. Возвращает True если запись найдена."""
        with self.SessionLocal() as session:
            result = session.execute(text("""
                UPDATE Total_Price
                SET Status = 'active', PriceText = '', updated_at = :updated_at
                WHERE Status = 'discontinued' AND Vendor = :vendor AND Part_Num = :article
            """), {'vendor': vendor, 'article': article, 'updated_at': datetime.now()})
            session.commit()
            ok = result.rowcount > 0
        logger.info("[DISCONTINUED] unmark: vendor=%s article=%s ok=%s", vendor, article, ok)
        return ok

    def get_discontinued_articles(self, vendor: str) -> Set[str]:
        """Возвращает множество артикулов со статусом discontinued для вендора."""
        with self.SessionLocal() as session:
            result = session.execute(text(f"""
                SELECT Part_Num FROM Total_Price {self._nolock}
                WHERE Status = 'discontinued' AND Vendor = :vendor
            """), {'vendor': vendor})
            articles = {row[0] for row in result}
        logger.debug("[DISCONTINUED] get_discontinued_articles: vendor=%s count=%d", vendor, len(articles))
        return articles

    def get_discontinued_items(self, vendor: str = None) -> List[dict]:
        """Возвращает список снятых с производства позиций."""
        params = {}
        vendor_clause = ""
        if vendor:
            vendor_clause = "AND Vendor = :vendor"
            params['vendor'] = vendor
        with self.SessionLocal() as session:
            result = session.execute(text(f"""
                SELECT Vendor, Part_Num, Descr, Storage, updated_at
                FROM Total_Price {self._nolock}
                WHERE Status = 'discontinued' {vendor_clause}
                ORDER BY Vendor, Part_Num
            """), params)
            items = [
                {'vendor': row[0], 'part_num': row[1], 'descr': row[2] or '',
                 'storage': row[3] or '', 'updated_at': row[4]}
                for row in result
            ]
        logger.info("[DISCONTINUED] get_discontinued_items: vendor=%s count=%d", vendor, len(items))
        return items

    def backfill_vendor_for_filter(self, synonyms_map: dict) -> int:
        """Заполнить VendorForFilter для записей где он NULL или пустой"""
        total_updated = 0
        with self.SessionLocal() as session:
            # Сначала применяем синонимы
            for vendor, vff in synonyms_map.items():
                result = session.execute(text("""
                    UPDATE Total_Price
                    SET VendorForFilter = :vff
                    WHERE Vendor = :vendor
                    AND (VendorForFilter IS NULL OR VendorForFilter = '')
                """), {'vff': vff, 'vendor': vendor})
                total_updated += result.rowcount

            # Затем для остальных: VendorForFilter = Vendor
            result = session.execute(text("""
                UPDATE Total_Price
                SET VendorForFilter = Vendor
                WHERE VendorForFilter IS NULL OR VendorForFilter = ''
            """))
            total_updated += result.rowcount
            session.commit()
        return total_updated