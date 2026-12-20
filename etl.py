"""ETL-конвейер: Excel (2015–2023) -> единая SQLite БД (Single Source of Truth) + SQL-витрины."""

from __future__ import annotations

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
    # Поддержка строк вида "27,04,2017", "27.04.2017", "27/04/17"
    m = re.search(r"(?<!\d)(\d{1,2})[.,/\-](\d{1,2})[.,/\-](\d{2,4})(?!\d)", text)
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


def detect_client_type(contract_norm: str, fio_raw: str) -> str:
    combined = f"{contract_norm} {fio_raw.lower()}"
    if any(kw in combined for kw in B2B_KEYWORDS):
        return "B2B"
    return "B2C"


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

        CREATE TABLE raw_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_year INTEGER NOT NULL,
            source_file TEXT NOT NULL,
            excel_row INTEGER NOT NULL,
            row_type TEXT NOT NULL,            -- 'order_item' | 'subtotal' | 'note'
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
            order_key TEXT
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
            prepay_share_pct REAL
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
        CREATE INDEX idx_orders_year_month ON orders(source_year, order_month);
        CREATE INDEX idx_orders_client ON orders(client_id);
        CREATE INDEX idx_dq_code ON dq_issues(issue_code, source_year);
        """
    )


def extract_year_from_filename(path: Path) -> int:
    m = re.search(r"(\d{4})", path.name)
    if not m:
        raise ValueError(f"Не удалось определить год из имени файла: {path.name}")
    return int(m.group(1))


def run_etl(source_dir: Path = DEFAULT_SOURCE_DIR, db_path: Path = DEFAULT_DB_PATH) -> dict[str, int]:
    xlsx_files = sorted(source_dir.glob("*.xlsx"))
    if not xlsx_files:
        raise FileNotFoundError(f"В папке {source_dir} не найдено ни одного .xlsx файла.")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    init_schema(conn)

    issues_to_insert: list[tuple[Any, ...]] = []
    raw_to_insert: list[tuple[Any, ...]] = []
    clean_items: list[dict[str, Any]] = []

    for xlsx in xlsx_files:
        year = extract_year_from_filename(xlsx)
        wb_f = load_workbook(xlsx, read_only=True, data_only=False)
        wb_v = load_workbook(xlsx, read_only=True, data_only=True)
        ws_f, ws_v = wb_f.active, wb_v.active

        seen_sigs: dict[tuple[Any, ...], int] = {}

        for excel_row, (rf, rv) in enumerate(
            zip(ws_f.iter_rows(max_col=13, values_only=True), ws_v.iter_rows(max_col=13, values_only=True)),
            start=1,
        ):
            if excel_row == 1:
                continue
            vf = list(rf) + [None] * (13 - len(rf))
            vv = list(rv) + [None] * (13 - len(rv))
            if all(v is None or clean_str(v) == "" for v in vv):
                continue

            d_ord_v, d_rdy_v, contract_v, fio_v, addr_v, thick_v, phone_v, col_h_v, ext_v, int_v, locks_v, amt_v, prep_v = vv
            amt_formula = vf[11] if isinstance(vf[11], str) and vf[11].startswith("=") else None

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
            amount_rub, amt_flag = parse_money(amt_v)
            prepay_rub, prep_flag = parse_money(prep_v)

            # 1. Классификация строки: Excel-итог (subtotal), заметка (note) или реальная позиция (order_item)
            has_identity = any((ord_date, contract_norm, fio_norm, addr_raw, phone_raw))
            is_formula_subtotal = bool(amt_formula and ("SUM" in amt_formula.upper() or "СУММ" in amt_formula.upper()))
            if is_formula_subtotal or (not has_identity and amount_rub is not None):
                row_type = "subtotal"
                issues_to_insert.append(
                    (year, xlsx.name, excel_row, None, "SUBTOTAL_ROW", "info", f"Исключён итог Excel ({amount_rub})")
                )
            elif not has_identity and amount_rub is None:
                row_type = "note"
                issues_to_insert.append(
                    (year, xlsx.name, excel_row, None, "NOTE_OR_GARBAGE_ROW", "info", "Служебная текстовая строка без заказа")
                )
            else:
                row_type = "order_item"

            client_type = detect_client_type(contract_norm, fio_raw) if row_type == "order_item" else None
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

            if row_type == "order_item":
                # Флаги качества данных на уровне строки
                if ord_date is None:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, "MISSING_ORDER_DATE", "warning", "Отсутствует дата заказа"))
                if ord_date_flag:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, ord_date_flag, "info", f"Дата заказа текстом: {clean_str(d_ord_v)}"))
                if rdy_date_flag:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, rdy_date_flag, "info", f"Дата готовности текстом: {clean_str(d_rdy_v)}"))
                if ord_date and rdy_date and rdy_date < ord_date:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, "READY_BEFORE_ORDER", "error", f"Готовность {rdy_date} раньше заказа {ord_date}"))
                if amount_rub is None:
                    code = amt_flag or "MISSING_AMOUNT"
                    issues_to_insert.append((year, xlsx.name, excel_row, None, code, "warning", f"Нет числовой суммы заказа: {clean_str(amt_v)}"))
                if prep_flag == "NON_NUMERIC_MONEY":
                    issues_to_insert.append((year, xlsx.name, excel_row, None, "NON_NUMERIC_PREPAY", "info", f"Нечисловая предоплата: {clean_str(prep_v)}"))
                if phone_flag:
                    issues_to_insert.append((year, xlsx.name, excel_row, None, phone_flag, "info", f"Телефон: {phone_kind}"))

                # Проверка полного дубля строки внутри года
                sig = (
                    ord_date or "", contract_norm, fio_norm, addr_raw.lower(),
                    thick_raw.lower(), phone_norm or "", clean_str(col_h_v).lower(),
                    ext_raw.lower(), int_raw.lower(), locks_raw.lower(),
                    amount_rub, prepay_rub,
                )
                if sig in seen_sigs:
                    is_dup = 1
                    dup_of = seen_sigs[sig]
                    issues_to_insert.append(
                        (year, xlsx.name, excel_row, None, "EXACT_DUPLICATE", "warning", f"Полный дубль строки {dup_of} (сумма {amount_rub})")
                    )
                else:
                    seen_sigs[sig] = excel_row

                # Ключ клиента и ключ заказа (договора)
                if phone_norm and phone_kind in ("mobile", "city_cherepovets"):
                    client_key = f"phone:{phone_norm}"
                elif fio_norm:
                    client_key = f"fio:{fio_norm}"
                else:
                    client_key = f"anon:{year}:{excel_row}"

                if contract_norm:
                    order_key = f"{year}|c:{contract_norm}|{ord_date or 'nodate'}"
                else:
                    order_key = f"{year}|row:{excel_row}"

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
                            "client_key": client_key,
                            "order_key": order_key,
                        }
                    )

            raw_to_insert.append(
                (
                    year, xlsx.name, excel_row, row_type, is_dup, dup_of,
                    ord_date, rdy_date, order_month, contract_raw, contract_norm,
                    fio_raw, fio_norm, client_type, addr_raw, thick_raw,
                    phone_raw, phone_norm, phone_kind, door_size, door_price,
                    ext_raw, int_raw, locks_raw,
                    door_series, is_fireproof, has_thermo,
                    ext_finish_group, int_finish_group,
                    lock_brand, has_closer,
                    delivery_mode, street_norm, district,
                    amount_rub, prepay_rub,
                    amt_formula, client_key, order_key,
                )
            )

        wb_f.close()
        wb_v.close()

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
        lead_days: int | None = None
        if ord_date and rdy_date:
            lead_days = (date.fromisoformat(rdy_date) - date.fromisoformat(ord_date)).days

        ctype = "B2B" if any(x["client_type"] == "B2B" for x in items) else "B2C"
        ckey = first["client_key"]

        order_obj = {
            "order_key": order_key,
            "source_year": first["source_year"],
            "order_date": ord_date,
            "ready_date": rdy_date,
            "order_month": first["order_month"],
            "lead_time_days": lead_days,
            "contract_norm": first["contract_norm"],
            "client_key": ckey,
            "client_type": ctype,
            "items_count": len(items),
            "total_amount": total_amount,
            "total_prepay": total_prepay,
            "prepay_share_pct": prepay_share,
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
            amount_formula, client_key, order_key
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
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
            contract_norm, client_id, client_type, items_count, total_amount, total_prepay, prepay_share_pct
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        [
            (
                o["order_key"], o["source_year"], o["order_date"], o["ready_date"], o["order_month"],
                o["lead_time_days"], o["contract_norm"], client_id_map[o["client_key"]], o["client_type"],
                o["items_count"], o["total_amount"], o["total_prepay"], o["prepay_share_pct"],
            )
            for o in built_orders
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

    stats = {
        "files": len(xlsx_files),
        "raw_rows": len(raw_to_insert),
        "clean_items": len(clean_items),
        "orders": len(built_orders),
        "clients": len(client_id_map),
        "dq_issues": len(issues_to_insert),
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
