"""
huntflow-cli — точка входа Click.

Команды:
  huntflow export      — основная выгрузка кандидатов в Excel
  huntflow tag-hires   — назначить метку недавним вышедшим сотрудникам
  huntflow list-stages — показать этапы воронки
  huntflow logout      — удалить токен из Keychain
"""

import asyncio
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Optional

import click
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from huntflow_cli import auth
from huntflow_cli.export import export as to_excel
from huntflow_cli.hire_tagging import HireCandidate, find_recent_hires
from huntflow_cli.hire_export import export_hire_ids, export_hire_xlsx
from huntflow_cli.api.async_client import (
    collect_applications,
    fetch_profiles,
    fetch_rejection_reasons,
)
from huntflow_cli.api.sync_client import HFClient
from huntflow_cli.models import CandidateRow, Stage, Vacancy, STAGE_MAP

console = Console()
HIRE_VACANCY_STATES = ("OPEN", "CLOSED", "HOLD")


# ─── Helpers ──────────────────────────────────────────────────────────────

def pick_account(api: HFClient) -> dict:
    accounts = api.accounts()
    if not accounts:
        console.print("[red]Аккаунты не найдены[/red]")
        sys.exit(1)

    if len(accounts) == 1:
        console.print(f"[green]✓ Аккаунт:[/green] {accounts[0]['name']}")
        return accounts[0]

    t = Table(title="Доступные аккаунты")
    t.add_column("#", style="cyan", width=4)
    t.add_column("Название")
    t.add_column("ID", style="dim", width=8)
    for i, a in enumerate(accounts, 1):
        t.add_row(str(i), a["name"], str(a["id"]))
    console.print(t)

    idx = int(Prompt.ask("Выберите аккаунт", default="1")) - 1
    return accounts[max(0, min(idx, len(accounts) - 1))]


def pick_vacancies(
    api: HFClient,
    account_id: int,
    keyword: str,
    vacancy_states: Optional[list[str]] = None,
) -> list[Vacancy]:
    """
    Выбирает вакансии по ключевым словам или точным ID.

    - Если все значения в keyword являются числами → запрашивает каждую
      вакансию через get_vacancy (находит даже архивные).
    - Иначе — поиск по подстроке в названии, используя переданные states
      (по умолчанию OPEN и CLOSED, без HOLD/ARCHIVED).
    """
    parts = [k.strip() for k in keyword.split(",") if k.strip()]
    if not parts:
        console.print("[red]Не заданы критерии поиска вакансий[/red]")
        sys.exit(0)

    # Режим поиска по ID
    try:
        vac_ids = [int(p) for p in parts]
        # Режим поиска по ID: запрашиваем каждую вакансию отдельно
        matched = []
        not_found = []
        for vid in vac_ids:
            vac_data = api.get_vacancy(account_id, vid)
            if vac_data:
                matched.append(
                    Vacancy(
                        id=vac_data["id"],
                        position=vac_data.get("position", ""),
                        state=vac_data.get("state", ""),
                    )
                )
            else:
                not_found.append(str(vid))

        if not matched:
            console.print(f"[red]Ни одна из вакансий с ID {parts} не найдена[/red]")
            sys.exit(0)

        # Вывод найденных
        t = Table(title=f"Найдено вакансий по ID: {len(matched)}")
        t.add_column("ID", style="dim", width=8)
        t.add_column("Название", min_width=32)
        t.add_column("Статус", width=12)
        for v in matched:
            state = "[green]Открыта[/green]" if v.state == "OPEN" else "[dim]Закрыта[/dim]"
            t.add_row(str(v.id), v.position, state)
        console.print(t)

        if not_found:
            console.print(f"[yellow]⚠ Вакансии с ID {', '.join(not_found)} не найдены[/yellow]")
        return matched

    except ValueError:
        # Режим поиска по ключевым словам
        states_to_use = vacancy_states if vacancy_states else ["OPEN", "CLOSED"]
        with console.status("Загружаю вакансии..."):
            raw = api.vacancies(account_id, states=states_to_use, console=console)

        keywords = [p.lower() for p in parts]
        matched = [
            Vacancy(id=v["id"], position=v.get("position", ""), state=v.get("state", ""))
            for v in raw
            if any(kw in v.get("position", "").lower() for kw in keywords)
        ]

        if not matched:
            console.print(f"[red]Вакансии с '{keyword}' не найдены[/red]")
            sys.exit(0)

        t = Table(title=f"Найдено вакансий: {len(matched)}")
        t.add_column("#", style="cyan", width=4)
        t.add_column("ID", style="dim", width=8)
        t.add_column("Название", min_width=32)
        t.add_column("Статус", width=12)
        for i, v in enumerate(matched, 1):
            state = "[green]Открыта[/green]" if v.state == "OPEN" else "[dim]Закрыта[/dim]"
            t.add_row(str(i), str(v.id), v.position, state)
        console.print(t)

        choice = Prompt.ask("Вакансии (через запятую или 'все')", default="все")
        if choice.lower() in ("все", "all", "*"):
            return matched
        try:
            indices = [int(x.strip()) - 1 for x in choice.split(",")]
            return [matched[i] for i in indices if 0 <= i < len(matched)]
        except ValueError:
            console.print("[yellow]Некорректный ввод — беру все[/yellow]")
            return matched


