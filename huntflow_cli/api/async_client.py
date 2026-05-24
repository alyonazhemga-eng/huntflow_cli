"""
Асинхронные запросы — для массовой загрузки кандидатов и профилей.

Рабочий endpoint для кандидатов:
  GET /accounts/{id}/applicants?vacancy={id}&status={id}&count=100&page=N
  (endpoint /vacancies/{id}/applicants возвращает 404)

Причина отказа берётся из поля links[].rejection_reason прямо в ответе —
отдельные запросы не нужны.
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

async def _fetch_applicants_for_pair(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    account_id: int,
    vacancy_id: int,
    status_id: int,
) -> tuple[int, int, list[dict]]:
    """
    Все страницы кандидатов для одной пары (вакансия, этап).
    Endpoint: GET /applicants?vacancy={id}&status={id}&page=N
    Возвращает (vacancy_id, status_id, items).
    """
    items: list[dict] = []
    page = 1

    while True:
        async with sem:
            try:
                r = await client.get(
                    f"/accounts/{account_id}/applicants",
                    params={
                        "vacancy": vacancy_id,
                        "status": status_id,
                        "count": 100,
                        "page": page,
                    },
                )
                r.raise_for_status()
                data = r.json()
            except Exception as e:
                console.print(f"[dim red]Ошибка vac={vacancy_id} status={status_id} p={page}: {e}[/dim red]")
                break

        batch = data.get("items", [])
        items.extend(batch)

        total_pages = data.get("total_pages", 1)
        if page >= total_pages or not batch:
            break
        page += 1

    return vacancy_id, status_id, items


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Собирает уникальных кандидатов по всем парам (вакансия × этап).
    Rejection_reason берётся из links[] — без дополнительных запросов.
    Если передан limit — обрезает после сбора.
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
                [_fetch_applicants_for_pair(client, sem, account_id, v, s) for v, s in pairs]
            ):
                vac_id, st_id, items = await coro

                for item in items:
                    app_id = item.get("id")
                    if not app_id:
                        continue

                    if app_id not in result:
                        result[app_id] = Application(applicant_id=app_id)

                    result[app_id].vacancy_ids.add(vac_id)
                    result[app_id].stage_ids.add(st_id)

                    # Rejection reason из links — уже есть в ответе, доп. запрос не нужен
                    for link in item.get("links", []):
                        if link.get("vacancy") == vac_id and link.get("rejection_reason"):
                            result[app_id].rejection_reasons[vac_id] = link["rejection_reason"]

                prog.advance(task)

                if limit and len(result) >= limit:
                    prog.update(task, description=f"[yellow]Лимит {limit} достигнут[/yellow]")
                    break

    if limit:
        return dict(list(result.items())[:limit])

    return result


# ─── Profile fetching ─────────────────────────────────────────────────────────

async def fetch_profiles(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, dict]:
    """Параллельно загружает полные профили кандидатов (образование, опыт и т.д.)."""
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


# ─── Rejection reasons (legacy, не используется — причины берутся из links) ───

async def fetch_rejection_reasons(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, str]:
    """
    Не используется в основном флоу — причины отказа уже есть в collect_applications.
    Оставлен для совместимости.
    """
    return {}