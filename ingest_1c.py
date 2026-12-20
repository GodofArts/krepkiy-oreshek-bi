"""Безопасный идемпотентный импорт выгрузок 1С (CSV/XLSX) через Dry-Run, State Hash, Backup и Rollback."""

from __future__ import annotations

import csv
import io
import json
import re
import secrets
from datetime import date
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

import crm_storage
import etl

SUPPORTED_EXTENSIONS = {".csv", ".tsv", ".xlsx", ".xlsm"}

# Словарь синонимов колонок 1С / Excel (нормализованный нижний регистр)
COLUMN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "order_date": ("дата заказа", "дата", "order_date", "date", "дата документа", "дата отгрузки"),
    "ready_date": ("дата готовности", "готовность", "ready_date", "срок готовности", "дата монтажа"),
    "contract": ("договор", "№ договора", "номер договора", "номер", "№", "contract", "заказ", "номер заказа"),
    "fio": ("фио", "клиент", "контрагент", "заказчик", "покупатель", "fio", "client", "наименование контрагента"),
    "phone": ("телефон", "тел", "тел.", "номер телефона", "phone", "контактный телефон", "моб"),
    "address": ("адрес", "адрес доставки", "адрес установки", "address", "объект"),
    "door_thickness": ("дверь", "серия", "модель", "толщина", "номенклатура", "товар", "door_thickness", "door_series"),
    "door_size": ("размер", "габариты", "door_size", "размер двери"),
    "ext_finish": ("наружная отделка", "наружная", "внешняя отделка", "внешняя", "ext_finish"),
    "int_finish": ("внутренняя отделка", "внутренняя", "внутр", "int_finish"),
    "locks_config": ("замки", "фурнитура", "комплектация", "locks", "locks_config"),
    "amount": ("сумма", "итого", "стоимость", "сумма заказа", "сумма документа", "amount", "total", "цена"),
    "prepay": ("предоплата", "аванс", "оплачено", "prepay", "prepayment"),
}


def _norm_header(name: Any) -> str:
    s = etl.clean_str(name).lower().replace("ё", "е")
    s = re.sub(r"\s+", " ", s).strip(" .:")
    return s


def _map_columns(headers: list[str]) -> dict[str, int]:
    """Сопоставляет заголовки файла из 1С с внутренними полями CRM."""
    mapped: dict[str, int] = {}
    normed = [_norm_header(h) for h in headers]
    for field, aliases in COLUMN_SYNONYMS.items():
        # Сначала точное совпадение
        for idx, h in enumerate(normed):
            if h in aliases and field not in mapped:
                mapped[field] = idx
                break
        if field in mapped:
            continue
        # Затем частичное совпадение
        for idx, h in enumerate(normed):
            if any(alias in h for alias in aliases) and field not in mapped:
                mapped[field] = idx
                break
    return mapped


def _decode_csv_bytes(raw_bytes: bytes) -> tuple[str, str]:
    """Автоматически определяет кодировку 1С CSV (utf-8-sig / utf-8 / cp1251)."""
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw_bytes.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("cp1251", errors="replace"), "cp1251-replace"


def _detect_csv_delimiter(sample: str) -> str:
    first_lines = "\n".join(sample.splitlines()[:5])
    counts = {sep: first_lines.count(sep) for sep in (";", ",", "\t")}
    best = max(counts, key=lambda k: counts[k])
    return best if counts[best] > 0 else ";"