def resolve_stages(
    api: HFClient, account_id: int, stage_names: list[str]
) -> tuple[list[Stage], dict[int, str]]:
    """
    Сопоставляет переданные подстроки с реальными названиями этапов в HF.
    Если API этапов недоступен, использует локальную карту STAGE_MAP.
    Один этап может совпасть с несколькими подстроками — дедупликация по ID.
    """
    with console.status("Загружаю этапы воронки..."):
        raw = api.pipeline_stages(account_id)

    if raw:
        all_stages = [
            Stage(id=s["id"], name=s.get("name", ""), type=s.get("type", ""))
            for s in raw
        ]
        console.print("[green]✓ Этапы загружены из API[/green]")
    else:
        console.print("[yellow]⚠ API этапов недоступен — использую локальную карту[/yellow]")
        all_stages = [Stage(id=sid, name=name) for sid, name in STAGE_MAP.items()]

    stage_map = {s.id: s.name for s in all_stages}

    matched: dict[int, Stage] = {}
    for name in stage_names:
        needle = name.lower()
        found = [s for s in all_stages if needle in s.name.lower()]
        if found:
            for s in found:
                matched[s.id] = s
        else:
            console.print(
                f"[yellow]⚠ Этап '{name}' не найден (используй list-stages для списка)[/yellow]"
            )

    if not matched:
        console.print("[red]Ни один этап не распознан — прерываю[/red]")
        sys.exit(1)

    names_str = ", ".join(s.name for s in matched.values())
    console.print(f"[green]✓ Этапы:[/green] {names_str}")
    return list(matched.values()), stage_map


def build_hf_link(account_id: int, vacancy_ids: set[int], stage_ids: set[int], app_id: int) -> str:
    """Прямая ссылка на карточку кандидата."""
    vac_id = next(iter(vacancy_ids), "")
    st_id = next(iter(stage_ids), "")
    if vac_id and st_id:
        return f"https://huntflow.ru/app/my/positivehr/vacancy/{vac_id}/filter/{st_id}/id/{app_id}"
    return f"https://huntflow.ru/accounts/{account_id}/applicants/{app_id}"


def build_candidate_row(
    app_id: int,
    profile: dict,
    vacancy_ids: set[int],
    stage_ids: set[int],
    vac_map: dict[int, str],
    stage_map: dict[int, str],
    rejection_reasons: dict[int, int],
    account_id: int,
    resume_data: dict | None = None,
) -> CandidateRow:
    # Компания: сначала из резюме (опыт), затем из профиля
    company = ""
    if resume_data and isinstance(resume_data, dict) and "resume" in resume_data:
        resume_content = resume_data["resume"]
        if resume_content and isinstance(resume_content, dict):
            experience = resume_content.get("experience")
            if experience:
                current = next((e for e in experience if not e.get("date_to")), experience[0])
                company = current.get("company", "")
    if not company:
        company = profile.get("company", "")
    if not company:
        # попытка извлечь из позиции (иногда там пишут компанию)
        pos = profile.get("position")
        if pos and " at " in pos:
            company = pos.split(" at ")[-1].strip()
        elif pos and "," in pos:
            company = pos.split(",")[-1].strip()

    # Образование: сначала из резюме, потом из профиля
    edu_names = []
    if resume_data and isinstance(resume_data, dict) and "resume" in resume_data:
        resume_content = resume_data["resume"]
        if resume_content and isinstance(resume_content, dict):
            edu_info = resume_content.get("education", {})
            if isinstance(edu_info, dict):
                for level in ("higher", "vocational", "elementary", "additional"):
                    for edu in edu_info.get(level, []):
                        name = edu.get("name", "").strip()
                        if name:
                            edu_names.append(name)
    if not edu_names:
        edu = profile.get("education") or {}
        if isinstance(edu, dict):
            for h in edu.get("higher", []):
                n = h.get("name", "").strip()
                if n:
                    edu_names.append(n)

    return CandidateRow(
        id=app_id,
        last_name=profile.get("last_name") or "",
        first_name=profile.get("first_name") or "",
        company=company,
        education="; ".join(edu_names[:2]),
        vacancies="; ".join(vac_map.get(v, str(v)) for v in vacancy_ids),
        stages="; ".join(stage_map.get(s, str(s)) for s in stage_ids),
        rejection_reason=(
            "; ".join(str(r) for r in rejection_reasons.values())
            if rejection_reasons else ""
        ),
        hf_link=build_hf_link(account_id, vacancy_ids, stage_ids, app_id),
    )


