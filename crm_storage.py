"""Слой надёжности SQLite (WAL, Connection.backup), профиль компании, аудиты и Exact-Call Approvals."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
DEFAULT_PROFILE_PATH = PROJECT_DIR / "company_profile.json"
LOCAL_PROFILE_PATH = PROJECT_DIR / "company_profile.local.json"
DEFAULT_ENV_PATH = PROJECT_DIR / ".env"

ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SECRET_KEY_SUBSTRINGS = ("token", "secret", "password", "pin", "api_key", "authorization")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_company_profile(
    profile_path: Path = DEFAULT_PROFILE_PATH,
    local_override_path: Path = LOCAL_PROFILE_PATH,
) -> dict[str, Any]:
    """Загружает тиражируемый company_profile.json с опциональным локальным переопределением."""
    base: dict[str, Any] = {}
    if profile_path.is_file():
        base = json.loads(profile_path.read_text(encoding="utf-8"))
    if local_override_path.is_file():
        try:
            override = json.loads(local_override_path.read_text(encoding="utf-8"))
            if isinstance(override, dict):
                base = _deep_merge(base, override)
        except (OSError, json.JSONDecodeError):
            pass
    return base


def resolve_profile_path(profile: dict[str, Any], key: str, fallback: str) -> Path:
    raw = str((profile.get("paths") or {}).get(key) or fallback)
    p = Path(raw)
    return p if p.is_absolute() else (PROJECT_DIR / p).resolve()


def load_dotenv_map(env_file: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    """Читает локальный .env строго в память (Separation of Authority: без записи в логи/БД)."""
    result: dict[str, str] = {}
    if not env_file or not env_file.is_file():
        return result
    try:
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if ENV_NAME_RE.match(key):
                result[key] = val
    except OSError:
        return result
    return result


def get_secret(var_name: str, *, env_file: Path = DEFAULT_ENV_PATH) -> str:
    clean = (var_name or "").strip()
    if not clean or not ENV_NAME_RE.match(clean):
        return ""
    val = os.environ.get(clean, "").strip()
    if val:
        return val
    return load_dotenv_map(env_file).get(clean, "").strip()


def redact_secrets(obj: Any) -> Any:
    """Рекурсивно очищает любые поля с токенами/паролями перед записью в аудит-лог."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(s in kl for s in SECRET_KEY_SUBSTRINGS) and not kl.endswith("_sha256") and not kl.endswith("_env"):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [redact_secrets(x) for x in obj]
    if isinstance(obj, str) and len(obj) > 20 and obj.startswith(("y0__", "sk-", "gsk_", "xai-")):
        return "[REDACTED_TOKEN]"
    return obj


