"""Поиск кодов 1С по артикулу в векторной БД (Qdrant).

Зачем: в 1С бывает два элемента с ОДНИМ артикулом — рабочий и помеченный
(## не использовать, ДУБЛЬ, ПометкаУдаления). Рабочий элемент может не
попасть в выгрузку Nomenklatura (окно 7 дней по версиям + остатки), и тогда
строка прайса остаётся с кодом «мусорного» элемента. Удалять её нельзя —
позиция живая, просто код в базе устарел.

Векторный индекс (Qdrant, коллекция nomenklatura) помнит оба элемента:
по нему находим второй код той же позиции и перепривязываем ArticlePC.

Ключ поиска берём из строки Total_Price (артикул + вендор), а не из ленты
отзывов: в 1С маркер «## не использовать» может попасть в поле артикула,
и такой артикул в индексе не найдёт.

Обращаемся по REST (без qdrant-client — в проекте его нет, нужен один POST
/points/scroll по фильтру article).
"""
import logging

import requests

logger = logging.getLogger(__name__)

#: Основной адрес и запасной (если Qdrant живёт на хосте Docker).
DEFAULT_URL = 'http://192.168.10.19:6333'
FALLBACK_URL = 'http://host.docker.internal:6333'


def _first_str(payload: dict, keys) -> str:
    """Первое непустое значение из payload по списку ключей."""
    for key in keys:
        value = (payload.get(key) or '').strip()
        if value:
            return value
    return ''


def _as_bool(value) -> bool:
    """Признак «Проверен» из payload: 1С кладёт bool, но в индексе могут
    остаться и строки («Да»/«Нет») — приводим к одному виду, иначе
    bool('Нет') даст True и приоритет «проверен» сработает неверно.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value or '').strip().lower()
    if not text:
        return False
    return text in ('да', 'true', '1', 'y', 'yes', 'истина')


class QdrantNomenclature:
    """Доступ к коллекции номенклатуры в Qdrant по REST."""

    def __init__(self, url: str = '', collection: str = 'nomenklatura', timeout: int = 10):
        self.collection = collection
        self.timeout = timeout
        self._urls = list(dict.fromkeys([u for u in (url, DEFAULT_URL, FALLBACK_URL) if u]))
        self._session = requests.Session()
        self._working_url = None
        self._cache = {}

    def _base_url(self) -> str:
        """Рабочий адрес: пробуем по очереди, первый доступный запоминаем."""
        if self._working_url:
            return self._working_url
        for base in self._urls:
            try:
                resp = self._session.get(f'{base}/collections', timeout=self.timeout)
                if resp.status_code == 200:
                    self._working_url = base
                    return base
            except Exception as e:
                logger.debug("[QDRANT] %s недоступен: %s", base, e)
        raise RuntimeError('Qdrant недоступен: ' + ', '.join(self._urls))

    def _scroll_by_article(self, article: str, manufacturer: str) -> list:
        """Точки коллекции по точному артикулу (и производителю, если задан)."""
        base = self._base_url()
        must = [{'key': 'article', 'match': {'value': article}}]
        if manufacturer:
            must.append({'key': 'manufacturer', 'match': {'value': manufacturer}})

        body = {
            'limit': 50,
            'with_payload': True,
            'with_vector': False,
            'filter': {'must': must},
        }
        resp = self._session.post(
            f'{base}/collections/{self.collection}/points/scroll',
            json=body, timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json().get('result', {}).get('points', [])

    def find_entries(self, article: str, manufacturer: str = '') -> list:
        """Точки по артикулу позиции: [{'code', 'manufacturer', 'article'}].

        manufacturer задаётся, если известен: сначала строгий поиск
        (артикул + производитель), а если ничего — только по артикулу
        (в индексе производитель может быть записан иначе: ИЭК / IEK).
        Пустой список и исключение — разные вещи: исключение значит,
        что Qdrant недоступен, и вызывающий обязан это учесть.
        """
        article = (article or '').strip()
        manufacturer = (manufacturer or '').strip()
        if not article:
            return []

        cache_key = (article, manufacturer.upper())
        if cache_key in self._cache:
            return self._cache[cache_key]

        def _entries(points):
            out = []
            for point in points:
                payload = point.get('payload') or {}
                code = (payload.get('code') or '').strip()
                if not code:
                    continue
                out.append({
                    'code': code,
                    'manufacturer': (payload.get('manufacturer') or '').strip(),
                    'article': (payload.get('article') or '').strip(),
                    'name': (payload.get('name') or '').strip(),
                    'checked': _as_bool(payload.get('checked')),
                    'date_modified': (payload.get('date_modified') or '').strip(),
                    # вид номенклатуры: название и (если индексатор кладёт) UID
                    'item_type': (payload.get('item_type') or '').strip(),
                    'item_type_guid': _first_str(payload, (
                        'item_type_id', 'item_type_uid', 'item_type_guid',
                        'type_id', 'type_uid', 'type_guid', 'uid',
                    )),
                })
            return out

        entries = _entries(self._scroll_by_article(article, manufacturer))
        if not entries and manufacturer:
            entries = _entries(self._scroll_by_article(article, ''))

        self._cache[cache_key] = entries
        return entries

    def fetch_item_type_index(self) -> dict:
        """Карта «код 1С → вид номенклатуры» по всей коллекции.

        В payload индексатора есть item_type (название вида номенклатуры)
        и иногда UID вида. Нужна, когда в выгрузке 1С вид номенклатуры не
        указан или указан иначе, чем в индексе (например, без суффикса
        «с ОБЩИМ хар»).

        Returns:
            {code: {'item_type': str, 'guid': str}}
        """
        base = self._base_url()
        index: dict = {}
        offset = None
        while True:
            body = {
                'limit': 1000,
                'with_payload': True,
                'with_vector': False,
            }
            if offset is not None:
                body['offset'] = offset
            resp = self._session.post(
                f'{base}/collections/{self.collection}/points/scroll',
                json=body, timeout=max(self.timeout, 30),
            )
            resp.raise_for_status()
            result = resp.json().get('result', {})
            points = result.get('points') or []
            for point in points:
                payload = point.get('payload') or {}
                code = (payload.get('code') or '').strip()
                if not code:
                    continue
                index[code] = {
                    'item_type': (payload.get('item_type') or '').strip(),
                    'guid': _first_str(payload, (
                        'item_type_id', 'item_type_uid', 'item_type_guid',
                        'type_id', 'type_uid', 'type_guid', 'uid',
                    )),
                }
            offset = result.get('next_page_offset')
            if not offset or not points:
                break
        logger.info("[QDRANT] Индекс видов номенклатуры: %d позиций", len(index))
        return index
