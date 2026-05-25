"""
Стратегия сбора кандидатов через search_by_cursor по каждой вакансии.
Для каждого ID запрашивается полный профиль, чтобы извлечь links.
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from huntflow_cli.models import Application, STAGE_MAP

BASE_URL = "https://api.huntflow.ru/v2"
COUNT = 50                     # размер страницы для search_by_cursor (можно больше)
MAX_CONCURRENT_PROFILES = 10   # параллельных запросов профилей
RETRY_DELAY_BASE = 2
MAX_RETRIES = 3

console = Console()
_global_semaphore = asyncio.Semaphore(MAX_CONCURRENT_PROFILES)


async def _fetch_applicant_ids_for_vacancy(
    client: httpx.AsyncClient,
    account_id: int,
    vacancy_id: int,
) -> list[int]:
    """Обходит все страницы search_by_cursor и собирает ID кандидатов."""
    ids = []
    cursor = None
    url = f"{BASE_URL}/accounts/{account_id}/applicants/search_by_cursor"

    while True:
        params = {"vacancy_id": vacancy_id, "count": COUNT}
        if cursor:
            params["next_page_cursor"] = cursor

        # используем глобальный семафор для ограничения одновременных запросов
        async with _global_semaphore:
            try:
                r = await client.get(url, params=params)
                r.raise_for_status()
                data = r.json()
            except Exception as e:
                console.print(f"[red]Ошибка получения списка кандидатов для вакансии {vacancy_id}: {e}[/red]")
                break

        items = data.get("items", [])
        for item in items:
            aid = item.get("id")
            if aid:
                ids.append(aid)

        next_cursor = data.get("next_page_cursor")
        if not next_cursor or not items:
            break
        cursor = next_cursor
        await asyncio.sleep(0.2)  # небольшая пауза между страницами

    return ids


async def _fetch_full_profile(
    client: httpx.AsyncClient,
    account_id: int,
    applicant_id: int,
) -> dict:
    """Получает полный профиль кандидата (с links)."""
    url = f"{BASE_URL}/accounts/{account_id}/applicants/{applicant_id}"
    for attempt in range(MAX_RETRIES):
        async with _global_semaphore:
            try:
                r = await client.get(url)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                if attempt == MAX_RETRIES - 1:
                    console.print(f"[red]Не удалось загрузить профиль {applicant_id} после {MAX_RETRIES} попыток: {e}[/red]")
                    return {}
                await asyncio.sleep(RETRY_DELAY_BASE * (attempt + 1))
    return {}


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Основная функция:
    - Собирает ID кандидатов по каждой вакансии (search_by_cursor).
    - Загружает их профили, фильтрует по статусам.
    """
    headers = {"Authorization": f"Bearer {token}"}
    result: dict[int, Application] = {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        # Шаг 1: сбор ID по вакансиям
        all_ids: set[int] = set()
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Сбор ID кандидатов по вакансиям", total=len(vacancy_ids))
            for vac_id in vacancy_ids:
                prog.update(task, description=f"ID кандидатов для вакансии {vac_id}")
                ids = await _fetch_applicant_ids_for_vacancy(client, account_id, vac_id)
                all_ids.update(ids)
                prog.advance(task)
                console.print(f"  Вакансия {vac_id}: найдено {len(ids)} кандидатов")

        if not all_ids:
            console.print("[yellow]Не найдено ни одного кандидата по указанным вакансиям[/yellow]")
            return result

        console.print(f"Всего уникальных ID: {len(all_ids)}. Загружаю профили...")

        # Шаг 2: загрузка профилей и фильтрация по статусам
        status_set = set(status_ids)
        tasks = [_fetch_full_profile(client, account_id, aid) for aid in all_ids]
        processed = 0

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Загрузка профилей и фильтрация", total=len(all_ids))
            for coro in asyncio.as_completed(tasks):
                profile = await coro
                if not profile:
                    prog.advance(task)
                    continue

                app_id = profile.get("id")
                if not app_id:
                    prog.advance(task)
                    continue

                # Фильтр по links
                matching = [
                    lnk for lnk in profile.get("links", [])
                    if lnk.get("vacancy") in set(vacancy_ids) and lnk.get("status") in status_set
                ]
                if not matching:
                    prog.advance(task)
                    continue

                if app_id not in result:
                    result[app_id] = Application(applicant_id=app_id)
                for lnk in matching:
                    result[app_id].vacancy_ids.add(lnk["vacancy"])
                    result[app_id].stage_ids.add(lnk["status"])
                    if lnk.get("rejection_reason"):
                        result[app_id].rejection_reasons[lnk["vacancy"]] = lnk["rejection_reason"]

                processed += 1
                prog.update(task, description=f"Загружено профилей: {processed}, найдено {len(result)} кандидатов")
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
    """Загрузка профилей (уже используется в collect_applications, но оставлена для совместимости)."""
    headers = {"Authorization": f"Bearer {token}"}
    out: dict[int, dict] = {}

    async def _one(client: httpx.AsyncClient, aid: int):
        async with _global_semaphore:
            try:
                r = await client.get(f"{BASE_URL}/accounts/{account_id}/applicants/{aid}")
                r.raise_for_status()
                return aid, r.json()
            except Exception:
                return aid, {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        tasks = [_one(client, aid) for aid in app_ids]
        for coro in asyncio.as_completed(tasks):
            aid, data = await coro
            if data:
                out[aid] = data
    return out


async def fetch_rejection_reasons(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, str]:
    return {}