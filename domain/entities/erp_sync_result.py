from dataclasses import dataclass, field
from typing import List, Dict


@dataclass
class ErpSyncResult:
    """Результат синхронизации с 1C-ERP"""

    total_received: int = 0
    added: int = 0
    updated: int = 0
    skipped_existing: int = 0
    skipped_duplicates: int = 0
    errors: int = 0
    duplicate_codes: List[str] = field(default_factory=list)
    error_details: List[str] = field(default_factory=list)

    # Лента отзывов: сколько позиций-«мусора» из 1С удалено из прайса
    # и сколько осталось в прайсе, но с другим (живым) кодом 1С
    deleted_from_pricelist: int = 0
    rebound: int = 0

    # Характеристики 1С: общие наборы (виды номенклатуры) и индивидуальные позиции
    char_general_sets: int = 0
    char_individual_items: int = 0
    char_added: int = 0
    char_reactivated: int = 0
    char_deactivated: int = 0
    char_renamed: int = 0
    char_deleted: int = 0
    # Сколько позиций получили ссылку на набор общих характеристик
    # (Total_Price.CharSetId) и сколько осталось без неё
    char_types_linked: int = 0
    char_types_unmatched: int = 0

    # Детали для отчёта: что именно добавлено/привязано
    added_details: List[Dict[str, str]] = field(default_factory=list)
    linked_details: List[Dict[str, str]] = field(default_factory=list)

    @property
    def has_duplicates(self) -> bool:
        return len(self.duplicate_codes) > 0

    @property
    def has_errors(self) -> bool:
        return self.errors > 0
