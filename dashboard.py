"""Локальный BI-дашборд и Qwen SQL-агент (витрины по запросу + детектор вранья)."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import sql_agent

HOST = "127.0.0.1"
PORT = 8780
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
HTML_FILE = PROJECT_DIR / "dashboard.html"
DB_PATH = DEFAULT_DB_PATH


def _fetch_view(db_path: Path, view_name: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(f"SELECT * FROM {view_name}").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_overview_payload(db_path: Path = DB_PATH) -> dict[str, Any]:
    yearly = _fetch_view(db_path, "v_yearly_kpi")
    monthly = _fetch_view(db_path, "v_monthly_kpi")
    prepay = _fetch_view(db_path, "v_prepayment_yearly")
    client_summary = _fetch_view(db_path, "v_client_summary")
    client_yearly = _fetch_view(db_path, "v_client_yearly")
    dq_summary = _fetch_view(db_path, "v_dq_summary")
    dups_audit = _fetch_view(db_path, "v_duplicates_audit")
    reconciliation = _fetch_view(db_path, "v_reconciliation")

    total_revenue = round(sum(float(r["total_revenue"] or 0) for r in yearly), 2)
    total_orders = sum(int(r["orders_count"] or 0) for r in yearly)
    total_items = sum(int(r["clean_items"] or 0) for r in yearly)
    total_clients = sum(int(r["unique_clients"] or 0) for r in client_summary)
    repeat_clients = sum(int(r["repeat_clients"] or 0) for r in client_summary)
    excluded_subtotals = round(sum(float(r["excluded_subtotals_sum"] or 0) for r in reconciliation), 2)
    excluded_dups = round(sum(float(r["excluded_exact_dups_sum"] or 0) for r in reconciliation), 2)
    total_prepay = round(sum(float(r["total_prepay"] or 0) for r in prepay), 2)
    rev_with_prepay = round(sum(float(r["revenue_with_prepay"] or 0) for r in prepay), 2)

    return {
        "model": sql_agent.OLLAMA_MODEL,
        "kpi": {
            "total_revenue": total_revenue,
            "total_orders": total_orders,
            "total_items": total_items,
            "total_clients": total_clients,
            "repeat_clients": repeat_clients,
            "repeat_rate_pct": round(100.0 * repeat_clients / total_clients, 1) if total_clients else 0.0,
            "avg_order_check": round(total_revenue / total_orders, 2) if total_orders else 0.0,
            "avg_prepay_share_pct": round(100.0 * total_prepay / rev_with_prepay, 1) if rev_with_prepay else 0.0,
            "excluded_subtotals": excluded_subtotals,
            "excluded_dups": excluded_dups,
        },
        "yearly": yearly,
        "monthly": monthly,
        "prepay": prepay,
        "client_summary": client_summary,
        "client_yearly": client_yearly,
        "dq_summary": dq_summary,
        "dups_audit": dups_audit,
        "reconciliation": reconciliation,
    }


class DashboardHandler(BaseHTTPRequestHandler):
    def send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html", "/dashboard.html"):
            html = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/api/overview":
            self.send_json(get_overview_payload(DB_PATH))
            return
        self.send_json({"error": "Маршрут не найден"}, status=404)

    def do_POST(self) -> None:
        if self.path != "/api/ask":
            self.send_json({"error": "Маршрут не найден"}, status=404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw) if raw else {}
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "Некорректный JSON"}, status=400)
            return
        question = str(data.get("question", "")).strip()
        if not question:
            self.send_json({"error": "Введите вопрос для построения витрины"}, status=400)
            return
        result = sql_agent.ask_sql_agent(question, db_path=DB_PATH)
        self.send_json(result)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    if not DB_PATH.exists():
        print(f"База данных не найдена: {DB_PATH}. Сначала запустите etl.py.")
        sys.exit(1)
    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"BI-дашборд «Крепкий Орешек» запущен: {url}")
    print("Для остановки нажмите Ctrl+C.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
