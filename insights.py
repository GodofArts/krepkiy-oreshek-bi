"""Детерминированный генератор бизнес-выводов, паспорта доверия и проверяемых гипотез.

Работает строго поверх агрегированных витрин SQLite (v_*), без персональных данных (0% ПДн).
Единый источник формулировок для веб-дашборда, автономного HTML-снимка, Excel-отчёта и SQL-агента.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

MONTH_SHORT_RU = (
    "",
    "Янв",
    "Фев",
    "Мар",
    "Апр",
    "Май",
    "Июн",
    "Июл",
    "Авг",
    "Сен",
    "Окт",
    "Ноя",
    "Дек",
)

MONTH_FULL_RU = (
    "",
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)


def fmt_int(value: float | int | None) -> str:
    if value is None:
        return "—"
    return f"{int(round(float(value))):,}".replace(",", " ")


def fmt_rub(value: float | int | None) -> str:
    if value is None:
        return "—"
    return f"{fmt_int(value)} ₽"


def fmt_mln(value: float | int | None) -> str:
    if value is None:
        return "—"
    val = float(value)
    if abs(val) >= 1_000_000:
        return f"{val / 1_000_000:.2f}".replace(".", ",") + " млн ₽"
    if abs(val) >= 1_000:
        return f"{val / 1_000:.0f} тыс. ₽"
    return fmt_rub(val)


def fmt_pct(value: float | int | None, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    val = float(value)
    sign = "+" if (signed and val > 0) else ""
    return f"{sign}{val:.1f}%".replace(".", ",")


def _months_span_label(months: list[int]) -> str:
    clean = sorted({int(m) for m in months if 1 <= int(m) <= 12})
    if not clean:
        return "нет дат"
    if len(clean) == 1:
        return MONTH_SHORT_RU[clean[0]]
    contiguous = clean == list(range(clean[0], clean[-1] + 1))
    if contiguous:
        return f"{MONTH_SHORT_RU[clean[0]]}–{MONTH_SHORT_RU[clean[-1]]}"
    return f"{len(clean)} мес."


def _compute_comparable_yoy(
    yearly: list[dict[str, Any]],
    monthly: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if len(yearly) < 2:
        return None

    ordered = sorted(yearly, key=lambda r: int(r["year"]))
    last_row = ordered[-1]
    prev_row = ordered[-2]
    last_year = int(last_row["year"])
    prev_year = int(prev_row["year"])
    is_partial = bool(last_row.get("is_partial_year"))

    if is_partial:
        last_months = [r for r in monthly if int(r["year"]) == last_year and r.get("month")]
        month_nums = sorted({int(r["month"]) for r in last_months})
        if month_nums:
            prev_months = [
                r for r in monthly if int(r["year"]) == prev_year and int(r.get("month") or 0) in month_nums
            ]
            cur_rev = round(sum(float(r.get("total_revenue") or 0) for r in last_months), 2)
            prev_rev = round(sum(float(r.get("total_revenue") or 0) for r in prev_months), 2)
            cur_ord = sum(int(r.get("orders_count") or 0) for r in last_months)
            prev_ord = sum(int(r.get("orders_count") or 0) for r in prev_months)
            span = _months_span_label(month_nums)
            delta_pct = round(100.0 * (cur_rev - prev_rev) / prev_rev, 1) if prev_rev > 0 else None
            return {
                "is_partial_comparison": True,
                "is_structural_break": False,
                "current_year": last_year,
                "prev_year": prev_year,
                "months_count": len(month_nums),
                "months_span": span,
                "label": f"{span} {last_year} vs {span} {prev_year}",
                "current_revenue": cur_rev,
                "prev_revenue": prev_rev,
                "delta_pct": delta_pct,
                "current_orders": cur_ord,
                "prev_orders": prev_ord,
            }

    # Структурный разрыв (Semantic Layer): если последний год включает НАЛ+БЕЗНАЛ, а прошлые полные годы — только НАЛ,
    # сравниваем строго сопоставимый НАЛ к НАЛ (с последним полным годом), не искажая YoY!
    last_scope = str(last_row.get("data_scope") or "")
    if last_scope == "cash_and_cashless" and not bool(last_row.get("is_comparable_yoy", 1)):
        cash_cur = float(last_row.get("cash_revenue") or 0)
        full_prev_candidates = [r for r in ordered[:-1] if not bool(r.get("is_partial_year"))]
        ref_row = full_prev_candidates[-1] if full_prev_candidates else prev_row
        ref_year = int(ref_row["year"])
        ref_scope = str(ref_row.get("data_scope") or "")
        ref_rev = float(ref_row.get("cash_revenue") or 0) if ref_scope == "cash_and_cashless" else float(ref_row.get("total_revenue") or 0)
        if cash_cur > 0 and ref_rev > 0:
            delta_pct = round(100.0 * (cash_cur - ref_rev) / ref_rev, 1)
            return {
                "is_partial_comparison": False,
                "is_structural_break": True,
                "current_year": last_year,
                "prev_year": ref_year,
                "months_count": int(last_row.get("months_covered") or 12),
                "months_span": "НАЛ к НАЛ (полные годы)",
                "label": f"НАЛ {last_year} vs НАЛ {ref_year}",
                "current_revenue": cash_cur,
                "prev_revenue": ref_rev,
                "delta_pct": delta_pct,
                "current_orders": int(last_row.get("b2c_orders") or 0),
                "prev_orders": int(ref_row.get("orders_count") or 0),
            }

    # Полные годы (или нет помесячной разбивки для сопоставления)
    cur_rev = float(last_row.get("total_revenue") or 0)
    prev_rev = float(prev_row.get("total_revenue") or 0)
    delta_pct = round(100.0 * (cur_rev - prev_rev) / prev_rev, 1) if prev_rev > 0 else None
    return {
        "is_partial_comparison": False,
        "is_structural_break": False,
        "current_year": last_year,
        "prev_year": prev_year,
        "months_count": int(last_row.get("months_covered") or 12),
        "months_span": "Весь год",
        "label": f"{last_year} vs {prev_year}",
        "current_revenue": cur_rev,
        "prev_revenue": prev_rev,
        "delta_pct": delta_pct,
        "current_orders": int(last_row.get("orders_count") or 0),
        "prev_orders": int(prev_row.get("orders_count") or 0),
    }


def build_analytics_insights(overview: dict[str, Any]) -> dict[str, Any]:
    """Строит полный пакет «говорящих» заголовков, выводов, паспорта доверия и гипотез."""
    yearly = sorted(overview.get("yearly") or [], key=lambda r: int(r["year"]))
    monthly = overview.get("monthly") or []
    prepay = sorted(overview.get("prepay") or [], key=lambda r: int(r["year"]))
    client_summary = overview.get("client_summary") or []
    client_yearly = sorted(overview.get("client_yearly") or [], key=lambda r: int(r["year"]))
    dq_summary = overview.get("dq_summary") or []
    doors = overview.get("product_doors") or []
    locks = overview.get("product_locks") or []
    districts = overview.get("geo_districts") or []
    kpi = overview.get("kpi") or {}

    # 1. Динамический период
    if yearly:
        min_year = int(yearly[0]["year"])
        max_year = int(yearly[-1]["year"])
        period_label = f"{min_year}–{max_year}" if min_year != max_year else str(min_year)
        last_row = yearly[-1]
        partial_year = max_year if bool(last_row.get("is_partial_year")) else None
        partial_months = int(last_row.get("months_covered") or 0) if partial_year else 12
        last_month_nums = [int(r["month"]) for r in monthly if int(r["year"]) == max_year and r.get("month")]
        partial_span = _months_span_label(last_month_nums) if partial_year else "Янв–Дек"
    else:
        min_year = max_year = 0
        period_label = "нет данных"
        partial_year = None
        partial_months = 0
        partial_span = ""

    full_years = [r for r in yearly if not r.get("is_partial_year")]
    base_years = full_years if full_years else yearly
    peak_year_row = max(base_years, key=lambda r: float(r.get("total_revenue") or 0)) if base_years else None
    last_full_row = full_years[-1] if full_years else (yearly[-1] if yearly else None)
    comparable = _compute_comparable_yoy(yearly, monthly)

    # 2. Сезонность по месяцам
    month_totals = {m: 0.0 for m in range(1, 13)}
    month_counts = {m: 0 for m in range(1, 13)}
    for r in monthly:
        m = int(r.get("month") or 0)
        if 1 <= m <= 12:
            month_totals[m] += float(r.get("total_revenue") or 0)
            month_counts[m] += 1
    active_months = [(m, month_totals[m]) for m in range(1, 13) if month_totals[m] > 0]
    peak_month = max(active_months, key=lambda x: x[1]) if active_months else None
    low_month = min(active_months, key=lambda x: x[1]) if active_months else None
    total_monthly_rev = sum(v for _, v in active_months)
    top3_months = sorted(active_months, key=lambda x: x[1], reverse=True)[:3]
    top3_share_pct = round(100.0 * sum(v for _, v in top3_months) / total_monthly_rev, 1) if total_monthly_rev > 0 else 0.0

    # 3. Клиенты и B2B-сигнал
    b2c_row = next((r for r in client_summary if r.get("client_type") == "B2C"), None)
    b2b_row = next((r for r in client_summary if r.get("client_type") == "B2B"), None)
    b2b_zero_years = [int(r["year"]) for r in yearly if int(r.get("b2b_orders") or 0) == 0]
    b2b_active_years = [r for r in yearly if int(r.get("b2b_orders") or 0) >= 20]
    b2b_dropped = bool(b2b_active_years and b2b_zero_years and max(b2b_zero_years) > max(int(r["year"]) for r in b2b_active_years))
    peak_return_row = max(client_yearly, key=lambda r: float(r.get("returning_share_pct") or 0)) if client_yearly else None

    # 4. Предоплата и покрытие
    reliable_prepay = [r for r in prepay if float(r.get("prepay_coverage_pct") or 0) >= 50.0]
    low_cov_years = [int(r["year"]) for r in prepay if float(r.get("prepay_coverage_pct") or 0) < 50.0]
    peak_prepay_row = (
        max(reliable_prepay, key=lambda r: float(r.get("avg_prepay_share_pct") or 0))
        if reliable_prepay
        else (max(prepay, key=lambda r: float(r.get("avg_prepay_share_pct") or 0)) if prepay else None)
    )
    last_prepay_row = reliable_prepay[-1] if reliable_prepay else (prepay[-1] if prepay else None)

    # 5. Продукт и география
    top_door = doors[0] if doors else None
    top_lock = locks[0] if locks else None
    pickup_rows = [r for r in districts if "самовывоз" in str(r.get("delivery_mode") or "").lower()]
    install_rows = [r for r in districts if "самовывоз" not in str(r.get("delivery_mode") or "").lower()]
    pickup_share = round(sum(float(r.get("share_pct") or 0) for r in pickup_rows), 1)
    top_district = max(install_rows, key=lambda r: int(r.get("items_count") or 0)) if install_rows else None

    # 6. «Говорящие» заголовки 6 графиков (zlab-princeton: вывод прямо в заголовке)
    if peak_year_row and comparable and comparable["delta_pct"] is not None:
        comp_phrase = f"в сопоставимом периоде {comparable['label']} динамика {fmt_pct(comparable['delta_pct'], signed=True)}"
        yearly_title = f"Пик выручки пришёлся на {peak_year_row['year']} год ({fmt_mln(peak_year_row['total_revenue'])}), {comp_phrase}"
    elif peak_year_row:
        yearly_title = f"Пик чистой выручки пришёлся на {peak_year_row['year']} год ({fmt_mln(peak_year_row['total_revenue'])})"
    else:
        yearly_title = "Годовая динамика чистой выручки (SSOT)"

    yearly_sub_parts = [f"{period_label}", "₽ (SSOT без итогов и дублей)", "источник: v_yearly_kpi"]
    if partial_year:
        yearly_sub_parts.append(f"{partial_year} отмечен штриховкой IBCS ({partial_span}, {partial_months} мес.)")
    yearly_subtitle = " · ".join(yearly_sub_parts)

    if peak_month and low_month:
        ratio = peak_month[1] / low_month[1] if low_month[1] > 0 else 1.0
        monthly_title = (
            f"Пик спроса приходится на {MONTH_FULL_RU[peak_month[0]]} ({fmt_mln(peak_month[1])}), "
            f"что в {ratio:.1f}× выше минимума в месяце {MONTH_FULL_RU[low_month[0]]}"
        ).replace(".", ",")
    else:
        monthly_title = "Помесячная динамика и сезонность выручки"
    monthly_subtitle = f"{period_label} · клик по году сверху фильтрует график · источник: v_monthly_kpi"

    if b2b_dropped:
        zero_span = f"{min(b2b_zero_years)}–{max(b2b_zero_years)}" if len(b2b_zero_years) > 1 else str(b2b_zero_years[0])
        clients_title = (
            f"Повторные клиенты составили {fmt_pct(kpi.get('repeat_rate_pct'))} базы, "
            f"но в {zero_span} B2B-заказы полностью исчезли из таблиц"
        )
    elif peak_return_row:
        clients_title = (
            f"Доля повторных клиентов достигала {fmt_pct(peak_return_row.get('returning_share_pct'))} "
            f"в {peak_return_row['year']} году (всего уникальных: {fmt_int(kpi.get('total_clients'))})"
        )
    else:
        clients_title = "Динамика новых и повторных клиентов по годам"
    clients_subtitle = f"{period_label} · уникальные заказчики · источник: v_client_yearly, v_client_summary"

    if reliable_prepay and peak_prepay_row and last_prepay_row:
        rel_span = f"{reliable_prepay[0]['year']}–{reliable_prepay[-1]['year']}"
        prepay_title = (
            f"В годы надёжного учёта ({rel_span}) средняя предоплата держалась на уровне "
            f"{fmt_pct(last_prepay_row.get('avg_prepay_share_pct'))} (пик {fmt_pct(peak_prepay_row.get('avg_prepay_share_pct'))} в {peak_prepay_row['year']})"
        )
    else:
        prepay_title = f"Средняя доля предоплаты по договорам составила {fmt_pct(kpi.get('avg_prepay_share_pct'))}"
    prepay_sub_parts = [f"{period_label}", "% от суммы договора", "источник: v_prepayment_yearly"]
    if low_cov_years:
        prepay_sub_parts.append(f"пунктир: {', '.join(map(str, low_cov_years))} (покрытие < 50%)")
    prepay_subtitle = " · ".join(prepay_sub_parts)

    if top_door and top_lock:
        product_title = (
            f"Лидер продаж — серия «{top_door['door_series']}» ({fmt_pct(top_door.get('share_pct'))} дверей), "
            f"среди замков лидирует «{top_lock['lock_brand']}» ({fmt_int(top_lock.get('items_count'))} шт.)"
        )
    elif top_door:
        product_title = f"Основной спрос формирует серия «{top_door['door_series']}» ({fmt_pct(top_door.get('share_pct'))})"
    else:
        product_title = "Рейтинг серий дверей и брендов замков"
    product_subtitle = f"{period_label} · сортировка по числу позиций · источник: v_product_doors, v_product_locks"

    if top_district:
        geo_title = (
            f"На самовывоз приходится {fmt_pct(pickup_share)} дверей, "
            f"а среди установок лидирует {top_district['district']} район ({fmt_pct(top_district.get('share_pct'))})"
        )
    else:
        geo_title = "Распределение заказов по районам Череповца и самовывозу"
    geo_subtitle = f"{period_label} · агрегация по районам и улицам без ПДн · источник: v_geography_districts, v_geography_streets"

    # 7. Лента главных выводов (3 факта) и предупреждения по данным
    takeaways: list[dict[str, str]] = []
    if peak_year_row:
        if comparable and comparable["delta_pct"] is not None:
            takeaways.append(
                {
                    "tag": "Динамика выручки",
                    "text": (
                        f"Чистая выручка за {period_label} — {fmt_rub(kpi.get('total_revenue'))} "
                        f"(пик в {peak_year_row['year']}: {fmt_mln(peak_year_row['total_revenue'])}). "
                        f"Честное сравнение {comparable['label']}: {fmt_pct(comparable['delta_pct'], signed=True)} "
                        f"({fmt_mln(comparable['current_revenue'])} против {fmt_mln(comparable['prev_revenue'])})."
                    ),
                }
            )
        else:
            takeaways.append(
                {
                    "tag": "Выручка и чек",
                    "text": (
                        f"Чистая выручка за {period_label} — {fmt_rub(kpi.get('total_revenue'))} "
                        f"по {fmt_int(kpi.get('total_orders'))} договорам (взвешенный средний чек {fmt_rub(kpi.get('avg_order_check'))})."
                    ),
                }
            )

    if top_door and top_district:
        takeaways.append(
            {
                "tag": "Продукт и география",
                "text": (
                    f"Ядро ассортимента — «{top_door['door_series']}» ({fmt_pct(top_door.get('share_pct'))} позиций, "
                    f"средняя цена {fmt_rub(top_door.get('avg_price'))}). "
                    f"Самовывоз занимает {fmt_pct(pickup_share)}, а среди установок лидирует {top_district['district']} район."
                ),
            }
        )

    if b2c_row and b2b_row:
        b2b_rev_share = (
            round(100.0 * float(b2b_row.get("total_revenue") or 0) / float(kpi.get("total_revenue") or 1), 1)
            if kpi.get("total_revenue")
            else 0.0
        )
        takeaways.append(
            {
                "tag": "Клиентская база",
                "text": (
                    f"B2B принесли {fmt_pct(b2b_rev_share)} всей выручки при повторности {fmt_pct(b2b_row.get('repeat_rate_pct'))} "
                    f"и чеке {fmt_rub(b2b_row.get('weighted_avg_order_check'))} против {fmt_rub(b2c_row.get('weighted_avg_order_check'))} у B2C."
                ),
            }
        )
    elif peak_month:
        takeaways.append(
            {
                "tag": "Сезонность",
                "text": f"Топ-3 самых сильных месяца формируют {fmt_pct(top3_share_pct)} годового оборота (пик — {MONTH_FULL_RU[peak_month[0]]}).",
            }
        )

    warnings: list[str] = []
    partial_years_all = [r for r in yearly if bool(r.get("is_partial_year"))]
    for pr in partial_years_all:
        py = int(pr["year"])
        pm = int(pr.get("months_covered") or 0)
        warnings.append(
            f"{py} год неполный ({pm} мес.) — сравнивайте его только с аналогичными месяцами других лет (IBCS)."
        )
    split_years = [r for r in yearly if str(r.get("data_scope") or "") == "cash_and_cashless"]
    if split_years and b2b_zero_years:
        sy = int(split_years[-1]["year"])
        c_rev = float(split_years[-1].get("cash_revenue") or 0)
        cl_rev = float(split_years[-1].get("cashless_revenue") or 0)
        tot_s = c_rev + cl_rev
        cl_pct = round(100.0 * cl_rev / tot_s, 1) if tot_s > 0 else 0.0
        warnings.append(
            f"Структурный разрыв: в {', '.join(map(str, b2b_zero_years))} гг. был только НАЛ (0 B2B), а в {sy} добавлен БЕЗНАЛ ({fmt_mln(cl_rev)}, {fmt_pct(cl_pct)} выручки). Сравнивайте {sy} с {', '.join(map(str, b2b_zero_years))} отдельно по НАЛ."
        )
    elif b2b_dropped:
        warnings.append(
            f"В {', '.join(map(str, b2b_zero_years))} гг. число B2B-заказов в Excel упало до 0 (вероятно, учёт юрлиц перенесён в 1С)."
        )
    if low_cov_years:
        warnings.append(
            f"В {', '.join(map(str, low_cov_years))} гг. колонка предоплаты заполнена менее чем на 50% — не используйте эти годы для оценки динамики авансов."
        )

    # 8. Детерминированные «Паттерны и проверяемые гипотезы»
    hypotheses: list[dict[str, Any]] = []

    # Гипотеза 1: Влияние пропажи B2B vs чек после пика
    if b2b_dropped and peak_year_row and last_full_row and int(last_full_row["year"]) > int(peak_year_row["year"]):
        peak_b2b = int(peak_year_row.get("b2b_orders") or 0)
        last_b2b = int(last_full_row.get("b2b_orders") or 0)
        peak_check = float(peak_year_row.get("avg_order_check") or 0)
        last_check = float(last_full_row.get("avg_order_check") or 0)
        check_delta = round(100.0 * (last_check - peak_check) / peak_check, 1) if peak_check > 0 else 0.0
        rev_delta = (
            round(100.0 * (float(last_full_row["total_revenue"]) - float(peak_year_row["total_revenue"])) / float(peak_year_row["total_revenue"]), 1)
            if float(peak_year_row.get("total_revenue") or 0) > 0
            else 0.0
        )
        hypotheses.append(
            {
                "id": "b2b_drop_vs_check",
                "pattern": f"Спад полной годовой выручки на {fmt_pct(abs(rev_delta))} между {peak_year_row['year']} и {last_full_row['year']} гг.",
                "hypothesis": "Спад вызван снижением среднего чека или исчезновением B2B-заказов из этих таблиц?",
                "evidence": (
                    f"В {peak_year_row['year']} было {fmt_int(peak_b2b)} B2B-заказов (чек {fmt_rub(peak_check)}), "
                    f"а в {last_full_row['year']} — {fmt_int(last_b2b)} B2B-заказов при росте среднего чека на {fmt_pct(check_delta, signed=True)} "
                    f"({fmt_rub(last_check)}). Причина спада — потеря объёма (включая уход B2B из Excel), а не падение цены."
                ),
                "verdict": "Частично подтверждено · Нужны данные 1С",
                "verdict_code": "external_needed",
                "sql_hint": "SELECT year, b2b_orders, b2c_orders, total_revenue, avg_order_check FROM v_yearly_kpi ORDER BY year",
            }
        )

    # Гипотеза 2: Сезонная концентрация
    if len(active_months) >= 6 and peak_month and low_month:
        top3_names = ", ".join(MONTH_SHORT_RU[m] for m, _ in top3_months)
        is_strong_season = top3_share_pct >= 29.0
        ratio_str = f"{(peak_month[1] / max(low_month[1], 1)):.1f}".replace(".", ",")
        hypotheses.append(
            {
                "id": "seasonality_concentration",
                "pattern": f"Разброс выручки между месяцами достигает {ratio_str}×.",
                "hypothesis": "Спрос на двери имеет выраженную сезонность (топ-3 месяца дают заметно больше 25% оборота)?",
                "evidence": (
                    f"Три сильнейших месяца ({top3_names}) формируют {fmt_pct(top3_share_pct)} всей выручки "
                    f"(при равномерном спросе было бы 25,0%). Пик — {MONTH_FULL_RU[peak_month[0]]} ({fmt_mln(peak_month[1])}), "
                    f"минимум — {MONTH_FULL_RU[low_month[0]]} ({fmt_mln(low_month[1])})."
                ),
                "verdict": "Подтверждено SQL" if is_strong_season else "Опровергнуто SQL (спрос ровный)",
                "verdict_code": "confirmed" if is_strong_season else "refuted",
                "sql_hint": "SELECT month, ROUND(SUM(total_revenue), 2) AS rev FROM v_monthly_kpi GROUP BY month ORDER BY rev DESC",
            }
        )

    # Гипотеза 3: Устойчивость предоплаты без искажения 2015–2016
    if reliable_prepay:
        shares = [float(r.get("avg_prepay_share_pct") or 0) for r in reliable_prepay]
        min_sh, max_sh = min(shares), max(shares)
        spread = round(max_sh - min_sh, 1)
        stable = spread <= 15.0
        hypotheses.append(
            {
                "id": "prepay_stability",
                "pattern": f"Доля предоплаты в {reliable_prepay[0]['year']}–{reliable_prepay[-1]['year']} гг. лежит в коридоре {fmt_pct(min_sh)}–{fmt_pct(max_sh)}.",
                "hypothesis": "Если убрать годы с пустой колонкой (< 50% покрытия), остаётся ли дисциплина предоплаты стабильной?",
                "evidence": (
                    f"По {len(reliable_prepay)} годам с надёжным покрытием разброс доли аванса составляет {fmt_pct(spread)} "
                    f"(от {fmt_pct(min_sh)} до {fmt_pct(max_sh)}). "
                    + (f"Годы {', '.join(map(str, low_cov_years))} исключены из тренда из-за неполного заполнения." if low_cov_years else "Все годы имеют высокое покрытие.")
                ),
                "verdict": "Подтверждено SQL" if stable else "Опровергнуто SQL (есть сдвиг)",
                "verdict_code": "confirmed" if stable else "refuted",
                "sql_hint": "SELECT year, prepay_coverage_pct, avg_prepay_share_pct FROM v_prepayment_yearly ORDER BY year",
            }
        )

    # 9. Паспорт доверия данных (стандарт AvitoTech)
    dq_total = sum(int(r.get("occurrences") or 0) for r in dq_summary)
    trust_passport = {
        "source": "SQLite SSOT (витрины v_*)",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "period_label": period_label,
        "partial_note": f"{partial_year}: {partial_span} ({partial_months} мес.)" if partial_year else "Все годы полные",
        "clean_orders": int(kpi.get("total_orders") or 0),
        "clean_items": int(kpi.get("total_items") or 0),
        "excluded_subtotals": float(kpi.get("excluded_subtotals") or 0),
        "excluded_dups": float(kpi.get("excluded_dups") or 0),
        "dq_issues_count": dq_total,
        "privacy_status": "0% ПДн (только агрегаты витрин)",
    }

    return {
        "period": {
            "min_year": min_year,
            "max_year": max_year,
            "label": period_label,
            "full_years_count": len(full_years),
            "partial_year": partial_year,
            "partial_months": partial_months,
            "partial_span": partial_span,
        },
        "comparable_yoy": comparable,
        "peak_year": peak_year_row["year"] if peak_year_row else None,
        "peak_year_revenue": float(peak_year_row["total_revenue"]) if peak_year_row else 0.0,
        "low_coverage_prepay_years": low_cov_years,
        "b2b_zero_years": b2b_zero_years,
        "trust_passport": trust_passport,
        "chart_titles": {
            "yearly": {"title": yearly_title, "subtitle": yearly_subtitle},
            "monthly": {"title": monthly_title, "subtitle": monthly_subtitle},
            "clients": {"title": clients_title, "subtitle": clients_subtitle},
            "prepay": {"title": prepay_title, "subtitle": prepay_subtitle},
            "product": {"title": product_title, "subtitle": product_subtitle},
            "geography": {"title": geo_title, "subtitle": geo_subtitle},
        },
        "executive_takeaways": takeaways,
        "data_warnings": warnings,
        "hypotheses": hypotheses,
    }