# ─── Commands ─────────────────────────────────────────────────────────────

@click.group()
def cli():
    """Huntflow CLI — экспорт кандидатов и автоматизация меток сотрудников."""


@cli.command(
    help="""
Экспортировать кандидатов из Huntflow в Excel по заданным вакансиям и этапам.

Поиск вакансий:
  - Если все переданные значения в --vacancy являются числами, они считаются ID вакансий.
    В этом режиме каждая вакансия запрашивается напрямую (включая архивные).
  - Иначе значения воспринимаются как ключевые слова для поиска по названию позиции.
    Можно указать несколько слов через запятую. По умолчанию поиск ведётся по
    открытым и закрытым вакансиям. Используйте --state, чтобы включить другие статусы.

Этапы:
  - --stages принимает одну или несколько подстрок, разделённых запятыми.
    Будут выбраны все этапы, в названии которых содержится любая из подстрок.
    Регистр не учитывается. Рекомендуется сначала запустить list-stages, чтобы
    увидеть точные названия.

Сбор данных:
  - Для каждой выбранной вакансии и каждого выбранного этапа собираются все кандидаты.
  - Убираются дубликаты (один кандидат мог участвовать в нескольких вакансиях).
  - Для каждого кандидата загружается полный профиль и, если доступно, первое резюме
    (для получения сведений о последнем месте работы и образовании).

Вывод:
  - Формируется Excel-файл с колонками: ID, Фамилия, Имя, Компания, Образование,
    Вакансии, Этапы, Причина отказа, Ссылка в HF.
  - Ссылка ведёт непосредственно в карточку кандидата внутри воронки.
"""
)
@click.option(
    "--vacancy", "-v",
    default="ML",
    help="🔍 Ключевые слова или ID вакансий через запятую (пример: 'ML' или '3966529,4033392').",
)
@click.option(
    "--stages", "-s",
    default="Техническое интервью,Финал,Оффер",
    help="📌 Этапы воронки через запятую (подстроки названий).",
)
@click.option(
    "--output", "-o",
    default=None,
    help="💾 Имя выходного .xlsx файла (по умолчанию генерируется автоматически).",
)
@click.option(
    "--limit", "-l",
    default=None,
    type=int,
    help="🧪 Ограничить количество кандидатов (удобно для тестов).",
)
@click.option(
    "--state",
    "vacancy_states",
    multiple=True,
    default=["OPEN", "CLOSED"],
    type=click.Choice(["OPEN", "CLOSED", "HOLD"], case_sensitive=False),
    help="📂 Состояния вакансий для поиска по ключевым словам (при ID игнорируется).",
)
@click.option(
    "--no-rejections",
    is_flag=True,
    default=False,
    help="⚡ Не загружать причины отказа (быстрее).",
)
def export(
    vacancy: str,
    stages: str,
    output: Optional[str],
    limit: Optional[int],
    vacancy_states: list[str],
    no_rejections: bool,
) -> None:
    """
    Экспортировать кандидатов из Huntflow в Excel.

    Примеры:
      huntflow export -v "ML" -s "Отказ" --limit 10
      huntflow export -v "3966529,4033392" -s "Отказ,Техническое собеседование"
      huntflow export -v "ML" --state OPEN --state HOLD
    """

    console.print(Panel.fit(
        "[bold blue]Huntflow CLI[/bold blue]  [dim]экспорт кандидатов[/dim]",
        border_style="blue",
    ))

    if limit:
        console.print(f"[yellow]⚡ Тестовый режим: не более {limit} кандидатов[/yellow]")

    # ── Setup ─────────────────────────────────────────────────────────────────
    token = auth.get_token()
    api = HFClient(token)

    account = pick_account(api)
    account_id: int = account["id"]

    selected_vacs = pick_vacancies(api, account_id, vacancy, list(vacancy_states))
    vac_map = {v.id: v.position for v in selected_vacs}

    stage_names = [s.strip() for s in stages.split(",") if s.strip()]
    selected_stages, stage_map = resolve_stages(api, account_id, stage_names)
    stage_ids = [s.id for s in selected_stages]

    console.rule()

    # Сбор кандидатов (профили и резюме загружаются внутри)
    applications = asyncio.run(
        collect_applications(
            token=token,
            account_id=account_id,
            vacancy_ids=list(vac_map),
            status_ids=stage_ids,
            limit=limit,
        )
    )

    if not applications:
        console.print("[yellow]Кандидаты не найдены[/yellow]")
        sys.exit(0)

    console.print(f"[green]✓ Уникальных кандидатов:[/green] {len(applications)}")

    # Формирование строк
    rows = sorted(
        [
            build_candidate_row(
                app_id=aid,
                profile=app.profile,
                vacancy_ids=app.vacancy_ids,
                stage_ids=app.stage_ids,
                vac_map=vac_map,
                stage_map=stage_map,
                rejection_reasons=app.rejection_reasons,
                account_id=account_id,
                resume_data=app.resume_data,
            )
            for aid, app in applications.items()
        ],
        key=lambda r: (r.last_name or "", r.first_name or ""),
    )

    # Экспорт в Excel
    if not output:
        ts = datetime.now().strftime("%Y%m%d_%H%M")
        kw = vacancy.replace(" ", "_")
        output = f"candidates_{kw}_{ts}.xlsx"
    if not output.endswith(".xlsx"):
        output += ".xlsx"

    to_excel(rows, output)

    console.print(f"\n[bold green]✅ Готово![/bold green] → [cyan]{output}[/cyan]")
    console.print(f"[dim]Экспортировано: {len(rows)} кандидатов[/dim]")


