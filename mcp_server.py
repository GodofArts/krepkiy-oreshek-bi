"""Локальный Read-Only MCP-сервер (JSON-RPC 2.0 over Stdio) для базы «Крепкий Орешек»."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from sql_agent import DEFAULT_DB_PATH, run_readonly_sql

SERVER_INFO = {"name": "krepkiy-oreshek-readonly", "version": "1.1.0"}
SUPPORTED_PROTOCOL = "2024-11-05"

# Защита приватности: через MCP запрещён прямой доступ к таблицам с ФИО и телефонами
# (плюс дублируется на уровне движка SQLite через conn.set_authorizer в sql_agent.py).
PII_TABLES_RE = re.compile(r"\b(clients|raw_rows|sqlite_master|sqlite_schema|sqlite_temp_master)\b", re.IGNORECASE)

TOOLS = [
    {
        "name": "list_marts",
        "description": (
            "Возвращает список готовых аналитических SQL-витрин (v_*) базы «Крепкий Орешек» "
            "и их колонки. Без персональных данных клиентов."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {
            "title": "Список аналитических витрин",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "query_readonly",
        "description": (
            "Выполняет безопасный SELECT-запрос (только чтение, потолок 100 строк, set_authorizer) "
            "к аналитическим витринам v_* и таблице orders базы «Крепкий Орешек». "
            "Прямой доступ к таблицам с личными данными (clients, raw_rows) и sqlite_master заблокирован."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "Один SQL SELECT-запрос к витринам v_* или orders.",
                }
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
        "annotations": {
            "title": "Безопасный SQL SELECT (Read-Only)",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


def list_marts(db_path: Path) -> list[dict[str, Any]]:
    """Возвращает имена и колонки всех SQL-витрин (VIEW) в режиме только чтения."""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        views = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='view' AND name LIKE 'v_%' ORDER BY name"
            ).fetchall()
        ]
        result: list[dict[str, Any]] = []
        for view in views:
            cur = conn.execute(f'SELECT * FROM "{view}" LIMIT 0')
            cols = [d[0] for d in cur.description] if cur.description else []
            result.append({"view": view, "columns": cols})
        return result
    finally:
        conn.close()


def query_readonly_safe(db_path: Path, sql: str) -> dict[str, Any]:
    """Проверяет SQL на отсутствие модификаций и PII-таблиц, затем выполняет SELECT через set_authorizer."""
    if PII_TABLES_RE.search(sql or ""):
        raise ValueError("Доступ к таблицам с персональными данными (clients, raw_rows) и системным таблицам через MCP запрещён.")
    safe_sql, cols, rows = run_readonly_sql(db_path, sql, block_pii=True)
    return {
        "sql": safe_sql,
        "columns": cols,
        "row_count": len(rows),
        "rows": rows,
    }


def handle_request(msg: dict[str, Any], db_path: Path) -> dict[str, Any] | None:
    """Обрабатывает одно JSON-RPC 2.0 сообщение по протоколу MCP."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Уведомления без id (например, notifications/initialized) не требуют ответа.
    if msg_id is None:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") or SUPPORTED_PROTOCOL
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            if name == "list_marts":
                payload = list_marts(db_path)
            elif name == "query_readonly":
                payload = query_readonly_safe(db_path, str(arguments.get("sql", "")))
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Неизвестный инструмент: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"Ошибка: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Метод не поддерживается: {method}"},
    }


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    db_arg = sys.argv[1] if len(sys.argv) > 1 else os.getenv("KREPKIY_DB_PATH")
    db_path = Path(db_arg) if db_arg else DEFAULT_DB_PATH

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Invalid JSON: {exc}"},
            }
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_request(msg, db_path)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
