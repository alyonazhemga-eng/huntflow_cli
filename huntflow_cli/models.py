from dataclasses import dataclass, field

# Карта этапов воронки (ID → название)
# Получена из интерфейса HF, endpoint /applicant/statuses недоступен
STAGE_MAP: dict[int, str] = {
    154963: "Новый кандидат",
    161994: "Резерв",
    154964: "Первичный контакт",
    154966: "Интервью с HR",
    162142: "На рассмотрении у заказчика",
    162268: "Интервью с нанимающим",
    154967: "Техническое собеседование",
    154968: "Финальное интервью",
    161966: "Проверка СБ",
    154969: "Выставлен оффер",
    154971: "Трудоустройство",
    154970: "Вышел на работу/Hired",
    154972: "Отказ",
}


@dataclass
class Stage:
    id: int
    name: str
    type: str = ""


@dataclass
class Vacancy:
    id: int
    position: str
    state: str = ""


@dataclass
class Application:
    """
    Один кандидат может быть привязан к нескольким вакансиям и этапам.
    rejection_reasons: {vacancy_id: rejection_reason_id} — берётся из links[].
    """
    applicant_id: int
    vacancy_ids: set[int] = field(default_factory=set)
    stage_ids: set[int] = field(default_factory=set)
    rejection_reasons: dict[int, int] = field(default_factory=dict)  # vac_id → reason_id
    profile: dict = field(default_factory=dict)
    resume_data: dict | None = field(default_factory=dict)


@dataclass
class CandidateRow:
    """Итоговая строка для экспорта в Excel."""
    id: int
    last_name: str
    first_name: str
    company: str
    education: str
    vacancies: str
    stages: str
    rejection_reason: str   # ID или пусто
    hf_link: str