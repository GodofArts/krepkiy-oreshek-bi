"""Экспорт SQL-витрин «Крепкий Орешек» (2015–2023) в многолистовой Excel-отчёт без персональных данных."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
DEFAULT_REPORT_PATH = PROJECT_DIR / "output" / "krepkiy_oreshek_analytics.xlsx"

SHEETS = [
    ("Годовая сводка", "SELECT * FROM v_yearly_kpi"),
    ("Помесячно", "SELECT * FROM v_monthly_kpi"),
    ("Предоплата", "SELECT * FROM v_prepayment_yearly"),
    ("Клиенты B2C-B2B", "SELECT * FROM v_client_summary"),
    ("Клиенты по годам", "SELECT * FROM v_client_yearly"),
    ("Серии дверей", "SELECT * FROM v_product_doors"),
    ("Отделки", "SELECT * FROM v_product_finishes"),
    ("Замки", "SELECT * FROM v_product_locks"),
    ("Районы и самовывоз", "SELECT * FROM v_geography_districts"),
    ("Улицы Череповца", "SELECT * FROM v_geography_streets LIMIT 50"),
    ("Качество данных", "SELECT * FROM v_dq_summary"),
    ("Сверка с сырым Excel", "SELECT * FROM v_reconciliation"),
    ("Аудит дублей", "SELECT * FROM v_duplicates_audit"),
]

HEADER_FILL = PatternFill(start_color="2B214A", end_color="2B214A", fill_type="solid")
HEADER_FONT = Font(bold=True, color="FFFFFF")


def export_analytics_workbook(
    db_path: Path = DEFAULT_DB_PATH,
    output_path: Path = DEFAULT_REPORT_PATH,
) -> Path:
    if not db_path.exists():
        raise FileNotFoundError(f"База данных не найдена: {db_path}. Сначала запустите etl.py.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    wb = Workbook()
    wb.remove(wb.active)

    try:
        for title, query in SHEETS:
            ws = wb.create_sheet(title=title)
            cur = conn.execute(query)
            headers = [desc[0] for desc in cur.description]
            rows = cur.fetchall()

            ws.append(headers)
            for col_idx in range(1, len(headers) + 1):
                cell = ws.cell(row=1, column=col_idx)
                cell.fill = HEADER_FILL
                cell.font = HEADER_FONT
                cell.alignment = Alignment(horizontal="center", vertical="center")

            for row in rows:
                ws.append(list(row))

            # Автоподбор ширины столбцов и закрепление шапки
            ws.freeze_panes = "A2"
            for col_idx, header in enumerate(headers, start=1):
                max_len = len(str(header))
                for row in rows[:200]:
                    val = row[col_idx - 1]
                    if val is not None:
                        max_len = max(max_len, len(str(val)))
                ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 4, 38)
    finally:
        conn.close()

    wb.save(output_path)
    return output_path


def main() -> None:
    db = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DB_PATH
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_REPORT_PATH
    path = export_analytics_workbook(db, out)
    print(f"Аналитический Excel-отчёт создан: {path}")


if __name__ == "__main__":
    main()
