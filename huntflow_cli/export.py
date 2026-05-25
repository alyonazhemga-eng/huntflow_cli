import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from huntflow_cli.models import CandidateRow

_HEADERS = [
    "ID", "Фамилия", "Имя", "Компания", "Образование",
    "Вакансии", "Этапы", "Причина отказа", "Ссылка в HF",
]
_COL_WIDTHS = [10, 20, 18, 25, 30, 35, 25, 30, 55]

_HDR_FILL  = PatternFill("solid", start_color="1F4E79")
_HDR_FONT  = Font(bold=True, color="FFFFFF", name="Arial", size=10)
_ALT_FILL  = PatternFill("solid", start_color="EBF3FB")
_LNK_FONT  = Font(color="0563C1", underline="single", name="Arial", size=10)
_TXT_FONT  = Font(name="Arial", size=10)


def export(rows: list[CandidateRow], path: str) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Кандидаты"

    # ── Header row ────────────────────────────────────────────────────────────
    for col, (h, w) in enumerate(zip(_HEADERS, _COL_WIDTHS), 1):
        c = ws.cell(row=1, column=col, value=h)
        c.fill = _HDR_FILL
        c.font = _HDR_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col)].width = w

    ws.row_dimensions[1].height = 28
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_HEADERS))}1"

    # ── Data rows ─────────────────────────────────────────────────────────────
    for ri, row in enumerate(rows, 2):
        values = [
            row.id, row.last_name, row.first_name, row.company,
            row.education, row.vacancies, row.stages,
            row.rejection_reason, row.hf_link,
        ]
        use_alt = ri % 2 == 0

        for col, val in enumerate(values, 1):
            c = ws.cell(row=ri, column=col, value=val)
            c.alignment = Alignment(vertical="top", wrap_text=True)

            if col == 9 and val:          # ссылка в HF — кликабельная
                c.hyperlink = val
                c.font = _LNK_FONT
                c.style = 'Hyperlink'
            else:
                c.font = _TXT_FONT

            if use_alt:
                c.fill = _ALT_FILL

    wb.save(path)