@cli.command("list-stages")
def list_stages() -> None:
    """Показать все этапы воронки найма."""
    token = auth.get_token()
    api = HFClient(token)
    account = pick_account(api)

    stages = api.pipeline_stages(account["id"])
    if stages:
        rows = [
            Stage(id=s["id"], name=s.get("name", "—"), type=s.get("type", "—"))
            for s in stages
        ]
        title = f"Этапы воронки — {account['name']} (из API)"
    else:
        rows = [Stage(id=sid, name=name) for sid, name in STAGE_MAP.items()]
        title = f"Этапы воронки — {account['name']} (локальная карта)"
        console.print("[yellow]⚠ API этапов недоступен, показываю локальную карту[/yellow]")

    t = Table(title=title)
    t.add_column("ID", style="dim", width=8)
    t.add_column("Название", min_width=30)
    t.add_column("Тип", style="dim", width=16)
    for s in rows:
        t.add_row(str(s.id), s.name, s.type or "—")
    console.print(t)
    console.print(
        '\n[dim]Используй подстроку названия в --stages, напр.: --stages "Техническое,Финальное,оффер"[/dim]'
    )


@cli.command()
def logout() -> None:
    """Удалить API токен из macOS Keychain."""
    auth.clear_token()


DEFAULT_PROFILE_WORKERS = 10


def _fetch_applicant_profile(api: HFClient, account_id: int, item: dict) -> tuple[dict | None, tuple[int, str] | None]:
    """Загружает одну полную карточку. Используется в пуле потоков."""
    try:
        applicant_id = int(item["id"])
        profile = api.get_applicant(account_id, applicant_id)
        if not isinstance(profile, dict):
            raise ValueError("API вернул некорректную карточку кандидата")
        profile.setdefault("id", applicant_id)
        for field in ("first_name", "last_name", "middle_name"):
            if not profile.get(field) and item.get(field):
                profile[field] = item[field]
        return profile, None
    except Exception as exc:
        try:
            failed_id = int(item.get("id", 0))
        except (TypeError, ValueError):
            failed_id = 0
        return None, (failed_id, str(exc))


def _print_candidate_table(
    candidates: list[HireCandidate],
    console: Console,
    *,
    title: str,
    empty_message: str,
) -> None:
    """Выводит кандидатов с ID, ФИО и временем перехода на этап."""
    if not candidates:
        console.print(f"[dim]{empty_message}[/dim]")
        return

    table = Table(title=f"{title} ({len(candidates)})")
    table.add_column("№", justify="right", style="dim", width=4)
    table.add_column("ID", style="cyan", width=12)
    table.add_column("Фамилия", min_width=18)
    table.add_column("Имя", min_width=14)
    table.add_column("Переход на этап (UTC)", style="dim")

    for index, candidate in enumerate(candidates, start=1):
        changed_at = candidate.changed_at.strftime("%Y-%m-%d %H:%M:%S")
        table.add_row(
            str(index),
            str(candidate.applicant_id),
            candidate.last_name or "—",
            candidate.first_name or "—",
            changed_at,
        )

    console.print(table)


