from dataclasses import dataclass, field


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
    """Один кандидат может быть привязан к нескольким вакансиям/этапам."""
    applicant_id: int
    vacancy_ids: set[int] = field(default_factory=set)
    stage_ids: set[int] = field(default_factory=set)


@dataclass
class CandidateRow:
    """Итоговая строка для экспорта в Excel."""
    id: int
    last_name: str
    first_name: str
    company: str
    education: str
    vacancies: str       # join названий вакансий
    stages: str          # join названий этапов
    rejection_reason: str
    hf_link: str
