"""
Ускоренная стратегия:
- Получаем первую страницу, узнаём total_pages.
- Параллельно запрашиваем оставшиеся страницы с семафором.
- Для лёгких статусов (~200 чел.) отрабатывает мгновенно.
- Для "Отказа" (~13500 чел.) 450 страниц при 10 параллельных запросах
  пройдут за ~30–60 секунд (против 8+ минут).
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from huntflow_cli.models import Application, STAGE_MAP

BASE_URL = "https://api.huntflow.ru/v2"
MAX_CONCURRENT_STATUSES = 3   # одновременных обработок статусов
MAX_CONCURRENT_PAGES = 10     # одновременных запросов страниц внутри статуса
COUNT = 30                    # максимум, разрешённый API

console = Console()


async def _fetch_pages_parallel(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    account_id: int,
    status_id: int,
    total_pages: int,
) -> list[dict]:
    """Запрашивает страницы со 2-й до total_pages параллельно."""
    items: list[dict] = []
    page_sem = asyncio.Semaphore(MAX_CONCURRENT_PAGES)

    async def _fetch_page(page: int):
        async with page_sem:
            url = f"{BASE_URL}/accounts/{account_id}/applicants"
            try:
                r = await client.get(
                    url,
                    params={"status": status_id, "count": COUNT, "page": page},
                )
                r.raise_for_status()
                return r.json().get("items", [])
            except Exception as e:
                console.print(f"[dim red]Ошибка status={status_id} p={page}: {e}[/dim red]")
                return []

    tasks = [_fetch_page(p) for p in range(2, total_pages + 1)]
    results = await asyncio.gather(*tasks)
    for batch in results:
        items.extend(batch)
    return items


async def _fetch_by_status(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    account_id: int,
    status_id: int,
) -> tuple[int, list[dict]]:
    """Получает всех кандидатов с данным статусом, используя параллельные страницы."""
    url = f"{BASE_URL}/accounts/{account_id}/applicants"
    params = {"status": status_id, "count": COUNT, "page": 1}

    async with sem:
        try:
            r = await client.get(url, params=params)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            console.print(f"[red]Не удалось получить первую страницу для status={status_id}: {e}[/red]")
            return status_id, []

    items = list(data.get("items", []))
    total_pages = data.get("total_pages", 1)
    total_items = data.get("total_items", 0)

    stage_name = STAGE_MAP.get(status_id, str(status_id))
    console.print(f"[dim]{stage_name}: {total_items} кандидатов, {total_pages} страниц[/dim]")

    if total_pages > 1:
        rest = await _fetch_pages_parallel(client, sem, account_id, status_id, total_pages)
        items.extend(rest)

    return status_id, items


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Основная функция сбора кандидатов.
    Для каждого статуса получает всех кандидатов, фильтрует по links.
    """
    headers = {"Authorization": f"Bearer {token}"}
    vacancy_set = set(vacancy_ids)
    result: dict[int, Application] = {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        sem = asyncio.Semaphore(MAX_CONCURRENT_STATUSES)

        # Прогресс-бар по статусам
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Сбор кандидатов по этапам", total=len(status_ids))

            tasks_list = [
                asyncio.create_task(_fetch_by_status(client, sem, account_id, s))
                for s in status_ids
            ]

            for coro in asyncio.as_completed(tasks_list):
                st_id, items = await coro

                for item in items:
                    app_id = item.get("id")
                    if not app_id:
                        continue
                    matching = [
                        lnk for lnk in item.get("links", [])
                        if lnk.get("vacancy") in vacancy_set and lnk.get("status") == st_id
                    ]
                    if not matching:
                        continue

                    if app_id not in result:
                        result[app_id] = Application(applicant_id=app_id)
                    for lnk in matching:
                        result[app_id].vacancy_ids.add(lnk["vacancy"])
                        result[app_id].stage_ids.add(st_id)
                        if lnk.get("rejection_reason"):
                            result[app_id].rejection_reasons[lnk["vacancy"]] = lnk["rejection_reason"]

                stage_name = STAGE_MAP.get(st_id, str(st_id))
                prog.update(task, description=f"[green]{stage_name}[/green] → найдено {len(result)}")
                prog.advance(task)

                if limit and len(result) >= limit:
                    for t in tasks_list:
                        t.cancel()
                    await asyncio.gather(*tasks_list, return_exceptions=True)
                    break

    if limit:
        return dict(list(result.items())[:limit])
    return result


async def fetch_profiles(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, dict]:
    """Загрузка полных профилей (образование, опыт) – без изменений."""
    headers = {"Authorization": f"Bearer {token}"}
    out: dict[int, dict] = {}

    async def _one(client: httpx.AsyncClient, sem: asyncio.Semaphore, aid: int):
        async with sem:
            try:
                r = await client.get(f"{BASE_URL}/accounts/{account_id}/applicants/{aid}")
                r.raise_for_status()
                return aid, r.json()
            except Exception:
                return aid, {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        sem = asyncio.Semaphore(MAX_CONCURRENT_PAGES)
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Загрузка профилей", total=len(app_ids))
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
    """Причины отказа уже есть в Application.rejection_reasons — не используется."""
    return {}