def _print_candidate_preview(
    candidates: list[HireCandidate],
    console: Console,
) -> None:
    """Показывает точный список кандидатов, которым будет назначена метка."""
    _print_candidate_table(
        candidates,
        console,
        title="Кандидаты для назначения метки",
        empty_message="Список кандидатов для назначения пуст.",
    )


def _load_profiles_in_batches(
    api: HFClient,
    account_id: int,
    applicants: list[dict],
    console: Console,
    workers: int = DEFAULT_PROFILE_WORKERS,
) -> tuple[list[dict], list[tuple[int, str]]]:
    """Загружает карточки с непрерывным пулом ограниченного размера.

    В отличие от фиксированных партий по N карточек, следующий кандидат
    отправляется в пул сразу после освобождения любого worker. Число активных
    запросов при этом никогда не превышает workers.
    """
    if workers < 1:
        raise ValueError("workers должен быть не меньше 1")

    profiles: list[dict] = []
    errors: list[tuple[int, str]] = []
    total = len(applicants)
    if not total:
        return profiles, errors

    applicant_iter = iter(applicants)
    with console.status(
        f"Загружаю карточки: 0/{total} "
        f"(параллельно до {workers}; адаптивный лимит API)..."
    ) as status:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            pending = {}

            # Заполняем начальное окно задач.
            for _ in range(min(workers, total)):
                item = next(applicant_iter, None)
                if item is None:
                    break
                future = executor.submit(_fetch_applicant_profile, api, account_id, item)
                pending[future] = item

            processed = 0
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    pending.pop(future, None)
                    profile, error = future.result()
                    if profile is not None:
                        profiles.append(profile)
                    if error is not None:
                        errors.append(error)

                    processed += 1
                    status.update(
                        f"Загружаю карточки: {processed}/{total} "
                        f"(параллельно до {workers}; "
                        f"лимит {api.current_rps:.2f} req/s)..."
                    )

                    # Сразу подменяем завершённую задачу следующей, не ждём
                    # окончания всей партии и не оставляем worker без работы.
                    item = next(applicant_iter, None)
                    if item is not None:
                        next_future = executor.submit(
                            _fetch_applicant_profile, api, account_id, item
                        )
                        pending[next_future] = item

    return profiles, errors

@cli.command("tag-hires", context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--tag-id", "-t",
    required=False,
    type=click.IntRange(min=1),
    help="ID метки. Если не указан, CLI покажет список и попросит выбрать метку.",
)
@click.option(
    "--stage-id", "-s",
    default=154970,
    show_default=True,
    type=click.IntRange(min=1),
    help="ID этапа «Вышел на работу».",
)
@click.option(
    "--hours", "-H",
    default=24.0,
    show_default=True,
    type=click.FloatRange(min=0.01),
    help="Окно поиска в часах от момента запуска.",
)
@click.option(
    "--output", "-o",
    default=None,
    help="Файл результата: .txt (ID) или .xlsx (таблица). По умолчанию создаётся .txt.",
)
@click.option(
    "--limit", "-l",
    type=click.IntRange(min=1),
    default=None,
    help="Максимум кандидатов, которым будет назначена метка. На поиск не влияет.",
)
@click.option(
    "--scan-limit", "-n",
    type=click.IntRange(min=1),
    default=None,
    help="Проверить не более N кандидатов. Может сделать статистику неполной.",
)
@click.option(
    "--dry-run", "-d",
    is_flag=True,
    default=False,
    help="Только показать план; ничего не менять в Huntflow.",
)
@click.option(
    "--yes", "-y", "assume_yes",
    is_flag=True,
    default=False,
    help="Не спрашивать подтверждение перед назначением метки.",
)
@click.option(
    "--current-only", "-c",
    is_flag=True,
    default=False,
    help="Искать только кандидатов, которые сейчас находятся на указанном этапе.",
)
@click.option(
    "--profile-workers", "-w",
    default=DEFAULT_PROFILE_WORKERS,
    show_default=True,
    type=click.IntRange(min=1, max=64),
    help="Количество одновременно загружаемых карточек кандидатов (1–64).",
)
def tag_hires(
    tag_id: Optional[int],
    stage_id: int,
    hours: float,
    output: Optional[str],
    limit: Optional[int],
    scan_limit: Optional[int],
    dry_run: bool,
    assume_yes: bool,
    current_only: bool,
    profile_workers: int,
) -> None:
    """Найти недавние переходы на этап «Вышел на работу» и добавить выбранную метку."""
    console.print(Panel.fit(
        "[bold blue]Huntflow CLI[/bold blue]  [dim]метка новым сотрудникам[/dim]",
        border_style="blue",
    ))
    if dry_run:
        console.print("[yellow]Режим dry-run: изменения в Huntflow выполняться не будут[/yellow]")
    console.print(
        f"Параллельная загрузка карточек: [cyan]{profile_workers}[/cyan] "
        "(адаптивный лимит API: старт 8, максимум 9 запросов/сек)"
    )
    if limit:
        console.print(
            f"[yellow]Лимит назначения: не более {limit} кандидатов "
            f"(на полноту поиска не влияет)[/yellow]"
        )
    if scan_limit:
        console.print(
            f"[yellow]Лимит поиска: будет проверено не более {scan_limit} кандидатов; "
            f"статистика может быть неполной[/yellow]"
        )

    token = auth.get_token()
    api = HFClient(token, max_connections=profile_workers + 5)
    try:
        _run_tag_hires(
            api=api,
            tag_id=tag_id,
            stage_id=stage_id,
            hours=hours,
            output=output,
            limit=limit,
            scan_limit=scan_limit,
            dry_run=dry_run,
            assume_yes=assume_yes,
            current_only=current_only,
            profile_workers=profile_workers,
        )
    finally:
        api.close()


