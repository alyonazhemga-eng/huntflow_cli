"""Экспорт кандидатов, которым успешно назначена метка."""

from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from huntflow_cli.hire_tagging import HireCandidate


def export_hire_ids(candidates: list[HireCandidate], path: str | Path) -> None:
    Path(path).write_text(
        "".join(f"{candidate.applicant_id}\n" for candidate in candidates),
        encoding="utf-8",
    )


def export_hire_xlsx(candidates: list[HireCandidate], path: str | Path) -> None:
    headers = ["ID кандидата", "Фамилия", "Имя", "Дата перехода", "ID вакансий"]
    widths = [16, 22, 20, 24, 24]

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Наши сотрудники"
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(bold=True, color="FFFFFF", name="Arial", size=10)
    cell_font = Font(name="Arial", size=10)

    for column, (header, width) in enumerate(zip(headers, widths), 1):
        cell = sheet.cell(row=1, column=column, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.column_dimensions[get_column_letter(column)].width = width

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"
    sheet.row_dimensions[1].height = 28

    for row_index, candidate in enumerate(candidates, 2):
        values = [
            candidate.applicant_id,
            candidate.last_name,
            candidate.first_name,
            candidate.changed_at.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
            ", ".join(map(str, candidate.vacancy_ids)),
        ]
        for column, value in enumerate(values, 1):
            cell = sheet.cell(row=row_index, column=column, value=value)
            cell.font = cell_font
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    workbook.save(path)
