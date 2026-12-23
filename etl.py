"""ETL-конвейер: Excel (2015–2024+) -> единая SQLite БД (Single Source of Truth) + SQL-витрины."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

DEFAULT_SOURCE_DIR = Path(r"C:\Users\caba9\Downloads\project_clients")
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
MARTS_SQL_PATH = PROJECT_DIR / "marts.sql"
PROFILE_PATH = PROJECT_DIR / "company_profile.json"

NO_CONTRACT_MARKERS = {"б/д", "б\\д", "б.д", "б.д.", "без договора", "-", "—"}

LEGACY_COLUMN_ORDER = (
    "order_date",
    "ready_date",
    "contract",
    "fio",
    "address",
    "door_thickness",
    "phone",
    "door_col_h",
    "ext_finish",
    "int_finish",
    "locks",
    "amount",
    "prepay",
)

HEADER_MATCHERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("order_date", ("дата заказа",)),
    ("ready_date", ("дата готовности",)),
    ("contract", ("договор", "счет", "счёт")),
    ("fio", ("ф.и.о", "фио", "заказчик", "клиент", "предприят", "организац", "наименован")),
    ("address", ("адрес",)),
    ("door_thickness", ("толщин",)),
    ("phone", ("телефон", "контактн")),
    ("door_col_h", ("размер", "цена двери")),
    ("ext_finish", ("наружн",)),
    ("int_finish", ("внутренн",)),
    ("locks", ("замк",)),
    ("amount", ("сумма заказа", "сумма")),
    ("prepay", ("предопл",)),
    ("balance", ("остаток",)),
)

B2B_KEYWORDS = (
    "ооо", "оао", "зао", "пао", "тсж", "жск", "мбу", "гбу", "фгуп",
    "школа", "детский сад", "больница", "поликлиника", "администрац",
    "завод", "комбинат", "ук ", "ип ", "счет", "сч ", "сч.", "безнал", "ндс",
)

DISTRICT_STREETS: dict[str, tuple[str, ...]] = {
    "Зашекснинский": (
        "шекснинск", "октябрьск", "раахе", "ленинградск", "любецк", "городецк",
        "рыбинск", "наседкин", "монтклер", "батюшков", "матуринск", "сазонов",
        "ленинград", "шекснин", "октябр", "годовиков", "ольхов",
    ),
    "Заягорбский": (
        "побед", "архангельск", "краснодонц", "первомайск", "беляев", "олимпийск",
        "юбилейн", "гогол", "моченков", "командарм", "белов", "суворов", "остинск",
        "краснодон", "белинск", "к. белова", "к.белова",
    ),
    "Индустриальный": (
        "ленин", "металлург", "сталевар", "горьк", "верещаг", "советск", "вологодск",
        "бардин", "ломоносов", "луначарск", "строител", "комсомольск", "карла либкнехт",
        "карла маркс", "максима горьк", "менделеев", "ледовый", "чкалов", "устюженск",
        "красная", "красн", "московск", "набережн", "труда", "мамлеев", "парков", "химик", "ветеран",
    ),
    "Северный": (
        "пионерск", "северное ш", "молодежн", "кирилловск", "маяковск", "тина",
    ),
    "Пригород / район": (
        "малечкин", "тоншалов", "ирдоматк", "ботов", "суда", "мякса", "климовск",
        "нелазск", "кадуй", "шексна", "вологд", "белозерск", "кириллов", "д.", "пос.", "п.", "с.",
    ),
}

STREET_ALIASES: dict[str, str] = {
    "победы": "пр. Победы",
    "пр. победы": "пр. Победы",
    "пр.победы": "пр. Победы",
    "пр-т победы": "пр. Победы",
    "ленина": "ул. Ленина",
    "раахе": "ул. Раахе",
    "шекснинский": "Шекснинский пр.",
    "октябрьский": "Октябрьский пр.",
    "краснодонцев": "ул. Краснодонцев",
    "ленинградская": "ул. Ленинградская",
    "архангельская": "ул. Архангельская",
    "м. горького": "ул. М. Горького",
    "м.горького": "ул. М. Горького",
    "горького": "ул. М. Горького",
    "первомайская": "ул. Первомайская",
    "вологодская": "ул. Вологодская",
    "любецкая": "ул. Любецкая",
    "городецкая": "ул. Городецкая",
    "сталеваров": "ул. Сталеваров",
    "рыбинская": "ул. Рыбинская",
    "металлургов": "ул. Металлургов",
    "олимпийская": "ул. Олимпийская",
    "остинская": "ул. Остинская",
    "беляева": "ул. Беляева",
    "верещагина": "ул. Верещагина",
    "моченкова": "ул. Моченкова",
    "гоголя": "ул. Гоголя",
    "луначарского": "пр. Луначарского",
    "северное шоссе": "Северное шоссе",
    "юбилейная": "ул. Юбилейная",
    "красная": "ул. Красная",
    "ломоносова": "ул. Ломоносова",
    "батюшкова": "ул. Батюшкова",
    "годовикова": "ул. Годовикова",
    "к. белова": "ул. Командарма Белова",
    "к.белова": "ул. Командарма Белова",
    "московский": "Московский пр.",
    "комсомольская": "ул. Комсомольская",
    "набережная": "ул. Набережная",
    "белинского": "ул. Белинского",
    "кирилловское шоссе": "Кирилловское шоссе",
    "труда": "ул. Труда",
    "наседкина": "ул. Наседкина",
    "советский": "Советский пр.",
    "ольховая": "ул. Ольховая",
    "суворова": "ул. Суворова",
    "мамлеева": "ул. Мамлеева",
    "парковая": "ул. Парковая",
    "строителей": "пр. Строителей",
    "химиков": "ул. Химиков",
    "ветеранов": "ул. Ветеранов",
    "п. малечкино": "п. Малечкино",
    "малечкино": "п. Малечкино",
    "п. кадуй": "п. Кадуй",
    "кадуй": "п. Кадуй",
}


def normalize_door_series(val: Any) -> tuple[str, int, int]:
    """Возвращает (серия_двери, is_fireproof, has_thermo)."""
    raw = clean_str(val).lower()
    if not raw:
        return "Не указано", 0, 0
    is_fire = 1 if ("прот" in raw or "пож" in raw or "ei" in raw) else 0
    has_thermo = 1 if "термо" in raw else 0
    if "решет" in raw or "решёт" in raw:
        return "Решётка", is_fire, has_thermo
    if "ремонт" in raw:
        return "Ремонт / сервис", is_fire, has_thermo
    m = re.search(r"д\s*=?\s*(\d{2,3})", raw)
    if m:
        num = m.group(1)
        if is_fire:
            return f"Д={num} Противопожарная", 1, has_thermo
        if has_thermo:
            return f"Д={num} Терморазрыв", is_fire, 1
        return f"Д={num}", is_fire, has_thermo
    return "Прочее", is_fire, has_thermo


def normalize_finish_group(val: Any, is_internal: bool = False) -> str:
    raw = clean_str(val).lower()
    if not raw:
        return "Не указано"
    if "лдсп" in raw:
        return "ЛДСП"
    if "мдф" in raw or "фрез" in raw or "панел" in raw:
        return "МДФ / панель"
    m_ral = re.search(r"\b(8017|7040|7035|7004|8019|9003|9005|9016|7024|7016|6005|5005|3005)\b", raw)
    if m_ral:
        return f"RAL {m_ral.group(1)}"
    if "антик" in raw and ("черн" in raw or "чёрн" in raw):
        return "Антик чёрный"
    if "ап." in raw or "ап " in raw or "апельсин" in raw or ("антик" in raw and "кор" in raw):
        return "Ап. Кор / Антик кор."
    if "антик" in raw:
        return "Антик (прочий)"
    if "шагрен" in raw:
        return "Шагрень"
    if "бел" in raw:
        return "Белый / эмаль"
    if "рал" in raw or "ral" in raw or "порош" in raw or "к-03" in raw:
        return "Порошок / RAL (прочие)"
    return "Прочее" if not is_internal else "Прочее (внутр.)"


def normalize_lock_brand(val: Any) -> tuple[str, int]:
    """Возвращает (основной_бренд_или_тип, has_closer)."""
    raw = clean_str(val).lower()
    if not raw:
        return "Не указано", 0
    has_closer = 1 if "доводчик" in raw else 0
    if "противопож" in raw or "пожар" in raw:
        return "Противопожарный", has_closer
    if "меттем" in raw:
        return "Меттем", has_closer
    if "апекс" in raw or "apecs" in raw:
        return "Апекс (Apecs)", has_closer
    if "кале" in raw or "kale" in raw:
        return "Кале (Kale)", has_closer
    if "гардиан" in raw or "guardian" in raw:
        return "Гардиан", has_closer
    if "бордер" in raw or "border" in raw:
        return "Бордер", has_closer
    if "эльбор" in raw:
        return "Эльбор", has_closer
    if "чиза" in raw or "cisa" in raw:
        return "Cisa", has_closer
    if "свои" in raw or "клиент" in raw:
        return "Замки клиента", has_closer
    return "Прочие / комбо", has_closer


def normalize_street_and_delivery(val: Any) -> tuple[str, str, str]:
    """Возвращает (delivery_mode, street_norm, district)."""
    raw = clean_str(val)
    low = raw.lower()
    if not low:
        return "Не указано", "Не указано", "Не указано"
    if "без уст" in low or "без дост" in low or "самовывоз" in low:
        return "Самовывоз / без установки", "Самовывоз / без установки", "Самовывоз / без установки"

    head = re.split(r"\s+\d|\s*д\.\s*\d|\s*кв\.|,", low)[0].strip(" .,-")
    head = re.sub(r"^(ул\.|улица|пер\.|переулок)\s+", "", head).strip()
    if head in STREET_ALIASES:
        street = STREET_ALIASES[head]
    elif head:
        street = head.title()
    else:
        street = "Прочие адреса"

    district = "Прочие / не определён"
    check_text = f"{head} {low}"
    for dist_name, patterns in DISTRICT_STREETS.items():
        if any(pat in check_text for pat in patterns):
            district = dist_name
            break
    return "Установка / доставка", street, district


def clean_str(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val)).strip()


def parse_date(val: Any) -> tuple[str | None, str | None]:
    """Возвращает (ISO YYYY-MM-DD | None, dq_flag | None) с проверкой диапазона лет 2010..2035."""
    if val is None or clean_str(val) == "":
        return None, None
    if isinstance(val, datetime):
        d_obj = val.date()
        if not (2010 <= d_obj.year <= 2035):
            return None, "OUT_OF_RANGE_DATE"
        return d_obj.isoformat(), None
    if isinstance(val, date):
        if not (2010 <= val.year <= 2035):
            return None, "OUT_OF_RANGE_DATE"
        return val.isoformat(), None
    text = clean_str(val)
    # Сначала проверяем ISO-формат YYYY-MM-DD (чтобы "2026-12-01" не парсилось как "26-12-01")
    m_iso = re.search(r"(?<!\d)(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})(?!\d)", text)
    if m_iso:
        y = int(m_iso.group(1))
        if not (2010 <= y <= 2035):
            return None, "OUT_OF_RANGE_DATE"
        try:
            return date(y, int(m_iso.group(2)), int(m_iso.group(3))).isoformat(), "STRING_DATE"
        except ValueError:
            return None, "INVALID_DATE"
    # Поддержка строк вида "27,04,2017", "27.04.2017", "27/04/17", "19..11.2024"
    m = re.search(r"(?<!\d)(\d{1,2})[.,/\-]+(\d{1,2})[.,/\-]+(\d{2,4})(?!\d)", text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        if not (2010 <= y <= 2035):
            return None, "OUT_OF_RANGE_DATE"
        try:
            return date(y, mo, d).isoformat(), "STRING_DATE"
        except ValueError:
            return None, "INVALID_DATE"
    return None, "INVALID_DATE"


def parse_money(val: Any) -> tuple[float | None, str | None]:
    """Возвращает (число | None, dq_flag | None)."""
    if val is None or clean_str(val) == "":
        return None, None
    if isinstance(val, (int, float)):
        v = round(float(val), 2)
        if v < 0:
            return v, "NEGATIVE_AMOUNT"
        return v, None
    text = clean_str(val).replace(" ", "").replace(",", ".")
    # Безопасный разбор простого произведения вида "31330*5" (строго два числа)
    m_mul = re.fullmatch(r"(\d+(?:\.\d+)?)\*(\d+(?:\.\d+)?)", text)
    if m_mul:
        v = round(float(m_mul.group(1)) * float(m_mul.group(2)), 2)
        return v, "FORMULA_TEXT_MONEY"
    try:
        v = round(float(text), 2)
        if v < 0:
            return v, "NEGATIVE_AMOUNT"
        return v, "STRING_NUMBER"
    except ValueError:
        return None, "NON_NUMERIC_MONEY"


def normalize_phone(val: Any) -> tuple[str | None, str, str | None]:
    """Возвращает (нормализованный телефон, тип, dq_flag | None)."""
    raw = clean_str(val)
    if not raw:
        return None, "missing", "MISSING_PHONE"
    # Сначала пробуем вытащить первый валидный российский мобильный номер
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None, "invalid", "NON_STANDARD_PHONE"
    if len(digits) == 11 and digits[0] in ("7", "8"):
        return "+7" + digits[1:], "mobile", None
    if len(digits) == 10 and digits[0] == "9":
        return "+7" + digits, "mobile", None
    if len(digits) == 6:
        return "8202" + digits, "city_cherepovets", None
    if len(digits) > 11:
        m_mob = re.search(r"[78](9\d{9})", digits)
        if m_mob:
            return "+7" + m_mob.group(1), "mobile", "MULTI_PHONE"
        m_mob10 = re.search(r"(9\d{9})", digits)
        if m_mob10:
            return "+7" + m_mob10.group(1), "mobile", "MULTI_PHONE"
        return digits[:11], "other", "MULTI_PHONE"
    return digits, "non_standard", "NON_STANDARD_PHONE"


def normalize_contract(val: Any) -> str:
    raw = clean_str(val)
    if not raw:
        return ""
    # Убираем .0 у float-целых из Excel
    if re.fullmatch(r"\d+\.0", raw):
        raw = raw[:-2]
    return raw.lower()


def detect_client_type(contract_norm: str, fio_raw: str, base_channel: str = "legacy_mixed") -> str:
    if base_channel == "cashless":
        return "B2B"
    combined = f"{contract_norm} {fio_raw.lower()}"
    if any(kw in combined for kw in B2B_KEYWORDS):
        return "B2B"
    return "B2C"


def detect_file_channel(path: Path) -> str:
    """Определяет канал файла по его имени (cashless / cash / legacy_mixed)."""
    low = path.stem.lower()
    if "cashless" in low or "безнал" in low or "beznal" in low:
        return "cashless"
    if "cash" in low or "нал" in low or "nal" in low:
        return "cash"
    return "legacy_mixed"


def is_direct_cashbox_note(text: str) -> bool:
    """Определяет пометку «Сашин заказ» / «Заказ Саша» (деньги непосредственно в кассу)."""
    low = clean_str(text).lower()
    return bool(low and re.search(r"саш", low))


def detect_legal_entity(contract_raw: str, base_channel: str) -> str:
    """Определяет НАШЕ юрлицо (ИП vs ООО) строго по колонке договора/счёта и каналу файла."""
    low = clean_str(contract_raw).lower()
    if base_channel == "cashless":
        if re.search(r"(?:^|[^а-яa-z])ип(?:$|[^а-яa-z])", low) or "от ип" in low or low.endswith("ип") or "белояров" in low:
            return "ИП"
        if "ооо" in low or "гордсавер" in low or "белта" in low:
            return "ООО"
        return "Не указано"
    if base_channel == "cash":
        if "ооо" in low or "гордсавер" in low or "белта" in low:
            return "ООО"
        return "ИП"
    return "Не указано"


def detect_payment_terms(
    total_amount: float,
    total_prepay: float,
    prepay_raw_text: str = "",
    extra_notes_text: str = "",
) -> str:
    """Классифицирует условия оплаты на старте сделки (стандарт Odoo / 1С:УНФ)."""
    combined = f"{prepay_raw_text} {extra_notes_text}".lower()
    if "взаимозач" in combined or "взаимоч" in combined:
        return "barter"
    if "рассрочк" in combined:
        return "installment"
    if "долг" in combined:
        return "postpay_debt"
    if total_amount > 0 and total_prepay >= total_amount:
        return "prepaid_full"
    if total_prepay > 0:
        return "prepaid_partial"
    return "unknown"


def parse_money_with_qty(val: Any) -> tuple[float | None, int, str | None]:
    """Возвращает (сумма | None, количество_единиц, dq_flag | None), распознавая 'цена*кол-во' (напр. 52120*13)."""
    if val is None or clean_str(val) == "":
        return None, 1, None
    if isinstance(val, (int, float)):
        v, fl = parse_money(val)
        return v, 1, fl
    text = clean_str(val).replace(" ", "").replace(",", ".")
    m_mul = re.fullmatch(r"(\d+(?:\.\d+)?)\*(\d+(?:\.\d+)?)", text)
    if m_mul:
        a, b = float(m_mul.group(1)), float(m_mul.group(2))
        total = round(a * b, 2)
        if b.is_integer() and 2 <= int(b) <= 200 and a >= 500:
            qty = int(b)
        elif a.is_integer() and 2 <= int(a) <= 200 and b >= 500:
            qty = int(a)
        else:
            qty = 1
        return total, qty, "FORMULA_TEXT_MONEY"
    v, fl = parse_money(val)
    return v, 1, fl


def detect_legal_entity_name(contract_raw: str, legal_entity: str, year: int) -> str:
    """Определяет конкретное наше юрлицо (ООО БелТа / ООО ГордСавер / ИП Белоярова Т.Ю.) для истории группы."""
    low = clean_str(contract_raw).lower()
    if "гордсавер" in low:
        return "ООО ГордСавер"
    if "белта" in low:
        return "ООО БелТа"
    if "белояров" in low:
        return "ИП Белоярова Т.Ю."
    if legal_entity == "ООО":
        return "ООО БелТа (до 2025)" if year < 2025 else "ООО ГордСавер / ООО"
    if legal_entity == "ИП":
        return "ИП Белоярова Т.Ю."
    return "Не указано"


def detect_payment_status(
    source_year: int,
    payment_terms: str,
    total_amount: float,
    total_prepay: float,
    source_file: str = "",
) -> str:
    """Разделяет архивные закрытые сделки (<= 2025) и живые статусы 2026+ (отличая открытый долг от погашенного)."""
    if source_year <= 2025 and source_file != "manual_crm":
        return "historical_closed"
    if payment_terms == "postpay_debt":
        if total_amount > 0 and total_prepay >= total_amount:
            return "paid_after_debt"
        return "open_debt"
    if total_amount > 0 and total_prepay >= total_amount:
        return "paid"
    if total_prepay > 0:
        return "partial"
    return "pending"


def resolve_column_map(header_row: list[Any]) -> tuple[dict[str, int], list[tuple[str, str, str]]]:
    """
    Schema Contract Validator: сопоставляет колонки по названиям заголовков (защита от перестановки).
    Возвращает (col_map: field -> 0-based index, contract_issues: [(code, severity, details)]).
    """
    col_map: dict[str, int] = {}
    issues: list[tuple[str, str, str]] = []
    matched_indices: set[int] = set()

    for idx, raw_h in enumerate(header_row):
        h = clean_str(raw_h).lower()
        if not h:
            continue
        matched_field: str | None = None
        for field, patterns in HEADER_MATCHERS:
            if field in col_map:
                continue
            if any(pat in h for pat in patterns):
                matched_field = field
                break
        if matched_field:
            col_map[matched_field] = idx
            matched_indices.add(idx)
        else:
            issues.append(("SCHEMA_CONTRACT_EXTRA_HEADER", "info", f"Неизвестный заголовок колонки {idx + 1}: {clean_str(raw_h)}"))

    # Заполняем не найденные заголовки по legacy-позициям (для старых/нестандартных файлов)
    for legacy_idx, field in enumerate(LEGACY_COLUMN_ORDER):
        if field not in col_map:
            col_map[field] = legacy_idx
        elif col_map[field] != legacy_idx:
            issues.append(
                (
                    "SCHEMA_DRIFT_COLUMN_REORDERED",
                    "info",
                    f"Колонка '{field}' сдвинута: позиция {col_map[field] + 1} вместо {legacy_idx + 1} (распознана по заголовку)",
                )
            )
    return col_map, issues


def load_tax_reference(profile_path: Path = PROFILE_PATH) -> dict[str, Any]:
    """Читает справочные налоговые ставки из company_profile.json (без хардкода в SQL)."""
    defaults = {
        "ip_rate_pct": 5.0,
        "ooo_rate_pct": 22.0,
        "usn_vat_threshold_rub": 20_000_000.0,
        "note": "Справочная налоговая оценка РФ (ИП ~5%, ООО ~22%, порог НДС на УСН 20 млн ₽).",
    }
    if not profile_path.is_file():
        return defaults
    try:
        data = json.loads(profile_path.read_text(encoding="utf-8"))
        ref = data.get("tax_reference") or {}
        if isinstance(ref, dict):
            return {
                "ip_rate_pct": float(ref.get("ip_rate_pct", defaults["ip_rate_pct"])),
                "ooo_rate_pct": float(ref.get("ooo_rate_pct", defaults["ooo_rate_pct"])),
                "usn_vat_threshold_rub": float(ref.get("usn_vat_threshold_rub", defaults["usn_vat_threshold_rub"])),
                "note": str(ref.get("note", defaults["note"])),
            }
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return defaults


def split_col_h(val: Any) -> tuple[str | None, float | None]:
    """Колонка H (2015–2022 'Цена двери', 2023 'Размер двери') -> (size_str, door_price)."""
    raw = clean_str(val)
    if not raw:
        return None, None
    if re.search(r"\d+\s*[xх\*\/]\s*\d+", raw.lower()):
        return raw, None
    num, err = parse_money(val)
    if num is not None and err is None:
        return None, num
    return raw, None


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS dq_issues;
        DROP TABLE IF EXISTS orders;
        DROP TABLE IF EXISTS clients;
        DROP TABLE IF EXISTS raw_rows;
        DROP TABLE IF EXISTS reserved_contracts;
        DROP TABLE IF EXISTS tax_config;

        CREATE TABLE IF NOT EXISTS crm_reserved_overrides (
            override_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_year INTEGER NOT NULL,
            payment_channel TEXT NOT NULL,
            contract_num TEXT NOT NULL,
            status TEXT NOT NULL,              -- 'filled' | 'voided'
            order_date TEXT,
            ready_date TEXT,
            fio_raw TEXT DEFAULT '',
            phone_raw TEXT DEFAULT '',
            address_raw TEXT DEFAULT '',
            door_thickness TEXT DEFAULT '',
            door_size TEXT DEFAULT '',
            ext_finish TEXT DEFAULT '',
            int_finish TEXT DEFAULT '',
            locks_config TEXT DEFAULT '',
            amount_rub REAL DEFAULT 0,
            prepay_rub REAL DEFAULT 0,
            legal_entity TEXT DEFAULT 'ИП',
            payment_terms TEXT DEFAULT 'unknown',
            adjustment_reason TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT 'manager',
            updated_at TEXT NOT NULL DEFAULT '',
            linked_order_key TEXT DEFAULT '',
            UNIQUE(source_year, payment_channel, contract_num)
        );

        CREATE TABLE tax_config (
            legal_entity TEXT PRIMARY KEY,
            est_tax_rate_pct REAL NOT NULL,
            threshold_rub REAL,
            note TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE reserved_contracts (
            reserve_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_year INTEGER NOT NULL,
            payment_channel TEXT NOT NULL,
            contract_num TEXT NOT NULL,
            source_file TEXT NOT NULL,
            excel_row INTEGER,
            order_date TEXT,
            reserve_reason TEXT NOT NULL,      -- 'reserved_blank' | 'needs_amount' | 'missing_gap'
            note TEXT NOT NULL DEFAULT '',
            UNIQUE(source_year, payment_channel, contract_num)
        );

        CREATE TABLE raw_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_year INTEGER NOT NULL,
            source_file TEXT NOT NULL,
            excel_row INTEGER NOT NULL,
            row_type TEXT NOT NULL,            -- 'order_item' | 'subtotal' | 'note' | 'reserved'
            is_exact_duplicate INTEGER NOT NULL DEFAULT 0,
            duplicate_of_row INTEGER,
            order_date TEXT,
            ready_date TEXT,
            order_month INTEGER,
            contract_raw TEXT,
            contract_norm TEXT,
            fio_raw TEXT,
            fio_norm TEXT,
            client_type TEXT,
            address_raw TEXT,
            door_thickness TEXT,
            phone_raw TEXT,
            phone_norm TEXT,
            phone_kind TEXT,
            door_size TEXT,
            door_price REAL,
            ext_finish TEXT,
            int_finish TEXT,
            locks_config TEXT,
            door_series TEXT,
            is_fireproof INTEGER NOT NULL DEFAULT 0,
            has_thermo INTEGER NOT NULL DEFAULT 0,
            ext_finish_group TEXT,
            int_finish_group TEXT,
            lock_brand TEXT,
            has_closer INTEGER NOT NULL DEFAULT 0,
            delivery_mode TEXT,
            street_norm TEXT,
            district TEXT,
            amount_rub REAL,
            prepay_rub REAL,
            amount_formula TEXT,
            client_key TEXT,
            order_key TEXT,
            payment_channel TEXT NOT NULL DEFAULT 'legacy_mixed',
            legal_entity TEXT NOT NULL DEFAULT 'Не указано',
            legal_entity_name TEXT NOT NULL DEFAULT 'Не указано',
            payment_terms TEXT NOT NULL DEFAULT 'unknown',
            payment_status TEXT NOT NULL DEFAULT 'historical_closed',
            prepay_raw TEXT DEFAULT '',
            extra_notes TEXT DEFAULT '',
            item_qty INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE clients (
            client_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_key TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL,
            phone_norm TEXT,
            client_type TEXT NOT NULL,
            first_year INTEGER NOT NULL,
            last_year INTEGER NOT NULL,
            orders_count INTEGER NOT NULL,
            items_count INTEGER NOT NULL,
            total_spent REAL NOT NULL,
            avg_order_check REAL NOT NULL
        );

        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_key TEXT UNIQUE NOT NULL,
            source_year INTEGER NOT NULL,
            order_date TEXT,
            ready_date TEXT,
            order_month INTEGER,
            lead_time_days INTEGER,
            contract_norm TEXT,
            client_id INTEGER NOT NULL REFERENCES clients(client_id),
            client_type TEXT NOT NULL,
            items_count INTEGER NOT NULL,
            total_amount REAL NOT NULL,
            total_prepay REAL NOT NULL,
            prepay_share_pct REAL,
            payment_channel TEXT NOT NULL DEFAULT 'legacy_mixed',
            legal_entity TEXT NOT NULL DEFAULT 'Не указано',
            legal_entity_name TEXT NOT NULL DEFAULT 'Не указано',
            payment_terms TEXT NOT NULL DEFAULT 'unknown',
            payment_status TEXT NOT NULL DEFAULT 'historical_closed',
            extra_notes TEXT DEFAULT '',
            is_manual_override INTEGER NOT NULL DEFAULT 0,
            units_count INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE dq_issues (
            issue_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_year INTEGER NOT NULL,
            source_file TEXT NOT NULL,
            excel_row INTEGER,
            order_key TEXT,
            issue_code TEXT NOT NULL,
            severity TEXT NOT NULL,            -- 'info' | 'warning' | 'error'
            details TEXT NOT NULL
        );

        CREATE INDEX idx_raw_year_type ON raw_rows(source_year, row_type, is_exact_duplicate);
        CREATE INDEX idx_raw_channel_entity ON raw_rows(source_year, payment_channel, legal_entity);
        CREATE INDEX idx_orders_year_month ON orders(source_year, order_month);
        CREATE INDEX idx_orders_channel_entity ON orders(source_year, payment_channel, legal_entity);
        CREATE INDEX idx_orders_terms ON orders(source_year, payment_terms, payment_status);
        CREATE INDEX idx_orders_client ON orders(client_id);
        CREATE INDEX idx_dq_code ON dq_issues(issue_code, source_year);
        """
    )
    tax_ref = load_tax_reference()
    conn.executemany(
        "INSERT OR REPLACE INTO tax_config (legal_entity, est_tax_rate_pct, threshold_rub, note) VALUES (?,?,?,?)",
        [
            ("ИП", float(tax_ref["ip_rate_pct"]), float(tax_ref["usn_vat_threshold_rub"]), str(tax_ref["note"])),
            ("ООО", float(tax_ref["ooo_rate_pct"]), None, str(tax_ref["note"])),
            ("Не указано", 0.0, None, "Юрлицо не указано в исходнике — налоговая ставка не применяется."),
        ],
    )


