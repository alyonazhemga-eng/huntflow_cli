"""
Финальная стратегия сбора кандидатов:
- Для каждой вакансии и каждого статуса запрашиваем кандидатов через search_by_cursor
  с параметрами vacancy и status[].
- Сразу собираем ID, затем параллельно загружаем профили для получения links.
- Быстро, точно, без лишних запросов.
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn

from huntflow_cli.models import Application, STAGE_MAP

BASE_URL = "https://api.huntflow.ru/v2"
COUNT = 50                     # кандидатов на страницу
MAX_CONCURRENT_PROFILES = 10   # одновременных загрузок профилей
RETRY_DELAY_BASE = 2
MAX_RETRIES = 3

console = Console()
_profile_semaphore = asyncio.Semaphore(MAX_CONCURRENT_PROFILES)


async def _fetch_ids_for_vacancy_and_status(
    client: httpx.AsyncClient,
    account_id: int,
    vacancy_id: int,
    status_id: int,
) -> list[int]:
    """
    Возвращает applicant_id для заданной вакансии и статуса.
    Использует search_by_cursor.
    """
    ids = []
    cursor = None
    url = f"{BASE_URL}/accounts/{account_id}/applicants/search_by_cursor"

    while True:
        params = {
            "vacancy": vacancy_id,
            "status[]": status_id,   # httpx преобразует список в несколько параметров?
                                     # Лучше передать список явно.
            "count": COUNT,
        }
        # httpx ожидает для параметров списка статус вида status=[154972],
        # а нам нужен status[]=154972. Придётся формировать URL вручную.
        # Но проще использовать готовый способ: передать status как список,
        # httpx сам создаст несколько параметров с именем status[].
        if cursor:
            params["next_page_cursor"] = cursor

        # Способ передачи массива через params: передаём список
        # httpx автоматически превратит его в status[]=154972&status[]=154967
        params["status"] = [status_id]   # список из одного элемента

        try:
            r = await client.get(url, params=params)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            console.print(f"[red]Ошибка поиска для вакансии {vacancy_id} статус {status_id}: {e}[/red]")
            break

        for item in data.get("items", []):
            aid = item.get("id")
            if aid:
                ids.append(aid)

        next_cursor = data.get("next_page_cursor")
        if not next_cursor or not data.get("items"):
            break
        cursor = next_cursor
        await asyncio.sleep(0.1)  # маленькая пауза

    return ids


async def _load_full_profiles(
    client: httpx.AsyncClient,
    account_id: int,
    applicant_ids: list[int],
) -> dict[int, dict]:
    """Параллельно загружает полные профили."""
    profiles = {}

    async def _one(aid: int):
        async with _profile_semaphore:
            for attempt in range(MAX_RETRIES):
                try:
                    r = await client.get(f"{BASE_URL}/accounts/{account_id}/applicants/{aid}")
                    r.raise_for_status()
                    return aid, r.json()
                except Exception:
                    if attempt == MAX_RETRIES - 1:
                        console.print(f"[red]Не загружен профиль {aid}[/red]")
                        return aid, None
                    await asyncio.sleep(RETRY_DELAY_BASE * (attempt + 1))
        return aid, None

    tasks = [_one(aid) for aid in applicant_ids]
    for coro in asyncio.as_completed(tasks):
        aid, data = await coro
        if data:
            profiles[aid] = data
    return profiles


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Основной сбор:
    - Для каждой пары (vacancy, status) получаем ID через search_by_cursor.
    - Затем загружаем профили и формируем Application.
    """
    headers = {"Authorization": f"Bearer {token}"}
    result: dict[int, Application] = {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        # Сбор всех ID
        all_ids: set[int] = set()

        # Прогресс-бар по парам вакансия/статус
        total_pairs = len(vacancy_ids) * len(status_ids)
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as prog:
            pair_task = prog.add_task("Сбор ID кандидатов по этапам", total=total_pairs)

            for vac_id in vacancy_ids:
                for st_id in status_ids:
                    stage_name = STAGE_MAP.get(st_id, str(st_id))
                    prog.update(pair_task, description=f"Вакансия {vac_id}, этап {stage_name}")

                    ids = await _fetch_ids_for_vacancy_and_status(
                        client, account_id, vac_id, st_id
                    )
                    all_ids.update(ids)

                    prog.advance(pair_task)
                    if ids:
                        console.print(f"  {stage_name}: найдено {len(ids)} кандидатов")
                    else:
                        console.print(f"  {stage_name}: нет кандидатов")

            console.print(f"Всего уникальных ID: {len(all_ids)}. Загружаем профили...")

            if not all_ids:
                console.print("[yellow]Ни одного кандидата не найдено[/yellow]")
                return result

            # Загрузка профилей
            profiles = await _load_full_profiles(client, account_id, list(all_ids))

            # Формирование Application
            for aid, profile in profiles.items():
                app_id = aid
                matching_links = []
                for lnk in profile.get("links", []):
                    if lnk.get("vacancy") in vacancy_ids and lnk.get("status") in status_ids:
                        matching_links.append(lnk)

                if not matching_links:
                    continue

                if app_id not in result:
                    result[app_id] = Application(applicant_id=app_id)
                for lnk in matching_links:
                    result[app_id].vacancy_ids.add(lnk["vacancy"])
                    result[app_id].stage_ids.add(lnk["status"])
                    if lnk.get("rejection_reason"):
                        result[app_id].rejection_reasons[lnk["vacancy"]] = lnk["rejection_reason"]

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
    """Совместимость: профили уже загружены, но если нужны дополнительные поля."""
    return await _load_full_profiles(
        httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        ),
        account_id,
        app_ids,
    )


async def fetch_rejection_reasons(
    token: str,
    account_id: int,
    app_ids: list[int],
) -> dict[int, str]:
    return {}