"""Поиск недавних переводов на этап «Вышел на работу» и назначение метки."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any


@dataclass(frozen=True)
class HireCandidate:
    applicant_id: int
    last_name: str
    first_name: str
    changed_at: datetime
    vacancy_ids: tuple[int, ...]
    existing_tag_ids: tuple[int, ...]
    tags_known: bool = True


def parse_huntflow_datetime(value: Any) -> datetime | None:
    """Разбирает ISO datetime Huntflow; naive значения считаются UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_tag_ids(applicant: dict) -> tuple[tuple[int, ...], bool]:
    """Читает ID меток из tags[].tag; не угадывает ID по связующей записи tags[].id."""
    if "tags" not in applicant:
        return (), False

    raw_tags = applicant.get("tags")
    if raw_tags is None:
        return (), True
    if not isinstance(raw_tags, list):
        return (), False

    tag_ids: set[int] = set()
    for item in raw_tags:
        if isinstance(item, (int, str)):
            raw_id = item
        elif isinstance(item, dict):
            raw_id = item.get("tag")
            if isinstance(raw_id, dict):
                raw_id = raw_id.get("id")
            # В некоторых ответах API тег представлен напрямую как {id, name}.
            # Не используем id связующей записи, если нет признака объекта тега.
            if raw_id is None and "name" in item:
                raw_id = item.get("id")
        else:
            return (), False

        if raw_id is None:
            return (), False
        try:
            tag_ids.add(int(raw_id))
        except (TypeError, ValueError):
            return (), False

    return tuple(sorted(tag_ids)), True


def find_recent_hires(
    applicants: list[dict],
    status_id: int,
    hours: float = 24,
    now: datetime | None = None,
) -> list[HireCandidate]:
    """
    Оставляет кандидатов, которые сейчас находятся на status_id и перешли
    на этот этап в интервале [now - hours, now]. Дедуплицирует по applicant ID.
    """
    if hours <= 0:
        raise ValueError("hours должно быть больше нуля")

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    current_time = current_time.astimezone(timezone.utc)
    cutoff = current_time - timedelta(hours=hours)

    found: dict[int, HireCandidate] = {}
    for applicant in applicants:
        try:
            applicant_id = int(applicant["id"])
        except (KeyError, TypeError, ValueError):
            continue

        links = applicant.get("links") or []
        recent_links: list[tuple[datetime, int | None]] = []
        for link in links:
            try:
                link_status = int(link.get("status"))
            except (AttributeError, TypeError, ValueError):
                continue
            if link_status != status_id:
                continue

            changed_at = parse_huntflow_datetime(link.get("changed"))
            if changed_at is None or not (cutoff <= changed_at <= current_time):
                continue

            vacancy_id = link.get("vacancy")
            try:
                vacancy_id = int(vacancy_id) if vacancy_id is not None else None
            except (TypeError, ValueError):
                vacancy_id = None
            recent_links.append((changed_at, vacancy_id))

        if not recent_links:
            continue

        existing_tag_ids, tags_known = _read_tag_ids(applicant)
        most_recent_change = max(changed for changed, _ in recent_links)
        vacancy_ids = tuple(sorted({vacancy for _, vacancy in recent_links if vacancy is not None}))

        candidate = HireCandidate(
            applicant_id=applicant_id,
            last_name=str(applicant.get("last_name") or ""),
            first_name=str(applicant.get("first_name") or ""),
            changed_at=most_recent_change,
            vacancy_ids=vacancy_ids,
            existing_tag_ids=existing_tag_ids,
            tags_known=tags_known,
        )

        # Если кандидата вернули по нескольким связям с вакансиями, объединяем их.
        previous = found.get(applicant_id)
        if previous:
            candidate = HireCandidate(
                applicant_id=applicant_id,
                last_name=candidate.last_name or previous.last_name,
                first_name=candidate.first_name or previous.first_name,
                changed_at=max(candidate.changed_at, previous.changed_at),
                vacancy_ids=tuple(sorted(set(candidate.vacancy_ids) | set(previous.vacancy_ids))),
                existing_tag_ids=tuple(sorted(set(candidate.existing_tag_ids) | set(previous.existing_tag_ids))),
                tags_known=candidate.tags_known and previous.tags_known,
            )
        found[applicant_id] = candidate

    return sorted(found.values(), key=lambda item: (item.changed_at, item.applicant_id))