def open_db(db_path: Path = DEFAULT_DB_PATH, *, readonly: bool = False) -> sqlite3.Connection:
    """Открывает SQLite-соединение с WAL, busy_timeout и Row factory."""
    if readonly:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS crm_pending_approvals (
    approval_id TEXT PRIMARY KEY,
    action_type TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    preview_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS crm_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    device_id TEXT DEFAULT '',
    specialist TEXT DEFAULT '',
    action TEXT NOT NULL,
    target TEXT DEFAULT '',
    status TEXT NOT NULL,
    evidence_summary TEXT DEFAULT '',
    details_json TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_crm_audit_ts ON crm_audit_log(ts DESC);

CREATE TABLE IF NOT EXISTS crm_devices (
    device_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'office',
    token_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    app_version TEXT DEFAULT '',
    llm_profile TEXT DEFAULT '',
    last_heartbeat_at TEXT DEFAULT '',
    health_json TEXT DEFAULT '{}',
    remote_config_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_llm_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    base_url TEXT DEFAULT '',
    model TEXT DEFAULT '',
    api_key_env TEXT DEFAULT '',
    num_ctx INTEGER NOT NULL DEFAULT 4096,
    timeout_sec INTEGER NOT NULL DEFAULT 90,
    is_active INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS crm_eval_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    profile_name TEXT NOT NULL,
    model TEXT NOT NULL,
    passed INTEGER NOT NULL,
    total INTEGER NOT NULL,
    pass_rate REAL NOT NULL,
    p50_ms REAL DEFAULT 0,
    p95_ms REAL DEFAULT 0,
    tok_s REAL DEFAULT 0,
    details_json TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS web_metrika_daily (
    counter_id TEXT NOT NULL,
    day TEXT NOT NULL,
    visits INTEGER NOT NULL DEFAULT 0,
    users INTEGER NOT NULL DEFAULT 0,
    pageviews INTEGER NOT NULL DEFAULT 0,
    bounce_rate REAL NOT NULL DEFAULT 0,
    avg_duration_sec REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (counter_id, day)
);

CREATE TABLE IF NOT EXISTS web_metrika_goals (
    counter_id TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    goal_name TEXT NOT NULL,
    goal_type TEXT DEFAULT '',
    reaches_30d INTEGER NOT NULL DEFAULT 0,
    conversion_rate_30d REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (counter_id, goal_id)
);

CREATE TABLE IF NOT EXISTS web_webmaster_queries (
    host_id TEXT NOT NULL,
    query_text TEXT NOT NULL,
    impressions INTEGER NOT NULL DEFAULT 0,
    clicks INTEGER NOT NULL DEFAULT 0,
    avg_position REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (host_id, query_text)
);

CREATE TABLE IF NOT EXISTS sync_meta (
    source_key TEXT PRIMARY KEY,
    last_sync_at TEXT NOT NULL,
    status TEXT NOT NULL,
    summary_json TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS site_catalog_items (
    item_id TEXT PRIMARY KEY,
    item_type TEXT NOT NULL,
    category_id TEXT DEFAULT '',
    category_title TEXT DEFAULT '',
    title TEXT NOT NULL,
    url TEXT DEFAULT '',
    body TEXT NOT NULL,
    meta_json TEXT DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS site_catalog_fts USING fts5(
    item_id UNINDEXED,
    title,
    category_title,
    body
);

CREATE TABLE IF NOT EXISTS crm_manual_locks (
    entity_key TEXT NOT NULL,
    field_name TEXT NOT NULL,
    locked_by TEXT NOT NULL DEFAULT 'manager',
    locked_at TEXT NOT NULL,
    PRIMARY KEY (entity_key, field_name)
);

CREATE TABLE IF NOT EXISTS crm_ingest_batches (
    batch_id TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    backup_path TEXT NOT NULL,
    inserted_rows INTEGER NOT NULL DEFAULT 0,
    updated_rows INTEGER NOT NULL DEFAULT 0,
    skipped_dups INTEGER NOT NULL DEFAULT 0,
    protected_skips INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'committed',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_ingest_row_hashes (
    row_hash TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    order_key TEXT NOT NULL,
    source_file TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_reserved_overrides (
    override_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_year INTEGER NOT NULL,
    payment_channel TEXT NOT NULL,
    contract_num TEXT NOT NULL,
    status TEXT NOT NULL,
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
"""


def ensure_crm_schema(db_path: Path = DEFAULT_DB_PATH) -> None:
    """Создаёт все таблицы Шага 6.4 и дефолтные профили LLM без разрушения существующих данных."""
    conn = open_db(db_path, readonly=False)
    try:
        conn.executescript(SCHEMA_SQL)
        cnt = int(conn.execute("SELECT COUNT(*) FROM crm_llm_profiles").fetchone()[0])
        if cnt == 0:
            default_profiles = [
                (
                    "Ollama Local (qwen3.5:4b)",
                    "ollama",
                    "http://127.0.0.1:11434",
                    os.getenv("OLLAMA_MODEL", "qwen3.5:4b"),
                    "",
                    4096,
                    90,
                    1,
                ),
                (
                    "Lite / CPU-only (без GPU)",
                    "rules_lite",
                    "",
                    "deterministic-rules",
                    "",
                    2048,
                    10,
                    0,
                ),
                (
                    "OpenAI-Compat / Сервер (vLLM / llama.cpp)",
                    "openai_compat",
                    "http://127.0.0.1:8080/v1",
                    "default",
                    "OPENAI_API_KEY",
                    8192,
                    90,
                    0,
                ),
            ]
            conn.executemany(
                """
                INSERT OR IGNORE INTO crm_llm_profiles
                    (name, provider, base_url, model, api_key_env, num_ctx, timeout_sec, is_active)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                default_profiles,
            )
            conn.commit()
    finally:
        conn.close()


def create_atomic_backup(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    label: str = "manual",
    backups_dir: Path | None = None,
    keep_last: int = 10,
) -> Path:
    """Делает 100% консистентный снимок SQLite WAL-базы через Online Backup API."""
    target_dir = backups_dir or (db_path.parent / "backups")
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r"[^A-Za-z0-9_-]+", "_", label).strip("_") or "snap"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest_path = target_dir / f"{db_path.stem}_{safe_label}_{stamp}.db"

    src = open_db(db_path, readonly=False)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    # Ротация старых бэкапов (оставляем keep_last свежих)
    if keep_last > 0:
        existing = sorted(
            target_dir.glob(f"{db_path.stem}_*.db"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in existing[keep_last:]:
            try:
                old.unlink()
            except OSError:
                pass
    return dest_path


def restore_backup(db_path: Path, backup_path: Path) -> None:
    """Атомарно восстанавливает БД из бэкапа через SQLite Online Backup API."""
    if not backup_path.is_file():
        raise FileNotFoundError(f"Файл бэкапа не найден: {backup_path}")
    src = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True)
    dst = open_db(db_path, readonly=False)
    try:
        src.backup(dst)
        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        dst.close()
        src.close()


def log_audit(
    db_path: Path,
    *,
    actor_role: str,
    action: str,
    status: str = "ok",
    specialist: str = "",
    target: str = "",
    device_id: str = "",
    evidence_summary: str = "",
    details: dict[str, Any] | None = None,
) -> int:
    """Записывает событие в единый SQLite audit_log (секреты автоматически вырезаются)."""
    ensure_crm_schema(db_path)
    safe_details = redact_secrets(details or {})
    conn = open_db(db_path, readonly=False)
    try:
        with conn:
            cur = conn.execute(
                """
                INSERT INTO crm_audit_log
                    (ts, actor_role, device_id, specialist, action, target, status, evidence_summary, details_json)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    local_now_str(),
                    actor_role,
                    device_id,
                    specialist,
                    action,
                    target,
                    status,
                    evidence_summary[:500],
                    json.dumps(safe_details, ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid)
    finally:
        conn.close()


def list_audit_log(db_path: Path, *, limit: int = 80) -> list[dict[str, Any]]:
    ensure_crm_schema(db_path)
    conn = open_db(db_path, readonly=True)
    try:
        rows = conn.execute(
            """
            SELECT id, ts, actor_role, device_id, specialist, action, target, status, evidence_summary, details_json
            FROM crm_audit_log
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 500)),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["details"] = json.loads(item.pop("details_json") or "{}")
            except json.JSONDecodeError:
                item["details"] = {}
            out.append(item)
        return out
    finally:
        conn.close()


def create_pending_approval(
    db_path: Path,
    *,
    action_type: str,
    actor_role: str,
    state_hash: str,
    payload: dict[str, Any],
    preview: dict[str, Any],
    ttl_minutes: int = 30,
) -> dict[str, Any]:
    """Создаёт точечное подтверждение Exact-Call Approval с привязкой к state_hash и TTL."""
    ensure_crm_schema(db_path)
    approval_id = f"apr_{secrets.token_hex(6)}"
    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=max(1, ttl_minutes))
    created_s = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_s = expires.strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = open_db(db_path, readonly=False)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO crm_pending_approvals
                    (approval_id, action_type, actor_role, state_hash, payload_json, preview_json, status, created_at, expires_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    approval_id,
                    action_type,
                    actor_role,
                    state_hash,
                    json.dumps(redact_secrets(payload), ensure_ascii=False),
                    json.dumps(redact_secrets(preview), ensure_ascii=False),
                    "pending",
                    created_s,
                    expires_s,
                ),
            )
    finally:
        conn.close()
    return {
        "approval_id": approval_id,
        "action_type": action_type,
        "state_hash": state_hash,
        "status": "pending",
        "created_at": created_s,
        "expires_at": expires_s,
        "preview": preview,
    }


def verify_and_consume_approval(
    db_path: Path,
    *,
    approval_id: str,
    expected_action_type: str,
    current_state_hash: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    """
    Проверяет Exact-Call Approval:
    - запись существует и status == 'pending';
    - не истёк TTL;
    - action_type совпадает;
    - current_state_hash строго совпадает с зафиксированным (NVIDIA NOCA Observation-Bound).
    """
    ensure_crm_schema(db_path)
    conn = open_db(db_path, readonly=False)
    try:
        row = conn.execute(
            "SELECT * FROM crm_pending_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if not row:
            return False, "Запрос подтверждения не найден.", None
        if row["status"] != "pending":
            return False, f"Подтверждение уже имеет статус '{row['status']}' и не может быть применено повторно.", None
        if row["action_type"] != expected_action_type:
            return False, "Тип операции не совпадает с выданным подтверждением.", None

        now_s = utc_now_iso()
        if now_s > str(row["expires_at"]):
            with conn:
                conn.execute(
                    "UPDATE crm_pending_approvals SET status = 'expired', decided_at = ? WHERE approval_id = ?",
                    (now_s, approval_id),
                )
            return False, "Срок действия подтверждения истёк. Повторите предпросмотр.", None

        if str(row["state_hash"]) != str(current_state_hash):
            with conn:
                conn.execute(
                    "UPDATE crm_pending_approvals SET status = 'invalidated_state_drift', decided_at = ? WHERE approval_id = ?",
                    (now_s, approval_id),
                )
            return (
                False,
                "Отказ безопасности (State Hash mismatch): файл или база данных изменились после предпросмотра. Выполните проверку заново.",
                None,
            )

        with conn:
            conn.execute(
                "UPDATE crm_pending_approvals SET status = 'approved', decided_at = ? WHERE approval_id = ?",
                (now_s, approval_id),
            )
        payload = json.loads(row["payload_json"] or "{}")
        return True, "OK", payload
    finally:
        conn.close()


def lock_manual_fields(db_path: Path, entity_key: str, fields: list[str], locked_by: str = "manager") -> None:
    """Фиксирует вручную отредактированные менеджером поля, чтобы автоимпорт не затирал их."""
    if not entity_key or not fields:
        return
    ensure_crm_schema(db_path)
    now = local_now_str()
    conn = open_db(db_path, readonly=False)
    try:
        with conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO crm_manual_locks (entity_key, field_name, locked_by, locked_at)
                VALUES (?,?,?,?)
                """,
                [(entity_key, f, locked_by, now) for f in fields],
            )
    finally:
        conn.close()


def get_locked_fields(db_path: Path, entity_key: str) -> set[str]:
    ensure_crm_schema(db_path)
    conn = open_db(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT field_name FROM crm_manual_locks WHERE entity_key = ?",
            (entity_key,),
        ).fetchall()
        return {str(r["field_name"]) for r in rows}
    finally:
        conn.close()


def list_reserved_contracts(db_path: Path) -> list[dict[str, Any]]:
    """Возвращает реестр зарезервированных/пропущенных договоров (без ПДн)."""
    ensure_crm_schema(db_path)
    conn = open_db(db_path, readonly=True)
    try:
        rows = conn.execute("SELECT * FROM v_reserved_contracts").fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def save_reserved_override(
    db_path: Path,
    payload: dict[str, Any],
    *,
    actor_role: str = "manager",
) -> dict[str, Any]:
    """
    Adjustment Layer (dbt/Kimball): сохраняет ручное дозаполнение ('filled') или аннулирование ('voided')
    зарезервированного договора в crm_reserved_overrides и синхронно обновляет SSOT (raw_rows/orders/clients).
    """
    import etl

    ensure_crm_schema(db_path)
    source_year = int(payload.get("year") or payload.get("source_year") or 0)
    if not (2010 <= source_year <= 2035):
        raise ValueError("Укажите корректный год договора (2010–2035).")
    payment_channel = etl.clean_str(payload.get("payment_channel") or "cash") or "cash"
    if payment_channel not in ("cash", "cash_direct_cashbox", "cashless", "legacy_mixed"):
        raise ValueError(f"Недопустимый канал оплаты: {payment_channel}")
    contract_num = etl.clean_str(payload.get("contract_num") or "")
    if not contract_num:
        raise ValueError("Укажите номер договора.")
    status = etl.clean_str(payload.get("status") or "").lower()
    if status not in ("filled", "voided"):
        raise ValueError("Статус должен быть 'filled' (заполнено) или 'voided' (аннулировано).")

    adjustment_reason = etl.clean_str(payload.get("adjustment_reason") or payload.get("note") or "")
    if status == "voided" and not adjustment_reason:
        adjustment_reason = "Бумажный бланк аннулирован / испорчен (подтверждено вручную)"
    elif status == "filled" and not adjustment_reason:
        adjustment_reason = "Ручное дозаполнение зарезервированного договора из бумажного бланка"

    ord_date: str | None = None
    rdy_date: str | None = None
    amount_rub = 0.0
    prepay_rub = 0.0
    fio_raw = etl.clean_str(payload.get("fio") or payload.get("fio_raw") or "")
    phone_raw = etl.clean_str(payload.get("phone") or payload.get("phone_raw") or "")
    address_raw = etl.clean_str(payload.get("address") or payload.get("address_raw") or "")
    thick_raw = etl.clean_str(payload.get("door_thickness") or "")
    size_raw = etl.clean_str(payload.get("door_size") or "")
    ext_raw = etl.clean_str(payload.get("ext_finish") or "")
    int_raw = etl.clean_str(payload.get("int_finish") or "")
    locks_raw = etl.clean_str(payload.get("locks_config") or "")
    legal_entity = etl.clean_str(payload.get("legal_entity") or "ИП") or "ИП"
    if legal_entity not in ("ИП", "ООО", "Не указано"):
        legal_entity = "ИП"
    payment_terms = etl.clean_str(payload.get("payment_terms") or "unknown") or "unknown"

    if status == "filled":
        ord_in = etl.clean_str(payload.get("order_date") or "")
        if ord_in:
            ord_date, _ = etl.parse_date(ord_in)
            if not ord_date:
                raise ValueError(f"Некорректная дата заказа: {ord_in}")
        rdy_in = etl.clean_str(payload.get("ready_date") or "")
        if rdy_in:
            rdy_date, _ = etl.parse_date(rdy_in)
            if not rdy_date:
                raise ValueError(f"Некорректная дата готовности: {rdy_in}")
        amt_val, amt_err = etl.parse_money(payload.get("amount"))
        if amt_val is None or amt_err == "NON_NUMERIC_MONEY" or amt_val <= 0:
            raise ValueError("Для заполненного договора укажите положительную сумму заказа.")
        amount_rub = amt_val
        prep_in = payload.get("prepay", 0)
        if prep_in not in (None, ""):
            prep_val, prep_err = etl.parse_money(prep_in)
            if prep_val is None or prep_err == "NON_NUMERIC_MONEY" or prep_val < 0:
                raise ValueError("Предоплата должна быть числом >= 0.")
            prepay_rub = prep_val
        if payment_terms == "unknown":
            payment_terms = etl.detect_payment_terms(amount_rub, prepay_rub, "", adjustment_reason)

    now_s = local_now_str()
    contract_norm = etl.normalize_contract(contract_num)
    linked_order_key = f"{source_year}|reserved:{payment_channel}:{contract_norm}" if status == "filled" else ""

    conn = open_db(db_path, readonly=False)
    try:
        with conn:
            cur = conn.cursor()
            prev = cur.execute(
                "SELECT linked_order_key FROM crm_reserved_overrides WHERE source_year = ? AND payment_channel = ? AND contract_num = ?",
                (source_year, payment_channel, contract_num),
            ).fetchone()
            old_okey = str(prev["linked_order_key"] or "") if prev else ""

            # Если раньше этот резерв уже был заполнен, удаляем его старую строку заказа и пересчитываем клиента
            if old_okey:
                old_ord = cur.execute(
                    "SELECT client_id, total_amount, items_count FROM orders WHERE order_key = ?",
                    (old_okey,),
                ).fetchone()
                cur.execute("DELETE FROM raw_rows WHERE order_key = ? AND source_file = 'reserved_override'", (old_okey,))
                cur.execute("DELETE FROM orders WHERE order_key = ?", (old_okey,))
                if old_ord:
                    old_cid = int(old_ord["client_id"])
                    rem = cur.execute(
                        "SELECT COUNT(*) AS cnt, COALESCE(SUM(items_count),0) AS ic, COALESCE(SUM(total_amount),0) AS sp, MIN(source_year) AS fy, MAX(source_year) AS ly FROM orders WHERE client_id = ?",
                        (old_cid,),
                    ).fetchone()
                    if int(rem["cnt"]) == 0:
                        cur.execute("DELETE FROM clients WHERE client_id = ?", (old_cid,))
                    else:
                        sp = round(float(rem["sp"]), 2)
                        cnt = int(rem["cnt"])
                        cur.execute(
                            "UPDATE clients SET orders_count=?, items_count=?, total_spent=?, avg_order_check=?, first_year=?, last_year=? WHERE client_id=?",
                            (cnt, int(rem["ic"]), sp, round(sp / cnt, 2), int(rem["fy"]), int(rem["ly"]), old_cid),
                        )

            cur.execute(
                """
                INSERT INTO crm_reserved_overrides (
                    source_year, payment_channel, contract_num, status,
                    order_date, ready_date, fio_raw, phone_raw, address_raw,
                    door_thickness, door_size, ext_finish, int_finish, locks_config,
                    amount_rub, prepay_rub, legal_entity, payment_terms,
                    adjustment_reason, updated_by, updated_at, linked_order_key
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_year, payment_channel, contract_num) DO UPDATE SET
                    status=excluded.status,
                    order_date=excluded.order_date,
                    ready_date=excluded.ready_date,
                    fio_raw=excluded.fio_raw,
                    phone_raw=excluded.phone_raw,
                    address_raw=excluded.address_raw,
                    door_thickness=excluded.door_thickness,
                    door_size=excluded.door_size,
                    ext_finish=excluded.ext_finish,
                    int_finish=excluded.int_finish,
                    locks_config=excluded.locks_config,
                    amount_rub=excluded.amount_rub,
                    prepay_rub=excluded.prepay_rub,
                    legal_entity=excluded.legal_entity,
                    payment_terms=excluded.payment_terms,
                    adjustment_reason=excluded.adjustment_reason,
                    updated_by=excluded.updated_by,
                    updated_at=excluded.updated_at,
                    linked_order_key=excluded.linked_order_key
                """,
                (
                    source_year, payment_channel, contract_num, status,
                    ord_date, rdy_date, fio_raw, phone_raw, address_raw,
                    thick_raw, size_raw, ext_raw, int_raw, locks_raw,
                    amount_rub, prepay_rub, legal_entity, payment_terms,
                    adjustment_reason, actor_role, now_s, linked_order_key,
                ),
            )
            ov_id = int(
                cur.execute(
                    "SELECT override_id FROM crm_reserved_overrides WHERE source_year = ? AND payment_channel = ? AND contract_num = ?",
                    (source_year, payment_channel, contract_num),
                ).fetchone()[0]
            )

            if status == "filled":
                fio_norm = fio_raw.lower()
                phone_norm, phone_kind, _ = etl.normalize_phone(phone_raw)
                client_type = etl.detect_client_type(contract_norm, fio_raw, base_channel=payment_channel)
                door_series, is_fire, has_thermo = etl.normalize_door_series(thick_raw)
                ext_g = etl.normalize_finish_group(ext_raw, is_internal=False)
                int_g = etl.normalize_finish_group(int_raw, is_internal=True)
                lock_b, has_closer = etl.normalize_lock_brand(locks_raw)
                deliv, street, district = etl.normalize_street_and_delivery(address_raw)
                ord_month = int(ord_date[5:7]) if ord_date and len(ord_date) >= 7 else None
                lead_days = (
                    (datetime.fromisoformat(rdy_date).date() - datetime.fromisoformat(ord_date).date()).days
                    if (ord_date and rdy_date)
                    else None
                )
                prepay_share = round(100.0 * prepay_rub / amount_rub, 1) if amount_rub > 0 and prepay_rub > 0 else None
                p_status = etl.detect_payment_status(source_year, payment_terms, amount_rub, prepay_rub, "reserved_override")

                if phone_norm and phone_kind in ("mobile", "city_cherepovets"):
                    client_key = f"phone:{phone_norm}"
                elif fio_norm:
                    client_key = f"fio:{fio_norm}"
                else:
                    client_key = f"reserved:{source_year}:{contract_norm}"

                existing_client = cur.execute(
                    "SELECT client_id, first_year, last_year, orders_count, items_count, total_spent, client_type FROM clients WHERE client_key = ?",
                    (client_key,),
                ).fetchone()
                if existing_client:
                    cid = int(existing_client["client_id"])
                    new_oc = int(existing_client["orders_count"]) + 1
                    new_ic = int(existing_client["items_count"]) + 1
                    new_sp = round(float(existing_client["total_spent"]) + amount_rub, 2)
                    new_ct = "B2B" if "B2B" in (str(existing_client["client_type"]), client_type) else "B2C"
                    cur.execute(
                        "UPDATE clients SET first_year=?, last_year=?, orders_count=?, items_count=?, total_spent=?, avg_order_check=?, client_type=? WHERE client_id=?",
                        (
                            min(int(existing_client["first_year"]), source_year),
                            max(int(existing_client["last_year"]), source_year),
                            new_oc, new_ic, new_sp, round(new_sp / new_oc, 2), new_ct, cid,
                        ),
                    )
                    client_id = cid
                else:
                    cur.execute(
                        "INSERT INTO clients (client_key, display_name, phone_norm, client_type, first_year, last_year, orders_count, items_count, total_spent, avg_order_check) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (client_key, fio_raw or f"Договор {contract_num}", phone_norm, client_type, source_year, source_year, 1, 1, amount_rub, amount_rub),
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
                        amount_rub, prepay_rub, amount_formula, client_key, order_key,
                        payment_channel, legal_entity, payment_terms, payment_status, prepay_raw, extra_notes
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        source_year, "reserved_override", ov_id, "order_item", 0, None,
                        ord_date, rdy_date, ord_month, contract_num, contract_norm,
                        fio_raw, fio_norm, client_type, address_raw, thick_raw,
                        phone_raw, phone_norm, phone_kind, size_raw or None, None,
                        ext_raw, int_raw, locks_raw,
                        door_series, is_fire, has_thermo,
                        ext_g, int_g,
                        lock_b, has_closer,
                        deliv, street, district,
                        amount_rub, prepay_rub, None, client_key, linked_order_key,
                        payment_channel, legal_entity, payment_terms, p_status,
                        str(prepay_rub) if prepay_rub else "", adjustment_reason,
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO orders (
                        order_key, source_year, order_date, ready_date, order_month, lead_time_days,
                        contract_norm, client_id, client_type, items_count, total_amount, total_prepay, prepay_share_pct,
                        payment_channel, legal_entity, payment_terms, payment_status, extra_notes, is_manual_override
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        linked_order_key, source_year, ord_date, rdy_date, ord_month, lead_days,
                        contract_norm, client_id, client_type, 1, amount_rub, prepay_rub, prepay_share,
                        payment_channel, legal_entity, payment_terms, p_status, adjustment_reason, 1,
                    ),
                )
    finally:
        conn.close()

    log_audit(
        db_path,
        actor_role=actor_role,
        specialist="crm_manager",
        action=f"reserved_contract_{status}",
        target=f"{source_year}/{payment_channel}/{contract_num}",
        status="ok",
        evidence_summary=f"Договор №{contract_num} ({source_year}) -> {status} · {amount_rub} ₽ · {adjustment_reason[:120]}",
    )
    return {
        "ok": True,
        "year": source_year,
        "payment_channel": payment_channel,
        "contract_num": contract_num,
        "status": status,
        "amount_rub": amount_rub,
        "linked_order_key": linked_order_key,
        "updated_at": now_s,
    }
