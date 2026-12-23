"""Экспорт SQL-витрин «Крепкий Орешек» в «говорящий» Excel-отчёт без персональных данных.

Соответствует стандартам xlsx/SKILL.md (живые формулы =SUM/=IFERROR, Arial, форматы ₽/%)
и talking-analytics-zlab (титульный лист с выводами, таблицы без вертикальных линий, 3 встроенных графика).
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import dashboard

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
DEFAULT_REPORT_PATH = PROJECT_DIR / "output" / "krepkiy_oreshek_analytics.xlsx"

SHEETS = [
    ("Годовая сводка", "SELECT * FROM v_yearly_kpi"),
    ("Каналы и ИП-ООО", "SELECT year, channel_label, legal_entity, entity_names, client_type, orders_count, items_count, units_count, unique_clients, gross_revenue, avg_order_check, total_prepay, est_tax_rate_pct, est_tax_rub, est_net_after_tax FROM v_entity_channel_kpi"),
    ("Условия оплаты", "SELECT year, payment_channel, terms_label, status_label, orders_count, items_count, total_revenue, total_prepay, share_of_year_revenue_pct FROM v_payment_terms_summary"),
    ("Резерв договоров", "SELECT year, payment_channel, contract_num, reason_label, status_label, order_date, override_amount, note, updated_at FROM v_reserved_contracts"),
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

# Русские заголовки и типы числовых форматов (pct_raw = число вида 64.7 -> 0.0"%")
COL_SPEC: dict[str, tuple[str, str]] = {
    "year": ("Год", "id"),
    "month": ("Месяц", "id"),
    "year_month": ("Год-Месяц", "id"),
    "months_covered": ("Мес. в базе", "int"),
    "is_partial_year": ("Неполный год", "int"),
    "raw_non_empty_rows": ("Сырых строк", "int"),
    "subtotal_rows": ("Строк итогов", "int"),
    "note_rows": ("Заметок", "int"),
    "exact_duplicate_rows": ("Дублей", "int"),
    "clean_items": ("Дверей (чист.)", "int"),
    "items_count": ("Дверей", "int"),
    "orders_count": ("Договоров", "int"),
    "total_orders": ("Договоров", "int"),
    "unique_clients": ("Клиентов", "int"),
    "active_clients": ("Активных клиентов", "int"),
    "new_clients": ("Новых клиентов", "int"),
    "returning_clients": ("Повторных клиентов", "int"),
    "repeat_clients": ("Повторных клиентов", "int"),
    "returning_share_pct": ("Доля повторных", "pct_raw"),
    "repeat_rate_pct": ("Повторность", "pct_raw"),
    "b2b_orders": ("Заказов B2B", "int"),
    "b2c_orders": ("Заказов B2C", "int"),
    "total_revenue": ("Выручка", "rub"),
    "avg_order_check": ("Средний чек", "rub"),
    "weighted_avg_order_check": ("Взвеш. ср. чек", "rub"),
    "avg_item_price": ("Средняя цена двери", "rub"),
    "avg_price": ("Средняя цена", "rub"),
    "avg_ltv": ("Средний LTV", "rub"),
    "avg_lead_days": ("Срок изготовл. (дн.)", "dec"),
    "duplicate_revenue_excluded": ("Отсечено дублей", "rub"),
    "orders_with_prepay": ("Заказов с авансом", "int"),
    "prepay_coverage_pct": ("Покрытие авансом", "pct_raw"),
    "revenue_with_prepay": ("Выручка с авансом", "rub"),
    "total_prepay": ("Сумма авансов", "rub"),
    "avg_prepay_share_pct": ("Доля предоплаты", "pct_raw"),
    "prepay_share_pct": ("Доля предоплаты", "pct_raw"),
    "prepay_of_all_revenue_pct": ("Аванс от всей выр.", "pct_raw"),
    "prepay_gt_order_anomalies": ("Аванс > суммы", "int"),
    "client_type": ("Сегмент", "text"),
    "door_series": ("Серия двери", "text"),
    "share_pct": ("Доля", "pct_raw"),
    "fireproof_cnt": ("Противопожарных", "int"),
    "thermo_cnt": ("Терморазрыв", "int"),
    "side": ("Сторона", "text"),
    "finish_group": ("Группа отделки", "text"),
    "lock_brand": ("Бренд замка", "text"),
    "with_closer_cnt": ("С доводчиком", "int"),
    "closer_share_pct": ("Доля доводчиков", "pct_raw"),
    "district": ("Район", "text"),
    "delivery_mode": ("Формат доставки", "text"),
    "street": ("Улица", "text"),
    "naive_raw_sum_with_subtotals_and_dups": ("Наивная сумма Excel", "rub"),
    "excluded_subtotals_sum": ("Отсечено итогов", "rub"),
    "excluded_exact_dups_sum": ("Отсечено дублей", "rub"),
    "clean_ssot_revenue": ("Чистая выручка SSOT", "rub"),
    "issue_code": ("Код проблемы", "text"),
    "severity": ("Важность", "text"),
    "occurrences": ("Случаев", "int"),
    "years_affected": ("Лет затронуто", "int"),
    "first_year": ("Первый год", "id"),
    "last_year": ("Последний год", "id"),
    "source_file": ("Исходный файл", "text"),
    "excel_row": ("Строка Excel", "int"),
    "order_date": ("Дата заказа", "id"),
    "contract_norm": ("Договор", "text"),
    "amount_rub": ("Сумма", "rub"),
    "prepay_rub": ("Предоплата", "rub"),
    "duplicate_of_row": ("Дубль строки", "int"),
    "cash_revenue": ("НАЛ (вкл. в кассу)", "rub"),
    "direct_cashbox_revenue": ("В кассу (Сашин заказ)", "rub"),
    "cashless_revenue": ("БЕЗНАЛ", "rub"),
    "data_scope": ("Охват данных", "text"),
    "is_comparable_yoy": ("Сопоставим YoY", "int"),
    "comparability_note": ("Сопоставимость", "text"),
    "payment_channel": ("Канал", "text"),
    "channel_label": ("Канал оплаты", "text"),
    "legal_entity": ("Наше юрлицо", "text"),
    "entity_names": ("Юрлица группы", "text"),
    "units_count": ("Штук (с множ.)", "int"),
    "gross_revenue": ("Валовая выручка", "rub"),
    "est_tax_rate_pct": ("Ставка налога*", "pct_raw"),
    "est_tax_rub": ("Оценка налога*", "rub"),
    "est_net_after_tax": ("После налога*", "rub"),
    "terms_label": ("Условия оплаты", "text"),
    "status_label": ("Статус", "text"),
    "share_of_year_revenue_pct": ("Доля года", "pct_raw"),
    "contract_num": ("№ договора", "id"),
    "reason_label": ("Причина резерва", "text"),
    "override_amount": ("Внесённая сумма", "rub"),
    "note": ("Пояснение", "text"),
    "updated_at": ("Обновлено", "text"),
}

# Какие листы и колонки получают живую строку «Итого» (=SUM / =IFERROR)
TOTAL_SUM_COLS: dict[str, set[str]] = {
    "Годовая сводка": {
        "raw_non_empty_rows", "subtotal_rows", "exact_duplicate_rows", "clean_items",
        "orders_count", "b2b_orders", "b2c_orders", "total_revenue", "duplicate_revenue_excluded",
        "cash_revenue", "direct_cashbox_revenue", "cashless_revenue",
    },
    "Каналы и ИП-ООО": {"orders_count", "items_count", "units_count", "gross_revenue", "total_prepay", "est_tax_rub", "est_net_after_tax"},
    "Условия оплаты": {"orders_count", "items_count", "total_revenue", "total_prepay"},
    "Предоплата": {"total_orders", "orders_with_prepay", "total_revenue", "revenue_with_prepay", "total_prepay", "prepay_gt_order_anomalies"},
    "Клиенты B2C-B2B": {"unique_clients", "repeat_clients", "total_orders", "total_revenue"},
    "Серии дверей": {"items_count", "total_revenue", "fireproof_cnt", "thermo_cnt"},
    "Замки": {"items_count", "with_closer_cnt", "total_revenue"},
    "Районы и самовывоз": {"items_count", "total_revenue"},
    "Сверка с сырым Excel": {
        "naive_raw_sum_with_subtotals_and_dups", "excluded_subtotals_sum", "excluded_exact_dups_sum", "clean_ssot_revenue",
    },
}

# Палитра и стили zlab-princeton (Arial, стальной синий, 0 вертикальных линий)
FONT_TITLE = Font(name="Arial", size=14, bold=True, color="101828")
FONT_SECTION = Font(name="Arial", size=11, bold=True, color="1B365D")
FONT_SUB = Font(name="Arial", size=9, italic=True, color="475467")
FONT_HEADER = Font(name="Arial", size=10, bold=True, color="FFFFFF")
FONT_BODY = Font(name="Arial", size=10, color="101828")
FONT_BOLD = Font(name="Arial", size=10, bold=True, color="101828")

FILL_HEADER = PatternFill(start_color="1B365D", end_color="1B365D", fill_type="solid")
FILL_TOTAL = PatternFill(start_color="EDF1F7", end_color="EDF1F7", fill_type="solid")
FILL_SOFT = PatternFill(start_color="F5F7FA", end_color="F5F7FA", fill_type="solid")
FILL_WARN = PatternFill(start_color="FFFAEB", end_color="FFFAEB", fill_type="solid")

SIDE_THIN = Side(style="thin", color="D5DDE8")
SIDE_STRONG = Side(style="medium", color="1B365D")
BORDER_HEADER = Border(bottom=SIDE_STRONG)
BORDER_ROW = Border(bottom=SIDE_THIN)
BORDER_TOTAL = Border(top=SIDE_STRONG, bottom=SIDE_STRONG)

NUM_FORMATS = {
    "rub": '#,##0 "₽"',
    "int": "#,##0",
    "dec": "0.0",
    "pct_raw": '0.0"%"',
    "pct_ratio": "0.0%",
}


def _apply_number_format(cell: Any, col_type: str) -> None:
    fmt = NUM_FORMATS.get(col_type)
    if fmt:
        cell.number_format = fmt
    if col_type in ("rub", "int", "dec", "pct_raw", "pct_ratio"):
        cell.alignment = Alignment(horizontal="right", vertical="center")
    elif col_type == "id":
        cell.alignment = Alignment(horizontal="center", vertical="center")
    else:
        cell.alignment = Alignment(horizontal="left", vertical="center")


def _write_data_sheet(wb: Workbook, title: str, headers: list[str], rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    ws = wb.create_sheet(title=title)
    ws.views.sheetView[0].showGridLines = True

    ru_headers = [COL_SPEC.get(h, (h, "text"))[0] for h in headers]
    col_types = [COL_SPEC.get(h, (h, "text"))[1] for h in headers]
    ws.append(ru_headers)
    ws.row_dimensions[1].height = 24

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = FILL_HEADER
        cell.font = FONT_HEADER
        cell.border = BORDER_HEADER
        cell.alignment = Alignment(
            horizontal="right" if col_types[col_idx - 1] in ("rub", "int", "dec", "pct_raw") else "left",
            vertical="center",
            wrap_text=True,
        )

    for row in rows:
        ws.append(list(row))

    last_data_row = 1 + len(rows)
    for r_idx in range(2, last_data_row + 1):
        ws.row_dimensions[r_idx].height = 19
        for c_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.font = FONT_BODY
            cell.border = BORDER_ROW
            _apply_number_format(cell, col_types[c_idx - 1])

    # Живая итоговая строка (=SUM / =IFERROR) для ключевых листов
    total_row_idx = None
    if rows and title in TOTAL_SUM_COLS:
        total_row_idx = last_data_row + 1
        ws.row_dimensions[total_row_idx].height = 22
        sum_cols = TOTAL_SUM_COLS[title]
        col_index_by_name = {h: i + 1 for i, h in enumerate(headers)}

        for c_idx, col_name in enumerate(headers, start=1):
            cell = ws.cell(row=total_row_idx, column=c_idx)
            cell.fill = FILL_TOTAL
            cell.font = FONT_BOLD
            cell.border = BORDER_TOTAL
            col_letter = get_column_letter(c_idx)

            if c_idx == 1:
                cell.value = "Итого"
                cell.alignment = Alignment(horizontal="left", vertical="center")
            elif col_name in sum_cols:
                cell.value = f"=SUM({col_letter}2:{col_letter}{last_data_row})"
                _apply_number_format(cell, col_types[c_idx - 1])
            elif col_name == "avg_order_check" and "total_revenue" in col_index_by_name and "orders_count" in col_index_by_name:
                rev_l = get_column_letter(col_index_by_name["total_revenue"])
                ord_l = get_column_letter(col_index_by_name["orders_count"])
                cell.value = f"=IFERROR({rev_l}{total_row_idx}/{ord_l}{total_row_idx},0)"
                _apply_number_format(cell, "rub")
            elif col_name == "weighted_avg_order_check" and "total_revenue" in col_index_by_name and "total_orders" in col_index_by_name:
                rev_l = get_column_letter(col_index_by_name["total_revenue"])
                ord_l = get_column_letter(col_index_by_name["total_orders"])
                cell.value = f"=IFERROR({rev_l}{total_row_idx}/{ord_l}{total_row_idx},0)"
                _apply_number_format(cell, "rub")
            elif col_name == "avg_prepay_share_pct" and "total_prepay" in col_index_by_name and "revenue_with_prepay" in col_index_by_name:
                prep_l = get_column_letter(col_index_by_name["total_prepay"])
                revp_l = get_column_letter(col_index_by_name["revenue_with_prepay"])
                cell.value = f"=IFERROR(100*{prep_l}{total_row_idx}/{revp_l}{total_row_idx},0)"
                _apply_number_format(cell, "pct_raw")
            elif col_name == "repeat_rate_pct" and "repeat_clients" in col_index_by_name and "unique_clients" in col_index_by_name:
                rep_l = get_column_letter(col_index_by_name["repeat_clients"])
                cli_l = get_column_letter(col_index_by_name["unique_clients"])
                cell.value = f"=IFERROR(100*{rep_l}{total_row_idx}/{cli_l}{total_row_idx},0)"
                _apply_number_format(cell, "pct_raw")

    ws.freeze_panes = "A2"
    for c_idx, ru_h in enumerate(ru_headers, start=1):
        max_len = len(str(ru_h))
        for row in rows[:200]:
            val = row[c_idx - 1]
            if val is not None:
                max_len = max(max_len, len(str(val)) + 3)
        ws.column_dimensions[get_column_letter(c_idx)].width = min(max(max_len + 4, 13), 38)

    return {
        "headers": headers,
        "last_data_row": last_data_row,
        "total_row": total_row_idx,
        "row_count": len(rows),
    }


def _build_executive_summary_sheet(
    wb: Workbook,
    overview: dict[str, Any],
    sheet_meta: dict[str, dict[str, Any]],
) -> None:
    ws = wb.create_sheet(title="Сводка для руководителя", index=0)
    ws.views.sheetView[0].showGridLines = False

    ins = overview.get("insights") or {}
    period_label = (ins.get("period") or {}).get("label") or ""
    tp = ins.get("trust_passport") or {}

    ws["A1"] = f"Крепкий Орешек · Управленческая сводка ({period_label})"
    ws["A1"].font = FONT_TITLE
    ws.row_dimensions[1].height = 26

    ws["A2"] = (
        f"Паспорт доверия: {tp.get('source', 'SQLite SSOT')} · Срез: {tp.get('generated_at', '')} · "
        f"{tp.get('partial_note', '')} · {tp.get('privacy_status', '0% ПДн')}"
    )
    ws["A2"].font = FONT_SUB
    ws.row_dimensions[2].height = 18

    # Блок 1: KPI на живых Excel-формулах (никаких хардкод-сумм!)
    ws["A4"] = "Ключевые показатели (живые формулы по витринам)"
    ws["A4"].font = FONT_SECTION
    ws.row_dimensions[4].height = 22

    for col_idx, header in enumerate(("Показатель", "Значение", "Комментарий"), start=1):
        c = ws.cell(row=5, column=col_idx, value=header)
        c.fill = FILL_HEADER
        c.font = FONT_HEADER
        c.border = BORDER_HEADER
        c.alignment = Alignment(horizontal="right" if col_idx == 2 else "left", vertical="center")
    ws.row_dimensions[5].height = 22

    y_meta = sheet_meta.get("Годовая сводка", {})
    c_meta = sheet_meta.get("Клиенты B2C-B2B", {})
    p_meta = sheet_meta.get("Предоплата", {})
    r_meta = sheet_meta.get("Сверка с сырым Excel", {})

    y_end = max(2, int(y_meta.get("last_data_row", 2)))
    c_end = max(2, int(c_meta.get("last_data_row", 2)))
    p_end = max(2, int(p_meta.get("last_data_row", 2)))
    r_end = max(2, int(r_meta.get("last_data_row", 2)))

    y_cols = {h: get_column_letter(i + 1) for i, h in enumerate(y_meta.get("headers", []))}
    c_cols = {h: get_column_letter(i + 1) for i, h in enumerate(c_meta.get("headers", []))}
    p_cols = {h: get_column_letter(i + 1) for i, h in enumerate(p_meta.get("headers", []))}
    r_cols = {h: get_column_letter(i + 1) for i, h in enumerate(r_meta.get("headers", []))}

    rev_col = y_cols.get("total_revenue", "L")
    ord_col = y_cols.get("orders_count", "H")
    itm_col = y_cols.get("clean_items", "G")
    cli_col = c_cols.get("unique_clients", "B")
    rep_col = c_cols.get("repeat_clients", "C")
    prp_col = p_cols.get("total_prepay", "G")
    prp_rev_col = p_cols.get("revenue_with_prepay", "F")
    sub_col = r_cols.get("excluded_subtotals_sum", "C")
    dup_col = r_cols.get("excluded_exact_dups_sum", "D")

    comp = ins.get("comparable_yoy") or {}
    comp_note = (
        f"Сопоставимо ({comp['label']}): {'+' if (comp.get('delta_pct') or 0) > 0 else ''}{comp.get('delta_pct')}%"
        if comp.get("delta_pct") is not None
        else f"Период {period_label}"
    )

    kpi_rows = [
        ("Чистая выручка (SSOT)", f"=SUM('Годовая сводка'!{rev_col}2:{rev_col}{y_end})", "rub", comp_note),
        ("Всего договоров (заказов)", f"=SUM('Годовая сводка'!{ord_col}2:{ord_col}{y_end})", "int", "Многодверные заказы объединены"),
        ("Всего позиций дверей", f"=SUM('Годовая сводка'!{itm_col}2:{itm_col}{y_end})", "int", "Без итогов Excel и полных дублей"),
        ("Взвешенный средний чек договора", "=IFERROR(B6/B7,0)", "rub", "Выручка / договоры (не среднее средних)"),
        ("Уникальных заказчиков", f"=SUM('Клиенты B2C-B2B'!{cli_col}2:{cli_col}{c_end})", "int", "B2C + B2B без ПДн"),
        ("Доля повторных клиентов", f"=IFERROR(SUM('Клиенты B2C-B2B'!{rep_col}2:{rep_col}{c_end})/B10,0)", "pct_ratio", "Заказчики с ≥ 2 договорами"),
        ("Средняя доля предоплаты", f"=IFERROR(SUM('Предоплата'!{prp_col}2:{prp_col}{p_end})/SUM('Предоплата'!{prp_rev_col}2:{prp_rev_col}{p_end}),0)", "pct_ratio", "По договорам с указанным авансом"),
        ("Отсечено мусора (итоги + дубли)", f"=SUM('Сверка с сырым Excel'!{sub_col}2:{sub_col}{r_end})+SUM('Сверка с сырым Excel'!{dup_col}2:{dup_col}{r_end})", "rub", "Защита от двойного счёта Excel"),
    ]

    for idx, (label, formula, fmt_key, note) in enumerate(kpi_rows, start=6):
        ws.row_dimensions[idx].height = 20
        c1 = ws.cell(row=idx, column=1, value=label)
        c2 = ws.cell(row=idx, column=2, value=formula)
        c3 = ws.cell(row=idx, column=3, value=note)
        c1.font = FONT_BODY
        c2.font = FONT_BOLD
        c3.font = FONT_SUB
        for c in (c1, c2, c3):
            c.border = BORDER_ROW
        c1.alignment = Alignment(horizontal="left", vertical="center")
        c3.alignment = Alignment(horizontal="left", vertical="center")
        _apply_number_format(c2, fmt_key)

    # Блок 2: Главные выводы и предупреждения
    row_ptr = 15
    ws.cell(row=row_ptr, column=1, value="Главные управленческие выводы").font = FONT_SECTION
    ws.row_dimensions[row_ptr].height = 22
    row_ptr += 1

    for item in ins.get("executive_takeaways") or []:
        ws.merge_cells(start_row=row_ptr, start_column=1, end_row=row_ptr, end_column=3)
        cell = ws.cell(row=row_ptr, column=1, value=f"• {item['tag']}: {item['text']}")
        cell.font = FONT_BODY
        cell.fill = FILL_SOFT
        cell.border = BORDER_ROW
        cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.row_dimensions[row_ptr].height = 30
        row_ptr += 1

    warnings = ins.get("data_warnings") or []
    if warnings:
        row_ptr += 1
        ws.cell(row=row_ptr, column=1, value="Оговорки качества данных").font = FONT_SECTION
        ws.row_dimensions[row_ptr].height = 22
        row_ptr += 1
        for w_text in warnings:
            ws.merge_cells(start_row=row_ptr, start_column=1, end_row=row_ptr, end_column=3)
            cell = ws.cell(row=row_ptr, column=1, value=f"! {w_text}")
            cell.font = FONT_BODY
            cell.fill = FILL_WARN
            cell.border = BORDER_ROW
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            ws.row_dimensions[row_ptr].height = 28
            row_ptr += 1

    # Блок 3: Проверенные гипотезы
    hypos = ins.get("hypotheses") or []
    if hypos:
        row_ptr += 1
        ws.cell(row=row_ptr, column=1, value="Паттерны и проверенные гипотезы (SQLite SSOT)").font = FONT_SECTION
        ws.row_dimensions[row_ptr].height = 22
        row_ptr += 1
        for col_idx, h_lbl in enumerate(("Гипотеза", "Вердикт", "Факты из SQL"), start=1):
            c = ws.cell(row=row_ptr, column=col_idx, value=h_lbl)
            c.fill = FILL_HEADER
            c.font = FONT_HEADER
            c.border = BORDER_HEADER
        ws.row_dimensions[row_ptr].height = 22
        row_ptr += 1
        for h in hypos:
            c1 = ws.cell(row=row_ptr, column=1, value=h.get("hypothesis", ""))
            c2 = ws.cell(row=row_ptr, column=2, value=h.get("verdict", ""))
            c3 = ws.cell(row=row_ptr, column=3, value=h.get("evidence", ""))
            for c in (c1, c2, c3):
                c.font = FONT_BODY
                c.border = BORDER_ROW
                c.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            c2.font = FONT_BOLD
            ws.row_dimensions[row_ptr].height = 44
            row_ptr += 1

    ws.column_dimensions["A"].width = 36
    ws.column_dimensions["B"].width = 24
    ws.column_dimensions["C"].width = 56

    # Блок 4: 3 встроенных «говорящих» графика справа (колонка E)
    ct = ins.get("chart_titles") or {}

    # График 1: Выручка по годам
    if y_meta.get("row_count", 0) >= 1 and "total_revenue" in y_meta.get("headers", []):
        ws_y = wb["Годовая сводка"]
        rev_idx = y_meta["headers"].index("total_revenue") + 1
        bar1 = BarChart()
        bar1.type = "col"
        bar1.style = 10
        bar1.legend = None
        bar1.title = (ct.get("yearly") or {}).get("title", "Выручка по годам (SSOT)")[:120]
        bar1.y_axis.title = "Выручка, ₽"
        bar1.x_axis.title = "Год"
        bar1.width = 18
        bar1.height = 9.5
        data_ref = Reference(ws_y, min_col=rev_idx, min_row=1, max_row=y_end)
        cats_ref = Reference(ws_y, min_col=1, min_row=2, max_row=y_end)
        bar1.add_data(data_ref, titles_from_data=True)
        bar1.set_categories(cats_ref)
        if bar1.series:
            bar1.series[0].graphicalProperties.solidFill = "1B76D2"
        ws.add_chart(bar1, "E4")

    # График 2: Доля предоплаты по годам
    if p_meta.get("row_count", 0) >= 1 and "avg_prepay_share_pct" in p_meta.get("headers", []):
        ws_p = wb["Предоплата"]
        sh_idx = p_meta["headers"].index("avg_prepay_share_pct") + 1
        line1 = LineChart()
        line1.style = 10
        line1.legend = None
        line1.title = (ct.get("prepay") or {}).get("title", "Доля предоплаты по годам (%)")[:120]
        line1.y_axis.title = "Доля предоплаты, %"
        line1.y_axis.scaling.min = 0
        line1.y_axis.scaling.max = 100
        line1.x_axis.title = "Год"
        line1.width = 18
        line1.height = 9.5
        data_ref = Reference(ws_p, min_col=sh_idx, min_row=1, max_row=p_end)
        cats_ref = Reference(ws_p, min_col=1, min_row=2, max_row=p_end)
        line1.add_data(data_ref, titles_from_data=True)
        line1.set_categories(cats_ref)
        if line1.series:
            line1.series[0].graphicalProperties.line.solidFill = "DC8969"
            line1.series[0].graphicalProperties.line.width = 24000
        ws.add_chart(line1, "E22")

    # График 3: Топ серий дверей (горизонтальный)
    d_meta = sheet_meta.get("Серии дверей", {})
    if d_meta.get("row_count", 0) >= 1 and "items_count" in d_meta.get("headers", []):
        ws_d = wb["Серии дверей"]
        cnt_idx = d_meta["headers"].index("items_count") + 1
        d_top_end = min(int(d_meta["last_data_row"]), 9)
        bar2 = BarChart()
        bar2.type = "bar"
        bar2.style = 10
        bar2.legend = None
        bar2.title = (ct.get("product") or {}).get("title", "Топ серий дверей по количеству")[:120]
        bar2.x_axis.title = "Позиций дверей, шт."
        bar2.width = 18
        bar2.height = 9.5
        data_ref = Reference(ws_d, min_col=cnt_idx, min_row=1, max_row=d_top_end)
        cats_ref = Reference(ws_d, min_col=1, min_row=2, max_row=d_top_end)
        bar2.add_data(data_ref, titles_from_data=True)
        bar2.set_categories(cats_ref)
        if bar2.series:
            bar2.series[0].graphicalProperties.solidFill = "1B76D2"
        ws.add_chart(bar2, "E40")


def export_analytics_workbook(
    db_path: Path = DEFAULT_DB_PATH,
    output_path: Path = DEFAULT_REPORT_PATH,
) -> Path:
    if not db_path.exists():
        raise FileNotFoundError(f"База данных не найдена: {db_path}. Сначала запустите etl.py.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    overview = dashboard.get_overview_payload(db_path)

    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    wb = Workbook()
    wb.remove(wb.active)

    sheet_meta: dict[str, dict[str, Any]] = {}
    try:
        for title, query in SHEETS:
            cur = conn.execute(query)
            headers = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
            sheet_meta[title] = _write_data_sheet(wb, title, headers, rows)
    finally:
        conn.close()

    _build_executive_summary_sheet(wb, overview, sheet_meta)
    wb.save(output_path)
    return output_path


def main() -> None:
    db = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DB_PATH
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_REPORT_PATH
    path = export_analytics_workbook(db, out)
    print(f"Аналитический Excel-отчёт создан: {path}")


if __name__ == "__main__":
    main()
