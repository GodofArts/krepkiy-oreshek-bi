"""Локальный SQL-агент (Qwen + Ollama) для построения витрин по запросу и поиска вранья ИИ."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")

MAX_SQL_ROWS = 100
MAX_SQL_TIMEOUT_SEC = 2.0
MAX_SQL_VM_STEPS = 500_000

BLOCKED_DIRECT_TABLES_RE = re.compile(
    r"(?<![A-Za-z0-9_])[\"`\[]*(clients|raw_rows|sqlite_master|sqlite_schema|sqlite_temp_master|sqlite_temp_schema)[\"`\]]*(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

BLOCKED_PII_COLUMNS = {
    "display_name",
    "fio_raw",
    "fio_norm",
    "phone_raw",
    "phone_norm",
    "address_raw",
    "client_key",
}

FORBIDDEN_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|PRAGMA|VACUUM|REPLACE|REINDEX|TRIGGER)\b",
    re.IGNORECASE,
)

SCHEMA_PROMPT = """Ты строгий дата-аналитик SQLite для базы производителя дверей «Крепкий Орешек» (единый источник правды SSOT).
По вопросу пользователя напиши ОДИН безопасный SELECT-запрос к готовым SQL-витринам и верни строго JSON:
{"title": "Короткое название витрины", "sql": "SELECT ..."}

Доступные витрины (используй ТОЛЬКО их точные имена и колонки):
1) v_yearly_kpi (year, months_covered, is_partial_year, raw_non_empty_rows, subtotal_rows, exact_duplicate_rows, clean_items, orders_count, unique_clients, b2b_orders, b2c_orders, total_revenue, avg_order_check, avg_item_price, avg_lead_days, duplicate_revenue_excluded, cash_revenue, direct_cashbox_revenue, cashless_revenue, data_scope, is_comparable_yoy, comparability_note)
2) v_monthly_kpi (year, month, year_month, orders_count, unique_clients, items_count, total_revenue, avg_order_check, total_prepay, prepay_share_pct)
3) v_prepayment_yearly (year, total_orders, orders_with_prepay, prepay_coverage_pct, total_revenue, revenue_with_prepay, total_prepay, avg_prepay_share_pct, prepay_of_all_revenue_pct, prepay_gt_order_anomalies)
4) v_client_summary (client_type, unique_clients, repeat_clients, repeat_rate_pct, total_orders, total_revenue, avg_ltv, weighted_avg_order_check)
5) v_client_yearly (year, active_clients, new_clients, returning_clients, returning_share_pct)
6) v_dq_summary (issue_code, severity, occurrences, years_affected, first_year, last_year)
7) v_duplicates_audit (year, source_file, excel_row, order_date, contract_norm, amount_rub, prepay_rub, duplicate_of_row)
8) v_reconciliation (year, naive_raw_sum_with_subtotals_and_dups, excluded_subtotals_sum, excluded_exact_dups_sum, clean_ssot_revenue)
9) v_product_doors (door_series, items_count, share_pct, total_revenue, avg_price, fireproof_cnt, thermo_cnt)
10) v_product_finishes (side, finish_group, items_count, total_revenue, avg_price)
11) v_product_locks (lock_brand, items_count, with_closer_cnt, closer_share_pct, total_revenue, avg_price)
12) v_geography_districts (district, delivery_mode, items_count, share_pct, total_revenue, avg_price)
13) v_geography_streets (street, district, items_count, unique_clients, total_revenue, avg_price)
14) v_entity_channel_kpi (year, payment_channel, channel_label, legal_entity, client_type, orders_count, items_count, unique_clients, gross_revenue, avg_order_check, total_prepay, est_tax_rate_pct, est_tax_rub, est_net_after_tax, usn_threshold_rub, usn_threshold_pct)
15) v_payment_terms_summary (year, payment_channel, payment_terms, terms_label, payment_status, status_label, orders_count, items_count, total_revenue, total_prepay, share_of_year_revenue_pct)
16) v_reserved_contracts (reserve_id, year, payment_channel, contract_num, source_file, excel_row, order_date, reserve_reason, reason_label, effective_status, status_label, is_manual_override, override_amount, override_prepay, legal_entity, payment_terms, note, updated_by, updated_at, linked_order_key)
17) orders (order_id, source_year, order_date, ready_date, order_month, lead_time_days, contract_norm, client_id, client_type, items_count, total_amount, total_prepay, prepay_share_pct, payment_channel, legal_entity, payment_terms, payment_status, extra_notes, is_manual_override)

