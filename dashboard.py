"""Локальный BI-дашборд и Qwen SQL-агент (витрины по запросу + детектор вранья)."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import etl
import insights
import sql_agent

WRITE_LOCK = threading.Lock()
ASK_LOCK = threading.Lock()
AUTH_LOCK = threading.Lock()

HOST = "127.0.0.1"
PORT = 8780
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
HTML_FILE = PROJECT_DIR / "dashboard.html"
COORDS_FILE = PROJECT_DIR / "cherepovets_coords.json"
DB_PATH = DEFAULT_DB_PATH

# Настройки гостевого режима (--share-readonly): 0% ПДн, без CRM, с HTTP Basic Auth
SHARE_READONLY = False
SHARE_USER = "demo"
SHARE_PIN = ""
AUTH_FAIL_WINDOW_SEC = 300.0
AUTH_FAIL_LIMIT = 10
AUTH_FAILS: dict[str, list[float]] = {}
CRM_ONLY_RE = re.compile(r"<!--\s*CRM_ONLY_START\s*-->.*?<!--\s*CRM_ONLY_END\s*-->", re.DOTALL)


def load_street_coords() -> dict[str, list[float]]:
    if not COORDS_FILE.exists():
        return {}
    try:
        data = json.loads(COORDS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _fetch_view(db_path: Path, view_name: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(f"SELECT * FROM {view_name}").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def create_manual_order(payload: dict[str, Any], db_path: Path = DB_PATH) -> dict[str, Any]:
    """Добавляет новый заказ через форму CRM в единую SQLite БД (не трогая исходные Excel)."""
    fio_raw = etl.clean_str(payload.get("fio", ""))
    phone_raw = etl.clean_str(payload.get("phone", ""))
    contract_raw = etl.clean_str(payload.get("contract", ""))
    address_raw = etl.clean_str(payload.get("address", ""))
    thick_raw = etl.clean_str(payload.get("door_thickness", ""))
    size_raw = etl.clean_str(payload.get("door_size", ""))
    ext_raw = etl.clean_str(payload.get("ext_finish", ""))
    int_raw = etl.clean_str(payload.get("int_finish", ""))
    locks_raw = etl.clean_str(payload.get("locks_config", ""))

    if not any((fio_raw, phone_raw, contract_raw)):
        raise ValueError("Укажите хотя бы ФИО, телефон или № договора.")

    ord_date_in = etl.clean_str(payload.get("order_date", "")) or date.today().isoformat()
    ord_date, _ = etl.parse_date(ord_date_in)
    if not ord_date:
        raise ValueError(f"Некорректная дата заказа: {ord_date_in}")

    rdy_date_in = etl.clean_str(payload.get("ready_date", ""))
    rdy_date, _ = etl.parse_date(rdy_date_in) if rdy_date_in else (None, None)

    amount_rub, amt_err = etl.parse_money(payload.get("amount"))
    if amount_rub is None or amt_err == "NON_NUMERIC_MONEY" or amount_rub <= 0:
        raise ValueError("Сумма заказа должна быть положительным числом.")

    prepay_in = payload.get("prepay", 0)
    if prepay_in is None or etl.clean_str(prepay_in) == "":
        prepay_rub = 0.0
    else:
        prepay_rub, prep_err = etl.parse_money(prepay_in)
        if prepay_rub is None or prep_err == "NON_NUMERIC_MONEY" or prepay_rub < 0:
            raise ValueError("Предоплата должна быть числом >= 0.")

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

    lead_days = (date.fromisoformat(rdy_date) - date.fromisoformat(ord_date)).days if rdy_date else None
    prepay_share = round(100.0 * prepay_rub / amount_rub, 1) if prepay_rub > 0 else None

    if phone_norm and phone_kind in ("mobile", "city_cherepovets"):
        client_key = f"phone:{phone_norm}"
    elif fio_norm:
        client_key = f"fio:{fio_norm}"
    else:
        client_key = f"manual:{source_year}:{contract_norm}"

    with WRITE_LOCK:
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                cur = conn.cursor()
                next_row = int(
                    cur.execute(
                        "SELECT COALESCE(MAX(excel_row), 0) + 1 FROM raw_rows WHERE source_file = 'manual_crm'"
                    ).fetchone()[0]
                )
                order_key = f"{source_year}|manual:{next_row}"

                existing_client = cur.execute(
                    "SELECT client_id, first_year, last_year, orders_count, items_count, total_spent, client_type "
                    "FROM clients WHERE client_key = ?",
                    (client_key,),
                ).fetchone()

                if existing_client:
                    cid, fy, ly, oc, ic, spent, old_type = existing_client
                    new_oc = oc + 1
                    new_ic = ic + 1
                    new_spent = round(spent + amount_rub, 2)
                    new_type = "B2B" if "B2B" in (old_type, client_type) else "B2C"
                    cur.execute(
                        """
                        UPDATE clients
                        SET first_year = ?, last_year = ?, orders_count = ?, items_count = ?,
                            total_spent = ?, avg_order_check = ?, client_type = ?
                        WHERE client_id = ?
                        """,
                        (min(fy, source_year), max(ly, source_year), new_oc, new_ic, new_spent, round(new_spent / new_oc, 2), new_type, cid),
                    )
                    client_id = int(cid)
                else:
                    cur.execute(
                        """
                        INSERT INTO clients (
                            client_key, display_name, phone_norm, client_type,
                            first_year, last_year, orders_count, items_count, total_spent, avg_order_check
                        ) VALUES (?,?,?,?,?,?,?,?,?,?)
                        """,
                        (client_key, fio_raw or "Не указано", phone_norm, client_type, source_year, source_year, 1, 1, amount_rub, amount_rub),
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
                        source_year, "manual_crm", next_row, "order_item", 0, None,
                        ord_date, rdy_date, order_month, contract_raw, contract_norm,
                        fio_raw, fio_norm, client_type, address_raw, thick_raw,
                        phone_raw, phone_norm, phone_kind, size_raw or None, None,
                        ext_raw, int_raw, locks_raw,
                        door_series, is_fireproof, has_thermo,
                        ext_finish_group, int_finish_group,
                        lock_brand, has_closer,
                        delivery_mode, street_norm, district,
                        amount_rub, prepay_rub, None, client_key, order_key,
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
                        order_key, source_year, ord_date, rdy_date, order_month, lead_days,
                        contract_norm, client_id, client_type, 1, amount_rub, prepay_rub, prepay_share,
                    ),
                )

                if prepay_rub > amount_rub:
                    cur.execute(
                        "INSERT INTO dq_issues (source_year, source_file, excel_row, order_key, issue_code, severity, details) VALUES (?,?,?,?,?,?,?)",
                        (source_year, "manual_crm", next_row, order_key, "CONTRACT_PREPAY_GT_TOTAL", "error", f"Предоплата ({prepay_rub}) > суммы ({amount_rub})"),
                    )
        finally:
            conn.close()

    return {
        "ok": True,
        "order_key": order_key,
        "client_id": client_id,
        "client_type": client_type,
        "district": district,
        "door_series": door_series,
        "prepay_share_pct": prepay_share,
    }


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
    geo_streets = _fetch_view(db_path, "v_geography_streets")[:120]
    coords_map = load_street_coords()
    geo_map_points: list[dict[str, Any]] = []
    for row in geo_streets:
        pt = coords_map.get(str(row.get("street", "")))
        if pt and len(pt) == 2:
            geo_map_points.append({**row, "lat": pt[0], "lon": pt[1]})

    total_revenue = round(sum(float(r["total_revenue"] or 0) for r in yearly), 2)
    total_orders = sum(int(r["orders_count"] or 0) for r in yearly)
    total_items = sum(int(r["clean_items"] or 0) for r in yearly)
    total_clients = sum(int(r["unique_clients"] or 0) for r in client_summary)
    repeat_clients = sum(int(r["repeat_clients"] or 0) for r in client_summary)
    excluded_subtotals = round(sum(float(r["excluded_subtotals_sum"] or 0) for r in reconciliation), 2)
    excluded_dups = round(sum(float(r["excluded_exact_dups_sum"] or 0) for r in reconciliation), 2)
    total_prepay = round(sum(float(r["total_prepay"] or 0) for r in prepay), 2)
    rev_with_prepay = round(sum(float(r["revenue_with_prepay"] or 0) for r in prepay), 2)

    payload: dict[str, Any] = {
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
        "geo_map_points": geo_map_points,
    }
    payload["insights"] = insights.build_analytics_insights(payload)
    return payload


def _generate_share_pin() -> str:
    """Генерирует криптостойкий одноразовый пароль для гостевого доступа (никогда не хардкодится)."""
    digits = "".join(str(secrets.randbelow(10)) for _ in range(6))
    return f"oreshek-{digits}"


def _render_dashboard_html(*, share_readonly: bool = False) -> bytes:
    html = HTML_FILE.read_text(encoding="utf-8")
    if share_readonly:
        html = CRM_ONLY_RE.sub("", html)
        html = html.replace(
            'id="snapshot-badge" style="display:none;">Автономный снимок · 0% ПДн</span>',
            'id="snapshot-badge" style="display:inline-block;">Гостевой доступ Read-Only · 0% ПДн</span>',
            1,
        )
    return html.encode("utf-8")


def _sanitize_overview_for_share(payload: dict[str, Any]) -> dict[str, Any]:
    """Удаляет любые детализированные таблицы аудита строк из ответа в гостевом режиме."""
    safe = dict(payload)
    safe["dups_audit"] = []
    return safe


class DashboardHandler(BaseHTTPRequestHandler):
    def _client_key(self) -> str:
        cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            return cf_ip
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if xff:
            return xff
        return str(self.client_address[0] if self.client_address else "local")

    def _add_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        if SHARE_READONLY:
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")

    def _check_share_auth(self) -> bool:
        """Проверяет HTTP Basic Auth и защиту от перебора в режиме --share-readonly."""
        if not SHARE_READONLY:
            return True

        client = self._client_key()
        now = time.monotonic()
        with AUTH_LOCK:
            recent = [t for t in AUTH_FAILS.get(client, []) if (now - t) < AUTH_FAIL_WINDOW_SEC]
            AUTH_FAILS[client] = recent
            if len(recent) >= AUTH_FAIL_LIMIT:
                self.send_json({"error": "Слишком много неверных попыток входа. Повторите через 5 минут."}, status=429)
                return False

        auth_header = (self.headers.get("Authorization") or "").strip()
        ok = False
        if auth_header.lower().startswith("basic ") and SHARE_PIN:
            b64_part = auth_header[6:].strip()
            try:
                decoded = base64.b64decode(b64_part).decode("utf-8")
                if ":" in decoded:
                    user_in, pin_in = decoded.split(":", 1)
                    user_ok = hmac.compare_digest(user_in, SHARE_USER)
                    pin_ok = hmac.compare_digest(pin_in, SHARE_PIN)
                    ok = user_ok and pin_ok
            except Exception:
                ok = False

        if ok:
            with AUTH_LOCK:
                AUTH_FAILS.pop(client, None)
            return True

        if auth_header:
            with AUTH_LOCK:
                AUTH_FAILS.setdefault(client, []).append(now)

        body = "Требуется авторизация (гостевой доступ Read-Only).".encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Krepkiy Oreshek Read-Only Demo", charset="UTF-8"')
        self._add_security_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._add_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if not self._check_share_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path in ("/", "/index.html", "/dashboard.html"):
                html = _render_dashboard_html(share_readonly=SHARE_READONLY)
                self.send_response(200)
                self._add_security_headers()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if parsed.path == "/api/overview":
                ov = get_overview_payload(DB_PATH)
                if SHARE_READONLY:
                    ov = _sanitize_overview_for_share(ov)
                self.send_json(ov)
                return
            if parsed.path == "/api/snapshot":
                import snapshot_export

                snap_html = snapshot_export.build_snapshot_html(DB_PATH).encode("utf-8")
                fname = f"krepkiy_oreshek_snapshot_{date.today().isoformat()}.html"
                self.send_response(200)
                self._add_security_headers()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(snap_html)))
                self.end_headers()
                self.wfile.write(snap_html)
                return
            if parsed.path == "/api/search":
                if SHARE_READONLY:
                    self.send_json({"error": "Поиск по CRM отключён в гостевом режиме (0% ПДн)."}, status=403)
                    return
                params = urllib.parse.parse_qs(parsed.query)
                q = (params.get("q") or [""])[0]
                results = search_clients(q, db_path=DB_PATH)
                self.send_json({"query": q, "count": len(results), "results": results})
                return
            self.send_json({"error": "Маршрут не найден"}, status=404)
        except Exception as err:
            self.send_json({"error": f"Внутренняя ошибка сервера: {err}"}, status=500)

    def do_POST(self) -> None:
        if not self._check_share_auth():
            return
        if self.path not in ("/api/ask", "/api/orders"):
            self.send_json({"error": "Маршрут не найден"}, status=404)
            return
        if self.path == "/api/orders" and SHARE_READONLY:
            self.send_json({"error": "Запись в базу отключена в гостевом режиме Read-Only."}, status=403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw) if raw else {}
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "Некорректный JSON"}, status=400)
            return
        try:
            if self.path == "/api/orders":
                try:
                    created = create_manual_order(data, db_path=DB_PATH)
                    self.send_json(created, status=201)
                except ValueError as err:
                    self.send_json({"error": str(err)}, status=400)
                return
            question = str(data.get("question", "")).strip()
            if not question:
                self.send_json({"error": "Введите вопрос для построения витрины"}, status=400)
                return
            check_hypothesis = bool(data.get("check_hypothesis", False))
            with ASK_LOCK:
                result = sql_agent.ask_sql_agent(question, db_path=DB_PATH, check_hypothesis=check_hypothesis)
            self.send_json(result)
        except Exception as err:
            self.send_json({"error": f"Внутренняя ошибка сервера: {err}"}, status=500)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    global SHARE_READONLY, SHARE_USER, SHARE_PIN, PORT

    parser = argparse.ArgumentParser(description="BI-дашборд и SQL-агент «Крепкий Орешек»")
    parser.add_argument("--no-browser", action="store_true", help="Не открывать браузер автоматически")
    parser.add_argument("--port", type=int, default=PORT, help=f"Порт HTTP-сервера (по умолчанию {PORT})")
    parser.add_argument(
        "--share-readonly",
        action="store_true",
        help="Безопасный гостевой режим для удалённой ссылки: Basic Auth, 0% ПДн (CRM и запись отключены), только дашборд + SQL-Агент",
    )
    parser.add_argument("--user", default="demo", help="Логин для --share-readonly (по умолчанию demo)")
    parser.add_argument("--pin", default="", help="Пароль для --share-readonly (если пусто — генерируется автоматически)")
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"База данных не найдена: {DB_PATH}. Сначала запустите etl.py.")
        sys.exit(1)

    PORT = int(args.port)
    SHARE_READONLY = bool(args.share_readonly)
    if SHARE_READONLY:
        SHARE_USER = (args.user or "demo").strip() or "demo"
        SHARE_PIN = (args.pin or os.getenv("KO_SHARE_PIN", "")).strip() or _generate_share_pin()

    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"BI-дашборд «Крепкий Орешек» запущен: {url}", flush=True)
    if SHARE_READONLY:
        print("=" * 64, flush=True)
        print("ГОСТЕВОЙ РЕЖИМ READ-ONLY АКТИВЕН (0% ПДн · CRM и запись заблокированы)", flush=True)
        print(f"  Логин:  {SHARE_USER}", flush=True)
        print(f"  Пароль: {SHARE_PIN}", flush=True)
        print("  Заголовки безопасности: X-Robots-Tag: noindex, Cache-Control: no-store", flush=True)
        print(f"  Для ссылки с телефона во 2-м окне запустите туннель на {url}", flush=True)
        print("=" * 64, flush=True)
    print("Для остановки нажмите Ctrl+C.", flush=True)
    if not args.no_browser and not SHARE_READONLY:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
