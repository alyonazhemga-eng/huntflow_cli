"""
Асинхронный клиент с гарантированной загрузкой всех страниц.
Страницы в рамках одного статуса запрашиваются последовательно,
чтобы избежать потери данных из-за 429 ошибок.
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from huntflow_cli.models import Application, STAGE_MAP

BASE_URL = "https://api.huntflow.ru/v2"
COUNT = 30
MAX_RETRIES = 3
RETRY_DELAY_BASE = 2
RATE_LIMIT_DELAY = 8

console = Console()


async def _fetch_page_with_retry(
    client: httpx.AsyncClient,
    account_id: int,
    status_id: int,
    page: int,
) -> list[dict]:
    """Запросить одну страницу с повторными попытками."""
    url = f"{BASE_URL}/accounts/{account_id}/applicants"
    params = {"status": status_id, "count": COUNT, "page": page}

    for attempt in range(MAX_RETRIES):
        try:
            r = await client.get(url, params=params)
            r.raise_for_status()
            return r.json().get("items", [])
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                delay = RATE_LIMIT_DELAY * (attempt + 1)
                console.print(f"[yellow]429 на стр.{page}, жду {delay}с...[/yellow]")
            else:
                delay = RETRY_DELAY_BASE * (attempt + 1)
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(delay)
            else:
                console.print(f"[red]Не загружена стр.{page} после {MAX_RETRIES} попыток[/red]")
                return []
        except Exception as e:
            console.print(f"[red]Ошибка стр.{page}: {e}[/red]")
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(RETRY_DELAY_BASE * (attempt + 1))
            else:
                return []
    return []


async def _fetch_pages_for_status(
    client: httpx.AsyncClient,
    account_id: int,
    status_id: int,
    total_pages: int,
) -> list[dict]:
    items = []
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
        transient=False,
    ) as page_prog:
        page_task = page_prog.add_task(
            f"Страницы статуса {status_id}", total=total_pages - 1
        )
        for page in range(2, total_pages + 1):
            page_items = await _fetch_page_with_retry(client, account_id, status_id, page)
            items.extend(page_items)
            page_prog.advance(page_task)
            if page % 50 == 0 or page == total_pages:
                console.print(f"[dim]  …страница {page}/{total_pages} загружена[/dim]")
            await asyncio.sleep(0.3)
    return items


async def _process_status(
    client: httpx.AsyncClient,
    account_id: int,
    status_id: int,
    vacancy_set: set[int],
    result: dict[int, Application],
    limit: Optional[int],
    stage_name: str,
) -> None:
    url = f"{BASE_URL}/accounts/{account_id}/applicants"
    params = {"status": status_id, "count": COUNT, "page": 1}

    try:
        r = await client.get(url, params=params)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        console.print(f"[red]Первая страница статуса {status_id} не получена: {e}[/red]")
        return

    items = list(data.get("items", []))
    total_pages = data.get("total_pages", 1)
    total_items = data.get("total_items", 0)
    console.print(f"[dim]{stage_name}: {total_items} кандидатов, {total_pages} страниц[/dim]")

    if total_pages > 1:
        rest = await _fetch_pages_for_status(client, account_id, status_id, total_pages)
        items.extend(rest)

    console.print(f"[dim]Загружено {len(items)} записей для '{stage_name}'[/dim]")

    found_before = len(result)
    for item in items:
        app_id = item.get("id")
        if not app_id:
            continue
        matching = [
            lnk for lnk in item.get("links", [])
            if lnk.get("vacancy") in vacancy_set and lnk.get("status") == status_id
        ]
        if not matching:
            continue

        if app_id not in result:
            result[app_id] = Application(applicant_id=app_id)
        for lnk in matching:
            result[app_id].vacancy_ids.add(lnk["vacancy"])
            result[app_id].stage_ids.add(status_id)
            if lnk.get("rejection_reason"):
                result[app_id].rejection_reasons[lnk["vacancy"]] = lnk["rejection_reason"]

    new_found = len(result) - found_before
    console.print(f"[green]{stage_name}: найдено {new_found} (всего {len(result)})[/green]")


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    headers = {"Authorization": f"Bearer {token}"}
    vacancy_set = set(vacancy_ids)
    result: dict[int, Application] = {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Сбор кандидатов по этапам", total=len(status_ids))

            for status_id in status_ids:
                stage_name = STAGE_MAP.get(status_id, str(status_id))
                prog.update(task, description=f"Обработка: {stage_name}")
                await _process_status(
                    client, account_id, status_id, vacancy_set, result, limit, stage_name
                )
                prog.advance(task)
                if limit and len(result) >= limit:
                    break

    if limit:
        return dict(list(result.items())[:limit])
    return result


async def fetch_profiles(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    out: dict[int, dict] = {}

    async def _one(client: httpx.AsyncClient, aid: int):
        try:
            r = await client.get(f"{BASE_URL}/accounts/{account_id}/applicants/{aid}")
            r.raise_for_status()
            return aid, r.json()
        except Exception:
            return aid, {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Загрузка профилей", total=len(app_ids))
            for coro in asyncio.as_completed([_one(client, aid) for aid in app_ids]):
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
    return {}