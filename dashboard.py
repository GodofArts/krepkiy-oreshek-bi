"""Локальный BI-дашборд и Qwen SQL-агент (витрины по запросу + детектор вранья)."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
import urllib.parse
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


def search_clients(query: str, db_path: Path = DB_PATH, limit: int = 50) -> list[dict[str, Any]]:
    """Быстрый локальный поиск (мини-CRM) по телефону, ФИО, адресу или № договора."""
    clean = query.strip()
    if not clean:
        return []
    low = clean.lower()
    digits = re.sub(r"\D", "", clean)

    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                source_year AS year,
                order_date,
                ready_date,
                contract_raw AS contract,
                fio_raw AS fio,
                client_type,
                phone_norm,
                phone_raw,
                address_raw AS address,
                district,
                door_series,
                door_size,
                ext_finish,
                int_finish,
                locks_config,
                amount_rub,
                prepay_rub,
                is_exact_duplicate
            FROM raw_rows
            WHERE row_type = 'order_item'
            ORDER BY source_year DESC, COALESCE(order_date, '') DESC, excel_row DESC
            """
        ).fetchall()
    finally:
        conn.close()

    matches: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        haystack = " ".join(
            str(item.get(k) or "")
            for k in ("fio", "address", "contract", "phone_raw", "phone_norm", "locks_config", "door_series")
        ).lower()
        phone_digits = re.sub(r"\D", "", f"{item.get('phone_norm') or ''} {item.get('phone_raw') or ''}")
        if low in haystack or (len(digits) >= 4 and digits in phone_digits):
            matches.append(item)
            if len(matches) >= limit:
                break
    return matches


def get_overview_payload(db_path: Path = DB_PATH) -> dict[str, Any]:
    yearly = _fetch_view(db_path, "v_yearly_kpi")
    monthly = _fetch_view(db_path, "v_monthly_kpi")
    prepay = _fetch_view(db_path, "v_prepayment_yearly")
    client_summary = _fetch_view(db_path, "v_client_summary")
    client_yearly = _fetch_view(db_path, "v_client_yearly")
    dq_summary = _fetch_view(db_path, "v_dq_summary")
    dups_audit = _fetch_view(db_path, "v_duplicates_audit")
    reconciliation = _fetch_view(db_path, "v_reconciliation")
    product_doors = _fetch_view(db_path, "v_product_doors")
    product_finishes = _fetch_view(db_path, "v_product_finishes")
    product_locks = _fetch_view(db_path, "v_product_locks")
    geo_districts = _fetch_view(db_path, "v_geography_districts")
    geo_streets = _fetch_view(db_path, "v_geography_streets")[:30]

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
        "product_doors": product_doors,
        "product_finishes": product_finishes,
        "product_locks": product_locks,
        "geo_districts": geo_districts,
        "geo_streets": geo_streets,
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
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html", "/dashboard.html"):
            html = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if parsed.path == "/api/overview":
            self.send_json(get_overview_payload(DB_PATH))
            return
        if parsed.path == "/api/search":
            params = urllib.parse.parse_qs(parsed.query)
            q = (params.get("q") or [""])[0]
            results = search_clients(q, db_path=DB_PATH)
            self.send_json({"query": q, "count": len(results), "results": results})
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
