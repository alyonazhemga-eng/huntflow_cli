"""
Финальная стратегия:
- search_by_cursor с фильтром по vacancy и status[].
- Загрузка профилей и первого резюме для каждого кандидата.
- Сохранение всего в Application.profile и Application.resume_data.
- Визуализация прогресса на всех долгих этапах.
"""

import asyncio
from typing import Optional

import httpx
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn

from huntflow_cli.models import Application, STAGE_MAP

BASE_URL = "https://api.huntflow.ru/v2"
COUNT = 50                     # кандидатов на страницу
MAX_CONCURRENT_PROFILES = 8    # одновременных загрузок профилей/резюме
RETRY_DELAY_BASE = 2
MAX_RETRIES = 3

console = Console()


async def _fetch_ids_for_vacancy_and_status(
    client: httpx.AsyncClient,
    account_id: int,
    vacancy_id: int,
    status_id: int,
) -> list[int]:
    """Возвращает applicant_id для заданной вакансии и статуса."""
    ids = []
    cursor = None
    url = f"{BASE_URL}/accounts/{account_id}/applicants/search_by_cursor"

    while True:
        params = {
            "vacancy": vacancy_id,
            "status": [status_id],
            "count": COUNT,
        }
        if cursor:
            params["next_page_cursor"] = cursor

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
        await asyncio.sleep(0.1)

    return ids


async def _load_profiles_and_resumes_batch(
    client: httpx.AsyncClient,
    account_id: int,
    applicant_ids: list[int],
    semaphore: asyncio.Semaphore,
    progress: Progress,
    overall_task,
) -> dict[int, dict]:
    """
    Параллельная загрузка профилей и первого резюме.
    Возвращает словарь {aid: {"profile": ..., "resume": ...}}.
    """
    results = {}

    async def _one(aid: int):
        async with semaphore:
            # 1. Профиль
            profile = None
            for attempt in range(MAX_RETRIES):
                try:
                    r = await client.get(f"{BASE_URL}/accounts/{account_id}/applicants/{aid}")
                    r.raise_for_status()
                    profile = r.json()
                    break
                except Exception:
                    if attempt == MAX_RETRIES - 1:
                        console.print(f"[red]Не загружен профиль {aid}[/red]")
                        return aid, None, None
                    await asyncio.sleep(RETRY_DELAY_BASE * (attempt + 1))
            if not profile:
                return aid, None, None

            # 2. Резюме (первое external)
            resume = None
            externals = profile.get("external", [])
            if externals:
                ext_id = externals[0].get("id")
                if ext_id:
                    for attempt in range(MAX_RETRIES):
                        try:
                            r = await client.get(
                                f"{BASE_URL}/accounts/{account_id}/applicants/{aid}/externals/{ext_id}"
                            )
                            r.raise_for_status()
                            resume = r.json()
                            break
                        except Exception:
                            if attempt == MAX_RETRIES - 1:
                                console.print(f"[yellow]Не загружено резюме {aid}[/yellow]")
                                break
                            await asyncio.sleep(RETRY_DELAY_BASE * (attempt + 1))
            return aid, profile, resume

    tasks = [_one(aid) for aid in applicant_ids]
    completed = 0
    total = len(tasks)
    for coro in asyncio.as_completed(tasks):
        aid, profile, resume = await coro
        if profile:
            results[aid] = {"profile": profile, "resume": resume}
        completed += 1
        progress.update(overall_task, description=f"Загружено профилей/резюме: {completed}/{total}")
        progress.advance(overall_task)

    return results


async def collect_applications(
    token: str,
    account_id: int,
    vacancy_ids: list[int],
    status_ids: list[int],
    limit: Optional[int] = None,
) -> dict[int, Application]:
    """
    Основной сбор:
    - Для каждой пары (vacancy, status) получаем ID.
    - Затем загружаем профили и резюме.
    - Возвращает словарь Application с заполненными profile и resume_data.
    """
    headers = {"Authorization": f"Bearer {token}"}
    result: dict[int, Application] = {}

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_PROFILES)

        all_ids: set[int] = set()
        total_pairs = len(vacancy_ids) * len(status_ids)

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            # Этап 1: сбор ID
            pair_task = progress.add_task("Сбор ID кандидатов по этапам", total=total_pairs)

            for vac_id in vacancy_ids:
                for st_id in status_ids:
                    stage_name = STAGE_MAP.get(st_id, str(st_id))
                    progress.update(pair_task, description=f"Вакансия {vac_id}, этап {stage_name}")

                    ids = await _fetch_ids_for_vacancy_and_status(
                        client, account_id, vac_id, st_id
                    )
                    all_ids.update(ids)
                    progress.advance(pair_task)
                    if ids:
                        console.print(f"  {stage_name}: найдено {len(ids)} кандидатов")
                    else:
                        console.print(f"  {stage_name}: нет кандидатов")

            if not all_ids:
                console.print("[yellow]Ни одного кандидата не найдено[/yellow]")
                return result

            console.print(f"Всего уникальных ID: {len(all_ids)}. Загружаем профили и резюме...")

            # Этап 2: загрузка профилей и резюме
            profile_task = progress.add_task("Загрузка профилей/резюме", total=len(all_ids))
            profile_data = await _load_profiles_and_resumes_batch(
                client, account_id, list(all_ids), semaphore, progress, profile_task
            )

            # Формирование Application
            for aid, data in profile_data.items():
                profile = data["profile"]
                resume = data["resume"]

                matching_links = []
                for lnk in profile.get("links", []):
                    if lnk.get("vacancy") in vacancy_ids and lnk.get("status") in status_ids:
                        matching_links.append(lnk)

                if not matching_links:
                    continue

                app = Application(applicant_id=aid, profile=profile, resume_data=resume)
                for lnk in matching_links:
                    app.vacancy_ids.add(lnk["vacancy"])
                    app.stage_ids.add(lnk["status"])
                    if lnk.get("rejection_reason"):
                        app.rejection_reasons[lnk["vacancy"]] = lnk["rejection_reason"]

                result[aid] = app

                if limit and len(result) >= limit:
                    break

    if limit:
        return dict(list(result.items())[:limit])
    return result


# Заглушки для совместимости
async def fetch_profiles(*args, **kwargs):
    return {}

async def fetch_rejection_reasons(*args, **kwargs):
    return {}