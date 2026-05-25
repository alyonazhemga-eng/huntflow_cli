"""
Стратегия:
1. Для каждой вакансии собираем ID кандидатов через search_by_cursor (с визуализацией).
2. Сразу загружаем профили и фильтруем по статусам.
3. При достижении --limit прекращаем обработку следующих вакансий.
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn

from huntflow_cli.models import Application, STAGE_MAP

BASE_URL = "https://api.huntflow.ru/v2"
COUNT = 50                     # кандидатов на страницу search_by_cursor
MAX_CONCURRENT_PROFILES = 10   # одновременных запросов профилей
RETRY_DELAY_BASE = 2
MAX_RETRIES = 3

console = Console()
_global_semaphore = asyncio.Semaphore(MAX_CONCURRENT_PROFILES)


async def _fetch_applicant_ids_for_vacancy(
    client: httpx.AsyncClient,
    account_id: int,
    vacancy_id: int,
    progress_task,   # задача Progress для этой вакансии
    progress,
) -> list[int]:
    """
    Собирает все applicant_id для заданной вакансии.
    Обновляет progress_task, показывая количество найденных ID.
    """
    ids = []
    cursor = None
    url = f"{BASE_URL}/accounts/{account_id}/applicants/search_by_cursor"
    page = 0

    while True:
        params = {"vacancy_id": vacancy_id, "count": COUNT}
        if cursor:
            params["next_page_cursor"] = cursor

        async with _global_semaphore:
            try:
                r = await client.get(url, params=params)
                r.raise_for_status()
                data = r.json()
            except Exception as e:
                console.print(f"[red]Ошибка получения кандидатов для вакансии {vacancy_id}: {e}[/red]")
                break

        items = data.get("items", [])
        for item in items:
            aid = item.get("id")
            if aid:
                ids.append(aid)

        page += 1
        # обновляем описание задачи: сколько уже собрано ID
        if progress_task is not None:
            progress.update(progress_task, description=f"Вакансия {vacancy_id}: собрано {len(ids)} ID")
        else:
            # если progress нет, выводим в лог каждые 10 страниц
            if page % 10 == 0:
                console.print(f"  Вакансия {vacancy_id}: загружено {len(ids)} ID (страниц {page})")

        next_cursor = data.get("next_page_cursor")
        if not next_cursor or not items:
            break
        cursor = next_cursor
        await asyncio.sleep(0.2)  # пауза между страницами

    return ids


async def _load_and_filter_profiles(
    client: httpx.AsyncClient,
    account_id: int,
    applicant_ids: list[int],
    vacancy_ids: set[int],
    status_ids: set[int],
    result: dict[int, Application],
    limit: Optional[int],
) -> bool:
    """
    Загружает профили для списка applicant_ids и добавляет в result подходящих.
    Возвращает True, если достигнут лимит.
    """
    tasks = []
    for aid in applicant_ids:
        tasks.append(_fetch_full_profile(client, account_id, aid))

    found_before = len(result)
    for coro in asyncio.as_completed(tasks):
        profile = await coro
        if not profile:
            continue
        app_id = profile.get("id")
        if not app_id:
            continue
        matching = [
            lnk for lnk in profile.get("links", [])
            if lnk.get("vacancy") in vacancy_ids and lnk.get("status") in status_ids
        ]
        if not matching:
            continue
        if app_id not in result:
            result[app_id] = Application(applicant_id=app_id)
        for lnk in matching:
            result[app_id].vacancy_ids.add(lnk["vacancy"])
            result[app_id].stage_ids.add(lnk["status"])
            if lnk.get("rejection_reason"):
                result[app_id].rejection_reasons[lnk["vacancy"]] = lnk["rejection_reason"]

        if limit and len(result) >= limit:
            return True
    return False


async def _fetch_full_profile(
    client: httpx.AsyncClient,
    account_id: int,
    applicant_id: int,
) -> dict:
    """Загружает полный профиль (с links) с повторными попытками."""
    url = f"{BASE_URL}/accounts/{account_id}/applicants/{applicant_id}"
    for attempt in range(MAX_RETRIES):
        async with _global_semaphore:
            try:
                r = await client.get(url)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                if attempt == MAX_RETRIES - 1:
                    console.print(f"[red]Не загружен профиль {applicant_id}: {e}[/red]")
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
    Основной сбор:
    - Для каждой вакансии получаем ID через search_by_cursor.
    - Сразу загружаем профили и фильтруем по статусам.
    - При достижении лимита прекращаем обработку.
    """
    headers = {"Authorization": f"Bearer {token}"}
    vacancy_set = set(vacancy_ids)
    status_set = set(status_ids)
    result: dict[int, Application] = {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            # основной прогресс: количество вакансий
            main_task = progress.add_task("Обработка вакансий", total=len(vacancy_ids))

            for vac_id in vacancy_ids:
                # подзадача для сбора ID
                collect_task = progress.add_task(f"Сбор ID для вакансии {vac_id}", total=None)
                applicant_ids = await _fetch_applicant_ids_for_vacancy(
                    client, account_id, vac_id, collect_task, progress
                )
                progress.remove_task(collect_task)

                console.print(f"  Вакансия {vac_id}: получено {len(applicant_ids)} ID, загружаем профили")

                # загружаем профили и фильтруем
                stop = await _load_and_filter_profiles(
                    client, account_id, applicant_ids, vacancy_set, status_set, result, limit
                )
                progress.update(main_task, advance=1, description=f"Обработана вакансия {vac_id}, найдено {len(result)}")
                if stop:
                    console.print("[yellow]Достигнут лимит, останавливаемся[/yellow]")
                    break

    if limit:
        return dict(list(result.items())[:limit])
    return result


async def fetch_profiles(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, dict]:
    """Профили уже загружены в collect_applications, но оставлено для совместимости."""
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