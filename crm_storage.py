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
