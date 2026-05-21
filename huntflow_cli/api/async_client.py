"""
Асинхронные запросы — для массовой загрузки кандидатов и профилей.
Используем asyncio + httpx.AsyncClient с семафором на количество потоков.
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from huntflow_cli.models import Application

BASE_URL = "https://api.huntflow.ru/v2"
MAX_CONCURRENT = 12

console = Console()


# ─── Applicants collection ────────────────────────────────────────────────────

async def _fetch_vacancy_stage_pages(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    account_id: int,
    vacancy_id: int,
    status_id: int,
) -> tuple[int, int, list[dict]]:
    """
    Все страницы кандидатов для одной пары (вакансия, этап).
    Возвращает (vacancy_id, status_id, items).
    """
    items: list[dict] = []
    next_cursor: str | None = None

    while True:
        params: dict = {"count": 100, "status": status_id}
        if next_cursor:
            params["next"] = next_cursor

        async with sem:
            try:
                r = await client.get(
                    f"/accounts/{account_id}/vacancies/{vacancy_id}/applicants",
                    params=params,
                )
                r.raise_for_status()
                data = r.json()
            except Exception:
                break

        items.extend(data.get("items", []))
        next_cursor = data.get("next")
        if not next_cursor:
            break

    return vacancy_id, status_id, items


def _extract_applicant_id(item: dict) -> Optional[int]:
    """
    HF может вернуть applicant-объект вложенным или напрямую.
    Пробуем оба варианта.
    """
    nested = item.get("applicant")
    if isinstance(nested, dict):
        return nested.get("id")
    return item.get("id") or item.get("applicant_id")


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Собирает уникальных кандидатов по всем парам (вакансия × этап).
    Если передан limit — останавливается, набрав нужное количество уникальных ID.
    """
    headers = {"Authorization": f"Bearer {token}"}
    pairs = [(v, s) for v in vacancy_ids for s in status_ids]
    result: dict[int, Application] = {}

    async with httpx.AsyncClient(headers=headers, base_url=BASE_URL, timeout=30) as client:
        sem = asyncio.Semaphore(MAX_CONCURRENT)

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task(
                "Загружаю кандидатов из вакансий...", total=len(pairs)
            )

            for coro in asyncio.as_completed(
                [_fetch_vacancy_stage_pages(client, sem, account_id, v, s) for v, s in pairs]
            ):
                vac_id, st_id, items = await coro

                for item in items:
                    app_id = _extract_applicant_id(item)
                    if not app_id:
                        continue
                    if app_id not in result:
                        result[app_id] = Application(applicant_id=app_id)
                    result[app_id].vacancy_ids.add(vac_id)
                    result[app_id].stage_ids.add(st_id)

                prog.advance(task)

                if limit and len(result) >= limit:
                    prog.update(task, description=f"[yellow]Достигнут лимит {limit}[/yellow]")
                    break

    if limit:
        # Обрезаем до нужного количества
        limited = dict(list(result.items())[:limit])
        return limited

    return result


# ─── Profile fetching ─────────────────────────────────────────────────────────

async def fetch_profiles(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, dict]:
    """Параллельно загружает полные профили кандидатов."""
    headers = {"Authorization": f"Bearer {token}"}
    out: dict[int, dict] = {}

    async def _one(client: httpx.AsyncClient, sem: asyncio.Semaphore, aid: int):
        async with sem:
            try:
                r = await client.get(f"/accounts/{account_id}/applicants/{aid}")
                r.raise_for_status()
                return aid, r.json()
            except Exception:
                return aid, {}

    async with httpx.AsyncClient(headers=headers, base_url=BASE_URL, timeout=30) as client:
        sem = asyncio.Semaphore(MAX_CONCURRENT)

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Загружаю профили кандидатов...", total=len(app_ids))

            for coro in asyncio.as_completed([_one(client, sem, aid) for aid in app_ids]):
                aid, data = await coro
                if data:
                    out[aid] = data
                prog.advance(task)

    return out


# ─── Rejection reasons ────────────────────────────────────────────────────────

async def fetch_rejection_reasons(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, str]:
    """Загружает причины отказа из логов кандидатов."""
    headers = {"Authorization": f"Bearer {token}"}
    reasons: dict[int, str] = {}

    async def _one(client: httpx.AsyncClient, sem: asyncio.Semaphore, aid: int):
        async with sem:
            try:
                r = await client.get(f"/accounts/{account_id}/applicants/{aid}/logs")
                r.raise_for_status()
                return aid, r.json().get("items", [])
            except Exception:
                return aid, []

    async with httpx.AsyncClient(headers=headers, base_url=BASE_URL, timeout=30) as client:
        sem = asyncio.Semaphore(MAX_CONCURRENT)

        with Progress(
            SpinnerColumn(),
            TextColumn("Загружаю причины отказов..."),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("", total=len(app_ids))

            for coro in asyncio.as_completed([_one(client, sem, aid) for aid in app_ids]):
                aid, logs = await coro
                for log in logs:
                    rr = log.get("rejection_reason")
                    if rr:
                        reasons[aid] = (
                            rr.get("name", "") if isinstance(rr, dict) else str(rr)
                        )
                        break
                prog.advance(task)

    return reasons