def _run_tag_hires(
    *,
    api: HFClient,
    tag_id: Optional[int],
    stage_id: int,
    hours: float,
    output: Optional[str],
    limit: Optional[int],
    scan_limit: Optional[int],
    dry_run: bool,
    assume_yes: bool,
    current_only: bool,
    profile_workers: int,
) -> None:
    account = pick_account(api)
    account_id: int = account["id"]

    stage_name = STAGE_MAP.get(stage_id, f"ID {stage_id}")
    console.print(f"Этап: [cyan]{stage_name}[/cyan] (ID {stage_id})")
    console.print(f"Окно поиска: последние [cyan]{hours:g} ч.[/cyan]")
    if current_only:
        console.print("[dim]Фильтр: кандидат сейчас находится на этом этапе[/dim]")
    else:
        console.print("[dim]Фильтр: кандидат когда-либо находился на этом этапе; дату перехода проверяем по истории[/dim]")

    # Явно перечисляем вакансии доступных состояний. В историческом поиске
    # передаём их IDs через vacancy[]; в current-only закрытые/неоткрытые
    # вакансии дополнительно проверяем через cursor API.
    try:
        with console.status("Загружаю открытые, закрытые и приостановленные вакансии..."):
            hire_vacancies = api.vacancies(
                account_id,
                states=list(HIRE_VACANCY_STATES),
                console=None,
            )
        vacancy_ids = sorted({int(vacancy["id"]) for vacancy in hire_vacancies})
        vacancy_state_counts = {
            state: sum(1 for vacancy in hire_vacancies if vacancy.get("state") == state)
            for state in HIRE_VACANCY_STATES
        }
        console.print(
            "Вакансии для поиска: "
            f"[green]{vacancy_state_counts['OPEN']} открытых[/green], "
            f"[cyan]{vacancy_state_counts['CLOSED']} закрытых[/cyan], "
            f"[yellow]{vacancy_state_counts['HOLD']} приостановленных[/yellow] "
            f"(всего {len(vacancy_ids)})"
        )
        if not vacancy_ids:
            raise click.ClickException(
                "Не найдены вакансии в состояниях OPEN, CLOSED или HOLD. Поиск остановлен."
            )

        # Для обоих режимов используем документированный v2 search_by_cursor.
        # GET /accounts/{id}/applicants не является подтверждённым v2-маршрутом
        # для текущего API; ранее он возвращал 400. Различается только флаг
        # only_current_status. Все состояния вакансий включены через vacancy[].
        with console.status("Ищу кандидатов через search_by_cursor по всем состояниям вакансий..."):
            search_items = api.applicants_by_status_cursor(
                account_id,
                stage_id,
                only_current_status=current_only,
                scan_limit=scan_limit,
                vacancy_ids=vacancy_ids,
            )
        profiles, profile_errors = _load_profiles_in_batches(
            api, account_id, search_items, console, workers=profile_workers
        )
        if current_only:
            search_source = "GET /accounts/{id}/applicants/search_by_cursor (only_current_status=true; OPEN + CLOSED + HOLD)"
        else:
            search_source = "GET /applicants/search_by_cursor (OPEN + CLOSED + HOLD vacancies)"
    except click.ClickException:
        raise
    except Exception as exc:
        console.print(f"[red]Не удалось выполнить поиск кандидатов: {exc}[/red]")
        raise click.ClickException("Запрос поиска Huntflow завершился ошибкой") from exc

    recent_candidates = find_recent_hires(profiles, stage_id, hours=hours)
    with_any_tags = [
        candidate for candidate in recent_candidates
        if candidate.tags_known and candidate.existing_tag_ids
    ]
    without_tags = [
        candidate for candidate in recent_candidates
        if candidate.tags_known and not candidate.existing_tag_ids
    ]
    unknown_tags = [candidate for candidate in recent_candidates if not candidate.tags_known]

    # 2. Сначала показываем найденную выборку и распределение по наличию меток.
    console.rule("Результат поиска")
    search_summary = Table(show_header=False, box=None, padding=(0, 1))
    search_summary.add_column("Показатель", style="dim")
    search_summary.add_column("Количество", justify="right", style="bold")
    unique_search_count = len({
        int(item["id"]) for item in search_items
        if isinstance(item, dict) and item.get("id") is not None
    })
    search_summary.add_row(f"Получено через {search_source}", str(unique_search_count))
    search_summary.add_row("Полные карточки загружены", str(len(profiles)))
    search_summary.add_row("Проверено кандидатов", str(len(profiles)))
    if scan_limit and len(search_items) >= scan_limit:
        search_summary.add_row(
            "Ограничение поиска",
            f"[yellow]достигнут --scan-limit {scan_limit}; выборка может быть неполной[/yellow]",
        )
    search_summary.add_row(f"Переход на этап за последние {hours:g} ч.", f"[cyan]{len(recent_candidates)}[/cyan]")
    search_summary.add_row("С существующими метками", f"[green]{len(with_any_tags)}[/green]")
    search_summary.add_row("Без меток", str(len(without_tags)))
    search_summary.add_row("Не удалось прочитать метки", f"[yellow]{len(unknown_tags)}[/yellow]")
    search_summary.add_row("Не удалось загрузить карточки", f"[red]{len(profile_errors)}[/red]")
    console.print(search_summary)

    if profile_errors:
        console.print("[yellow]Ошибки загрузки карточек (эти кандидаты не обрабатывались):[/yellow]")
        for applicant_id, error in profile_errors:
            console.print(f"  {applicant_id}: {error}")

    if not recent_candidates:
        console.print("[yellow]За выбранный период кандидаты не найдены. Изменений нет.[/yellow]")
        return

    # 3. После вывода статистики получаем каталог меток и предлагаем выбор.
    try:
        with console.status("Загружаю список меток организации..."):
            available_tags = api.account_tags(account_id)
    except Exception as exc:
        console.print(f"[red]Не удалось загрузить список меток: {exc}[/red]")
        raise click.ClickException("Не удалось получить справочник меток Huntflow") from exc

    tag_by_id: dict[int, dict] = {}
    for tag in available_tags:
        try:
            tag_by_id[int(tag["id"])] = tag
        except (KeyError, TypeError, ValueError):
            continue

    if not tag_by_id:
        raise click.ClickException("В организации Huntflow нет доступных меток")

    if tag_id is None:
        tag_table = Table(title="Выберите метку для кандидатов")
        tag_table.add_column("ID", style="cyan", width=10)
        tag_table.add_column("Название", min_width=24)
        for available_id, tag in sorted(
            tag_by_id.items(), key=lambda pair: str(pair[1].get("name", "")).casefold()
        ):
            tag_table.add_row(str(available_id), str(tag.get("name") or "Без названия"))
        console.print(tag_table)
        tag_id = click.prompt(
            "Введите ID метки, которую нужно добавить",
            type=click.IntRange(min=1),
        )

    selected_tag = tag_by_id.get(tag_id)
    if selected_tag is None:
        raise click.ClickException(
            f"Метка с ID {tag_id} отсутствует в справочнике меток этой организации"
        )
    selected_tag_name = str(selected_tag.get("name") or f"ID {tag_id}")

    # 4. При выбранной метке пропускаем уже размеченных; прочие метки сохраняем.
    already_has_selected_tag = [
        candidate for candidate in recent_candidates
        if candidate.tags_known and tag_id in candidate.existing_tag_ids
    ]
    cannot_safely_update = [candidate for candidate in recent_candidates if not candidate.tags_known]
    eligible = [
        candidate for candidate in recent_candidates
        if candidate.tags_known and tag_id not in candidate.existing_tag_ids
    ]
    candidates_to_process = eligible[:limit] if limit else eligible

    console.rule("Назначение метки")
    console.print(f"Выбрана метка: [cyan]{selected_tag_name}[/cyan] (ID {tag_id})")

    # Сначала показываем кандидатов, которых не нужно менять: целевая метка
    # у них уже есть. Этот список не ограничивается --limit, поскольку все
    # такие кандидаты в любом случае будут пропущены.
    console.print(
        f"Уже имеют эту метку — пропуск: "
        f"[yellow]{len(already_has_selected_tag)}[/yellow]"
    )
    _print_candidate_table(
        already_has_selected_tag,
        console,
        title="Кандидаты с уже установленной меткой — будут пропущены",
        empty_message="Таких кандидатов нет.",
    )

    console.print(f"Нужно добавить метку: [bold green]{len(eligible)}[/bold green]")
    if limit and len(eligible) > limit:
        console.print(
            f"В этом запуске по --limit будут обработаны "
            f"[bold]{len(candidates_to_process)}[/bold] из {len(eligible)} кандидатов."
        )
    if cannot_safely_update:
        console.print(
            f"[yellow]Пропущено из-за неизвестного списка существующих меток: "
            f"{len(cannot_safely_update)}[/yellow]"
        )

    # Показываем точный список кандидатов, которым метка будет назначена
    # после подтверждения. В dry-run он также отображается.
    _print_candidate_preview(candidates_to_process, console)

    if dry_run:
        console.print(f"[bold]Кандидатов к назначению (dry-run): {len(candidates_to_process)}[/bold]")
        return

    if not candidates_to_process:
        console.print("[yellow]Нет кандидатов, которым нужно добавить выбранную метку.[/yellow]")
    elif not assume_yes and not click.confirm(
        f"Добавить метку «{selected_tag_name}» {len(candidates_to_process)} кандидатам?",
        default=False,
    ):
        console.print("[yellow]Операция отменена. Изменений в Huntflow нет.[/yellow]")
        return

    applied: list[HireCandidate] = []
    failed: list[tuple[HireCandidate, str]] = []
    for candidate in candidates_to_process:
        # Endpoint POST /applicants/{id}/tags заменяет весь список. Поэтому
        # объединяем текущие ID меток с выбранной, чтобы остальные сохранить.
        full_tag_ids = sorted(set(candidate.existing_tag_ids) | {tag_id})
        try:
            api.set_applicant_tags(account_id, candidate.applicant_id, full_tag_ids)
            applied.append(candidate)
            full_name = f"{candidate.last_name} {candidate.first_name}".strip()
            console.print(f"[green]✓[/green] {candidate.applicant_id} {full_name}")
        except Exception as exc:
            failed.append((candidate, str(exc)))
            console.print(f"[red]✗ {candidate.applicant_id}: {exc}[/red]")

    console.rule("Итог")
    summary = Table(show_header=False, box=None, padding=(0, 1))
    summary.add_column("Показатель", style="dim")
    summary.add_column("Значение", justify="right", style="bold")
    summary.add_row("Подходящих за период", str(len(recent_candidates)))
    summary.add_row("Существовали любые метки", str(len(with_any_tags)))
    summary.add_row("Без меток до обработки", str(len(without_tags)))
    summary.add_row("Уже имели выбранную метку", str(len(already_has_selected_tag)))
    summary.add_row("Успешно добавлена метка", f"[green]{len(applied)}[/green]")
    summary.add_row("Ошибки назначения", f"[red]{len(failed)}[/red]")
    summary.add_row("Неизвестные существующие метки", str(len(cannot_safely_update)))
    summary.add_row("Ошибки загрузки карточек", str(len(profile_errors)))
    if scan_limit and len(search_items) >= scan_limit:
        summary.add_row("Ограничение сканирования", f"--scan-limit {scan_limit}")
    console.print(summary)

    if failed:
        console.print("\n[yellow]Кандидаты с ошибками назначения:[/yellow]")
        for candidate, error in failed:
            console.print(f"  {candidate.applicant_id}: {error}")

    if not output:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output = f"tagged_hires_{timestamp}.txt"
    suffix = Path(output).suffix.lower()
    if not suffix:
        output += ".txt"
        suffix = ".txt"
    if suffix not in {".txt", ".xlsx"}:
        raise click.BadParameter("Поддерживаются только форматы .txt и .xlsx", param_hint="--output")

    try:
        if suffix == ".xlsx":
            export_hire_xlsx(applied, output)
        else:
            export_hire_ids(applied, output)
    except Exception as exc:
        console.print(f"[red]Не удалось сохранить файл {output}: {exc}[/red]")
        raise click.ClickException("Ошибка экспорта результата") from exc

    console.print(f"\n[green]Файл результата:[/green] [cyan]{output}[/cyan]")
    console.print("[dim]В файл включены только кандидаты, которым выбранная метка успешно назначена в этом запуске.[/dim]")