def _read_tabular_file(file_path: Path) -> tuple[list[str], list[list[Any]], str]:
    ext = file_path.suffix.lower()
    if ext in (".csv", ".tsv"):
        raw_bytes = file_path.read_bytes()
        text, enc = _decode_csv_bytes(raw_bytes)
        delim = "\t" if ext == ".tsv" else _detect_csv_delimiter(text)
        reader = csv.reader(io.StringIO(text), delimiter=delim)
        all_rows = [row for row in reader if any(etl.clean_str(c) for c in row)]
        if not all_rows:
            return [], [], enc
        return [etl.clean_str(c) for c in all_rows[0]], all_rows[1:], f"{enc} (разделитель '{delim}')"

    if ext in (".xlsx", ".xlsm"):
        wb = load_workbook(file_path, data_only=True, read_only=True)
        try:
            ws = wb.active
            all_rows = [list(r) for r in ws.iter_rows(values_only=True) if any(etl.clean_str(c) for c in r)]
        finally:
            wb.close()
        if not all_rows:
            return [], [], "xlsx"
        return [etl.clean_str(c) for c in all_rows[0]], all_rows[1:], "xlsx"

    raise ValueError(f"Неподдерживаемый формат файла: {ext}. Поддерживаются CSV, TSV, XLSX.")


