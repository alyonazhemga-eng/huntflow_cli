"""
Рабочая стратегия (проверена curl-тестами):

  GET /applicants?status={status_id}&count=100&page=N  ← работает
  GET /applicants?vacancy={id}                          ← 400
  GET /applicants?vacancy={id}&status={id}             ← 400 (кроме 154972)

Алгоритм:
  1. Для каждого status_id — забрать всех кандидатов с этим статусом
  2. Для каждого кандидата проверить links[] — есть ли ссылка на нужную вакансию
  3. Дедуплицировать по applicant_id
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


async def _fetch_by_status(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    account_id: int,
    status_id: int,
) -> tuple[int, list[dict]]:
    """
    Все страницы кандидатов с данным статусом.
    Возвращает (status_id, items).
    """
    items: list[dict] = []
    page = 1

    while True:
        async with sem:
            try:
                params = {"status": status_id, "count": 5}
                if page > 1:
                    params["page"] = page

                r = await client.get(
                    f"accounts/{account_id}/applicants",
                    params=params,
                )
                r.raise_for_status()
                data = r.json()
            except httpx.HTTPStatusError as e:
                console.print(
                    f"[dim red]HTTP {e.response.status_code} status={status_id} p={page} url={e.request.url}[/dim red]"
                )
                console.print(f"[dim red]{e.response.text}[/dim red]")
                break
            except Exception as e:
                console.print(f"[dim red]Ошибка status={status_id} p={page}: {e}[/dim red]")
                break

        batch = data.get("items", [])
        items.extend(batch)

        total_pages = data.get("total_pages", 1)
        if page >= total_pages or not batch:
            break
        page += 1
        await asyncio.sleep(0.3)

    return status_id, items


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Собирает кандидатов:
      - по каждому status_id через /applicants?status=...
      - фильтрует по vacancy_ids через links[].vacancy
      - дедуплицирует по applicant_id
    """
    headers = {"Authorization": f"Bearer {token}"}
    vacancy_set = set(vacancy_ids)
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
                "Загружаю кандидатов по этапам...", total=len(status_ids)
            )

            for coro in asyncio.as_completed(
                [_fetch_by_status(client, sem, account_id, s) for s in status_ids]
            ):
                st_id, items = await coro

                for item in items:
                    app_id = item.get("id")
                    if not app_id:
                        continue

                    # Найти links, ведущие к нашим вакансиям
                    matching_links = [
                        lnk for lnk in item.get("links", [])
                        if lnk.get("vacancy") in vacancy_set
                        and lnk.get("status") == st_id
                    ]
                    if not matching_links:
                        continue

                    if app_id not in result:
                        result[app_id] = Application(applicant_id=app_id)

                    for lnk in matching_links:
                        result[app_id].vacancy_ids.add(lnk["vacancy"])
                        result[app_id].stage_ids.add(st_id)
                        if lnk.get("rejection_reason"):
                            result[app_id].rejection_reasons[lnk["vacancy"]] = lnk["rejection_reason"]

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
                r = await client.get(f"accounts/{account_id}/applicants/{aid}")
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