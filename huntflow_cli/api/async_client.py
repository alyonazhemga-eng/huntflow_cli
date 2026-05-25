"""
Рабочая стратегия (подтверждена curl-тестами):

  GET /applicants?status={id}&count=30&page=N  ← работает
  GET /applicants?vacancy={id}                 ← 400 (параметр не поддерживается)
  GET /applicants?vacancy_id={id}              ← игнорируется, возвращает всех 136K

Алгоритм:
  1. Для каждого status_id — забрать всех кандидатов с этим статусом
  2. Для каждого кандидата проверить links[] — есть ли ссылка на нужную вакансию
  3. Дедуплицировать по applicant_id

Критичное замечание по URL:
  НЕ используем base_url в AsyncClient, чтобы избежать RFC 3986 резолвинга
  (httpx с base_url без trailing slash роняет /v2 из пути).
  Вместо этого строим полный URL через f"{BASE_URL}/...".
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from huntflow_cli.models import Application

BASE_URL = "https://api.huntflow.ru/v2"
MAX_CONCURRENT = 3   # HF rate limit — не увеличивать
COUNT = 30           # максимум, который принимает /applicants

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
    url = f"{BASE_URL}/accounts/{account_id}/applicants"   # полный URL

    while True:
        async with sem:
            try:
                r = await client.get(
                    url,
                    params={"status": status_id, "count": COUNT, "page": page},
                )
                r.raise_for_status()
                data = r.json()
            except httpx.HTTPStatusError as e:
                console.print(
                    f"[dim red]HTTP {e.response.status_code} "
                    f"status={status_id} p={page}[/dim red]"
                )
                console.print(f"[dim red]{e.response.text[:200]}[/dim red]")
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

    return status_id, items


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Собирает кандидатов по каждому статусу, фильтрует по вакансиям локально.

    Для каждого status_id:
      - 193 кандидата на "Техническое собеседование" = 7 страниц → ~10 сек
      - 13514 кандидатов на "Отказ" = 451 страница → ~3-5 мин
    """
    headers = {"Authorization": f"Bearer {token}"}
    vacancy_set = set(vacancy_ids)
    result: dict[int, Application] = {}

    # Предупреждаем если будет долго
    from huntflow_cli.models import STAGE_MAP
    for sid in status_ids:
        if sid == 154972:  # Отказ
            console.print(
                "[yellow]⚠ Этап 'Отказ' содержит ~13500 кандидатов по всей компании — "
                "поиск займёт 3-5 минут[/yellow]"
            )

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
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

                    # Найти links к нашим вакансиям с правильным статусом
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

                stage_name = STAGE_MAP.get(st_id, str(st_id))
                found = len(result)
                prog.update(task, description=f"[green]{stage_name}[/green] → {found} найдено")
                prog.advance(task)

                if limit and found >= limit:
                    prog.update(task, description=f"[yellow]Лимит {limit} достигнут[/yellow]")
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
    """Параллельная загрузка полных профилей (образование, опыт)."""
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