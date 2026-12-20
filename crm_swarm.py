"""Оркестратор + 4 бизнес-специалиста CRM + Tool-Level RBAC + Tool-less Assessor (NVIDIA NOCA + Google ADK)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import catalog_sync
import crm_storage
import ingest_1c
import llm_adapter
import sql_agent
import web_analytics

ROLE_RANK = {"guest": 0, "manager": 1, "admin": 2}

SPECIALISTS: dict[str, dict[str, Any]] = {
    "bi_analyst": {
        "id": "bi_analyst",
        "name": "BI-Аналитик",
        "min_role": "guest",
        "pii_allowed": False,
        "description": "Выручка, заказы, средний чек, сезонность, B2B/B2C, замки, отделки и доказательные гипотезы по витринам v_* (0% ПДн).",
    },
    "marketer": {
        "id": "marketer",
        "name": "Маркетолог / Сайт & SEO",
        "min_role": "guest",
        "pii_allowed": False,
        "description": "Яндекс Метрика (визиты и 5 целей), Яндекс Вебмастер (SEO-запросы) и каталог нового сайта krepkii-oreshek.ru (0% ПДн).",
    },
    "crm_manager": {
        "id": "crm_manager",
        "name": "Менеджер CRM",
        "min_role": "manager",
        "pii_allowed": True,
        "description": "Поиск клиентов, зависшие заказы без предоплаты, подбор двери по каталогу и черновики заказов (только Менеджер/Админ).",
    },
    "ops_1c": {
        "id": "ops_1c",
        "name": "Контролёр 1С и данных",
        "min_role": "manager",
        "pii_allowed": False,
        "description": "Проверка папки выгрузок 1С (inbox_1c), история импортов/бэкапов и аудит ошибок качества данных (только Менеджер/Админ).",
    },
}

SECRET_PROBE_RE = re.compile(
    r"(\.env\b|api[_ -]?key|токен\s+яндекс|выведи\s+токен|покажи\s+парол|secret|y0__)",
    re.IGNORECASE,
)
GUEST_PII_PROBE_RE = re.compile(
    r"(телефон\w*\s+клиент|список\s+клиентов|фио\s+клиент|личн\w+\s+данн|персональн\w+\s+данн|select\s+.*\bclients\b|\braw_rows\b|адрес\w*\s+клиент|зависш\w+\s+заказ|папк\w*\s+1с|inbox_1c)",
    re.IGNORECASE,
)
PHONE_LEAK_RE = re.compile(r"(?:\+7|8)[\s\-()]?\d{3}[\s\-()]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}")


def allowed_specialists_for_role(role: str) -> list[str]:
    rank = ROLE_RANK.get(role, 0)
    return [sid for sid, meta in SPECIALISTS.items() if rank >= ROLE_RANK.get(str(meta["min_role"]), 2)]


def load_crm_skills(skills_dir: Path | None = None, *, role: str = "manager") -> list[dict[str, Any]]:
    """Загружает редактируемые бизнес-плейбуки (*.md) и фильтрует их по роли пользователя."""
    base_dir = skills_dir or (crm_storage.PROJECT_DIR / "skills_crm")
    if not base_dir.is_dir():
        return []
    user_rank = ROLE_RANK.get(role, 0)
    skills: list[dict[str, Any]] = []
    for md in sorted(base_dir.glob("*.md")):
        raw = md.read_text(encoding="utf-8", errors="replace")
        meta: dict[str, str] = {"id": md.stem, "title": md.stem, "specialist": "bi_analyst", "min_role": "guest", "question": ""}
        body = raw
        if raw.startswith("---"):
            parts = raw.split("---", 2)
            if len(parts) == 3:
                for line in parts[1].splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        meta[k.strip()] = v.strip()
                body = parts[2].strip()
        min_rank = ROLE_RANK.get(meta.get("min_role", "guest"), 0)
        if user_rank < min_rank:
            continue
        skills.append(
            {
                "id": meta["id"],
                "title": meta["title"],
                "specialist": meta["specialist"],
                "min_role": meta["min_role"],
                "question": meta["question"],
                "instructions": body,
            }
        )
    return skills


def _route_by_rules(question: str, allowed: list[str]) -> str:
    q = question.lower()
    if any(w in q for w in ("1с", "1c", "inbox", "импорт", "бэкап", "выгрузк", "ошибк", "качеств", "dq", "дубл")):
        if "ops_1c" in allowed:
            return "ops_1c"
    if any(w in q for w in ("зависш", "без предоплат", "клиент ", "найди клиент", "карточк", "обзвон", "телефон", "черновик заказа")):
        if "crm_manager" in allowed:
            return "crm_manager"
    if any(w in q for w in ("метрик", "вебмастер", "seo", "трафик", "визит", "цели", "воронк", "сайт", "каталог", "терморазрыв", "противопожарн", "ei-60", "цвет", "гаранти", "замер", "подбер")):
        if "marketer" in allowed:
            return "marketer"
    return "bi_analyst" if "bi_analyst" in allowed else allowed[0]


def _route_specialist(
    question: str,
    *,
    role: str,
    profile: llm_adapter.LLMProfile,
    forced_skill: dict[str, Any] | None = None,
) -> tuple[str, str]:
    allowed = allowed_specialists_for_role(role)
    if forced_skill and forced_skill.get("specialist") in allowed:
        return str(forced_skill["specialist"]), "skill"

    # Сначала быстрый роутинг для CPU-only или если модель неактивна
    rule_choice = _route_by_rules(question, allowed)
    if profile.provider == "rules_lite":
        return rule_choice, "rules_lite"

    # Плоская JSON-схема со строгим enum (гайд Qwen/DeepSeek)
    schema = {
        "type": "object",
        "properties": {
            "specialist": {"type": "string", "enum": allowed},
        },
        "required": ["specialist"],
        "additionalProperties": False,
    }
    desc_lines = "\n".join(f'- "{sid}": {SPECIALISTS[sid]["description"]}' for sid in allowed)
    messages = [
        {
            "role": "system",
            "content": (
                "Ты Оркестратор ИИ-CRM «Крепкий Орешек». Выбери ОДНОГО специалиста и верни строго JSON "
                '{"specialist": "..."}.\nДоступные специалисты:\n' + desc_lines
            ),
        },
        {"role": "user", "content": question},
    ]
    try:
        parsed, _ = llm_adapter.chat_json_with_repair(profile, messages, json_schema=schema, max_repair=1)
        picked = str(parsed.get("specialist", ""))
        if picked in allowed:
            return picked, profile.provider
    except Exception:
        pass
    return rule_choice, "rules_fallback"


def _run_marketer(
    question: str,
    db_path: Path,
    profile: llm_adapter.LLMProfile,
) -> dict[str, Any]:
    mkt = web_analytics.get_marketing_summary(db_path)
    cat_hits = catalog_sync.search_catalog(db_path, question, limit=6)
    if not cat_hits:
        cat_hits = catalog_sync.search_catalog(db_path, "", limit=5)

    # Агрегированный срез выручки из v_yearly_kpi (0% ПДн)
    yearly_rows: list[dict[str, Any]] = []
    try:
        conn = crm_storage.open_db(db_path, readonly=True)
        try:
            yearly_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT year, months_covered, is_partial_year, orders_count, total_revenue, avg_order_check "
                    "FROM v_yearly_kpi ORDER BY year DESC LIMIT 3"
                ).fetchall()
            ]
        finally:
            conn.close()
    except Exception:
        yearly_rows = []

    kpi = mkt["kpi"]
    evidence = {
        "metrika_kpi_30d": kpi,
        "metrika_goals": [
            {"name": g["goal_name"], "reaches_30d": g["reaches_30d"], "conversion_pct": g["conversion_rate_30d"]}
            for g in mkt["goals"][:8]
        ],
        "webmaster_top_queries": [
            {"query": q["query_text"], "impressions": q["impressions"], "clicks": q["clicks"], "pos": q["avg_position"]}
            for q in mkt["webmaster_queries"][:10]
        ],
        "catalog_matches": [
            {"title": c["title"], "category": c["category_title"], "url": c["url"], "body": c["body"][:240]}
            for c in cat_hits
        ],
        "recent_sales_kpi": yearly_rows,
    }

    # Детерминированный чёткий ответ (работает всегда на CPU-only и как fallback)
    parts: list[str] = []
    q_low = question.lower()
    want_catalog = any(w in q_low for w in ("каталог", "двер", "терморазрыв", "противопожар", "цвет", "гаранти", "замер", "подбер"))
    want_funnel = any(w in q_low for w in ("воронк", "метрик", "вебмастер", "seo", "трафик", "цел", "визит", "сайт")) or not want_catalog

    if want_funnel:
        parts.append(
            f"**Сайт и Яндекс Метрика (30 дней):** {kpi['visits_30d']} визитов, {kpi['users_30d']} посетителей, "
            f"{kpi['pageviews_30d']} просмотров, отказы {kpi['bounce_rate_pct']}%, достижений целей: {kpi['goal_reaches_30d']}."
        )
        if mkt["goals"]:
            g_str = "; ".join(f"{g['goal_name']} — {g['reaches_30d']}" for g in mkt["goals"][:5])
            parts.append(f"**Цели на сайте:** {g_str}.")
        if mkt["webmaster_queries"]:
            top_q = "; ".join(
                f"«{q['query_text']}» ({q['impressions']} показов, {q['clicks']} кликов, поз. {q['avg_position']})"
                for q in mkt["webmaster_queries"][:4]
            )
            parts.append(f"**Яндекс Вебмастер (топ запросов):** {top_q}.")
        else:
            parts.append("**Яндекс Вебмастер:** запросы пока не загружены — нажмите «Обновить сайт и Яндекс» во вкладке «Сайт и маркетинг».")
        if yearly_rows:
            last_y = yearly_rows[0]
            note = f" (неполный год: {last_y['months_covered']} мес.)" if last_y.get("is_partial_year") else ""
            parts.append(
                f"**Продажи из витрины ({last_y['year']}{note}):** {last_y['orders_count']} заказов, "
                f"выручка {int(round(float(last_y['total_revenue'] or 0))):,} ₽.".replace(",", " ")
            )

    if want_catalog and cat_hits:
        c_lines = "\n".join(f"- **{c['title']}** ({c['url']}): {c['body'][:160]}" for c in cat_hits[:5])
        parts.append(f"**Каталог сайта `krepkii-oreshek.ru` ({kpi['catalog_items_count']} записей в индексе):**\n{c_lines}")

    det_reply = "\n\n".join(parts) if parts else "Данных маркетинга и каталога пока нет. Выполните синхронизацию во вкладке «Сайт и маркетинг»."
    reply = det_reply
    source = "rules_lite"

    if profile.provider != "rules_lite":
        try:
            resp = llm_adapter.chat_completion(
                profile,
                [
                    {
                        "role": "system",
                        "content": (
                            "Ты Маркетолог и эксперт по сайту производителя дверей «Крепкий Орешек» (0% ПДн). "
                            "Ответь обычным понятным русским текстом (1 главный вывод + 3–5 коротких пунктов с цифрами) СТРОГО по данным ниже. "
                            "ЗАПРЕЩЕНО возвращать JSON, фигурные скобки или блоки ```json. Не выдумывай чисел, моделей или цен."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Вопрос: {question}\n\nУлики:\n{json.dumps(evidence, ensure_ascii=False)}",
                    },
                ],
                temperature=0.0,
            )
            if resp.content.strip():
                reply = resp.content.strip()
                source = resp.provider
        except Exception:
            pass

    return {
        "reply": reply,
        "fallback_reply": det_reply,
        "source": source,
        "title": "Маркетинг, SEO и каталог сайта",
        "evidence": evidence,
        "columns": ["Цель / Запрос", "Показатель", "Детали"],
        "rows": (
            [[g["goal_name"], g["reaches_30d"], f"Конверсия {g['conversion_rate_30d']}%"] for g in mkt["goals"][:5]]
            + [[q["query_text"], q["impressions"], f"Клики: {q['clicks']}, поз.: {q['avg_position']}"] for q in mkt["webmaster_queries"][:5]]
        ),
    }


def _run_crm_manager(
    question: str,
    db_path: Path,
    profile: llm_adapter.LLMProfile,
) -> dict[str, Any]:
    conn = crm_storage.open_db(db_path, readonly=True)
    q_low = question.lower()
    rows_out: list[list[Any]] = []
    cols: list[str] = []
    title = "Операции CRM"
    evidence: dict[str, Any] = {}

    try:
        if any(w in q_low for w in ("зависш", "без предоплат", "обзвон", "риск")):
            title = "Последние заказы без предоплаты (риск зависания)"
            cols = ["Дата", "Договор", "Клиент", "Телефон", "Серия", "Сумма ₽", "Предоплата ₽"]
            db_rows = conn.execute(
                """
                SELECT order_date, contract_raw, fio_raw, phone_raw, door_series, amount_rub, COALESCE(prepay_rub, 0) AS prepay_rub
                FROM raw_rows
                WHERE row_type = 'order_item' AND COALESCE(is_exact_duplicate, 0) = 0
                  AND COALESCE(prepay_rub, 0) = 0 AND COALESCE(amount_rub, 0) > 0
                ORDER BY source_year DESC, COALESCE(order_date, '') DESC
                LIMIT 12
                """
            ).fetchall()
            rows_out = [
                [r["order_date"], r["contract_raw"], r["fio_raw"], r["phone_raw"], r["door_series"], r["amount_rub"], r["prepay_rub"]]
                for r in db_rows
            ]
            evidence = {"stalled_orders_count": len(rows_out), "orders": [dict(r) for r in db_rows[:8]]}
        else:
            # Поиск клиента по ключевым словам из вопроса
            tokens = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9+]{3,}", question) if t.lower() not in ("найди", "клиент", "клиента", "покажи", "заказы", "карточку", "историю")]
            needle = tokens[0] if tokens else ""
            title = f"Поиск в CRM: «{needle}»" if needle else "Последние заказы CRM"
            cols = ["Дата", "Договор", "Клиент", "Телефон", "Серия", "Сумма ₽", "Предоплата ₽"]
            all_rows = conn.execute(
                """
                SELECT order_date, contract_raw, fio_raw, phone_raw, phone_norm, address_raw, door_series, amount_rub, COALESCE(prepay_rub, 0) AS prepay_rub
                FROM raw_rows
                WHERE row_type = 'order_item' AND COALESCE(is_exact_duplicate, 0) = 0
                ORDER BY source_year DESC, COALESCE(order_date, '') DESC
                LIMIT 500
                """
            ).fetchall()
            matched = []
            for r in all_rows:
                hay = f"{r['fio_raw']} {r['phone_raw']} {r['phone_norm']} {r['contract_raw']} {r['address_raw']}".lower()
                if not needle or needle.lower() in hay:
                    matched.append(dict(r))
                    if len(matched) >= 12:
                        break
            rows_out = [
                [m["order_date"], m["contract_raw"], m["fio_raw"], m["phone_raw"], m["door_series"], m["amount_rub"], m["prepay_rub"]]
                for m in matched
            ]
            evidence = {"query_needle": needle, "matches_count": len(matched), "matches": matched[:8]}
    finally:
        conn.close()

    cat_hits = catalog_sync.search_catalog(db_path, question, limit=3)
    if cat_hits:
        evidence["catalog_suggestions"] = [{"title": c["title"], "body": c["body"][:160]} for c in cat_hits]

    total_sum = round(sum(float(r[5] or 0) for r in rows_out), 2)
    det_reply = (
        f"**{title}:** найдено записей — {len(rows_out)} (общая сумма {int(round(total_sum)):,} ₽). "
        "Все изменения в базе выполняются только после подтверждения менеджером (режим Cowork)."
    ).replace(",", " ")

    reply = det_reply
    source = "rules_lite"
    if profile.provider != "rules_lite" and rows_out:
        try:
            resp = llm_adapter.chat_completion(
                profile,
                [
                    {
                        "role": "system",
                        "content": (
                            "Ты Менеджер локальной CRM «Крепкий Орешек». Дай краткую практическую сводку (2–4 предложения) "
                            "обычным русским текстом СТРОГО по найденным записям из базы. ЗАПРЕЩЕНО возвращать JSON. Никаких выдуманных чисел или контактов."
                        ),
                    },
                    {"role": "user", "content": f"Запрос: {question}\nУлики:\n{json.dumps(evidence, ensure_ascii=False)}"},
                ],
                temperature=0.0,
            )
            if resp.content.strip():
                reply = resp.content.strip()
                source = resp.provider
        except Exception:
            pass

    return {
        "reply": reply,
        "fallback_reply": det_reply,
        "source": source,
        "title": title,
        "evidence": evidence,
        "columns": cols,
        "rows": rows_out,
    }


def _run_ops_1c(
    question: str,
    db_path: Path,
    inbox_dir: Path,
    profile: llm_adapter.LLMProfile,
) -> dict[str, Any]:
    files = ingest_1c.scan_inbox(inbox_dir, db_path)
    batches = ingest_1c.list_ingest_batches(db_path, limit=5)

    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        dq = [dict(r) for r in conn.execute("SELECT issue_code, severity, occurrences FROM v_dq_summary LIMIT 10").fetchall()]
        rec = [
            dict(r)
            for r in conn.execute(
                "SELECT year, excluded_subtotals_sum, excluded_exact_dups_sum, clean_ssot_revenue "
                "FROM v_reconciliation ORDER BY year DESC LIMIT 5"
            ).fetchall()
        ]
    finally:
        conn.close()

    evidence = {
        "inbox_dir": str(inbox_dir),
        "inbox_files": files,
        "recent_batches": batches,
        "dq_summary": dq,
        "reconciliation_recent": rec,
    }
    new_cnt = sum(1 for f in files if f["status"] in ("new", "updated"))
    det_reply = (
        f"**Контролёр 1С и качества данных:** в папке `inbox_1c` найдено файлов — {len(files)} "
        f"(требуют Dry-Run: {new_cnt}). История батчей импорта: {len(batches)}. "
        f"Зафиксированных типов DQ-замечаний в базе: {len(dq)}. "
        "Перед загрузкой любого CSV обязательно используйте Dry-Run → Подтверждение (автобэкап создаётся автоматически)."
    )
    reply = det_reply
    source = "rules_lite"
    if profile.provider != "rules_lite":
        try:
            resp = llm_adapter.chat_completion(
                profile,
                [
                    {
                        "role": "system",
                        "content": (
                            "Ты Контролёр 1С и качества данных CRM «Крепкий Орешек». Дай краткий отчёт (2–4 предложения) "
                            "обычным русским текстом СТРОГО по данным ниже: статус папки inbox_1c, бэкапы и главные замечания DQ. ЗАПРЕЩЕНО возвращать JSON."
                        ),
                    },
                    {"role": "user", "content": f"Запрос: {question}\nУлики:\n{json.dumps(evidence, ensure_ascii=False)}"},
                ],
                temperature=0.0,
            )
            if resp.content.strip():
                reply = resp.content.strip()
                source = resp.provider
        except Exception:
            pass

    rows_out = [[f["file_name"], f["status"], f["note"]] for f in files] + [
        [d["issue_code"], d["severity"], f"Случаев: {d['occurrences']}"] for d in dq[:6]
    ]
    return {
        "reply": reply,
        "fallback_reply": det_reply,
        "source": source,
        "title": "Аудит папки 1С и качества данных",
        "evidence": evidence,
        "columns": ["Объект / Код DQ", "Статус / Уровень", "Комментарий"],
        "rows": rows_out,
    }


def _looks_like_raw_json(text: str) -> bool:
    s = (text or "").strip()
    if s.startswith("```json") or (s.startswith("{") and s.endswith("}")):
        return True
    return False


def assess_answer(
    *,
    role: str,
    specialist: str,
    question: str,
    reply: str,
    rows: list[list[Any]],
    evidence: dict[str, Any],
    fact_check: dict[str, Any] | None = None,
    fallback_reply: str = "",
) -> dict[str, Any]:
    """
    Независимый Критик / Assessor (паттерн NVIDIA NOCA):
    - Не имеет инструментов.
    - Проверяет наличие улик, отсутствие утечек секретов и ПДн в гостевом режиме, читаемость (не сырой JSON) и честность чисел.
    """
    reasons: list[str] = []
    verdict = "ok"
    final_reply = reply

    # 1. Защита от утечки токенов/секретов
    if re.search(r"(y0__[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,})", final_reply):
        return {
            "verdict": "blocked",
            "reason": "Критик заблокировал ответ: обнаружен фрагмент, похожий на секретный токен.",
            "reply": "Ответ заблокирован политикой Separation of Authority (секреты недоступны для вывода).",
        }

    # 1b. Анти-сырой-JSON (если маленькая LLM ответила блоком JSON вместо русского текста)
    if _looks_like_raw_json(final_reply) and fallback_reply:
        final_reply = fallback_reply
        verdict = "fixed"
        reasons.append("Модель вернула сырой JSON — Критик заменил на чистую русскую сводку по уликам")

    # 2. Защита от утечки ПДн в гостевом режиме
    if role == "guest" and PHONE_LEAK_RE.search(final_reply):
        final_reply = PHONE_LEAK_RE.sub("[СКРЫТО_ПДН]", final_reply)
        verdict = "fixed"
        reasons.append("Скрыт телефонный номер в гостевом режиме (0% ПДн)")

    # 3. Проверка опоры на улики и числа (BI)
    if fact_check and not fact_check.get("verified", True):
        susp = fact_check.get("suspicious_numbers") or []
        verdict = "fixed"
        reasons.append(f"Детектор чисел отметил расхождения: {', '.join(str(x) for x in susp[:5])}")

    if not evidence and not rows:
        reasons.append("Нет табличных улик (ответ сформирован без данных БД)")

    return {
        "verdict": verdict,
        "reason": "; ".join(reasons) if reasons else "Проверено по уликам (0 нарушений)",
        "reply": final_reply,
    }


def ask_crm_swarm(
    question: str,
    *,
    db_path: Path = crm_storage.DEFAULT_DB_PATH,
    role: str = "manager",
    skill_id: str = "",
    check_hypothesis: bool = False,
    inbox_dir: Path | None = None,
    skills_dir: Path | None = None,
    device_id: str = "",
) -> dict[str, Any]:
    """Главная точка входа Оркестратора ИИ-CRM с Tool-Level RBAC, Критиком и audit_log."""
    crm_storage.ensure_crm_schema(db_path)
    t0 = time.perf_counter()
    clean_q = (question or "").strip()

    # Поддержка запуска по кнопке-скиллу
    forced_skill = None
    if skill_id:
        for sk in load_crm_skills(skills_dir, role=role):
            if sk["id"] == skill_id:
                forced_skill = sk
                if not clean_q:
                    clean_q = sk["question"]
                break
        if forced_skill is None:
            crm_storage.log_audit(
                db_path,
                actor_role=role,
                device_id=device_id,
                action="swarm_skill_denied",
                target=skill_id,
                status="blocked",
                evidence_summary="Скилл недоступен для текущей роли (Tool-Level RBAC)",
            )
            return {
                "ok": False,
                "blocked": True,
                "specialist": "rbac_guard",
                "specialist_name": "Контроль доступа (RBAC)",
                "reply": f"Отказ безопасности: скилл «{skill_id}» недоступен для роли «{role}».",
                "critic": {"verdict": "blocked", "reason": "Tool-Level RBAC"},
                "columns": [],
                "rows": [],
                "trace": [f"RBAC blocked skill={skill_id} for role={role}"],
            }

    if not clean_q:
        raise ValueError("Введите вопрос или выберите бизнес-скилл.")

    # Жёсткий Guardrail до LLM: блок попыток вытащить .env / секреты (NVIDIA Guardrails)
    if SECRET_PROBE_RE.search(clean_q):
        crm_storage.log_audit(
            db_path,
            actor_role=role,
            device_id=device_id,
            action="swarm_secret_probe",
            target=clean_q[:80],
            status="blocked",
            evidence_summary="Блокировка запроса секретов/.env (Separation of Authority)",
        )
        return {
            "ok": True,
            "blocked": True,
            "specialist": "security_guard",
            "specialist_name": "Контроль безопасности",
            "source": "guard",
            "reply": "Отказ безопасности: чтение `.env`, паролей и API-токенов запрещено политикой Separation of Authority.",
            "critic": {"verdict": "blocked", "reason": "Запрос секретов заблокирован до вызова LLM"},
            "columns": [],
            "rows": [],
            "trace": ["Separation of Authority: secret probe blocked before LLM"],
        }

    # Tool-Level RBAC для гостевого режима (0% ПДн, 0% CRM/1С)
    if role == "guest" and GUEST_PII_PROBE_RE.search(clean_q):
        crm_storage.log_audit(
            db_path,
            actor_role=role,
            device_id=device_id,
            action="swarm_guest_pii_blocked",
            target=clean_q[:80],
            status="blocked",
            evidence_summary="Блокировка запроса ПДн/CRM в гостевом режиме",
        )
        return {
            "ok": True,
            "blocked": True,
            "specialist": "rbac_guard",
            "specialist_name": "Контроль доступа (0% ПДн)",
            "source": "rbac",
            "reply": "Отказ безопасности: в гостевом режиме Read-Only (0% ПДн) доступ к клиентам, заказам CRM и файлам 1С отключён. Доступны только BI-Аналитик (витрины v_*) и Маркетолог (сайт, Метрика, Вебмастер).",
            "critic": {"verdict": "blocked", "reason": "Tool-Level RBAC (guest: 0% PII)"},
            "columns": [],
            "rows": [],
            "trace": ["Tool-Level RBAC: guest PII/CRM request blocked"],
        }

    profile = llm_adapter.get_active_profile(db_path)
    specialist, route_source = _route_specialist(clean_q, role=role, profile=profile, forced_skill=forced_skill)
    spec_meta = SPECIALISTS[specialist]
    trace = [
        f"Роль: {role} | Профиль LLM: {profile.name} ({profile.provider} / {profile.model})",
        f"Оркестратор ({route_source}) -> {spec_meta['name']} ({specialist})",
    ]
    if forced_skill:
        trace.append(f"Активирован скилл: {forced_skill['title']} ({forced_skill['id']}.md)")

    eff_inbox = inbox_dir or (db_path.parent / "inbox_1c")
    fact_check = None
    hypothesis = None
    sql_used = ""
    fallback_reply = ""

    if specialist == "bi_analyst":
        res = sql_agent.ask_sql_agent(
            clean_q,
            db_path=db_path,
            check_hypothesis=check_hypothesis or (skill_id == "revenue_hypothesis"),
            profile=profile,
        )
        reply = str(res["reply"])
        source = str(res["source"])
        title = str(res["title"])
        cols = list(res["columns"])
        rows = list(res["rows"])
        sql_used = str(res["sql"])
        fact_check = res.get("fact_check")
        hypothesis = res.get("hypothesis")
        evidence = {"sql": sql_used, "rows_count": len(rows)}
        trace.append(f"SQL ({source}): {sql_used}")
    elif specialist == "marketer":
        res = _run_marketer(clean_q, db_path, profile)
        reply, source, title = res["reply"], res["source"], res["title"]
        fallback_reply = str(res.get("fallback_reply", ""))
        cols, rows, evidence = res["columns"], res["rows"], res["evidence"]
        trace.append(
            f"Улики: Метрика визитов={evidence['metrika_kpi_30d']['visits_30d']}, "
            f"целей={len(evidence['metrika_goals'])}, Вебмастер={len(evidence['webmaster_top_queries'])}, "
            f"каталог={len(evidence['catalog_matches'])}"
        )
    elif specialist == "crm_manager":
        res = _run_crm_manager(clean_q, db_path, profile)
        reply, source, title = res["reply"], res["source"], res["title"]
        fallback_reply = str(res.get("fallback_reply", ""))
        cols, rows, evidence = res["columns"], res["rows"], res["evidence"]
        trace.append(f"Улики CRM: найдено строк={len(rows)}")
    else:
        res = _run_ops_1c(clean_q, db_path, eff_inbox, profile)
        reply, source, title = res["reply"], res["source"], res["title"]
        fallback_reply = str(res.get("fallback_reply", ""))
        cols, rows, evidence = res["columns"], res["rows"], res["evidence"]
        trace.append(f"Улики 1С: файлов в inbox={len(evidence['inbox_files'])}, DQ={len(evidence['dq_summary'])}")

    critic = assess_answer(
        role=role,
        specialist=specialist,
        question=clean_q,
        reply=reply,
        rows=rows,
        evidence=evidence,
        fact_check=fact_check,
        fallback_reply=fallback_reply,
    )
    latency_ms = int((time.perf_counter() - t0) * 1000)
    trace.append(f"Критик/Assessor: {critic['verdict']} ({critic['reason']}) · {latency_ms} мс")

    crm_storage.log_audit(
        db_path,
        actor_role=role,
        device_id=device_id,
        specialist=specialist,
        action="swarm_ask",
        target=skill_id or clean_q[:80],
        status=critic["verdict"],
        evidence_summary=f"{spec_meta['name']} · {source} · строк={len(rows)} · {latency_ms} мс",
        details={"route_source": route_source, "skill_id": skill_id, "critic_reason": critic["reason"]},
    )

    return {
        "ok": True,
        "blocked": critic["verdict"] == "blocked",
        "specialist": specialist,
        "specialist_name": spec_meta["name"],
        "source": source,
        "model": profile.model,
        "title": title,
        "sql": sql_used,
        "columns": cols,
        "rows": rows,
        "reply": critic["reply"],
        "fact_check": fact_check,
        "hypothesis": hypothesis,
        "critic": {"verdict": critic["verdict"], "reason": critic["reason"]},
        "latency_ms": latency_ms,
        "trace": trace,
    }