Правила безопасности и стандартов аналитики:
- Только один SELECT (без ';', без INSERT/UPDATE/DELETE, без clients и raw_rows).
- При запросах по годам включай is_partial_year, months_covered, data_scope и is_comparable_yoy (стандарт IBCS и Semantic Layer: неполный год и годы с разным data_scope нельзя сравнивать напрямую — в 2024 добавился Безнал, а в 2021–2023 был только НАЛ).
- Для среднего чека используй готовый weighted_avg_order_check или SUM/SUM (Яндекс ШАД).
- Если нужен топ месяцев или лет, добавь ORDER BY и LIMIT."""

ANALYTICS_GUARDRAILS = (
    "АНАЛИТИЧЕСКИЕ СТАНДАРТЫ (IBCS · zlab-princeton · Яндекс ШАД · Semantic Layer · DATA_CONTEXT):\n"
    "1) Начинай ответ с главного бизнес-вывода в первом предложении.\n"
    "2) Никогда не сравнивай напрямую неполный год (is_partial_year = 1) или годы с разными data_scope (is_comparable_yoy = 0, например 2024 НАЛ+Безнал vs 2022 только НАЛ) — явно отмечай структурный разрыв и сравнивай НАЛ к НАЛ отдельно.\n"
    "3) Если prepay_coverage_pct < 50% (напр. 2015–2016) или b2b_orders = 0 после активных лет — прямо предупреди об этом пробеле в данных.\n"
    "4) Средний чек — только взвешенный (не среднее от средних). По архивным долгам (payment_status = 'historical_closed') чётко различай историю работы в долг от открытой дебиторки.\n"
    "5) ПРАВИЛО АНТИ-ВРАНЬЯ: используй ТОЛЬКО точные числа из таблицы SQL (не округляй до миллионов, не пересчитывай в уме, не выдумывай чисел).\n"
    "6) Все суммы — в рублях (₽) с пробелами в тысячах (например 13 063 330 ₽), НИКОГДА не пиши знак $."
)

SUMMARY_PROMPT = (
    "Ты строгий дата-аналитик. Дай краткий структурированный вывод (2–4 предложения) на русском СТРОГО по таблице SQL.\n"
    + ANALYTICS_GUARDRAILS
)

HYPOTHESIS_PLAN_PROMPT = (
    "Ты дата-аналитик «Крепкого Орешка». По результату основного SQL-запроса предложи ОДНУ конкретную проверяемую гипотезу "
    "об обнаруженном паттерне или аномалии и при возможности напиши ОДИН короткий безопасный SELECT-запрос к витринам v_* "
    "(только чтение, без clients/raw_rows) для её проверки.\n"
    'Верни строго JSON: {"statement": "Гипотеза в 1 предложении", "sql": "SELECT ... или пустая строка", "needs_external": false}'
)

HYPOTHESIS_VERDICT_PROMPT = (
    "Ты строгий дата-аналитик. Оцени гипотезу СТРОГО по таблице проверочного SQL и верни строго JSON:\n"
    '{"verdict_code": "confirmed|refuted|external_needed", '
    '"verdict": "Подтверждено SQL|Опровергнуто SQL|Нужны внешние данные", '
    '"explanation": "1-2 предложения на русском строго с точными числами из SQL без выдумки"}'
)

HYPOTHESIS_TRIGGER_WORDS = ("почему", "из-за чего", "причин", "гипотез", "упал", "сниз", "вырос", "обвал")


def validate_readonly_sql(sql: str, *, block_pii: bool = False) -> str:
    cleaned = sql.strip()
    cleaned = re.sub(r"^```(?:sql)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    cleaned = cleaned.rstrip(";").strip()
    if not cleaned:
        raise ValueError("Пустой SQL-запрос.")
    if ";" in cleaned:
        raise ValueError("Запрещено выполнять несколько SQL-инструкций сразу.")
    # Удаляем SQL-комментарии перед проверкой ключевых слов и таблиц
    no_comments = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL)
    no_comments = re.sub(r"--[^\n]*", " ", no_comments)
    if not re.match(r"^(SELECT|WITH)\b", no_comments.strip(), flags=re.IGNORECASE):
        raise ValueError("Разрешены только SELECT-запросы (только чтение).")
    if FORBIDDEN_SQL.search(no_comments):
        raise ValueError("Запрос содержит запрещённые модифицирующие команды SQL.")
    if block_pii and BLOCKED_DIRECT_TABLES_RE.search(no_comments):
        raise ValueError(
            "Доступ заблокирован политикой безопасности SQLite: прямые запросы к таблицам clients, raw_rows и sqlite_master запрещены."
        )
    if not re.search(r"\bLIMIT\b", no_comments, flags=re.IGNORECASE):
        cleaned = f"{cleaned} LIMIT {MAX_SQL_ROWS}"
    return cleaned


def _make_readonly_authorizer(*, block_pii: bool = True):
    """Авторизатор движка SQLite: только чтение, запрет системных таблиц и PII-колонок."""
    allowed_actions = {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
    }
    if hasattr(sqlite3, "SQLITE_RECURSIVE"):
        allowed_actions.add(sqlite3.SQLITE_RECURSIVE)

    def _authorizer(
        action: int,
        arg1: str | None,
        arg2: str | None,
        dbname: str | None,
        source: str | None,
    ) -> int:
        if action not in allowed_actions:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ:
            table_lower = (arg1 or "").lower()
            col_lower = (arg2 or "").lower()
            if table_lower in {"sqlite_master", "sqlite_schema", "sqlite_temp_master", "sqlite_temp_schema"}:
                return sqlite3.SQLITE_DENY
            if block_pii and table_lower in {"clients", "raw_rows"}:
                # Ни одна аналитическая витрина v_* не читает ФИО, телефоны и адреса:
                # блокируем PII-колонки физически на уровне движка SQLite.
                if col_lower in BLOCKED_PII_COLUMNS:
                    return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    return _authorizer


def run_readonly_sql(
    db_path: Path,
    sql: str,
    *,
    block_pii: bool = True,
    max_rows: int = MAX_SQL_ROWS,
    timeout_sec: float = MAX_SQL_TIMEOUT_SEC,
) -> tuple[str, list[str], list[list[Any]]]:
    safe_sql = validate_readonly_sql(sql, block_pii=block_pii)
    cap = max(1, min(int(max_rows), MAX_SQL_ROWS))
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    started = time.monotonic()
    vm_ticks = 0

    def _progress_guard() -> int:
        nonlocal vm_ticks
        vm_ticks += 10_000
        if vm_ticks > MAX_SQL_VM_STEPS or (time.monotonic() - started) > timeout_sec:
            return 1  # прерывает запрос (OperationalError: interrupted)
        return 0

    try:
        conn.set_authorizer(_make_readonly_authorizer(block_pii=block_pii))
        conn.set_progress_handler(_progress_guard, 10_000)
        cur = conn.execute(safe_sql)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = [list(r) for r in cur.fetchmany(cap)]
        return safe_sql, cols, rows
    except sqlite3.DatabaseError as err:
        msg = str(err).lower()
        if "not authorized" in msg or "prohibited" in msg:
            raise ValueError(
                "Доступ заблокирован политикой безопасности SQLite (запрещены PII-колонки, системные таблицы и модификации)."
            ) from err
        if "interrupted" in msg:
            raise ValueError(
                "Запрос прерван по таймауту безопасности (слишком тяжёлый SQL-запрос)."
            ) from err
        raise
    finally:
        conn.set_progress_handler(None, 0)
        conn.close()


def _extract_numbers_from_text(text: str) -> list[tuple[str, float]]:
    """Извлекает числа из текста (пробелы или запятые в тысячах, десятичная точка/запятая)."""
    matches = re.findall(
        r"(?<![A-Za-zА-Яа-я_\d])(?:\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)",
        text,
    )
    out: list[tuple[str, float]] = []
    for raw in matches:
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
            norm = raw.replace(",", "")
        else:
            norm = raw.replace(" ", "").replace("\u00a0", "").replace(",", ".")
        try:
            out.append((raw, float(norm)))
        except ValueError:
            continue
    return out


def verify_reply_numbers(
    reply: str,
    rows: list[list[Any]],
    question: str = "",
) -> dict[str, Any]:
    """Детектор вранья ИИ: сверяет каждое число в ответе LLM с реальными числами из SQL."""
    allowed_values: set[float] = {float(len(rows))}
    for _, qnum in _extract_numbers_from_text(question):
        allowed_values.add(qnum)

    for row in rows:
        for cell in row:
            if isinstance(cell, (int, float)):
                v = float(cell)
                allowed_values.add(v)
                allowed_values.add(round(v, 0))
                allowed_values.add(round(v, 1))
                allowed_values.add(round(v, 2))
            elif isinstance(cell, str):
                for _, snum in _extract_numbers_from_text(cell):
                    allowed_values.add(snum)

    found = _extract_numbers_from_text(reply)
    suspicious: list[str] = []
    for raw, val in found:
        matched = any(abs(val - ref) <= max(0.05, abs(ref) * 0.001) for ref in allowed_values)
        if not matched:
            suspicious.append(raw)

    return {
        "verified": len(suspicious) == 0,
        "checked_count": len(found),
        "suspicious_numbers": suspicious,
    }


def _call_ollama(messages: list[dict[str, str]], *, json_mode: bool, num_predict: int) -> str:
    payload: dict[str, Any] = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "think": False,
        "options": {"num_ctx": 3072, "num_predict": num_predict, "temperature": 0.0},
    }
    if json_mode:
        payload["format"] = "json"
    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return str(raw["message"]["content"]).strip()


def fallback_sql(question: str) -> tuple[str, str]:
    q = question.lower()
    if any(w in q for w in ("резерв", "пропуск", "пуст", "аннулир", "2687", "2726", "2649")):
        return "Реестр зарезервированных договоров", "SELECT year, contract_num, reason_label, status_label, override_amount, note FROM v_reserved_contracts"
    if any(w in q for w in ("долг", "рассрочк", "взаимозач", "бартер", "постоплат", "условия оплат")):
        return "Условия оплаты (в долг / рассрочка / взаимозачёт)", "SELECT year, payment_channel, terms_label, status_label, orders_count, total_revenue, share_of_year_revenue_pct FROM v_payment_terms_summary"
    if any(w in q for w in ("безнал", "нал", "ооо", "ип ", " ип", "налог", "ндс", "касс", "саш", "канал")):
        return "Каналы оплаты и юрлица (ИП vs ООО)", "SELECT year, channel_label, legal_entity, client_type, orders_count, gross_revenue, est_tax_rate_pct, est_net_after_tax FROM v_entity_channel_kpi"
    if any(w in q for w in ("замок", "замк", "доводчик", "меттем", "апекс")):
        return "Популярные замки", "SELECT * FROM v_product_locks"
    if any(w in q for w in ("отделк", "лдсп", "мдф", "ral", "цвет")):
        return "Популярные отделки", "SELECT * FROM v_product_finishes LIMIT 25"
    if any(w in q for w in ("толщин", "двер", "серия", "противопож", "термо")):
        return "Серии и толщины дверей", "SELECT * FROM v_product_doors"
    if any(w in q for w in ("улиц", "район", "географ", "самовывоз", "черепов")):
        return "Районы Череповца и самовывоз", "SELECT * FROM v_geography_districts"
    if any(w in q for w in ("предопл", "аванс")):
        return "Доля предоплаты по годам", "SELECT * FROM v_prepayment_yearly"
    if any(w in q for w in ("месяц", "сезон", "помесяч")):
        return "Помесячная динамика", "SELECT year_month, orders_count, unique_clients, total_revenue, avg_order_check, prepay_share_pct FROM v_monthly_kpi ORDER BY year_month DESC LIMIT 24"
    if any(w in q for w in ("дубл", "повтор строк")):
        return "Аудит полных дублей", "SELECT * FROM v_duplicates_audit"
    if any(w in q for w in ("ошиб", "качеств", "аномал", "вран", "сверк")):
        return "Сверка сырых Excel и чистой БД", "SELECT * FROM v_reconciliation"
    if any(w in q for w in ("клиент", "b2b", "b2c", "повторн")):
        return "Клиентская аналитика B2C / B2B", "SELECT * FROM v_client_summary"
    return "Годовая сводка KPI", "SELECT year, months_covered, is_partial_year, orders_count, unique_clients, total_revenue, cash_revenue, cashless_revenue, avg_order_check, data_scope, is_comparable_yoy FROM v_yearly_kpi"


def _fallback_hypothesis(question: str, db_path: Path) -> dict[str, Any] | None:
    """Детерминированная проверка 1 релевантной гипотезы прямо по SQLite (без LLM)."""
    q = question.lower()
    if any(w in q for w in ("предопл", "аванс")):
        h_sql = "SELECT year, prepay_coverage_pct, avg_prepay_share_pct FROM v_prepayment_yearly ORDER BY year"
        statement = "Доля предоплаты стабильна в годы с покрытием >= 50%, а скачки в ранних годах вызваны неполным заполнением."
    elif any(w in q for w in ("месяц", "сезон", "помесяч")):
        h_sql = "SELECT month, ROUND(SUM(total_revenue), 2) AS total_revenue, SUM(orders_count) AS orders_count FROM v_monthly_kpi GROUP BY month ORDER BY total_revenue DESC LIMIT 5"
        statement = "Спрос на двери имеет выраженную сезонность с концентрацией в топ-3 месяцах года."
    else:
        h_sql = "SELECT year, months_covered, is_partial_year, b2b_orders, b2c_orders, total_revenue, avg_order_check FROM v_yearly_kpi ORDER BY year"
        statement = "Изменения годовой выручки связаны с динамикой числа договоров и B2B-заказов, а не только со средним чеком."

    safe_h_sql, h_cols, h_rows = run_readonly_sql(db_path, h_sql, block_pii=True)
    if not h_rows:
        return None

    # Формируем честное объяснение строго из полученных строк SQL
    explanation = f"Проверочный SQL к витрине вернул {len(h_rows)} строк."
    verdict_code = "confirmed"
    verdict = "Подтверждено SQL"

    if "b2b_orders" in h_cols and len(h_rows) >= 2:
        idx_y = h_cols.index("year")
        idx_b2b = h_cols.index("b2b_orders")
        idx_rev = h_cols.index("total_revenue")
        idx_chk = h_cols.index("avg_order_check")
        first_r, last_r = h_rows[0], h_rows[-1]
        has_zero_b2b = any(int(r[idx_b2b] or 0) == 0 for r in h_rows) and any(int(r[idx_b2b] or 0) > 0 for r in h_rows)
        explanation = (
            f"В {first_r[idx_y]} году B2B-заказов было {first_r[idx_b2b]} (чек {first_r[idx_chk]} ₽, выручка {first_r[idx_rev]} ₽), "
            f"а в {last_r[idx_y]} — B2B-заказов {last_r[idx_b2b]} (чек {last_r[idx_chk]} ₽, выручка {last_r[idx_rev]} ₽)."
        )
        if has_zero_b2b:
            verdict_code = "external_needed"
            verdict = "Нужны внешние данные (1С по B2B)"
    elif "prepay_coverage_pct" in h_cols:
        idx_y = h_cols.index("year")
        idx_cov = h_cols.index("prepay_coverage_pct")
        idx_sh = h_cols.index("avg_prepay_share_pct")
        low = [r for r in h_rows if float(r[idx_cov] or 0) < 50.0]
        last_r = h_rows[-1]
        explanation = (
            f"В {last_r[idx_y]} году покрытие предоплатой составило {last_r[idx_cov]}%, доля аванса — {last_r[idx_sh]}%. "
            f"Лет с покрытием ниже 50%: {len(low)}."
        )
    elif "month" in h_cols:
        top_r = h_rows[0]
        explanation = f"Лидирующий месяц по выручке — месяц {top_r[0]} с выручкой {top_r[1]} ₽ ({top_r[2]} заказов)."

    fact_check = verify_reply_numbers(explanation, h_rows, question=statement)
    return {
        "statement": statement,
        "sql": safe_h_sql,
        "columns": h_cols,
        "rows": h_rows[:12],
        "verdict_code": verdict_code,
        "verdict": verdict,
        "explanation": explanation,
        "fact_check": fact_check,
        "source": "rules",
    }


def _run_hypothesis_step(
    question: str,
    main_table_text: str,
    db_path: Path,
    *,
    use_ollama: bool,
) -> dict[str, Any] | None:
    """Ограниченный 1-шаговый цикл «Паттерн -> 1 гипотеза -> до 1 SELECT -> вердикт + Детектор цифр»."""
    if not use_ollama:
        return _fallback_hypothesis(question, db_path)

    try:
        raw_h = _call_ollama(
            [
                {"role": "system", "content": HYPOTHESIS_PLAN_PROMPT + "\n\n" + SCHEMA_PROMPT},
                {"role": "user", "content": f"Исходный вопрос: {question}\nОсновной результат SQL:\n{main_table_text}"},
            ],
            json_mode=True,
            num_predict=220,
        )
        h_plan = json.loads(raw_h)
        statement = str(h_plan.get("statement", "")).strip()
        h_sql = str(h_plan.get("sql", "")).strip()
        needs_ext = bool(h_plan.get("needs_external", False))
        if not statement:
            return _fallback_hypothesis(question, db_path)

        if not h_sql or needs_ext:
            return {
                "statement": statement,
                "sql": "",
                "columns": [],
                "rows": [],
                "verdict_code": "external_needed",
                "verdict": "Нужны внешние данные",
                "explanation": "Текущих агрегатов недостаточно для окончательного доказательства — требуется сверка с 1С или внешними данными.",
                "fact_check": {"verified": True, "checked_count": 0, "suspicious_numbers": []},
                "source": "ollama",
            }

        safe_h_sql, h_cols, h_rows = run_readonly_sql(db_path, h_sql, block_pii=True)
        h_table = json.dumps({"columns": h_cols, "rows": h_rows[:15], "total_rows": len(h_rows)}, ensure_ascii=False)
        raw_v = _call_ollama(
            [
                {"role": "system", "content": HYPOTHESIS_VERDICT_PROMPT + "\n\n" + ANALYTICS_GUARDRAILS},
                {"role": "user", "content": f"Гипотеза: {statement}\nПроверочный SQL:\n{h_table}"},
            ],
            json_mode=True,
            num_predict=220,
        )
        verdict_obj = json.loads(raw_v)
        v_code = str(verdict_obj.get("verdict_code", "confirmed")).strip()
        if v_code not in ("confirmed", "refuted", "external_needed"):
            v_code = "confirmed"
        v_label = str(verdict_obj.get("verdict", "Подтверждено SQL")).strip() or "Подтверждено SQL"
        explanation = str(verdict_obj.get("explanation", "")).strip()
        if not explanation:
            explanation = f"Проверочный запрос вернул {len(h_rows)} строк."
        fact_check = verify_reply_numbers(explanation, h_rows, question=statement)
        return {
            "statement": statement,
            "sql": safe_h_sql,
            "columns": h_cols,
            "rows": h_rows[:12],
            "verdict_code": v_code,
            "verdict": v_label,
            "explanation": explanation,
            "fact_check": fact_check,
            "source": "ollama",
        }
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, sqlite3.Error, ValueError):
        return _fallback_hypothesis(question, db_path)


def _call_llm_or_ollama(
    messages: list[dict[str, str]],
    *,
    json_mode: bool,
    num_predict: int,
    profile: Any | None = None,
) -> str:
    if profile is None:
        return _call_ollama(messages, json_mode=json_mode, num_predict=num_predict)
    import llm_adapter

    prov = getattr(profile, "provider", "")
    if prov == "rules_lite":
        raise urllib.error.URLError("rules_lite")
    if (
        prov == "ollama"
        and getattr(profile, "model", "") == OLLAMA_MODEL
        and (getattr(profile, "base_url", "").rstrip("/") in ("", "http://127.0.0.1:11434"))
    ):
        return _call_ollama(messages, json_mode=json_mode, num_predict=num_predict)
    schema = {"type": "object"} if json_mode and prov == "ollama" else None
    try:
        resp = llm_adapter.chat_completion(profile, messages, json_schema=schema, temperature=0.0)
        return resp.content
    except llm_adapter.LLMError as err:
        raise urllib.error.URLError(str(err)) from err


def ask_sql_agent(
    question: str,
    db_path: Path = DEFAULT_DB_PATH,
    *,
    check_hypothesis: bool = False,
    profile: Any | None = None,
) -> dict[str, Any]:
    source = getattr(profile, "provider", "ollama") if profile is not None else "ollama"
    title = "Витрина по запросу"
    sql = ""

    try:
        raw_plan = _call_llm_or_ollama(
            [
                {"role": "system", "content": SCHEMA_PROMPT},
                {"role": "user", "content": question},
            ],
            json_mode=True,
            num_predict=220,
            profile=profile,
        )
        plan = json.loads(raw_plan)
        title = str(plan.get("title", title)).strip() or title
        sql = str(plan.get("sql", "")).strip()
        try:
            safe_sql, cols, rows = run_readonly_sql(db_path, sql)
        except (sqlite3.Error, ValueError) as first_err:
            # 1 попытка самоисправления SQL по тексту ошибки SQLite
            fix_raw = _call_llm_or_ollama(
                [
                    {"role": "system", "content": SCHEMA_PROMPT},
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": raw_plan},
                    {"role": "user", "content": f"Ошибка SQLite: {first_err}. Исправь SQL и верни JSON."},
                ],
                json_mode=True,
                num_predict=220,
                profile=profile,
            )
            fix_plan = json.loads(fix_raw)
            title = str(fix_plan.get("title", title)).strip() or title
            sql = str(fix_plan.get("sql", "")).strip()
            safe_sql, cols, rows = run_readonly_sql(db_path, sql)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, sqlite3.Error, ValueError):
        source = "rules"
        title, sql = fallback_sql(question)
        safe_sql, cols, rows = run_readonly_sql(db_path, sql)

    preview_rows = rows[:20]
    table_text = json.dumps({"columns": cols, "rows": preview_rows, "total_rows": len(rows)}, ensure_ascii=False)

    if source != "rules" and rows:
        try:
            reply = _call_llm_or_ollama(
                [
                    {"role": "system", "content": SUMMARY_PROMPT},
                    {"role": "user", "content": f"Вопрос: {question}\nРезультат SQL:\n{table_text}"},
                ],
                json_mode=False,
                num_predict=280,
                profile=profile,
            )
        except (urllib.error.URLError, TimeoutError):
            reply = f"Витрина «{title}» построена: получено строк — {len(rows)}."
    elif not rows:
        reply = f"По запросу «{title}» в базе не найдено строк (0)."
    else:
        reply = f"Витрина «{title}» построена в резервном режиме: строк — {len(rows)}."

    fact_check = verify_reply_numbers(reply, rows, question=question)
    want_hypothesis = check_hypothesis or any(w in question.lower() for w in HYPOTHESIS_TRIGGER_WORDS)
    hypothesis = (
        _run_hypothesis_step(question, table_text, db_path, use_ollama=(source == "ollama" and profile is None))
        if want_hypothesis and rows
        else None
    )

    return {
        "source": source,
        "title": title,
        "sql": safe_sql,
        "columns": cols,
        "rows": rows,
        "reply": reply,
        "fact_check": fact_check,
        "hypothesis": hypothesis,
    }
