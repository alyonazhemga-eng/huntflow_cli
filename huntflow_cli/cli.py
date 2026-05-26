"""
huntflow-cli — точка входа Click.

Команды:
  huntflow export      — основная выгрузка кандидатов в Excel
  huntflow list-stages — показать этапы воронки
  huntflow logout      — удалить токен из Keychain
"""

import asyncio
import sys
from datetime import datetime
from typing import Optional

import click
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from huntflow_cli import auth
from huntflow_cli.export import export as to_excel
from huntflow_cli.api.async_client import (
    collect_applications,
    fetch_profiles,
    fetch_rejection_reasons,
)
from huntflow_cli.api.sync_client import HFClient
from huntflow_cli.models import CandidateRow, Stage, Vacancy, STAGE_MAP

console = Console()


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
    """Huntflow CLI — экспорт кандидатов по этапам воронки."""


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
    show_default=True,
    help="Ключевые слова или ID вакансий через запятую. Примеры: 'ML' или '3966529,4033392'.",
)
@click.option(
    "--stages", "-s",
    default="Техническое интервью,Финал,Оффер",
    show_default=True,
    help="Этапы воронки через запятую (подстроки названий).",
)
@click.option(
    "--output", "-o",
    default=None,
    help="Имя выходного .xlsx файла (по умолчанию генерируется автоматически).",
)
@click.option(
    "--limit", "-l",
    default=None,
    type=int,
    help="Ограничить количество кандидатов (удобно для тестов).",
)
@click.option(
    "--state",
    "vacancy_states",
    multiple=True,
    default=["OPEN", "CLOSED"],
    show_default=True,
    type=click.Choice(["OPEN", "CLOSED", "HOLD"], case_sensitive=False),
    help="Состояния вакансий для поиска по ключевым словам. При поиске по ID игнорируется.",
)
@click.option(
    "--no-rejections",
    is_flag=True,
    default=False,
    help="Не загружать причины отказа (ускоряет выполнение).",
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