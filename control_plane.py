"""Гибридный Admin Control Plane: реестр устройств, SHA-256 токены, heartbeat (0% ПДн), отзыв и готовность к Timeweb."""

from __future__ import annotations

import hmac
import json
import secrets
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import crm_storage
import llm_adapter

VALID_DEVICE_STATUSES = ("active", "paused", "revoked")
VALID_DEVICE_ROLES = ("office", "admin", "readonly_kiosk")


def register_device(
    db_path: Path,
    *,
    name: str,
    role: str = "office",
    app_version: str = "4.0.0-step64",
    actor_role: str = "admin",
) -> dict[str, Any]:
    """
    Регистрирует новое устройство в Control Plane.
    Токен возвращается в открытом виде РОВНО ОДИН РАЗ; в SQLite хранится только SHA-256 хеш.
    """
    crm_storage.ensure_crm_schema(db_path)
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Укажите понятное название устройства (например: Офис Череповец — ПК менеджера).")
    clean_role = role if role in VALID_DEVICE_ROLES else "office"
    device_id = f"dev_{secrets.token_hex(5)}"
    raw_token = f"ko_dev_{secrets.token_urlsafe(24)}"
    token_hash = crm_storage.sha256_text(raw_token)
    now = crm_storage.local_now_str()
    active_llm = llm_adapter.get_active_profile(db_path)

    conn = crm_storage.open_db(db_path, readonly=False)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO crm_devices
                    (device_id, name, role, token_sha256, status, app_version, llm_profile, last_heartbeat_at, health_json, remote_config_json, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    device_id,
                    clean_name,
                    clean_role,
                    token_hash,
                    "active",
                    app_version,
                    active_llm.name,
                    "",
                    "{}",
                    json.dumps({"llm_profile": active_llm.name, "heartbeat_interval_sec": 300}, ensure_ascii=False),
                    now,
                ),
            )
    finally:
        conn.close()

    crm_storage.log_audit(
        db_path,
        actor_role=actor_role,
        device_id=device_id,
        action="device_register",
        target=clean_name,
        status="ok",
        evidence_summary=f"Выпущен SHA-256 токен для {device_id} (роль={clean_role})",
    )
    return {
        "ok": True,
        "device_id": device_id,
        "name": clean_name,
        "role": clean_role,
        "status": "active",
        "token_once": raw_token,
        "token_sha256_prefix": token_hash[:12],
        "created_at": now,
    }