def extract_year_from_filename(path: Path) -> int:
    m = re.search(r"(\d{4})", path.name)
    if not m:
        raise ValueError(f"Не удалось определить год из имени файла: {path.name}")
    return int(m.group(1))


def _cell(row: list[Any], idx: int | None) -> Any:
    if idx is None or idx < 0 or idx >= len(row):
        return None
    return row[idx]


def run_etl(source_dir: Path = DEFAULT_SOURCE_DIR, db_path: Path = DEFAULT_DB_PATH) -> dict[str, Any]:
    xlsx_files = sorted(source_dir.glob("*.xlsx"))
    if not xlsx_files:
        raise FileNotFoundError(f"В папке {source_dir} не найдено ни одного .xlsx файла.")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    init_schema(conn)

    issues_to_insert: list[tuple[Any, ...]] = []
    raw_to_insert: list[tuple[Any, ...]] = []
    clean_items: list[dict[str, Any]] = []
    reserved_map: dict[tuple[int, str, str], dict[str, Any]] = {}
    numeric_contracts_by_year_channel: dict[tuple[int, str], set[int]] = defaultdict(set)

    for xlsx in xlsx_files:
        year = extract_year_from_filename(xlsx)
        base_channel = detect_file_channel(xlsx)
        wb_f = load_workbook(xlsx, read_only=True, data_only=False)
        wb_v = load_workbook(xlsx, read_only=True, data_only=True)
        ws_f, ws_v = wb_f.active, wb_v.active

        rows_f = [list(r) for r in ws_f.iter_rows(values_only=True)]
        rows_v = [list(r) for r in ws_v.iter_rows(values_only=True)]
        wb_f.close()
        wb_v.close()

        if not rows_v:
            continue

        header_row = rows_v[0]
        col_map, contract_issues = resolve_column_map(header_row)
        for code, sev, det in contract_issues:
            issues_to_insert.append((year, xlsx.name, 1, None, code, sev, det))

        mapped_col_indices = set(col_map.values())
        max_mapped_idx = max(mapped_col_indices) if mapped_col_indices else 12

        # Проход 1: распарсить все непустые строки листа в буфер для корректной привязки строк-продолжений
        parsed_rows: list[dict[str, Any]] = []
        n_rows = max(len(rows_f), len(rows_v))
        for idx in range(1, n_rows):
            excel_row = idx + 1
            rf = rows_f[idx] if idx < len(rows_f) else []
            rv = rows_v[idx] if idx < len(rows_v) else []
            max_len = max(len(rf), len(rv), max_mapped_idx + 1)
            vf = list(rf) + [None] * (max_len - len(rf))
            vv = list(rv) + [None] * (max_len - len(rv))

            if all(v is None or clean_str(v) == "" for v in vv):
                continue

            d_ord_v = _cell(vv, col_map.get("order_date"))
            d_rdy_v = _cell(vv, col_map.get("ready_date"))
            contract_v = _cell(vv, col_map.get("contract"))
            fio_v = _cell(vv, col_map.get("fio"))
            addr_v = _cell(vv, col_map.get("address"))
            thick_v = _cell(vv, col_map.get("door_thickness"))
            phone_v = _cell(vv, col_map.get("phone"))
            col_h_v = _cell(vv, col_map.get("door_col_h"))
            ext_v = _cell(vv, col_map.get("ext_finish"))
            int_v = _cell(vv, col_map.get("int_finish"))
            locks_v = _cell(vv, col_map.get("locks"))
            amt_v = _cell(vv, col_map.get("amount"))
            prep_v = _cell(vv, col_map.get("prepay"))
            bal_v = _cell(vv, col_map.get("balance")) if "balance" in col_map else None
            bal_raw = clean_str(bal_v)

            amt_idx = col_map.get("amount", 11)
            amt_raw_f = _cell(vf, amt_idx)
            amt_formula = amt_raw_f if isinstance(amt_raw_f, str) and amt_raw_f.startswith("=") else None

            # Собираем дополнительные колонки (14+): заметки, «Сашин заказ», сдвинутые суммы
            extra_vals: list[tuple[int, Any]] = []
            for c_i in range(max_mapped_idx + 1, len(vv)):
                if vv[c_i] is not None and clean_str(vv[c_i]) != "":
                    extra_vals.append((c_i + 1, vv[c_i]))

            ord_date, ord_date_flag = parse_date(d_ord_v)
            rdy_date, rdy_date_flag = parse_date(d_rdy_v)
            contract_raw = clean_str(contract_v)
            contract_norm = normalize_contract(contract_v)
            fio_raw = clean_str(fio_v)
            fio_norm = fio_raw.lower()
            addr_raw = clean_str(addr_v)
            thick_raw = clean_str(thick_v)
            phone_raw = clean_str(phone_v)
            phone_norm, phone_kind, phone_flag = normalize_phone(phone_v)
            door_size, door_price = split_col_h(col_h_v)
            ext_raw = clean_str(ext_v)
            int_raw = clean_str(int_v)
            locks_raw = clean_str(locks_v)
            door_series, is_fireproof, has_thermo = normalize_door_series(thick_raw)
            ext_finish_group = normalize_finish_group(ext_raw, is_internal=False)
            int_finish_group = normalize_finish_group(int_raw, is_internal=True)
            lock_brand, has_closer = normalize_lock_brand(locks_raw)
            delivery_mode, street_norm, district = normalize_street_and_delivery(addr_raw)
            amount_rub, item_qty, amt_flag = parse_money_with_qty(amt_v)
            prepay_rub, prep_flag = parse_money(prep_v)
            prepay_raw = clean_str(prep_v)

            has_identity = any((ord_date, contract_norm, fio_norm, addr_raw, phone_raw))
            has_door_spec = any((thick_raw, door_size, ext_raw, int_raw, locks_raw))
            is_formula_subtotal = bool(amt_formula and ("SUM" in amt_formula.upper() or "СУММ" in amt_formula.upper()))
            is_qty_expr = amt_flag == "FORMULA_TEXT_MONEY"

            # Первичная классификация строки
            is_continuation = False
            if is_formula_subtotal:
                row_type = "subtotal"
            elif not has_identity and not has_door_spec and is_qty_expr:
                # Выражения вида "42360*2" — это продолжение заказа (цена*кол-во), никогда не месячный итог!
                row_type = "order_item"
                is_continuation = True
            elif not has_identity and not has_door_spec and amount_rub is not None:
                row_type = "subtotal"
            elif not has_identity and not has_door_spec and amount_rub is None:
                row_type = "note"
            elif (
                contract_norm
                and contract_norm not in NO_CONTRACT_MARKERS
                and not fio_norm
                and not addr_raw
                and not phone_raw
                and not has_door_spec
                and amount_rub is None
            ):
                row_type = "reserved"
            elif not has_identity and has_door_spec:
                row_type = "order_item"
                is_continuation = True
            else:
                row_type = "order_item"

            # Восстановление сдвинутой суммы/предоплаты из колонок 14+ (например, стр. 82 НАЛ 2024: 59000 | 30000 | Это Сашин Заказ,
            # или сдвиг на 1 столбец вправо в Безнале 2026 R26: замок в сумме, сумма в предоплате, предоплата в col 14)
            recovered_shift = False
            extra_notes_parts: list[str] = []
            if row_type == "order_item" and amount_rub is None and amt_flag == "NON_NUMERIC_MONEY" and prepay_rub is not None and prepay_rub >= 1000 and extra_vals:
                ext_num, ext_err = parse_money(extra_vals[0][1])
                if ext_num is not None and ext_err in (None, "STRING_NUMBER") and ext_num >= 0:
                    amount_rub = prepay_rub
                    amt_flag = None
                    prepay_rub = ext_num
                    prep_flag = None
                    recovered_shift = True
                    extra_notes_parts = [clean_str(ev) for _, ev in extra_vals[1:]]
                else:
                    extra_notes_parts = [clean_str(ev) for _, ev in extra_vals]
            elif row_type == "order_item" and amount_rub is None and extra_vals:
                first_num, first_err = parse_money(extra_vals[0][1])
                if first_num is not None and first_err in (None, "STRING_NUMBER") and first_num >= 1000:
                    amount_rub = first_num
                    amt_flag = None
                    recovered_shift = True
                    consumed = 1
                    if prepay_rub is None and len(extra_vals) >= 2:
                        sec_num, sec_err = parse_money(extra_vals[1][1])
                        if sec_num is not None and sec_err in (None, "STRING_NUMBER") and sec_num >= 0:
                            prepay_rub = sec_num
                            prep_flag = None
                            consumed = 2
                    for _, ev in extra_vals[consumed:]:
                        extra_notes_parts.append(clean_str(ev))
                else:
                    extra_notes_parts = [clean_str(ev) for _, ev in extra_vals]
            else:
                extra_notes_parts = [clean_str(ev) for _, ev in extra_vals]

            # Если в колонке 'остаток' написано текстом 'долг' / 'рассрочка' / 'взаимозачет', сохраняем в extra_notes
            if bal_raw and any(kw in bal_raw.lower() for kw in ("долг", "рассрочк", "взаимозач", "взаимоч", "оплач")):
                extra_notes_parts.append(f"остаток:{bal_raw}")

            extra_notes = " | ".join(p for p in extra_notes_parts if p)

            parsed_rows.append(
                {
                    "excel_row": excel_row,
                    "row_type": row_type,
                    "is_continuation": is_continuation,
                    "is_formula_subtotal": is_formula_subtotal,
                    "has_identity": has_identity,
                    "recovered_shift": recovered_shift,
                    "d_ord_v": d_ord_v,
                    "d_rdy_v": d_rdy_v,
                    "amt_v": amt_v,
                    "prep_v": prep_v,
                    "col_h_v": col_h_v,
                    "amt_formula": amt_formula,
                    "ord_date": ord_date,
                    "ord_date_flag": ord_date_flag,
                    "rdy_date": rdy_date,
                    "rdy_date_flag": rdy_date_flag,
                    "contract_raw": contract_raw,
                    "contract_norm": contract_norm,
                    "fio_raw": fio_raw,
                    "fio_norm": fio_norm,
                    "addr_raw": addr_raw,
                    "thick_raw": thick_raw,
                    "phone_raw": phone_raw,
                    "phone_norm": phone_norm,
                    "phone_kind": phone_kind,
                    "phone_flag": phone_flag,
                    "door_size": door_size,
                    "door_price": door_price,
                    "ext_raw": ext_raw,
                    "int_raw": int_raw,
                    "locks_raw": locks_raw,
                    "door_series": door_series,
                    "is_fireproof": is_fireproof,
                    "has_thermo": has_thermo,
                    "ext_finish_group": ext_finish_group,
                    "int_finish_group": int_finish_group,
                    "lock_brand": lock_brand,
                    "has_closer": has_closer,
                    "delivery_mode": delivery_mode,
                    "street_norm": street_norm,
                    "district": district,
                    "amount_rub": amount_rub,
                    "item_qty": item_qty,
                    "amt_flag": amt_flag,
                    "prepay_rub": prepay_rub,
                    "prep_flag": prep_flag,
                    "prepay_raw": prepay_raw,
                    "extra_notes": extra_notes,
                }
            )

        # Проход 2: каскадная привязка строк-продолжений (и строк без даты/договора того же клиента впритык) строго внутри непрерывного блока
        for i, pr in enumerate(parsed_rows):
            prev_row = parsed_rows[i - 1] if i > 0 else None
            next_row = parsed_rows[i + 1] if i + 1 < len(parsed_rows) else None
            prev_contiguous = prev_row is not None and (pr["excel_row"] - prev_row["excel_row"] == 1)

            # Случай А: строка того же клиента впритык без даты и без договора (напр. 2025 НАЛ дог. 2767 R46-R48, Безнал R7-R8)
            if (
                not pr["is_continuation"]
                and pr["row_type"] == "order_item"
                and pr["ord_date"] is None
                and not pr["contract_norm"]
                and prev_contiguous
                and prev_row["row_type"] == "order_item"
                and (
                    (pr["fio_norm"] and prev_row["fio_norm"] == pr["fio_norm"])
                    or (base_channel == "cashless" and not pr["fio_norm"])
                )
            ):
                pr["ord_date"] = prev_row["ord_date"]
                pr["rdy_date"] = pr["rdy_date"] or prev_row["rdy_date"]
                pr["contract_raw"] = prev_row["contract_raw"]
                pr["contract_norm"] = prev_row["contract_norm"]
                pr["fio_raw"] = pr["fio_raw"] or prev_row["fio_raw"]
                pr["fio_norm"] = pr["fio_norm"] or prev_row["fio_norm"]
                pr["phone_raw"] = pr["phone_raw"] or prev_row["phone_raw"]
                pr["phone_norm"] = pr["phone_norm"] or prev_row["phone_norm"]
                pr["phone_kind"] = prev_row["phone_kind"] if not pr["phone_norm"] else pr["phone_kind"]
                issues_to_insert.append(
                    (
                        year, xlsx.name, pr["excel_row"], None,
                        "CONTINUATION_ROW_LINKED", "info",
                        f"Доп. строка клиента привязана к договору/счёту '{prev_row['contract_raw'] or prev_row['excel_row']}' (стр. {prev_row['excel_row']})",
                    )
                )
                continue

            if not pr["is_continuation"]:
                continue

            # Случай Б: чистая строка-продолжение (без даты/договора/ФИО)
            target: dict[str, Any] | None = None
            if (
                (prev_row is None or prev_row["row_type"] != "order_item" or not prev_contiguous)
                and next_row is not None
                and next_row["row_type"] == "order_item"
                and not next_row["is_continuation"]
                and next_row["amount_rub"] is None
                and (next_row["excel_row"] - pr["excel_row"] == 1)
            ):
                target = next_row
            elif prev_row is not None and prev_row["row_type"] == "order_item" and (prev_contiguous or base_channel == "legacy_mixed"):
                target = prev_row
            elif next_row is not None and next_row["row_type"] == "order_item" and (next_row["excel_row"] - pr["excel_row"] == 1):
                target = next_row

            if target is not None:
                pr["ord_date"] = target["ord_date"]
                pr["rdy_date"] = pr["rdy_date"] or target["rdy_date"]
                pr["contract_raw"] = target["contract_raw"]
                pr["contract_norm"] = target["contract_norm"]
                pr["fio_raw"] = target["fio_raw"]
                pr["fio_norm"] = target["fio_norm"]
                pr["addr_raw"] = pr["addr_raw"] or target["addr_raw"]
                pr["phone_raw"] = pr["phone_raw"] or target["phone_raw"]
                pr["phone_norm"] = pr["phone_norm"] or target["phone_norm"]
                pr["phone_kind"] = target["phone_kind"] if not pr["phone_norm"] else pr["phone_kind"]
                if pr["delivery_mode"] == "Не указано":
                    pr["delivery_mode"] = target["delivery_mode"]
                    pr["street_norm"] = target["street_norm"]
                    pr["district"] = target["district"]
                issues_to_insert.append(
                    (
                        year, xlsx.name, pr["excel_row"], None,
                        "CONTINUATION_ROW_LINKED", "info",
                        f"Строка-продолжение привязана к договору/счёту '{target['contract_raw'] or target['excel_row']}' (стр. {target['excel_row']})",
                    )
                )

        # Проход 3: основная обработка, наследование дат по счёту, дедупликация и сбор резервов
        seen_sigs: dict[tuple[Any, ...], int] = {}
        contract_date_cache: dict[str, str] = {}

        for pr in parsed_rows:
            excel_row = pr["excel_row"]
            row_type = pr["row_type"]
            ord_date = pr["ord_date"]
            rdy_date = pr["rdy_date"]
            contract_raw = pr["contract_raw"]
            contract_norm = pr["contract_norm"]
            fio_raw = pr["fio_raw"]
            fio_norm = pr["fio_norm"]
            addr_raw = pr["addr_raw"]
            thick_raw = pr["thick_raw"]
            phone_raw = pr["phone_raw"]
            phone_norm = pr["phone_norm"]
            phone_kind = pr["phone_kind"]
            amount_rub = pr["amount_rub"]
            prepay_rub = pr["prepay_rub"]
            prepay_raw = pr["prepay_raw"]
            extra_notes = pr["extra_notes"]

            # Определяем канал оплаты (с выделением «Сашин заказ -> в кассу») и наше юрлицо (ИП/ООО)
            row_all_notes = f"{extra_notes} {prepay_raw} {contract_raw}"
            if base_channel == "cash" and is_direct_cashbox_note(row_all_notes):
                payment_channel = "cash_direct_cashbox"
            else:
                payment_channel = base_channel
            legal_entity = detect_legal_entity(contract_raw, base_channel)
            legal_entity_name = detect_legal_entity_name(contract_raw, legal_entity, year)
            item_qty = int(pr.get("item_qty") or 1)

            if row_type == "subtotal":
                if pr["is_formula_subtotal"] and pr["has_identity"] and contract_norm and contract_norm not in NO_CONTRACT_MARKERS:
                    issues_to_insert.append(
                        (
                            year, xlsx.name, excel_row, None,
                            "SUBTOTAL_OVERWROTE_ORDER", "error",
                            f"Формула итога ({pr['amt_formula']} = {amount_rub}) записана поверх договора {contract_raw}",
                        )
                    )
                    rkey = (year, base_channel, contract_norm)
                    reserved_map[rkey] = {
                        "source_year": year,
                        "payment_channel": base_channel,
                        "contract_num": contract_raw or contract_norm,
                        "source_file": xlsx.name,
                        "excel_row": excel_row,
                        "order_date": ord_date,
                        "reserve_reason": "needs_amount",
                        "note": f"Сумма заказа затёрта формулой итога {pr['amt_formula']} ({amount_rub} ₽) — нужно дозаполнить вручную",
                    }
                    if contract_norm.isdigit():
                        numeric_contracts_by_year_channel[(year, base_channel)].add(int(contract_norm))
                else:
                    issues_to_insert.append(
                        (year, xlsx.name, excel_row, None, "SUBTOTAL_ROW", "info", f"Исключён итог Excel ({amount_rub})")
                    )
            elif row_type == "note":
                issues_to_insert.append(
                    (year, xlsx.name, excel_row, None, "NOTE_OR_GARBAGE_ROW", "info", "Служебная текстовая строка без заказа")
                )
            elif row_type == "reserved":
                issues_to_insert.append(
                    (
                        year, xlsx.name, excel_row, None,
                        "RESERVED_CONTRACT_BLANK", "info",
                        f"Зарезервирован пустой номер договора '{contract_raw}' для ручного заполнения",
                    )
                )
                rkey = (year, base_channel, contract_norm)
                reserved_map[rkey] = {
                    "source_year": year,
                    "payment_channel": base_channel,
                    "contract_num": contract_raw or contract_norm,
                    "source_file": xlsx.name,
                    "excel_row": excel_row,
                    "order_date": ord_date,
                    "reserve_reason": "reserved_blank",
                    "note": "Пустая строка с номером договора в файле (бумажный договор для ручного внесения)",
                }
                if contract_norm.isdigit():
                    numeric_contracts_by_year_channel[(year, base_channel)].add(int(contract_norm))

            # Наследование даты заказа для многострочных договоров/счетов без повторения даты (в НАЛ и БЕЗНАЛ)
            # Берём самую свежую дату этого номера счёта (чтобы повтор номера счёта в другом месяце не утягивал строку назад)
            if row_type == "order_item":
                if ord_date and contract_norm and contract_norm not in NO_CONTRACT_MARKERS:
                    contract_date_cache[contract_norm] = ord_date
                elif ord_date is None and base_channel in ("cash", "cashless") and contract_norm in contract_date_cache:
                    ord_date = contract_date_cache[contract_norm]
                    issues_to_insert.append(
                        (
                            year, xlsx.name, excel_row, None,
                            "INHERITED_ORDER_DATE", "info",
                            f"Дата заказа {ord_date} унаследована от договора/счёта '{contract_raw}'",
                        )
                    )

            client_type = detect_client_type(contract_norm, fio_raw, base_channel=base_channel) if row_type == "order_item" else None
            order_month: int | None = None
            if ord_date:
                ord_year = int(ord_date[:4])
                order_month = int(ord_date[5:7])
                if row_type == "order_item" and ord_year != year:
                    issues_to_insert.append(
                        (year, xlsx.name, excel_row, None, "DATE_YEAR_MISMATCH", "warning", f"Дата {ord_date} в файле за {year} год")
                    )

            is_dup = 0
            dup_of: int | None = None
            client_key: str | None = None
            order_key: str | None = None
            row_terms = "unknown"
            row_status = "historical_closed"

            if row_type == "order_item":
                if pr["recovered_shift"]:
                    issues_to_insert.append(
                        (
                            year, xlsx.name, excel_row, None,
                            "SHIFTED_AMOUNT_RECOVERED", "warning",
                            f"Восстановлена сдвинутая сумма ({amount_rub} ₽) из колонок 14+ ({extra_notes or 'без заметки'})",
                        )
                    )
                if ord_date is None:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, "MISSING_ORDER_DATE", "warning", "Отсутствует дата заказа"))
                if pr["ord_date_flag"]:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, pr["ord_date_flag"], "info", f"Дата заказа текстом/аномалия: {clean_str(pr['d_ord_v'])}"))
                if pr["rdy_date_flag"]:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, pr["rdy_date_flag"], "info", f"Дата готовности текстом/аномалия: {clean_str(pr['d_rdy_v'])}"))
                if ord_date and rdy_date and rdy_date < ord_date:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, "READY_BEFORE_ORDER", "error", f"Готовность {rdy_date} раньше заказа {ord_date}"))
                if amount_rub is None:
                    code = pr["amt_flag"] or "MISSING_AMOUNT"
                    issues_to_insert.append((year, xlsx.name, excel_row, None, code, "warning", f"Нет числовой суммы заказа: {clean_str(pr['amt_v'])}"))
                if pr["amt_flag"] == "FORMULA_TEXT_MONEY":
                    issues_to_insert.append(
                        (
                            year, xlsx.name, excel_row, None,
                            "MULTI_QTY_LINE", "info",
                            f"Выражение '{clean_str(pr['amt_v'])}' -> {amount_rub} ₽ ({item_qty} шт.) — проверить на опечатку менеджера",
                        )
                    )
                if pr["prep_flag"] == "NON_NUMERIC_MONEY":
                    issues_to_insert.append((year, xlsx.name, excel_row, None, "NON_NUMERIC_PREPAY", "info", f"Нечисловая предоплата: {prepay_raw}"))
                elif pr["prep_flag"] == "FORMULA_TEXT_MONEY":
                    issues_to_insert.append((year, xlsx.name, excel_row, None, "FORMULA_TEXT_MONEY", "info", f"Текстовое выражение предоплаты '{prepay_raw}' -> {prepay_rub}"))
                if pr["phone_flag"]:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, pr["phone_flag"], "info", f"Телефон: {phone_kind}"))

                if contract_norm and contract_norm.isdigit():
                    numeric_contracts_by_year_channel[(year, base_channel)].add(int(contract_norm))

                # Умная проверка дублей:
                # В B2B-безнале одинаковые строки одного счёта — это несколько одинаковых дверей (доказано по '80 от ИП' в 2024 и '49040*4=196160' в 2025).
                sig = (
                    ord_date or "", contract_norm, fio_norm, addr_raw.lower(),
                    thick_raw.lower(), phone_norm or "", clean_str(pr["col_h_v"]).lower(),
                    pr["ext_raw"].lower(), pr["int_raw"].lower(), pr["locks_raw"].lower(),
                    amount_rub, prepay_rub,
                )
                if sig in seen_sigs:
                    if base_channel == "cashless":
                        issues_to_insert.append(
                            (
                                year, xlsx.name, excel_row, None,
                                "MULTI_DOOR_IDENTICAL_LINE", "info",
                                f"Одинаковая позиция двери в безналичном счёте '{contract_raw or excel_row}' (сохранена, сумма {amount_rub})",
                            )
                        )
                    else:
                        is_dup = 1
                        dup_of = seen_sigs[sig]
                        issues_to_insert.append(
                            (year, xlsx.name, excel_row, None, "EXACT_DUPLICATE", "warning", f"Полный дубль строки {dup_of} (сумма {amount_rub})")
                        )
                else:
                    seen_sigs[sig] = excel_row

                # Ключ клиента (склеивается поверх ИП/ООО для честного LTV)
                if phone_norm and phone_kind in ("mobile", "city_cherepovets"):
                    client_key = f"phone:{phone_norm}"
                elif fio_norm:
                    client_key = f"fio:{fio_norm}"
                else:
                    client_key = f"anon:{year}:{base_channel}:{excel_row}"

                # Ключ заказа: не склеивать разные 'б/д' в один заказ и разделять cash / cashless в одном году
                has_real_contract = bool(contract_norm and contract_norm not in NO_CONTRACT_MARKERS)
                if base_channel == "legacy_mixed":
                    if has_real_contract:
                        order_key = f"{year}|c:{contract_norm}|{ord_date or 'nodate'}"
                    else:
                        order_key = f"{year}|row:{excel_row}"
                else:
                    if has_real_contract:
                        order_key = f"{year}|{base_channel}|c:{contract_norm}|{ord_date or 'nodate'}"
                    else:
                        order_key = f"{year}|{base_channel}|row:{excel_row}"

                row_terms = detect_payment_terms(amount_rub or 0.0, prepay_rub or 0.0, prepay_raw, extra_notes)
                row_status = detect_payment_status(year, row_terms, amount_rub or 0.0, prepay_rub or 0.0, xlsx.name)

                if is_dup == 0:
                    clean_items.append(
                        {
                            "source_year": year,
                            "source_file": xlsx.name,
                            "excel_row": excel_row,
                            "order_date": ord_date,
                            "ready_date": rdy_date,
                            "order_month": order_month,
                            "contract_norm": contract_norm,
                            "fio_raw": fio_raw,
                            "client_type": client_type,
                            "phone_norm": phone_norm,
                            "amount_rub": amount_rub or 0.0,
                            "prepay_rub": prepay_rub or 0.0,
                            "prepay_raw": prepay_raw,
                            "extra_notes": extra_notes,
                            "payment_channel": payment_channel,
                            "legal_entity": legal_entity,
                            "legal_entity_name": legal_entity_name,
                            "item_qty": item_qty,
                            "client_key": client_key,
                            "order_key": order_key,
                            "is_manual_override": 0,
                        }
                    )

            raw_to_insert.append(
                (
                    year, xlsx.name, excel_row, row_type, is_dup, dup_of,
                    ord_date, rdy_date, order_month, contract_raw, contract_norm,
                    fio_raw, fio_norm, client_type, addr_raw, thick_raw,
                    phone_raw, phone_norm, phone_kind, pr["door_size"], pr["door_price"],
                    pr["ext_raw"], pr["int_raw"], pr["locks_raw"],
                    pr["door_series"], pr["is_fireproof"], pr["has_thermo"],
                    pr["ext_finish_group"], pr["int_finish_group"],
                    pr["lock_brand"], pr["has_closer"],
                    pr["delivery_mode"], pr["street_norm"], pr["district"],
                    amount_rub, prepay_rub,
                    pr["amt_formula"], client_key, order_key,
                    payment_channel, legal_entity, legal_entity_name, row_terms, row_status,
                    prepay_raw, extra_notes, item_qty,
                )
            )

    # Автоматический аудит пропусков нумерации (ERP Sequence Gap Audit) для раздельных каналов (2024+ НАЛ)
    # Отсекаем единичные опечатки-выбросы (напр. 2283 вместо 2883) по медиане основного кластера
    for (y, ch), nums in numeric_contracts_by_year_channel.items():
        if y < 2024 or ch != "cash" or len(nums) < 5:
            continue
        sorted_nums = sorted(nums)
        median_n = sorted_nums[len(sorted_nums) // 2]
        inliers = [n for n in sorted_nums if abs(n - median_n) <= 250]
        outliers = [n for n in sorted_nums if abs(n - median_n) > 250]
        for out_n in outliers:
            issues_to_insert.append(
                (
                    y, f"clients_cash_{y}.xlsx", None, None,
                    "OUTLIER_CONTRACT_NUMBER", "warning",
                    f"Номер договора {out_n} выбивается из основного диапазона (медиана {median_n}) — вероятна опечатка",
                )
            )
        if len(inliers) < 5:
            continue
        lo, hi = min(inliers), max(inliers)
        if hi - lo > 500:
            continue
        inlier_set = set(inliers)
        for missing_n in range(lo, hi + 1):
            if missing_n not in inlier_set:
                c_str = str(missing_n)
                rkey = (y, ch, c_str)
                if rkey not in reserved_map:
                    reserved_map[rkey] = {
                        "source_year": y,
                        "payment_channel": ch,
                        "contract_num": c_str,
                        "source_file": f"clients_cash_{y}.xlsx",
                        "excel_row": None,
                        "order_date": None,
                        "reserve_reason": "missing_gap",
                        "note": "Пропуск в сквозной нумерации договоров (заполнить вручную или аннулировать бланк)",
                    }
                    issues_to_insert.append(
                        (
                            y, f"clients_cash_{y}.xlsx", None, None,
                            "CONTRACT_SEQUENCE_GAP", "info",
                            f"Пропущен номер договора {c_str} в диапазоне {lo}..{hi}",
                        )
                    )

    # Adjustment Layer (dbt/Kimball): накатываем сохранённые ручные дозаполнения резервных договоров (status='filled')
    saved_overrides = conn.execute(
        "SELECT * FROM crm_reserved_overrides WHERE status = 'filled' ORDER BY override_id"
    ).fetchall()
    for ov in saved_overrides:
        ov_year = int(ov["source_year"])
        ov_channel = str(ov["payment_channel"] or "cash")
        ov_contract_raw = clean_str(ov["contract_num"])
        ov_contract_norm = normalize_contract(ov_contract_raw)
        ov_ord_date = clean_str(ov["order_date"]) or None
        ov_rdy_date = clean_str(ov["ready_date"]) or None
        ov_month = int(ov_ord_date[5:7]) if ov_ord_date and len(ov_ord_date) >= 7 else None
        ov_fio = clean_str(ov["fio_raw"])
        ov_fio_norm = ov_fio.lower()
        ov_addr = clean_str(ov["address_raw"])
        ov_phone_raw = clean_str(ov["phone_raw"])
        ov_phone_norm, ov_phone_kind, _ = normalize_phone(ov_phone_raw)
        ov_thick = clean_str(ov["door_thickness"])
        ov_size = clean_str(ov["door_size"]) or None
        ov_ext = clean_str(ov["ext_finish"])
        ov_int = clean_str(ov["int_finish"])
        ov_locks = clean_str(ov["locks_config"])
        ov_amt = round(float(ov["amount_rub"] or 0.0), 2)
        ov_prep = round(float(ov["prepay_rub"] or 0.0), 2)
        ov_entity = clean_str(ov["legal_entity"]) or "ИП"
        ov_notes = clean_str(ov["adjustment_reason"])
        ov_door_series, ov_fire, ov_thermo = normalize_door_series(ov_thick)
        ov_ext_g = normalize_finish_group(ov_ext, is_internal=False)
        ov_int_g = normalize_finish_group(ov_int, is_internal=True)
        ov_lock_b, ov_closer = normalize_lock_brand(ov_locks)
        ov_deliv, ov_street, ov_dist = normalize_street_and_delivery(ov_addr)
        ov_ctype = detect_client_type(ov_contract_norm, ov_fio, base_channel=ov_channel)
        ov_terms = clean_str(ov["payment_terms"]) or detect_payment_terms(ov_amt, ov_prep, "", ov_notes)
        ov_status = detect_payment_status(ov_year, ov_terms, ov_amt, ov_prep, "reserved_override")

        if ov_phone_norm and ov_phone_kind in ("mobile", "city_cherepovets"):
            ov_ckey = f"phone:{ov_phone_norm}"
        elif ov_fio_norm:
            ov_ckey = f"fio:{ov_fio_norm}"
        else:
            ov_ckey = f"reserved:{ov_year}:{ov_contract_norm}"
        ov_okey = clean_str(ov["linked_order_key"]) or f"{ov_year}|reserved:{ov_contract_norm}"

        clean_items.append(
            {
                "source_year": ov_year,
                "source_file": "reserved_override",
                "excel_row": int(ov["override_id"]),
                "order_date": ov_ord_date,
                "ready_date": ov_rdy_date,
                "order_month": ov_month,
                "contract_norm": ov_contract_norm,
                "fio_raw": ov_fio,
                "client_type": ov_ctype,
                "phone_norm": ov_phone_norm,
                "amount_rub": ov_amt,
                "prepay_rub": ov_prep,
                "prepay_raw": str(ov_prep) if ov_prep else "",
                "extra_notes": ov_notes,
                "payment_channel": ov_channel,
                "legal_entity": ov_entity,
                "legal_entity_name": detect_legal_entity_name(ov_contract_raw, ov_entity, ov_year),
                "item_qty": 1,
                "client_key": ov_ckey,
                "order_key": ov_okey,
                "is_manual_override": 1,
                "forced_terms": ov_terms,
            }
        )
        raw_to_insert.append(
            (
                ov_year, "reserved_override", int(ov["override_id"]), "order_item", 0, None,
                ov_ord_date, ov_rdy_date, ov_month, ov_contract_raw, ov_contract_norm,
                ov_fio, ov_fio_norm, ov_ctype, ov_addr, ov_thick,
                ov_phone_raw, ov_phone_norm, ov_phone_kind, ov_size, None,
                ov_ext, ov_int, ov_locks,
                ov_door_series, ov_fire, ov_thermo,
                ov_ext_g, ov_int_g,
                ov_lock_b, ov_closer,
                ov_deliv, ov_street, ov_dist,
                ov_amt, ov_prep,
                None, ov_ckey, ov_okey,
                ov_channel, ov_entity, detect_legal_entity_name(ov_contract_raw, ov_entity, ov_year), ov_terms, ov_status,
                str(ov_prep) if ov_prep else "", ov_notes, 1,
            )
        )

    # Группируем чистые позиции в заказы (договоры)
    orders_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in clean_items:
        orders_map[item["order_key"]].append(item)

    # Строим клиентов и заказы
    client_orders: dict[str, list[dict[str, Any]]] = defaultdict(list)
    built_orders: list[dict[str, Any]] = []

    for order_key, items in orders_map.items():
        first = items[0]
        total_amount = round(sum(x["amount_rub"] for x in items), 2)
        total_prepay = round(sum(x["prepay_rub"] for x in items), 2)
        prepay_share = round(100.0 * total_prepay / total_amount, 1) if total_amount > 0 and total_prepay > 0 else None

        if total_amount > 0 and total_prepay > total_amount:
            issues_to_insert.append(
                (
                    first["source_year"], first["source_file"], first["excel_row"], order_key,
                    "CONTRACT_PREPAY_GT_TOTAL", "error",
                    f"Предоплата договора ({total_prepay}) больше суммы договора ({total_amount})",
                )
            )

        ord_date = next((x["order_date"] for x in items if x["order_date"]), None)
        rdy_date = next((x["ready_date"] for x in items if x["ready_date"]), None)
        ord_month = next((x["order_month"] for x in items if x["order_month"] is not None), None)
        lead_days: int | None = None
        if ord_date and rdy_date:
            lead_days = (date.fromisoformat(rdy_date) - date.fromisoformat(ord_date)).days

        ctype = "B2B" if any(x["client_type"] == "B2B" for x in items) else "B2C"
        ckey = first["client_key"]

        # Приоритет канала и юрлица по позициям заказа
        channels = [x["payment_channel"] for x in items]
        p_channel = "cash_direct_cashbox" if "cash_direct_cashbox" in channels else channels[0]
        entities = [x["legal_entity"] for x in items if x["legal_entity"] != "Не указано"]
        l_entity = entities[0] if entities else "Не указано"
        entity_names = [x.get("legal_entity_name", "Не указано") for x in items if x.get("legal_entity_name", "Не указано") != "Не указано"]
        l_entity_name = entity_names[0] if entity_names else "Не указано"

        # Умный подсчёт штук (units_count): если в заказе есть строка с множителем (напр. 86200*12),
        # дочерние строки-спецификации без суммы под ней не добавляют лишние штуки, чтобы не было двойного счёта.
        has_multi_qty = any(int(x.get("item_qty") or 1) > 1 for x in items)
        if has_multi_qty:
            units_cnt = sum(int(x.get("item_qty") or 1) for x in items if float(x.get("amount_rub") or 0) > 0)
            if units_cnt <= 0:
                units_cnt = len(items)
        else:
            units_cnt = sum(int(x.get("item_qty") or 1) for x in items)

        prepay_raw_all = " ".join(x.get("prepay_raw", "") for x in items if x.get("prepay_raw"))
        notes_all = " | ".join(dict.fromkeys(x.get("extra_notes", "") for x in items if x.get("extra_notes")))
        forced_terms = first.get("forced_terms")
        p_terms = forced_terms if (forced_terms and forced_terms != "unknown") else detect_payment_terms(
            total_amount, total_prepay, prepay_raw_all, notes_all
        )
        p_status = detect_payment_status(first["source_year"], p_terms, total_amount, total_prepay, first["source_file"])
        is_manual = 1 if any(x.get("is_manual_override") for x in items) else 0

        order_obj = {
            "order_key": order_key,
            "source_year": first["source_year"],
            "order_date": ord_date,
            "ready_date": rdy_date,
            "order_month": ord_month,
            "lead_time_days": lead_days,
            "contract_norm": first["contract_norm"],
            "client_key": ckey,
            "client_type": ctype,
            "items_count": len(items),
            "units_count": units_cnt,
            "total_amount": total_amount,
            "total_prepay": total_prepay,
            "prepay_share_pct": prepay_share,
            "payment_channel": p_channel,
            "legal_entity": l_entity,
            "legal_entity_name": l_entity_name,
            "payment_terms": p_terms,
            "payment_status": p_status,
            "extra_notes": notes_all,
            "is_manual_override": is_manual,
            "fio_raw": next((x["fio_raw"] for x in items if x["fio_raw"]), "Не указано"),
            "phone_norm": next((x["phone_norm"] for x in items if x["phone_norm"]), None),
        }
        built_orders.append(order_obj)
        client_orders[ckey].append(order_obj)

    # Вставляем raw_rows
    conn.executemany(
        """
        INSERT INTO raw_rows (
            source_year, source_file, excel_row, row_type, is_exact_duplicate, duplicate_of_row,
            order_date, ready_date, order_month, contract_raw, contract_norm,
            fio_raw, fio_norm, client_type, address_raw, door_thickness,
            phone_raw, phone_norm, phone_kind, door_size, door_price,
            ext_finish, int_finish, locks_config,
            door_series, is_fireproof, has_thermo,
            ext_finish_group, int_finish_group,
            lock_brand, has_closer,
            delivery_mode, street_norm, district,
            amount_rub, prepay_rub,
            amount_formula, client_key, order_key,
            payment_channel, legal_entity, legal_entity_name, payment_terms, payment_status,
            prepay_raw, extra_notes, item_qty
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        raw_to_insert,
    )

    # Вставляем clients и запоминаем client_id
    client_id_map: dict[str, int] = {}
    cur = conn.cursor()
    for ckey, c_orders in client_orders.items():
        years = [o["source_year"] for o in c_orders]
        total_spent = round(sum(o["total_amount"] for o in c_orders), 2)
        items_cnt = sum(o["items_count"] for o in c_orders)
        avg_chk = round(total_spent / len(c_orders), 2) if c_orders else 0.0
        ctype = "B2B" if any(o["client_type"] == "B2B" for o in c_orders) else "B2C"
        display_name = next((o["fio_raw"] for o in c_orders if o["fio_raw"] != "Не указано"), "Не указано")
        phone = next((o["phone_norm"] for o in c_orders if o["phone_norm"]), None)
        cur.execute(
            """
            INSERT INTO clients (
                client_key, display_name, phone_norm, client_type,
                first_year, last_year, orders_count, items_count, total_spent, avg_order_check
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (ckey, display_name, phone, ctype, min(years), max(years), len(c_orders), items_cnt, total_spent, avg_chk),
        )
        client_id_map[ckey] = int(cur.lastrowid)

    # Вставляем orders
    conn.executemany(
        """
        INSERT INTO orders (
            order_key, source_year, order_date, ready_date, order_month, lead_time_days,
            contract_norm, client_id, client_type, items_count, total_amount, total_prepay, prepay_share_pct,
            payment_channel, legal_entity, legal_entity_name, payment_terms, payment_status, extra_notes, is_manual_override, units_count
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        [
            (
                o["order_key"], o["source_year"], o["order_date"], o["ready_date"], o["order_month"],
                o["lead_time_days"], o["contract_norm"], client_id_map[o["client_key"]], o["client_type"],
                o["items_count"], o["total_amount"], o["total_prepay"], o["prepay_share_pct"],
                o["payment_channel"], o["legal_entity"], o["legal_entity_name"], o["payment_terms"], o["payment_status"],
                o["extra_notes"], o["is_manual_override"], o["units_count"],
            )
            for o in built_orders
        ],
    )

    # Вставляем reserved_contracts (реестр резерва и пропусков нумерации)
    if reserved_map:
        conn.executemany(
            """
            INSERT OR REPLACE INTO reserved_contracts (
                source_year, payment_channel, contract_num, source_file, excel_row, order_date, reserve_reason, note
            ) VALUES (?,?,?,?,?,?,?,?)
            """,
            [
                (
                    r["source_year"], r["payment_channel"], r["contract_num"], r["source_file"],
                    r["excel_row"], r["order_date"], r["reserve_reason"], r["note"],
                )
                for r in sorted(
                    reserved_map.values(),
                    key=lambda x: (x["source_year"], x["payment_channel"], int(x["contract_num"]) if str(x["contract_num"]).isdigit() else 999999, str(x["contract_num"])),
                )
            ],
        )

    # Вставляем dq_issues
    conn.executemany(
        """
        INSERT INTO dq_issues (source_year, source_file, excel_row, order_key, issue_code, severity, details)
        VALUES (?,?,?,?,?,?,?)
        """,
        issues_to_insert,
    )

    # Создаём SQL-витрины
    conn.executescript(MARTS_SQL_PATH.read_text(encoding="utf-8"))
    conn.commit()

    # dbt/Financial Reconciliation Assertion: сверка raw_rows == orders с точностью до копейки (<= 0.01 ₽)
    raw_ssot = float(
        conn.execute(
            "SELECT COALESCE(SUM(amount_rub), 0) FROM raw_rows WHERE row_type = 'order_item' AND is_exact_duplicate = 0"
        ).fetchone()[0]
    )
    orders_ssot = float(conn.execute("SELECT COALESCE(SUM(total_amount), 0) FROM orders").fetchone()[0])
    variance = round(raw_ssot - orders_ssot, 2)
    if abs(variance) > 0.01:
        conn.close()
        raise RuntimeError(f"Нарушена сверка SSOT: raw_rows={raw_ssot} vs orders={orders_ssot} (variance={variance})")

    stats = {
        "files": len(xlsx_files),
        "raw_rows": len(raw_to_insert),
        "clean_items": len(clean_items),
        "orders": len(built_orders),
        "clients": len(client_id_map),
        "reserved_contracts": len(reserved_map),
        "dq_issues": len(issues_to_insert),
        "reconciliation_variance": variance,
    }
    conn.close()
    return stats


def main() -> None:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SOURCE_DIR
    db = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_DB_PATH
    stats = run_etl(src, db)
    print(f"База данных собрана: {db}")
    for k, v in stats.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
