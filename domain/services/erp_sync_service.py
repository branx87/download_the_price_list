import logging
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import List

from adapters.erp.erp_client import ErpClient
from adapters.database.sql_repository import SqlRepository
from config.settings import settings
from domain.entities.erp_sync_result import ErpSyncResult
from domain.services.data_normalizer import DataNormalizer
from domain.services.erp_tombstone_store import load_marks, save_marks

logger = logging.getLogger(__name__)


def _norm_article(value: str) -> str:
    """Артикул в сравнимом виде: без пробелов и табуляций, верхний регистр.

    Тот же формат, что и в SQL (UPPER + REPLACE пробелов), — чтобы
    python-фильтр и удаление в базе считали одно и то же.
    """
    return re.sub(r'\s+', '', (value or '').strip().upper())


def _clean_marker(text: str) -> str:
    """Убирает маркеры «##» и «не использовать» из артикула/наименования 1С."""
    cleaned = (text or '').replace('##', ' ')
    cleaned = re.sub(r'(?i)не\s+использовать\w*', ' ', cleaned)
    return re.sub(r'\s+', ' ', cleaned).strip(' -;,.')


def _clean_char_values(values) -> List[str]:
    """Чистит список характеристик из 1С.

    В выгрузке встречается мусор: "." (пустое значение справочника),
    "## 5x0,8x13" (пометка «не использовать»). Такие значения выбрасываем,
    остальные обрезаем по краям, режем до длины колонки и убираем дубли
    без учёта регистра. Порядок 1С сохраняем (он же SortOrder в БД).
    """
    if not isinstance(values, (list, tuple)):
        return []
    out: List[str] = []
    seen = set()
    for raw in values:
        value = str(raw or '').replace('\xa0', ' ').strip()
        if not value:
            continue
        low = value.lower()
        if '##' in value or 'не использовать' in low or 'дубль' in low:
            continue
        # значение из одних пробелов/знаков препинания ('.', '-', '/') — мусор
        if not re.sub(r'[\s.,;:\-–—/_]+', '', value):
            continue
        value = value[:255]
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _norm_char_name(name: str) -> str:
    """Название вида номенклатуры: схлопнутые пробелы, нижний регистр."""
    return re.sub(r'\s+', ' ', name or '').strip().casefold()


def _match_type_guid(type_name: str, guid_by_name: dict, guid_by_norm: dict) -> str:
    """GUID набора общих характеристик по названию вида номенклатуры.

    Сопоставление строгое — только полное совпадение названия вида:
      1. точно (без учёта регистра);
      2. по нормализованному названию (схлопнутые пробелы).

    Подстрочное совпадение НЕ применяется: «Сырье и материалы (10.01)» и
    «Сырье и материалы (10.01) с ОБЩИМ хар» — разные виды номенклатуры,
    у второго есть общие характеристики, у первого нет.
    """
    if not type_name:
        return ''
    key = type_name.strip().casefold()
    if key in guid_by_name:
        return guid_by_name[key]
    norm = _norm_char_name(type_name)
    if norm in guid_by_norm:
        return guid_by_norm[norm]
    return ''


def _same_vendor(a: str, b: str, synonyms_map: dict = None) -> bool:
    """Один ли это вендор (с учётом синонимов ИЭК / IEK и т.п.).

    Вендор в строке Total_Price и вендор в индексе Qdrant могут быть
    записаны по-разному, поэтому сравниваем и напрямую, и через таблицу
    синонимов VendorSynonyms.
    """
    if not a or not b:
        return False
    synonyms_map = synonyms_map or {}
    na = DataNormalizer.normalize_vendor_name(a)
    nb = DataNormalizer.normalize_vendor_name(b)
    if na == nb:
        return True
    canon_a = {na, str(synonyms_map.get(na) or a).strip().upper()}
    canon_b = {nb, str(synonyms_map.get(nb) or b).strip().upper()}
    return bool(canon_a & canon_b)


def _date_key(value: str):
    """Сортируемый ключ даты 1С в формате 'dd.MM.yyyy HH:mm:ss'."""
    text = (value or '').strip()
    if not text:
        return (0, 0, 0, 0, 0, 0)
    for fmt in ('%d.%m.%Y %H:%M:%S', '%d.%m.%Y'):
        try:
            dt = datetime.strptime(text, fmt)
            return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
        except ValueError:
            continue
    return (0, 0, 0, 0, 0, 0)