def list_devices(db_path: Path) -> list[dict[str, Any]]:
    crm_storage.ensure_crm_schema(db_path)
    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        rows = conn.execute(
            """
            SELECT device_id, name, role, token_sha256, status, app_version, llm_profile,
                   last_heartbeat_at, health_json, remote_config_json, created_at
            FROM crm_devices
            ORDER BY created_at DESC
            """
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["token_sha256_prefix"] = str(item.pop("token_sha256") or "")[:12]
            try:
                item["health"] = json.loads(item.pop("health_json") or "{}")
            except json.JSONDecodeError:
                item["health"] = {}
            try:
                item["remote_config"] = json.loads(item.pop("remote_config_json") or "{}")
            except json.JSONDecodeError:
                item["remote_config"] = {}
            out.append(item)
        return out
    finally:
        conn.close()


def update_device(
    db_path: Path,
    device_id: str,
    *,
    status: str | None = None,
    remote_config: dict[str, Any] | None = None,
    actor_role: str = "admin",
) -> dict[str, Any]:
    crm_storage.ensure_crm_schema(db_path)
    conn = crm_storage.open_db(db_path, readonly=False)
    try:
        row = conn.execute("SELECT * FROM crm_devices WHERE device_id = ?", (device_id,)).fetchone()
        if not row:
            raise ValueError(f"Устройство {device_id} не найдено.")
        new_status = str(row["status"])
        if status is not None:
            if status not in VALID_DEVICE_STATUSES:
                raise ValueError(f"Недопустимый статус: {status}. Ожидается: {', '.join(VALID_DEVICE_STATUSES)}")
            new_status = status
        new_cfg_json = str(row["remote_config_json"] or "{}")
        if remote_config is not None:
            safe_cfg = crm_storage.redact_secrets(remote_config)
            new_cfg_json = json.dumps(safe_cfg, ensure_ascii=False)
        with conn:
            conn.execute(
                "UPDATE crm_devices SET status = ?, remote_config_json = ? WHERE device_id = ?",
                (new_status, new_cfg_json, device_id),
            )
    finally:
        conn.close()

    crm_storage.log_audit(
        db_path,
        actor_role=actor_role,
        device_id=device_id,
        action="device_update",
        target=device_id,
        status="ok",
        evidence_summary=f"status={new_status}",
    )
    return {"ok": True, "device_id": device_id, "status": new_status}


def verify_and_record_heartbeat(
    db_path: Path,
    *,
    device_id: str,
    raw_token: str,
    health: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """
    Принимает heartbeat от устройства:
    - Проверяет SHA-256 токена (hmac.compare_digest).
    - Блокирует отозванные устройства (HTTP 403).
    - Записывает только виталы (0% ПДн) и возвращает актуальный remote_config.
    """
    crm_storage.ensure_crm_schema(db_path)
    if not device_id or not raw_token:
        return 401, {"ok": False, "error": "Отсутствует device_id или токен устройства."}

    token_hash = crm_storage.sha256_text(raw_token)
    now = crm_storage.local_now_str()

    conn = crm_storage.open_db(db_path, readonly=False)
    try:
        row = conn.execute("SELECT * FROM crm_devices WHERE device_id = ?", (device_id,)).fetchone()
        if not row or not hmac.compare_digest(str(row["token_sha256"]), token_hash):
            crm_storage.log_audit(
                db_path,
                actor_role="device",
                device_id=device_id,
                action="device_heartbeat",
                target=device_id,
                status="unauthorized",
                evidence_summary="Неверный токен устройства",
            )
            return 401, {"ok": False, "error": "Неверный токен устройства."}

        st = str(row["status"])
        if st == "revoked":
            crm_storage.log_audit(
                db_path,
                actor_role="device",
                device_id=device_id,
                action="device_heartbeat",
                target=device_id,
                status="revoked",
                evidence_summary="Попытка heartbeat с отозванного устройства",
            )
            return 403, {"ok": False, "status": "revoked", "error": "Доступ устройства отозван администратором."}

        safe_health = crm_storage.redact_secrets(health or {})
        app_ver = str(safe_health.get("app_version") or row["app_version"] or "")
        llm_prof = str(safe_health.get("active_llm_profile") or row["llm_profile"] or "")
        with conn:
            conn.execute(
                """
                UPDATE crm_devices
                SET last_heartbeat_at = ?, app_version = ?, llm_profile = ?, health_json = ?
                WHERE device_id = ?
                """,
                (now, app_ver, llm_prof, json.dumps(safe_health, ensure_ascii=False), device_id),
            )
        remote_cfg = json.loads(row["remote_config_json"] or "{}")
    finally:
        conn.close()

    return 200, {
        "ok": True,
        "device_id": device_id,
        "status": st,
        "recorded_at": now,
        "remote_config": remote_cfg,
    }


def collect_local_health(
    db_path: Path = crm_storage.DEFAULT_DB_PATH,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Собирает лёгкий срез здоровья локальной CRM (строго 0% ПДн — безопасно для отправки на Timeweb)."""
    crm_storage.ensure_crm_schema(db_path)
    prof = profile or crm_storage.load_company_profile()
    active_llm = llm_adapter.get_active_profile(db_path)
    db_mb = round(db_path.stat().st_size / (1024 * 1024), 2) if db_path.is_file() else 0.0

    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        orders_cnt = int(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]) if _table_exists(conn, "orders") else 0
        last_batch = conn.execute(
            "SELECT file_name, inserted_rows, created_at FROM crm_ingest_batches WHERE status = 'committed' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        last_eval = conn.execute(
            "SELECT mode, pass_rate, passed, total, ts FROM crm_eval_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    return {
        "company_id": str(prof.get("company_id", "krepkiy_oreshek")),
        "app_version": str(prof.get("app_version", "4.0.0-step64")),
        "db_size_mb": db_mb,
        "orders_count": orders_cnt,
        "active_llm_profile": active_llm.name,
        "active_llm_provider": active_llm.provider,
        "active_llm_model": active_llm.model,
        "last_1c_ingest": dict(last_batch) if last_batch else None,
        "last_eval": dict(last_eval) if last_eval else None,
        "checked_at": crm_storage.local_now_str(),
    }


def _table_exists(conn: Any, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def send_outbound_heartbeat(
    *,
    heartbeat_url: str,
    device_id: str,
    raw_token: str,
    health: dict[str, Any],
    timeout: int = 8,
) -> dict[str, Any]:
    """
    Отправляет heartbeat на внешний сервер Control Plane (например Timeweb).
    Offline-First: при пустом URL или отсутствии сети офис продолжает работать автономно (fail-open).
    """
    url = (heartbeat_url or "").strip()
    if not url:
        return {"ok": True, "mode": "local_only", "message": "Внешний heartbeat_url не задан — локальный автономный режим."}
    payload = {"device_id": device_id, "health": crm_storage.redact_secrets(health)}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Device-Id": device_id,
            "Authorization": f"Bearer {raw_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {"ok": True, "mode": "remote", "http_status": int(resp.status), "response": body}
    except urllib.error.HTTPError as e:
        return {"ok": False, "mode": "remote", "http_status": int(e.code), "error": f"HTTP {e.code}"}
    except Exception as err:
        return {"ok": False, "mode": "offline_fail_open", "error": f"{type(err).__name__}: {err}"}
