import logging
import time
from typing import List, Optional

import requests
from requests.auth import HTTPBasicAuth

logger = logging.getLogger(__name__)


class ErpClient:
    """Клиент для работы с API 1C-ERP"""

    def __init__(self, base_url: str, login: str, password: str, deleted_url: str = None):
        self.base_url = base_url
        self.deleted_url = deleted_url or self._build_deleted_url(base_url)
        self.auth = HTTPBasicAuth(login, password)
        self.session = requests.Session()
        self.session.auth = self.auth
        self.session.headers.update({
            'Accept': 'application/json',
            'Content-Type': 'application/json'
        })

    @staticmethod
    def _build_deleted_url(base_url: str) -> str:
        """Строит URL ленты отзывов из URL основной выгрузки.

        ERP_BASE_URL в разных окружениях указывает либо на корень сервиса
        (.../hs/orders), либо сразу на метод (.../hs/orders/Nomenklatura).
        Лента отзывов — соседний метод NomenklaturaDeleted.
        """
        base = (base_url or '').strip().rstrip('/')
        if not base:
            return ''
        head, sep, tail = base.rpartition('/')
        if sep and tail.lower() == 'nomenklatura':
            return f"{head}/NomenklaturaDeleted"
        return f"{base}/NomenklaturaDeleted"

    def fetch_nomenclature(self) -> List[dict]:
        """
        Загружает номенклатуру из 1C-ERP.

        Returns:
            Список позиций из 1C (каждая — dict с полями code, name, article, manufacturer, unit и т.д.)
        """
        logger.info(f"Запрос номенклатуры из 1C-ERP: {self.base_url}")
        start_time = time.time()

        try:
            response = self.session.get(self.base_url, timeout=120)
            response.raise_for_status()

            elapsed = time.time() - start_time
            data = response.json()

            if isinstance(data, list):
                items = data
            elif isinstance(data, dict) and 'items' in data:
                items = data['items']
            else:
                items = data if isinstance(data, list) else []

            logger.info(f"Получено {len(items)} позиций из 1C-ERP за {elapsed:.1f}с")
            logger.debug(f"Первая позиция (пример): {items[0] if items else 'пусто'}")

            return items

        except requests.exceptions.HTTPError as e:
            logger.error(f"HTTP ошибка 1C-ERP: {e.response.status_code} - {e.response.text[:500]}")
            raise
        except requests.exceptions.ConnectionError as e:
            logger.error(f"Ошибка подключения к 1C-ERP ({self.base_url}): {e}")
            raise
        except requests.exceptions.Timeout:
            logger.error(f"Таймаут запроса к 1C-ERP (120с)")
            raise
        except Exception as e:
            logger.error(f"Неожиданная ошибка при запросе к 1C-ERP: {e}", exc_info=True)
            raise

    def fetch_deleted_nomenclature(self) -> Optional[List[dict]]:
        """Загружает ленту отзывов: позиции, которые ERP больше не публикует.

        Метод Nomenklatura молча выбрасывает из выгрузки номенклатуру,
        помеченную в 1С как «мусор» (ПометкаУдаления, ##, ДУБЛЬ). Без ленты
        отзывов потребитель не узнает, что позиция была у него, а потом
        исчезла из выгрузки.

        Returns:
            Список отзывов (code, name, article, manufacturer, reason, date_modified).
            None — эндпоинт на стороне 1С ещё недоступен (404), данных нет.
        """
        if not self.deleted_url:
            logger.warning("URL ленты отзывов не задан — отзывы не обрабатываются")
            return None

        logger.info(f"Запрос ленты отзывов из 1C-ERP: {self.deleted_url}")
        start_time = time.time()

        try:
            response = self.session.get(self.deleted_url, timeout=120)

            # Эндпоинт появится не сразу: пока его нет на стороне 1С — не шумим ошибкой
            if response.status_code == 404:
                logger.warning(
                    "Лента отзывов на 1С не найдена (404): %s — пропуск", self.deleted_url
                )
                return None

            response.raise_for_status()

            elapsed = time.time() - start_time
            data = response.json()

            if isinstance(data, list):
                items = data
            elif isinstance(data, dict) and 'items' in data:
                items = data['items']
            else:
                items = []

            logger.info(f"Получено {len(items)} отзывов из 1C-ERP за {elapsed:.1f}с")

            return items

        except requests.exceptions.HTTPError as e:
            logger.error(f"HTTP ошибка ленты отзывов 1C-ERP: {e.response.status_code} - {e.response.text[:500]}")
            raise
        except requests.exceptions.ConnectionError as e:
            logger.error(f"Ошибка подключения к ленте отзывов 1C-ERP ({self.deleted_url}): {e}")
            raise
        except requests.exceptions.Timeout:
            logger.error("Таймаут запроса ленты отзывов к 1C-ERP (120с)")
            raise
        except Exception as e:
            logger.error(f"Неожиданная ошибка при запросе ленты отзывов из 1C-ERP: {e}", exc_info=True)
            raise