class ErpSyncService:
    """Сервис синхронизации номенклатуры из 1C-ERP"""

    def __init__(self, erp_client: ErpClient, repository: SqlRepository, qdrant=None):
        self.erp_client = erp_client
        self.repository = repository
        #: Векторная БД (Qdrant) — источник запасных кодов 1С для позиций,
        #: у которых в базе остался код «мусорного» элемента. Может быть None —
        #: тогда отозванные позиции просто удаляются.
        self.qdrant = qdrant

    def sync_from_erp(self) -> ErpSyncResult:
        """
        Загрузка номенклатуры из 1C-ERP.

        Логика:
        1. Получаем все позиции из API
        2. Проверяем дубликаты по code (ArticlePC) — логируем, пропускаем
        3. Для каждой уникальной позиции:
           - Если ArticlePC уже есть в БД → пропускаем
           - Если найден по Vendor+Part_Num → проставляем ArticlePC
           - Иначе → INSERT новую запись
        """
        result = ErpSyncResult()

        try:
            # 1. Загружаем данные из 1C
            raw_items = self.erp_client.fetch_nomenclature()
            result.total_received = len(raw_items)
            logger.info(f"Получено {len(raw_items)} позиций из 1C-ERP")

            # 2. Фильтруем по типу номенклатуры
            #    ERP_ALLOWED_ITEM_TYPES (allow list) — приоритетнее
            #    ERP_SKIP_ITEM_TYPES (skip list) — используется если allow list не задан
            allowed_types = settings.ERP_ALLOWED_ITEM_TYPES
            skip_types = settings.ERP_SKIP_ITEM_TYPES
            if allowed_types:
                before = len(raw_items)
                kept = [i for i in raw_items if i.get('item_type', '') in allowed_types]
                skipped_items = [i for i in raw_items if i.get('item_type', '') not in allowed_types]
                raw_items = kept
                if skipped_items:
                    logger.info(f"[ERP] Пропущено по типу номенклатуры (allow list): {len(skipped_items)} из {before}")
                    skipped_types = {}
                    for item in skipped_items:
                        t = item.get('item_type', '(пусто)')
                        skipped_types[t] = skipped_types.get(t, 0) + 1
                    for t, cnt in sorted(skipped_types.items()):
                        logger.info(f"[ERP]   - {t}: {cnt} шт")
            elif skip_types:
                before = len(raw_items)
                kept = [i for i in raw_items if i.get('item_type', '') not in skip_types]
                skipped_items = [i for i in raw_items if i.get('item_type', '') in skip_types]
                raw_items = kept
                if skipped_items:
                    logger.info(f"[ERP] Пропущено по типу номенклатуры (skip list): {len(skipped_items)} из {before}")
                    skipped_types = {}
                    for item in skipped_items:
                        t = item.get('item_type', '(пусто)')
                        skipped_types[t] = skipped_types.get(t, 0) + 1
                    for t, cnt in sorted(skipped_types.items()):
                        logger.info(f"[ERP]   - {t}: {cnt} шт")

            # 3. Фильтруем по производителю (ERP_SKIP_MANUFACTURERS)
            skip_manufacturers = settings.ERP_SKIP_MANUFACTURERS
            if skip_manufacturers:
                before = len(raw_items)
                kept = [
                    i for i in raw_items
                    if (i.get('manufacturer') or '').strip().lower() not in skip_manufacturers
                ]
                skipped_items = [
                    i for i in raw_items
                    if (i.get('manufacturer') or '').strip().lower() in skip_manufacturers
                ]
                raw_items = kept
                if skipped_items:
                    logger.info(f"[ERP] Пропущено по производителю: {len(skipped_items)} из {before}")
                    skipped_mfrs = {}
                    for item in skipped_items:
                        m = item.get('manufacturer', '(пусто)')
                        skipped_mfrs[m] = skipped_mfrs.get(m, 0) + 1
                    for m, cnt in sorted(skipped_mfrs.items()):
                        logger.info(f"[ERP]   - {m}: {cnt} шт")

            # 4. Фильтруем по проверке (checked = true)
            before = len(raw_items)
            raw_items = [i for i in raw_items if i.get('checked') is True]
            skipped = before - len(raw_items)
            if skipped:
                logger.info(f"[ERP] Пропущено непроверенных (checked=false): {skipped} из {before}")

            # 5. Проверяем дубликаты по code
            unique_items, duplicate_codes = self._check_duplicates(raw_items)
            result.duplicate_codes = duplicate_codes
            result.skipped_duplicates = len(raw_items) - len(unique_items)

            if duplicate_codes:
                logger.warning(f"Обнаружено {len(duplicate_codes)} дублирующихся кодов ArticlePC")
                for code in duplicate_codes[:10]:
                    logger.warning(f"  Дубликат: {code}")
                if len(duplicate_codes) > 10:
                    logger.warning(f"  ... и ещё {len(duplicate_codes) - 10}")

            # 6. Загружаем маппинг синонимов для VendorForFilter
            # Ключи нормализуем в uppercase — иначе vendor_norm (всегда upper) не найдёт
            # синоним с raw-ключом типа 'Овен' или 'КМ-профиль'
            synonyms_map = {}
            raw_synonyms = {}
            if hasattr(self.repository, 'get_synonyms_cached'):
                raw_synonyms = self.repository.get_synonyms_cached()
                synonyms_map = {
                    DataNormalizer.normalize_vendor_name(k): v
                    for k, v in raw_synonyms.items()
                }
                logger.debug(f"[FIX] synonyms_map загружен: {len(synonyms_map)} записей (ключи нормализованы)")

            # 7. Загружаем существующие данные из БД для быстрого поиска
            logger.debug("Загрузка существующих ArticlePC из БД...")
            existing_article_pcs = self.repository.get_all_article_pcs()
            logger.debug(f"В БД найдено {len(existing_article_pcs)} ArticlePC")

            logger.debug("Загрузка существующих пар Vendor+Part_Num из БД...")
            existing_pairs = self.repository.get_all_vendor_part_num_pairs()
            logger.debug(f"В БД найдено {len(existing_pairs)} пар Vendor+Part_Num")

            # Строим lookup с учётом синонимов:
            # ключ   = (norm_vendor, norm_part_num) — для поиска по нормализованным данным из 1C
            # значение = set[(orig_vendor, orig_part_num, article_pc_upper)] — оригиналы из БД для UPDATE
            #
            # Важно: Part_Num хранится в БД как есть (с пробелами, напр. 'ШМТ осн 80х8').
            # Нормализация используется ТОЛЬКО для сравнения/поиска, но не меняет значения в БД.
            # pair_to_db_vendors: ключ = (norm_vendor, norm_part_num)
            # значение = set[(orig_vendor, orig_part_num, article_pc_upper)]
            # article_pc_upper — уже привязанный ArticlePC (или '' если не привязан)
            pair_to_db_vendors: dict = {}
            synonyms_resolved = 0
            for vendor_raw, part_num_raw, article_pc_upper, _apc_raw in existing_pairs:
                vendor_norm = DataNormalizer.normalize_vendor_name(vendor_raw)
                part_num_norm = DataNormalizer.normalize_article(part_num_raw)
                # Прямой ключ
                key = (vendor_norm, part_num_norm)
                if key not in pair_to_db_vendors:
                    pair_to_db_vendors[key] = set()
                pair_to_db_vendors[key].add((vendor_raw, part_num_raw, article_pc_upper))
                # Ключ по canonical имени синонима (нормализованный)
                # Нужен для случаев когда ERP шлёт vendor под именем VendorForFilter,
                # а в БД хранится под другим именем (напр. 'IKEM' в БД, 'IEK' в 1C)
                if vendor_norm in synonyms_map:
                    canonical_raw = synonyms_map[vendor_norm]
                    canonical_norm = DataNormalizer.normalize_vendor_name(canonical_raw)
                    if canonical_norm != vendor_norm:  # Добавляем только если canonical реально отличается
                        canon_key = (canonical_norm, part_num_norm)
                        if canon_key not in pair_to_db_vendors:
                            pair_to_db_vendors[canon_key] = set()
                            synonyms_resolved += 1
                        pair_to_db_vendors[canon_key].add((vendor_raw, part_num_raw, article_pc_upper))
            if synonyms_resolved:
                logger.info(
                    f"[ERP] Lookup с синонимами: {len(pair_to_db_vendors)} ключей "
                    f"(+{synonyms_resolved} через синонимы из {len(existing_pairs)} пар в БД)"
                )

            # Lookup article_pc_upper → (vendor_raw, part_num_raw, article_pc_raw)
            # article_pc_raw — реально хранимое значение в БД (WHERE ключ для UPDATE)
            article_pc_to_db_row = {
                apc_upper: (v, p, apc_raw)
                for v, p, apc_upper, apc_raw in existing_pairs
                if apc_upper
            }

            # 8. Классифицируем позиции
            to_insert = []
            to_update_article_pc = []
            to_update_raw_values = []
            total_items = len(unique_items)

            for idx, item in enumerate(unique_items):
                try:
                    code_raw = (item.get('code') or '').strip()
                    code_upper = code_raw.upper()  # Только для сравнения/поиска — не для хранения
                    manufacturer_raw = (item.get('manufacturer') or '').strip()
                    manufacturer = DataNormalizer.normalize_vendor_name(manufacturer_raw)
                    article_raw = (item.get('article') or '').strip()
                    article = DataNormalizer.normalize_article(article_raw)

                    # Разрешаем производителя через таблицу синонимов (напр.: КЭАЗ → KEAZ).
                    # synonyms_map содержит нормализованные ключи, поэтому ищем по manufacturer.
                    # ВАЖНО: manufacturer_raw (имя из 1С) НЕ заменяем на canonical —
                    # Vendor в БД должен остаться «как у нас» (Металлург), а не уехать
                    # в имя VendorForFilter. Canonical нужен только для ПОИСКА.
                    canonical_raw = synonyms_map.get(manufacturer)
                    if canonical_raw:
                        canonical_norm = DataNormalizer.normalize_vendor_name(canonical_raw)
                        logger.debug(
                            f"[ERP] Синоним производителя: '{manufacturer_raw}' -> '{canonical_raw}'"
                        )
                        manufacturer = canonical_norm
                    # Имя вендора как в БД (через синонимы): НПЦ МЕТАЛЛУРГ ООО -> Металлург
                    db_vendor_name = (
                        self.repository.resolve_db_vendor_name(manufacturer_raw, raw_synonyms)
                        if hasattr(self.repository, 'resolve_db_vendor_name')
                        else manufacturer_raw
                    )
                    vendor_for_filter = (
                        self.repository.resolve_vendor_for_filter(
                            db_vendor_name, raw_synonyms, default='1C-ERP'
                        )
                        if hasattr(self.repository, 'resolve_vendor_for_filter')
                        else (canonical_raw or manufacturer_raw)
                    )
                    name = (item.get('name') or '').strip()
                    unit = (item.get('unit') or 'шт').strip()

                    if manufacturer_raw != manufacturer:
                        logger.debug(f"[ERP] Нормализация производителя: '{manufacturer_raw}' -> '{manufacturer}'")
                    if article_raw != article:
                        logger.debug(f"[ERP] Нормализация артикула: '{article_raw}' -> '{article}'")
                    if code_raw != code_upper:
                        logger.debug(f"[ERP] Нормализация кода (только для поиска): '{code_raw}' -> '{code_upper}'")

                    if not code_raw or not manufacturer or not article:
                        logger.debug(f"Пропуск позиции без обязательных полей: code={code_raw}, "
                                    f"manufacturer={manufacturer}, article={article}")
                        result.errors += 1
                        result.error_details.append(
                            f"Пустые обязательные поля: code={code_raw}, manufacturer={manufacturer}, article={article}"
                        )
                        continue

                    # Шаг 1: ArticlePC уже есть в БД → пропускаем, но обновляем raw значения
                    if code_upper in existing_article_pcs:
                        db_row = article_pc_to_db_row.get(code_upper)
                        if db_row:
                            db_vendor, db_part_num, stored_article_pc = db_row
                            # Вендор-синоним — не повод перезаписывать Vendor в БД:
                            # 'Металлург' и 'НПЦ МЕТАЛЛУРГ ООО' для нас один вендор.
                            # Имя меняем только если 1С прислала реально другого.
                            same_vendor = _same_vendor(db_vendor, manufacturer_raw, synonyms_map)
                            needs_vendor_update = (not same_vendor) or db_part_num != article_raw
                            needs_case_fix = stored_article_pc != code_raw
                            if needs_vendor_update or needs_case_fix:
                                update_item = {
                                    'vendor': db_vendor if same_vendor else manufacturer_raw,
                                    'part_num': article_raw,
                                    'article_pc': stored_article_pc,  # WHERE ключ = реально хранимое
                                    'descr': name,
                                }
                                if needs_case_fix:
                                    update_item['new_article_pc'] = code_raw
                                    logger.debug(
                                        f"[FIX] Исправление регистра ArticlePC: "
                                        f"'{stored_article_pc}' -> '{code_raw}'"
                                    )
                                to_update_raw_values.append(update_item)
                        # Дополнительная проверка: есть ли строки с тем же нормализованным
                        # vendor+Part_Num, но без ArticlePC (дубль с другим регистром вендора)?
                        # Например: 'Овен/107381/УП-00515903' уже в БД,
                        # но 'ОВЕН/107381/' (прайс-файл) остался незалинкованным.
                        norm_key = (manufacturer, article)
                        if norm_key in pair_to_db_vendors:
                            for dup_vendor, dup_part_num, dup_apc in pair_to_db_vendors[norm_key]:
                                if not dup_apc:  # Строка без ArticlePC — нужно привязать
                                    to_update_article_pc.append({
                                        'vendor': dup_vendor,
                                        'part_num': dup_part_num,
                                        'article_pc': code_raw,
                                    })
                                    logger.info(
                                        f"[FIX] Привязка дубля к прайс-файловой строке: "
                                        f"vendor={dup_vendor!r} part_num={dup_part_num!r} "
                                        f"article_pc={code_raw!r}"
                                    )
                        result.skipped_existing += 1
                        continue

                    # Шаг 2: Найден по Vendor+Part_Num (с учётом синонимов) → привязываем ArticlePC
                    # Обновляем ВСЕ вендора с таким артикулом (SE + 1SE + A-SE)
                    if (manufacturer, article) in pair_to_db_vendors:
                        db_pairs = pair_to_db_vendors[(manufacturer, article)]
                        # db_pairs — set[(orig_vendor, orig_part_num, article_pc_upper)] из БД
                        db_vendor_names = {v for v, _, _ in db_pairs}

                        # Если у найденных DB-пар уже есть ArticlePC (любой) → не перезаписываем.
                        # Это предотвращает пинг-понг когда одна позиция имеет 2 кода в 1C:
                        # оба кода поочерёдно перезаписывали бы друг друга.
                        existing_apcs = {apc for _, _, apc in db_pairs if apc}
                        if existing_apcs:
                            # Строки уже привязаны. Добавляем ВСЕ коды (и текущий, и старые)
                            # в existing_article_pcs чтобы оба считались "обработанными"
                            existing_article_pcs.add(code_upper)
                            existing_article_pcs.update(existing_apcs)
                            result.skipped_existing += 1
                            if code_upper not in existing_apcs:
                                logger.debug(
                                    f"[ERP] Пропуск {code_raw!r}: пара уже имеет ArticlePC={sorted(existing_apcs)}"
                                )
                            continue

                        synonym_vendors = db_vendor_names - {manufacturer}
                        if synonym_vendors:
                            logger.debug(
                                f"[ERP] Найдено через синонимы: '{manufacturer}' -> {sorted(synonym_vendors)} | {article}"
                            )
                        for orig_vendor, orig_part_num, orig_apc in db_pairs:
                            # Используем оригинальный Part_Num из БД, чтобы JOIN в bulk_set_article_pc
                            # нашёл запись — даже если Part_Num содержит внутренние пробелы ('ШМТ осн 80х8')
                            logger.debug(
                                f"[ERP] to_update: vendor={orig_vendor!r} part_num={orig_part_num!r} "
                                f"article_pc={code_raw!r}"
                            )
                            to_update_article_pc.append({
                                'vendor': orig_vendor,
                                'part_num': orig_part_num,
                                'article_pc': code_raw
                            })
                        existing_article_pcs.add(code_upper)
                        result.updated += 1
                        result.linked_details.append({
                            'vendor': sorted(db_vendor_names)[0],
                            'part_num': article_raw,
                            'article_pc': code_raw,
                            'name': name
                        })
                        logger.debug(f"[ERP] Привязка ArticlePC: {sorted(db_vendor_names)} | {article} -> код {code_raw!r}")
                        continue

                    # Шаг 3: Нигде не найден → INSERT
                    # Сохраняем ОРИГИНАЛЬНЫЕ значения как есть (нормализация только для поиска).
                    # Vendor пишем тем именем, как вендор живёт в БД (через синонимы),
                    # чтобы не плодить «НПЦ МЕТАЛЛУРГ ООО» рядом с «Металлург».
                    logger.debug(
                        f"[FIX] INSERT: vendor={db_vendor_name!r} part_num={article_raw!r} "
                        f"(norm: vendor={manufacturer!r} article={article!r}) article_pc={code_raw!r}"
                    )
                    to_insert.append({
                        'vendor': db_vendor_name,
                        'part_num': article_raw,
                        'descr': name,
                        'units': unit,
                        'article_pc': code_raw,
                        'vendor_for_filter': vendor_for_filter
                    })
                    existing_article_pcs.add(code_upper)
                    pair_to_db_vendors[(manufacturer, article)] = {(db_vendor_name, article_raw, code_upper)}  # предотвращаем дубли в батче
                    result.added += 1
                    result.added_details.append({
                        'vendor': db_vendor_name,
                        'part_num': article_raw,
                        'article_pc': code_raw,
                        'name': name
                    })
                    logger.debug(f"[ERP] Новая позиция: {manufacturer} | {article} | {name} | код {code_raw!r}")

                except Exception as e:
                    result.errors += 1
                    result.error_details.append(f"Ошибка обработки позиции {item.get('code', '?')}: {e}")
                    logger.error(f"Ошибка обработки позиции: {e}", exc_info=True)

                # Прогресс каждые 5000 позиций
                if (idx + 1) % 5000 == 0:
                    logger.info(
                        f"[ERP] Классификация: {idx + 1}/{total_items} — "
                        f"новых: {result.added}, привязок: {result.updated}, пропущено: {result.skipped_existing}"
                    )

            # 9. Применяем изменения в БД
            if to_update_article_pc:
                logger.info(f"Обновление ArticlePC для {len(to_update_article_pc)} позиций...")
                self.repository.bulk_set_article_pc(to_update_article_pc)

            if to_insert:
                logger.info(f"Добавление {len(to_insert)} новых позиций из 1C-ERP...")
                self.repository.add_erp_items(to_insert)

            if to_update_raw_values:
                logger.info(f"Обновление vendor/part_num до raw значений для {len(to_update_raw_values)} позиций...")
                self.repository.bulk_update_raw_values(to_update_raw_values)

            # 9b. Характеристики номенклатуры: общие наборы + индивидуальные
            self._sync_characteristics(result, unique_items)

            # 10. Лента отзывов: позиции, которые 1С больше не отдаёт
            self._apply_erp_tombstones(result, unique_items, synonyms_map)

            logger.info(
                f"Синхронизация 1C-ERP завершена: "
                f"получено={result.total_received}, "
                f"добавлено={result.added}, "
                f"обновлено_ArticlePC={result.updated}, "
                f"пропущено_существующих={result.skipped_existing}, "
                f"дубликатов={result.skipped_duplicates}, "
                f"удалено_мусора={result.deleted_from_pricelist}, "
                f"ошибок={result.errors}"
            )

        except Exception as e:
            logger.error(f"Критическая ошибка синхронизации 1C-ERP: {e}", exc_info=True)
            result.errors += 1
            result.error_details.append(f"Критическая ошибка: {e}")

        return result

    def _check_duplicates(self, items: List[dict]) -> tuple:
        """
        Проверяет дубликаты по полю code.

        Returns:
            (unique_items, duplicate_codes)
        """
        code_counts = Counter(item.get('code', '') for item in items)
        duplicate_codes = [code for code, count in code_counts.items() if count > 1 and code]

        duplicate_set = set(duplicate_codes)
        seen_codes = set()
        unique_items = []

        for item in items:
            code = item.get('code', '')
            if code in duplicate_set:
                # Для дубликатов берём только первое вхождение
                if code not in seen_codes:
                    unique_items.append(item)
                    seen_codes.add(code)
            else:
                unique_items.append(item)
                seen_codes.add(code)

        return unique_items, duplicate_codes

    # ── Характеристики номенклатуры ─────────────────────────────────────────

    def _sync_characteristics(self, result: ErpSyncResult, items: List[dict]) -> None:
        """Синхронизирует характеристики номенклатуры и их актуальность.

        Два вида характеристик в 1С:
          * общие — отдельный эндпоинт отдаёт словарь
            { "<GUID вида номенклатуры>": {"name": "...", "characteristics": [...]} };
            позиция ссылается на набор через Total_Price.CharSetId (GUID);
          * индивидуальные — в самой позиции:
            characteristics_mode = "individual", characteristics = ["...", ...]
            (храним строками по ArticlePC = code).

        Актуальность: каждая синхронизация сверяет полный список —
        новые значения добавляются, пропавшие скрываются (IsActive=0).
        Если эндпоинт общих характеристик недоступен (None) — общие строки
        и ссылки CharSetId не трогаем, чтобы не скрыть всё из-за сбоя.
        """
        try:
            general_raw = None
            try:
                general_raw = self.erp_client.fetch_general_characteristics()
            except Exception as e:
                logger.error(f"[ERP] Не удалось получить общие характеристики: {e}", exc_info=True)
                result.errors += 1
                result.error_details.append(f"Ошибка эндпоинта общих характеристик: {e}")

            general_sets = None
            guid_by_name = {}
            guid_by_norm = {}
            set_names = {}
            if general_raw is not None:
                general_sets = {}
                for guid, entry in general_raw.items():
                    if not isinstance(entry, dict):
                        continue
                    set_id = str(guid).strip()
                    if not set_id:
                        continue
                    names = _clean_char_values(entry.get('characteristics'))
                    general_sets[set_id] = names
                    set_name = (entry.get('name') or '').strip()
                    if not set_name:
                        continue
                    set_names[set_id] = set_name
                    key = _norm_char_name(set_name)
                    if key in guid_by_norm and guid_by_norm[key] != set_id:
                        logger.warning(
                            "[ERP] Вид номенклатуры '%s' указан в двух наборах общих "
                            "характеристик (%s и %s) — берём первый",
                            set_name, guid_by_norm[key], set_id,
                        )
                        continue
                    guid_by_name[set_name.casefold()] = set_id
                    guid_by_norm[key] = set_id

                # Справочник «вид номенклатуры → GUID набора»: по нему прайс-импорт
                # проставляет CharSetId позициям, которых нет в выгрузке 1С.
                try:
                    self.repository.upsert_characteristic_sets(set_names)
                except Exception as e:
                    logger.error(
                        "[ERP] Не удалось обновить справочник наборов общих "
                        "характеристик: %s", e,
                    )

            individual = {}
            charset_assign = {}
            processed_codes = set()
            unmatched = {}
            linked = 0
            vector_index = None

            def vector_type_name(code: str) -> str:
                """Название вида номенклатуры из индекса векторной БД.

                Индекс тянем один раз и только если название вида в выгрузке
                1С не подошло — иначе лишний обход всей коллекции.
                """
                nonlocal vector_index
                if vector_index is None:
                    vector_index = {}
                    if self.qdrant is not None:
                        try:
                            vector_index = self.qdrant.fetch_item_type_index()
                        except Exception as e:
                            logger.warning(
                                "[ERP] Индекс видов номенклатуры (Qdrant) недоступен: %s", e
                            )
                return (vector_index.get(code) or {}).get('item_type', '')

            for item in items:
                code = (item.get('code') or '').strip()
                if not code:
                    continue
                processed_codes.add(code)
                mode = (item.get('characteristics_mode') or '').strip().lower()
                raw_chars = item.get('characteristics')
                chars = _clean_char_values(raw_chars) if isinstance(raw_chars, list) else []
                if mode == 'individual' or (mode != 'general' and chars):
                    individual[code] = chars
                    charset_assign[code] = None
                elif general_sets is not None:
                    # общие: GUID набора ищем по названию вида номенклатуры
                    type_name = (item.get('item_type') or '').strip()
                    guid = _match_type_guid(type_name, guid_by_name, guid_by_norm)
                    if not guid:
                        # вид в выгрузке 1С не указан или назван иначе —
                        # берём название из индекса векторной БД
                        type_name = vector_type_name(code) or type_name
                        guid = _match_type_guid(type_name, guid_by_name, guid_by_norm)
                    if guid:
                        charset_assign[code] = guid
                        linked += 1
                    else:
                        # неизвестный вид — старую ссылку не трогаем
                        unmatched[type_name or '(пусто)'] = unmatched.get(type_name or '(пусто)', 0) + 1

            counts = self.repository.sync_erp_characteristics(
                general_sets=general_sets,
                individual=individual,
                processed_codes=processed_codes,
                charset_assign=charset_assign,
            )
            result.char_general_sets = counts.get('sets', 0)
            result.char_individual_items = counts.get('individual_items', 0)
            result.char_added += counts.get('added', 0)
            result.char_reactivated += counts.get('reactivated', 0)
            result.char_deactivated += counts.get('deactivated', 0)
            result.char_renamed += counts.get('renamed', 0)
            result.char_deleted += counts.get('deleted', 0)
            result.char_types_linked = linked
            result.char_types_unmatched = sum(unmatched.values())

            if unmatched:
                top = sorted(unmatched.items(), key=lambda x: -x[1])[:10]
                logger.warning(
                    "[ERP] GUID набора общих характеристик не найден для %d позиций. "
                    "Виды номенклатуры: %s",
                    sum(unmatched.values()),
                    '; '.join(f'{name!r} — {cnt}' for name, cnt in top),
                )

            if (result.char_added or result.char_reactivated or result.char_deactivated
                    or result.char_renamed or result.char_deleted):
                logger.info(
                    "[ERP] Характеристики изменились: добавлено=%d, заменено=%d, "
                    "возвращено=%d, скрыто=%d, удалено=%d (наборов=%d, индивид.позиций=%d)",
                    result.char_added, result.char_renamed, result.char_reactivated,
                    result.char_deactivated, result.char_deleted,
                    result.char_general_sets, result.char_individual_items,
                )
        except Exception as e:
            logger.error(f"[ERP] Ошибка синхронизации характеристик: {e}", exc_info=True)
            result.errors += 1
            result.error_details.append(f"Ошибка синхронизации характеристик: {e}")

    # ── Лента отзывов (позиции, которые 1С перестал отдавать) ──────────────

    def _apply_erp_tombstones(self, result: ErpSyncResult, live_items: List[dict],
                               synonyms_map: dict = None) -> None:
        """Перепривязывает или удаляет позиции, которые 1С перестал отдавать.

        В 1С бывает два элемента с ОДНИМ артикулом: рабочий и помеченный
        (## не использовать, ДУБЛЬ, ПометкаУдаления). Рабочий элемент может
        не попасть в выгрузку (окно 7 дней по версиям + остатки), и тогда
        строка прайса остаётся с кодом «мусорного» элемента. Удалять её нельзя:
        позиция живая, устарел только код.

        Поэтому сначала ищем другой код той же позиции:
          1. в живой выгрузке 1С — самый свежий источник;
          2. в векторной БД (Qdrant) — там помнятся оба элемента, даже если
             рабочий давно не редактировался.
        Код найден — просто меняем ArticlePC, позиция остаётся в прайсе.
        Другого кода нет — позиция действительно мусор, удаляем строку.
        """
        try:
            deleted = self.erp_client.fetch_deleted_nomenclature()
        except Exception as e:
            logger.error(f"[ERP] Не удалось получить ленту отзывов: {e}", exc_info=True)
            result.errors += 1
            result.error_details.append(f"Ошибка ленты отзывов: {e}")
            return

        if deleted is None:
            # Ленты на стороне 1С ещё нет — мусор из прайса не убираем
            logger.warning("[ERP] Лента отзывов недоступна — мусор из прайса не убираем")
            return

        now_marks = {}
        for item in deleted:
            code = (item.get('code') or '').strip()
            if not code:
                continue
            now_marks[code] = {
                'reason': item.get('reason', ''),
                'date_modified': item.get('date_modified', ''),
                'manufacturer': (item.get('manufacturer') or '').strip(),
                'article': (item.get('article') or '').strip(),
                'marked_at': datetime.now().isoformat(timespec='seconds'),
            }

        # Живая выгрузка: артикул -> код. Если позиция в этом цикле пришла,
        # её код актуальный — перепривязываем на него.
        live_by_article = {}
        for item in live_items:
            code = (item.get('code') or '').strip()
            article = _norm_article(item.get('article') or '')
            if code and article:
                live_by_article.setdefault(article, code)

        synonyms_map = synonyms_map or {}
        garbage_codes = set(now_marks)
        to_delete = []
        rebound = 0

        # Строки прайса по отозванным кодам — одним запросом пачками.
        rows_by_code = {}
        for article_pc, vendor, part_num, status in self.repository.find_rows_by_article_pcs(
                list(garbage_codes)):
            rows_by_code.setdefault(article_pc, []).append((vendor, part_num, status))

        for code, meta in now_marks.items():
            rows = rows_by_code.get(code, [])
            if not rows:
                continue

            article = meta.get('article', '')

            for vendor, part_num, status in rows:
                # Ключ поиска берём из строки Total_Price (артикул + вендор):
                # в 1С маркер «## не использовать» может попасть в поле артикула,
                # и по такому артикулу в индексе ничего не найдётся.
                new_code = live_by_article.get(_norm_article(part_num or ''))

                if not new_code and self.qdrant is not None:
                    try:
                        new_code = self._find_alternative_code(
                            vendor, part_num, meta, garbage_codes, synonyms_map
                        )
                    except Exception as e:
                        # Qdrant недоступен — не удаляем: нечем проверить,
                        # есть ли у позиции другой живой код.
                        logger.error(
                            "[ERP] Qdrant недоступен (%s) — код %s не трогаем", e, code
                        )
                        result.errors += 1
                        continue

                if new_code and new_code != code:
                    changed = self.repository.rebind_article_pc(
                        code, new_code, vendor=vendor, part_num=part_num
                    )
                    rebound += changed
                    if changed:
                        logger.info(
                            "[ERP] Код устарел, перепривязано: %s -> %s | %s | %s | был %s",
                            code, new_code, vendor, part_num, status,
                        )
                        meta['rebind_to'] = new_code
                        meta['vendor'] = vendor
                        meta['part_num'] = part_num
                        try:
                            self.repository.rebind_characteristics(code, new_code)
                        except Exception as e:
                            logger.error(
                                "[ERP] Не удалось перенести характеристики %s -> %s: %s",
                                code, new_code, e,
                            )
                            result.errors += 1
                    continue

                # Другого кода нет — позиция действительно мусор.
                to_delete.append((code, part_num or article))
                meta['vendor'] = vendor
                meta['part_num'] = part_num or article

        result.rebound = rebound
        if to_delete:
            result.deleted_from_pricelist = self.repository.delete_erp_positions(to_delete)
            logger.info(
                "[ERP] Мусор из 1С: удалено из прайса: %d", result.deleted_from_pricelist
            )
            try:
                purged = self.repository.purge_orphan_characteristics()
                if purged:
                    logger.info("[ERP] Удалены сиротские характеристики: %d", purged)
            except Exception as e:
                logger.error("[ERP] Ошибка очистки сиротских характеристик: %s", e)
        if rebound:
            logger.info("[ERP] Перепривязано на живой код 1С: %d", rebound)

        # Список своих меток: по нему вендорский импорт не вернёт удалённые
        # позиции обратно в прайс и не потеряет привязку к живому коду.
        self._save_marks(now_marks)

    def _find_alternative_code(self, vendor: str, part_num: str, meta: dict,
                               garbage_codes: set, synonyms_map: dict) -> str:
        """Ищет другой код 1С для той же позиции (в векторной БД Qdrant).

        Ключи поиска — по очереди:
          1. артикул строки прайса (+ вендор строки) — он чистый, без маркеров;
          2. артикул 1С без маркера «## не использовать»;
          3. артикул 1С как есть.

        Если по артикулу нашлось несколько позиций, «правильную» выбирает
        _pick_best: по вендору, затем по наличию мусорных маркеров в
        наименовании и артикуле, затем по признаку «Проверен» и по дате изменения.
        """
        if self.qdrant is None:
            return ''

        row_article = (part_num or '').strip()
        mfr_1c = (meta.get('manufacturer') or '').strip()
        raw_article = (meta.get('article') or '').strip()

        keys = []
        if row_article:
            keys.append((row_article, (vendor or '').strip()))
        clean_article = _clean_marker(raw_article)
        if clean_article and (clean_article, mfr_1c) not in keys:
            keys.append((clean_article, mfr_1c))
        if raw_article and (raw_article, mfr_1c) not in keys:
            keys.append((raw_article, mfr_1c))

        for article, manufacturer in keys:
            entries = self.qdrant.find_entries(article, manufacturer)
            candidates = [e for e in entries if e['code'] not in garbage_codes]
            if not candidates:
                continue
            best = self._pick_best(candidates, vendor, synonyms_map, mfr_1c)
            if best:
                return best['code']

        return ''

    @staticmethod
    def _pick_best(entries: list, vendor: str, synonyms_map: dict, manufacturer_1c: str):
        """Выбирает «правильную» позицию из найденных по артикулу.

        Приоритеты:
          1. вендор позиции совпадает с вендором строки прайса (или с вендором
             из 1С) — с учётом синонимов ИЭК/IEK;
          2. в наименовании и артикуле нет мусорных маркеров (##, ДУБЛЬ,
             не использовать);
          3. позиция проверена в 1С («Проверен» = Да) — рабочие элементы обычно
             проверены, помеченные — нет;
          4. более свежая дата изменения.
        """
        pool = []
        for entry in entries:
            same_vendor = _same_vendor(entry.get('manufacturer', ''), vendor, synonyms_map)
            same_vendor_1c = (
                manufacturer_1c
                and _same_vendor(entry.get('manufacturer', ''), manufacturer_1c, synonyms_map)
            )
            if not (same_vendor or same_vendor_1c):
                continue
            name = (entry.get('name') or '').lower()
            article = (entry.get('article') or '').lower()
            is_junk = (
                '##' in name or 'дубль' in name or 'не использовать' in name
                or '##' in article or 'дубль' in article
                or 'не использовать' in article
            )
            checked = 1 if entry.get('checked') else 0
            pool.append((is_junk, -checked, _date_key(entry.get('date_modified', '')), entry))

        if not pool:
            return None
        # Сначала по дате (новые сверху), потом по приоритетам — сортировка
        # стабильная, поэтому итоговый порядок учитывает оба критерия.
        pool.sort(key=lambda x: x[2], reverse=True)
        pool.sort(key=lambda x: (x[0], x[1]))
        if pool[0][0]:
            # Все найденные позиции помечены как мусор (## / ДУБЛЬ / не
            # использовать) — живого элемента нет, перепривязывать не на что.
            return None
        return pool[0][3]

    def _marks_file(self) -> Path:
        return Path(settings.ERP_TOMBSTONE_FILE)

    def _load_marks(self) -> dict:
        """Коды позиций, которые мы удалили из прайса по данным 1С."""
        return load_marks(self._marks_file())

    def _save_marks(self, marks: dict) -> None:
        save_marks(self._marks_file(), marks)