def _current_db_fingerprint(db_path: Path) -> str:
    """Вычисляет отпечаток текущего состояния таблиц orders/raw_rows/batches для State Hash."""
    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        raw_cnt = int(conn.execute("SELECT COUNT(*) FROM raw_rows").fetchone()[0])
        ord_cnt = int(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
        max_ord = conn.execute("SELECT COALESCE(MAX(order_id), 0) FROM orders").fetchone()[0]
        batch_cnt = int(conn.execute("SELECT COUNT(*) FROM crm_ingest_batches").fetchone()[0])
        return f"raw={raw_cnt}|ord={ord_cnt}|max={max_ord}|batches={batch_cnt}"
    finally:
        conn.close()


def _compute_ingest_state_hash(file_path: Path, db_path: Path) -> tuple[str, str]:
    file_hash = crm_storage.sha256_file(file_path)
    db_fp = _current_db_fingerprint(db_path)
    state_hash = crm_storage.sha256_text(f"{file_path.name}|{file_hash}|{db_fp}")
    return file_hash, state_hash


def scan_inbox(inbox_dir: Path, db_path: Path) -> list[dict[str, Any]]:
    """Сканирует папку data/inbox_1c/ и помечает статус каждого файла."""
    crm_storage.ensure_crm_schema(db_path)
    inbox_dir.mkdir(parents=True, exist_ok=True)

    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        committed = {
            str(r["file_sha256"]): dict(r)
            for r in conn.execute(
                "SELECT batch_id, file_name, file_sha256, inserted_rows, created_at FROM crm_ingest_batches WHERE status = 'committed'"
            ).fetchall()
        }
        by_name = {
            str(r["file_name"]): str(r["file_sha256"])
            for r in conn.execute(
                "SELECT file_name, file_sha256 FROM crm_ingest_batches WHERE status = 'committed' ORDER BY created_at DESC"
            ).fetchall()
        }
    finally:
        conn.close()

    files: list[dict[str, Any]] = []
    for p in sorted(inbox_dir.iterdir(), key=lambda x: x.stat().st_mtime if x.is_file() else 0, reverse=True):
        if not p.is_file() or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        fhash = crm_storage.sha256_file(p)
        if fhash in committed:
            st = "imported"
            note = f"Уже загружен ({committed[fhash]['created_at']}, +{committed[fhash]['inserted_rows']} строк)"
        elif p.name in by_name:
            st = "updated"
            note = "Файл изменился с прошлого импорта — требуется Dry-Run"
        else:
            st = "new"
            note = "Новый файл 1С — готов к проверке (Dry-Run)"
        files.append(
            {
                "file_name": p.name,
                "size_bytes": p.stat().st_size,
                "file_sha256": fhash[:16],
                "status": st,
                "note": note,
            }
        )
    return files


def _parse_rows_for_ingest(file_path: Path, db_path: Path) -> dict[str, Any]:
    headers, data_rows, encoding_info = _read_tabular_file(file_path)
    if not headers:
        raise ValueError("Файл пуст или не содержит заголовков.")

    col_map = _map_columns(headers)
    if "amount" not in col_map:
        raise ValueError(
            f"Не найдена обязательная колонка суммы (ожидались: Сумма/Итого/Amount). Найдены заголовки: {headers}"
        )

    def _cell(row: list[Any], field: str) -> str:
        idx = col_map.get(field)
        if idx is None or idx >= len(row):
            return ""
        return etl.clean_str(row[idx])

    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        existing_hashes = {
            str(r[0]) for r in conn.execute("SELECT row_hash FROM crm_ingest_row_hashes").fetchall()
        }
        existing_contracts = {
            (int(r["source_year"]), str(r["contract_norm"]), round(float(r["total_amount"] or 0), 2))
            for r in conn.execute(
                "SELECT source_year, contract_norm, total_amount FROM orders WHERE contract_norm IS NOT NULL AND contract_norm != ''"
            ).fetchall()
        }
        locked_clients = {
            str(r["entity_key"]) for r in conn.execute("SELECT DISTINCT entity_key FROM crm_manual_locks").fetchall()
        }
    finally:
        conn.close()

    parsed_items: list[dict[str, Any]] = []
    skipped_dups = 0
    protected_conflicts: list[dict[str, Any]] = []
    validation_errors: list[dict[str, Any]] = []
    seen_in_file: set[str] = set()

    for idx, row in enumerate(data_rows, start=2):
        joined_low = " ".join(etl.clean_str(c).lower() for c in row)
        if not joined_low or joined_low.startswith(("итого", "всего")):
            continue

        fio_raw = _cell(row, "fio")
        phone_raw = _cell(row, "phone")
        contract_raw = _cell(row, "contract")
        address_raw = _cell(row, "address")
        thick_raw = _cell(row, "door_thickness")
        size_raw = _cell(row, "door_size")
        ext_raw = _cell(row, "ext_finish")
        int_raw = _cell(row, "int_finish")
        locks_raw = _cell(row, "locks_config")

        ord_date_raw = _cell(row, "order_date")
        ord_date, _ = etl.parse_date(ord_date_raw) if ord_date_raw else (date.today().isoformat(), None)
        if not ord_date:
            validation_errors.append({"row": idx, "error": f"Некорректная дата: '{ord_date_raw}'"})
            continue

        rdy_date_raw = _cell(row, "ready_date")
        rdy_date, _ = etl.parse_date(rdy_date_raw) if rdy_date_raw else (None, None)

        amount_raw = _cell(row, "amount")
        amount_rub, amt_err = etl.parse_money(amount_raw)
        if amount_rub is None or amt_err == "NON_NUMERIC_MONEY" or amount_rub <= 0:
            validation_errors.append({"row": idx, "error": f"Некорректная сумма: '{amount_raw}'"})
            continue

        prepay_raw = _cell(row, "prepay")
        if not prepay_raw:
            prepay_rub = 0.0
        else:
            prepay_rub, p_err = etl.parse_money(prepay_raw)
            if prepay_rub is None or p_err == "NON_NUMERIC_MONEY" or prepay_rub < 0:
                validation_errors.append({"row": idx, "error": f"Некорректная предоплата: '{prepay_raw}'"})
                continue

        if not any((fio_raw, phone_raw, contract_raw)):
            validation_errors.append({"row": idx, "error": "Нет ни ФИО, ни телефона, ни номера договора"})
            continue

        source_year = int(ord_date[:4])
        order_month = int(ord_date[5:7])
        contract_norm = etl.normalize_contract(contract_raw)
        fio_norm = fio_raw.lower()
        phone_norm, phone_kind, _ = etl.normalize_phone(phone_raw)
        client_type = etl.detect_client_type(contract_norm, fio_raw)
        door_series, is_fireproof, has_thermo = etl.normalize_door_series(thick_raw)
        ext_finish_group = etl.normalize_finish_group(ext_raw, is_internal=False)
        int_finish_group = etl.normalize_finish_group(int_raw, is_internal=True)
        lock_brand, has_closer = etl.normalize_lock_brand(locks_raw)
        delivery_mode, street_norm, district = etl.normalize_street_and_delivery(address_raw)

        if phone_norm and phone_kind in ("mobile", "city_cherepovets"):
            client_key = f"phone:{phone_norm}"
        elif fio_norm:
            client_key = f"fio:{fio_norm}"
        else:
            client_key = f"1c:{source_year}:{contract_norm or idx}"

        row_hash = crm_storage.sha256_text(
            f"{ord_date}|{contract_norm}|{phone_norm}|{fio_norm}|{door_series}|{round(amount_rub, 2)}|{round(prepay_rub, 2)}"
        )

        # Идемпотентность: защита от потопа дублей
        if row_hash in existing_hashes or row_hash in seen_in_file:
            skipped_dups += 1
            continue
        if contract_norm and (source_year, contract_norm, round(amount_rub, 2)) in existing_contracts:
            skipped_dups += 1
            continue

        seen_in_file.add(row_hash)

        # Защита ручных полей менеджера (Destructive Field Overwrites guard)
        has_manual_lock = client_key in locked_clients
        if has_manual_lock:
            protected_conflicts.append(
                {
                    "row": idx,
                    "client_key": client_key,
                    "fio": fio_raw,
                    "note": "У клиента есть защищённые ручные поля — карточка клиента не будет перезаписана, добавится только заказ.",
                }
            )

        lead_days = (date.fromisoformat(rdy_date) - date.fromisoformat(ord_date)).days if rdy_date else None
        prepay_share = round(100.0 * prepay_rub / amount_rub, 1) if prepay_rub > 0 else None

        parsed_items.append(
            {
                "row_num": idx,
                "row_hash": row_hash,
                "source_year": source_year,
                "order_month": order_month,
                "order_date": ord_date,
                "ready_date": rdy_date,
                "lead_days": lead_days,
                "contract_raw": contract_raw,
                "contract_norm": contract_norm,
                "fio_raw": fio_raw,
                "fio_norm": fio_norm,
                "client_type": client_type,
                "phone_raw": phone_raw,
                "phone_norm": phone_norm,
                "phone_kind": phone_kind,
                "address_raw": address_raw,
                "door_thickness": thick_raw,
                "door_size": size_raw or None,
                "ext_finish": ext_raw,
                "int_finish": int_raw,
                "locks_config": locks_raw,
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
                "amount_rub": round(amount_rub, 2),
                "prepay_rub": round(prepay_rub, 2),
                "prepay_share": prepay_share,
                "client_key": client_key,
                "has_manual_lock": has_manual_lock,
            }
        )

    return {
        "encoding": encoding_info,
        "mapped_columns": {k: headers[v] for k, v in col_map.items()},
        "parsed_items": parsed_items,
        "skipped_dups": skipped_dups,
        "protected_conflicts": protected_conflicts,
        "validation_errors": validation_errors,
    }


def dry_run_ingest(
    file_path: Path,
    db_path: Path,
    *,
    actor_role: str = "manager",
    ttl_minutes: int = 30,
) -> dict[str, Any]:
    """Выполняет сухой прогон файла 1С (без записи в БД) и создаёт Exact-Call Approval со State Hash."""
    crm_storage.ensure_crm_schema(db_path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Файл не найден: {file_path.name}")

    parsed = _parse_rows_for_ingest(file_path, db_path)
    file_hash, state_hash = _compute_ingest_state_hash(file_path, db_path)
    items = parsed["parsed_items"]
    total_amount = round(sum(float(i["amount_rub"]) for i in items), 2)

    preview = {
        "file_name": file_path.name,
        "file_sha256": file_hash[:16],
        "encoding": parsed["encoding"],
        "mapped_columns": parsed["mapped_columns"],
        "new_orders_count": len(items),
        "new_revenue_rub": total_amount,
        "skipped_dups": parsed["skipped_dups"],
        "protected_conflicts_count": len(parsed["protected_conflicts"]),
        "protected_conflicts": parsed["protected_conflicts"][:10],
        "validation_errors_count": len(parsed["validation_errors"]),
        "validation_errors": parsed["validation_errors"][:15],
        "sample_rows": [
            {
                "row": i["row_num"],
                "order_date": i["order_date"],
                "contract": i["contract_raw"],
                "fio": i["fio_raw"],
                "door_series": i["door_series"],
                "amount_rub": i["amount_rub"],
                "prepay_rub": i["prepay_rub"],
            }
            for i in items[:8]
        ],
    }

    approval = crm_storage.create_pending_approval(
        db_path,
        action_type="ingest_1c",
        actor_role=actor_role,
        state_hash=state_hash,
        payload={
            "file_path": str(file_path.resolve()),
            "file_name": file_path.name,
            "file_sha256": file_hash,
        },
        preview=preview,
        ttl_minutes=ttl_minutes,
    )

    crm_storage.log_audit(
        db_path,
        actor_role=actor_role,
        specialist="ops_1c",
        action="ingest_1c_dry_run",
        target=file_path.name,
        status="pending_approval",
        evidence_summary=f"новых={len(items)}, дублей={parsed['skipped_dups']}, ошибок={len(parsed['validation_errors'])}",
        details={"approval_id": approval["approval_id"], "state_hash": state_hash[:16]},
    )
    return {
        "ok": True,
        "approval_id": approval["approval_id"],
        "state_hash": state_hash,
        "expires_at": approval["expires_at"],
        "preview": preview,
    }


def commit_ingest(
    approval_id: str,
    db_path: Path,
    *,
    actor_role: str = "manager",
    backups_dir: Path | None = None,
) -> dict[str, Any]:
    """Применяет подтверждённый Dry-Run: проверяет State Hash, делает атомарный бэкап и заливает в одной транзакции."""
    crm_storage.ensure_crm_schema(db_path)

    # Сначала читаем путь файла из pending approval (без потребления), чтобы пересчитать текущий State Hash
    conn_r = crm_storage.open_db(db_path, readonly=True)
    try:
        row = conn_r.execute(
            "SELECT payload_json FROM crm_pending_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
    finally:
        conn_r.close()

    if not row:
        return {"ok": False, "error": "Запрос подтверждения не найден."}

    raw_payload = json.loads(row["payload_json"] or "{}")
    file_path = Path(str(raw_payload.get("file_path", "")))
    if not file_path.is_file():
        return {"ok": False, "error": f"Исходный файл исчез до подтверждения: {file_path.name}"}

    file_hash, current_state_hash = _compute_ingest_state_hash(file_path, db_path)
    ok, msg, payload = crm_storage.verify_and_consume_approval(
        db_path,
        approval_id=approval_id,
        expected_action_type="ingest_1c",
        current_state_hash=current_state_hash,
    )
    if not ok or payload is None:
        crm_storage.log_audit(
            db_path,
            actor_role=actor_role,
            specialist="ops_1c",
            action="ingest_1c_commit",
            target=file_path.name,
            status="rejected",
            evidence_summary=msg,
            details={"approval_id": approval_id},
        )
        return {"ok": False, "error": msg}

    parsed = _parse_rows_for_ingest(file_path, db_path)
    items = parsed["parsed_items"]
    if not items:
        return {
            "ok": True,
            "batch_id": "",
            "inserted_rows": 0,
            "skipped_dups": parsed["skipped_dups"],
            "message": "Новых уникальных строк для добавления нет (все строки уже в базе).",
        }

    # Атомарный бэкап SQLite Online Backup API до записи
    backup_path = crm_storage.create_atomic_backup(
        db_path,
        label="pre_1c_ingest",
        backups_dir=backups_dir,
    )

    batch_id = f"b1c_{secrets.token_hex(5)}"
    now = crm_storage.local_now_str()
    source_tag = f"1c:{file_path.name}"
    inserted = 0
    protected_skips = 0

    conn = crm_storage.open_db(db_path, readonly=False)
    try:
        with conn:
            cur = conn.cursor()
            next_row = int(
                cur.execute(
                    "SELECT COALESCE(MAX(excel_row), 0) + 1 FROM raw_rows WHERE source_file = ?",
                    (source_tag,),
                ).fetchone()[0]
            )
            for item in items:
                order_key = f"{item['source_year']}|1c:{batch_id}:{next_row}"
                client_key = item["client_key"]

                existing_client = cur.execute(
                    "SELECT client_id, first_year, last_year, orders_count, items_count, total_spent, client_type "
                    "FROM clients WHERE client_key = ?",
                    (client_key,),
                ).fetchone()

                if existing_client:
                    cid = int(existing_client["client_id"])
                    new_oc = int(existing_client["orders_count"]) + 1
                    new_ic = int(existing_client["items_count"]) + 1
                    new_spent = round(float(existing_client["total_spent"]) + float(item["amount_rub"]), 2)
                    new_type = "B2B" if "B2B" in (existing_client["client_type"], item["client_type"]) else "B2C"
                    # Защита ручных полей: display_name и phone_norm существующего клиента НЕ затираем!
                    if item["has_manual_lock"]:
                        protected_skips += 1
                    cur.execute(
                        """
                        UPDATE clients
                        SET first_year = ?, last_year = ?, orders_count = ?, items_count = ?,
                            total_spent = ?, avg_order_check = ?, client_type = ?
                        WHERE client_id = ?
                        """,
                        (
                            min(int(existing_client["first_year"]), int(item["source_year"])),
                            max(int(existing_client["last_year"]), int(item["source_year"])),
                            new_oc,
                            new_ic,
                            new_spent,
                            round(new_spent / new_oc, 2),
                            new_type,
                            cid,
                        ),
                    )
                    client_id = cid
                else:
                    cur.execute(
                        """
                        INSERT INTO clients (
                            client_key, display_name, phone_norm, client_type,
                            first_year, last_year, orders_count, items_count, total_spent, avg_order_check
                        ) VALUES (?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            client_key,
                            item["fio_raw"] or "Не указано",
                            item["phone_norm"],
                            item["client_type"],
                            item["source_year"],
                            item["source_year"],
                            1,
                            1,
                            item["amount_rub"],
                            item["amount_rub"],
                        ),
                    )
                    client_id = int(cur.lastrowid)

                cur.execute(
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
                        amount_rub, prepay_rub, amount_formula, client_key, order_key
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        item["source_year"], source_tag, next_row, "order_item", 0, None,
                        item["order_date"], item["ready_date"], item["order_month"],
                        item["contract_raw"], item["contract_norm"],
                        item["fio_raw"], item["fio_norm"], item["client_type"],
                        item["address_raw"], item["door_thickness"],
                        item["phone_raw"], item["phone_norm"], item["phone_kind"],
                        item["door_size"], None,
                        item["ext_finish"], item["int_finish"], item["locks_config"],
                        item["door_series"], item["is_fireproof"], item["has_thermo"],
                        item["ext_finish_group"], item["int_finish_group"],
                        item["lock_brand"], item["has_closer"],
                        item["delivery_mode"], item["street_norm"], item["district"],
                        item["amount_rub"], item["prepay_rub"], None, client_key, order_key,
                    ),
                )

                cur.execute(
                    """
                    INSERT INTO orders (
                        order_key, source_year, order_date, ready_date, order_month, lead_time_days,
                        contract_norm, client_id, client_type, items_count, total_amount, total_prepay, prepay_share_pct
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        order_key,
                        item["source_year"],
                        item["order_date"],
                        item["ready_date"],
                        item["order_month"],
                        item["lead_days"],
                        item["contract_norm"],
                        client_id,
                        item["client_type"],
                        1,
                        item["amount_rub"],
                        item["prepay_rub"],
                        item["prepay_share"],
                    ),
                )

                cur.execute(
                    """
                    INSERT INTO crm_ingest_row_hashes (row_hash, batch_id, order_key, source_file, created_at)
                    VALUES (?,?,?,?,?)
                    """,
                    (item["row_hash"], batch_id, order_key, file_path.name, now),
                )

                if float(item["prepay_rub"]) > float(item["amount_rub"]):
                    cur.execute(
                        "INSERT INTO dq_issues (source_year, source_file, excel_row, order_key, issue_code, severity, details) VALUES (?,?,?,?,?,?,?)",
                        (
                            item["source_year"],
                            source_tag,
                            next_row,
                            order_key,
                            "CONTRACT_PREPAY_GT_TOTAL",
                            "error",
                            f"Предоплата ({item['prepay_rub']}) > суммы ({item['amount_rub']})",
                        ),
                    )
                next_row += 1
                inserted += 1

            cur.execute(
                """
                INSERT INTO crm_ingest_batches
                    (batch_id, file_name, file_sha256, backup_path, inserted_rows, updated_rows, skipped_dups, protected_skips, status, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    batch_id,
                    file_path.name,
                    file_hash,
                    str(backup_path),
                    inserted,
                    0,
                    parsed["skipped_dups"],
                    protected_skips,
                    "committed",
                    now,
                ),
            )
        # Обновляем витрины (VIEWs)
        if etl.MARTS_SQL_PATH.is_file():
            conn.executescript(etl.MARTS_SQL_PATH.read_text(encoding="utf-8"))
    finally:
        conn.close()

    crm_storage.log_audit(
        db_path,
        actor_role=actor_role,
        specialist="ops_1c",
        action="ingest_1c_commit",
        target=file_path.name,
        status="ok",
        evidence_summary=f"batch={batch_id}, добавлено={inserted}, дублей={parsed['skipped_dups']}, бэкап={backup_path.name}",
        details={"batch_id": batch_id, "backup_name": backup_path.name, "protected_skips": protected_skips},
    )
    return {
        "ok": True,
        "batch_id": batch_id,
        "file_name": file_path.name,
        "inserted_rows": inserted,
        "skipped_dups": parsed["skipped_dups"],
        "protected_skips": protected_skips,
        "backup_name": backup_path.name,
        "message": f"Импорт выполнен: добавлено {inserted} заказов (дублей пропущено: {parsed['skipped_dups']}). Автобэкап сохранён.",
    }


def list_ingest_batches(db_path: Path, limit: int = 10) -> list[dict[str, Any]]:
    crm_storage.ensure_crm_schema(db_path)
    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        rows = conn.execute(
            """
            SELECT batch_id, file_name, file_sha256, backup_path, inserted_rows, skipped_dups, protected_skips, status, created_at
            FROM crm_ingest_batches
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["backup_exists"] = Path(str(item["backup_path"])).is_file()
            item["backup_name"] = Path(str(item["backup_path"])).name
            out.append(item)
        return out
    finally:
        conn.close()


def rollback_last_ingest(db_path: Path, *, actor_role: str = "manager") -> dict[str, Any]:
    """Откатывает последний успешно применённый батч импорта 1С из атомарного бэкапа."""
    crm_storage.ensure_crm_schema(db_path)
    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        last = conn.execute(
            """
            SELECT batch_id, file_name, backup_path, inserted_rows
            FROM crm_ingest_batches
            WHERE status = 'committed'
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        conn.close()

    if not last:
        return {"ok": False, "error": "Нет применённых импортов 1С для отката."}

    backup_path = Path(str(last["backup_path"]))
    if not backup_path.is_file():
        return {"ok": False, "error": f"Файл бэкапа не найден: {backup_path.name}"}

    crm_storage.restore_backup(db_path, backup_path)
    crm_storage.ensure_crm_schema(db_path)
    crm_storage.log_audit(
        db_path,
        actor_role=actor_role,
        specialist="ops_1c",
        action="ingest_1c_rollback",
        target=str(last["file_name"]),
        status="ok",
        evidence_summary=f"Откат батча {last['batch_id']} (-{last['inserted_rows']} строк) из {backup_path.name}",
    )
    return {
        "ok": True,
        "rolled_back_batch": str(last["batch_id"]),
        "file_name": str(last["file_name"]),
        "backup_name": backup_path.name,
        "message": f"Откат выполнен: база возвращена к состоянию до импорта {last['file_name']}.",
    }
