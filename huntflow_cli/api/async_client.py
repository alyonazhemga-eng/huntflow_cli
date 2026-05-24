"""
Асинхронные запросы — загрузка кандидатов и профилей.

Стратегия:
- GET /applicants?vacancy={id}&count=100&page=N  (БЕЗ фильтра status)
- Фильтрация по stage_ids на клиенте через links[].status
- MAX_CONCURRENT=3 чтобы не получать 429 от HF
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from huntflow_cli.models import Application

BASE_URL = "https://api.huntflow.ru/v2"
MAX_CONCURRENT = 3   # HF rate limit — не увеличивать

console = Console()


async def _fetch_all_for_vacancy(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    account_id: int,
    vacancy_id: int,
) -> tuple[int, list[dict]]:
    """
    Все страницы кандидатов для одной вакансии (без фильтра по статусу).
    Фильтрация по этапу — на клиенте через links[].status.
    """
    items: list[dict] = []
    page = 1

    while True:
        async with sem:
            try:
                r = await client.get(
                    f"/accounts/{account_id}/applicants",
                    params={"vacancy": vacancy_id, "count": 100, "page": page},
                )
                r.raise_for_status()
                data = r.json()
            except httpx.HTTPStatusError as e:
                console.print(f"[dim red]HTTP {e.response.status_code} vac={vacancy_id} p={page}[/dim red]")
                break
            except Exception as e:
                console.print(f"[dim red]Ошибка vac={vacancy_id} p={page}: {e}[/dim red]")
                break

        batch = data.get("items", [])
        items.extend(batch)

        total_pages = data.get("total_pages", 1)
        if page >= total_pages or not batch:
            break
        page += 1
        await asyncio.sleep(0.3)   # небольшая пауза между страницами

    return vacancy_id, items


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Собирает уникальных кандидатов по всем вакансиям, отфильтрованных по этапам.

    Алгоритм:
    1. Получить всех кандидатов для каждой вакансии
    2. Для каждого кандидата найти link с нужной вакансией
    3. Проверить, входит ли link.status в запрошенные stage_ids
    4. Дедуплицировать по applicant_id
    """
    headers = {"Authorization": f"Bearer {token}"}
    status_set = set(status_ids)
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
                "Загружаю кандидатов из вакансий...", total=len(vacancy_ids)
            )

            for coro in asyncio.as_completed(
                [_fetch_all_for_vacancy(client, sem, account_id, v) for v in vacancy_ids]
            ):
                vac_id, items = await coro

                for item in items:
                    app_id = item.get("id")
                    if not app_id:
                        continue

                    # Найти link именно для этой вакансии
                    vac_link = next(
                        (lnk for lnk in item.get("links", []) if lnk.get("vacancy") == vac_id),
                        None,
                    )
                    if not vac_link:
                        continue

                    # Фильтр по этапам
                    link_status = vac_link.get("status")
                    if status_set and link_status not in status_set:
                        continue

                    if app_id not in result:
                        result[app_id] = Application(applicant_id=app_id)

                    result[app_id].vacancy_ids.add(vac_id)
                    result[app_id].stage_ids.add(link_status)

                    # Причина отказа — уже в link, доп. запрос не нужен
                    if vac_link.get("rejection_reason"):
                        result[app_id].rejection_reasons[vac_id] = vac_link["rejection_reason"]

                prog.advance(task)

                if limit and len(result) >= limit:
                    prog.update(task, description=f"[yellow]Лимит {limit} достигнут[/yellow]")
                    break

    if limit:
        return dict(list(result.items())[:limit])

    return result


async def fetch_profiles(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, dict]:
    """Параллельная загрузка полных профилей (образование, опыт)."""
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


async def fetch_rejection_reasons(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, str]:
    """Не используется — причины уже в collect_applications из links[]."""
    return {}