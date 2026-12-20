"""Тесты Шага 6.4 (Автономная ИИ-CRM: WAL, 1С CSV, Сайт, Метрика/Вебмастер, Оркестратор, RBAC, Control Plane, Evals)."""

from __future__ import annotations

import base64
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import catalog_sync
import control_plane
import crm_evals
import crm_storage
import crm_swarm
import dashboard
import etl
import ingest_1c
import llm_adapter
import snapshot_export
import web_analytics


def _create_mini_db(tmp_path: Path) -> Path:
    db = tmp_path / "test_step64.db"
    conn = crm_storage.open_db(db, readonly=False)
    try:
        conn.executescript(
            """
            CREATE TABLE raw_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_year INTEGER, source_file TEXT, excel_row INTEGER,
                row_type TEXT, is_exact_duplicate INTEGER, duplicate_of_row INTEGER,
                order_date TEXT, ready_date TEXT, order_month INTEGER,
                contract_raw TEXT, contract_norm TEXT, fio_raw TEXT, fio_norm TEXT,
                client_type TEXT, address_raw TEXT, door_thickness TEXT,
                phone_raw TEXT, phone_norm TEXT, phone_kind TEXT,
                door_size TEXT, door_price REAL, ext_finish TEXT, int_finish TEXT,
                locks_config TEXT, door_series TEXT, is_fireproof INTEGER, has_thermo INTEGER,
                ext_finish_group TEXT, int_finish_group TEXT, lock_brand TEXT, has_closer INTEGER,
                delivery_mode TEXT, street_norm TEXT, district TEXT,
                amount_rub REAL, prepay_rub REAL, amount_formula TEXT, client_key TEXT, order_key TEXT
            );
            CREATE TABLE clients (
                client_id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_key TEXT UNIQUE, display_name TEXT, phone_norm TEXT,
                client_type TEXT, first_year INTEGER, last_year INTEGER,
                orders_count INTEGER, items_count INTEGER, total_spent REAL, avg_order_check REAL
            );
            CREATE TABLE orders (
                order_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_key TEXT UNIQUE, source_year INTEGER, order_date TEXT, ready_date TEXT,
                order_month INTEGER, lead_time_days INTEGER, contract_norm TEXT,
                client_id INTEGER, client_type TEXT, items_count INTEGER,
                total_amount REAL, total_prepay REAL, prepay_share_pct REAL
            );
            CREATE TABLE dq_issues (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_year INTEGER, source_file TEXT, excel_row INTEGER,
                order_key TEXT, issue_code TEXT, severity TEXT, details TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO clients (client_key, display_name, phone_norm, client_type, first_year, last_year, orders_count, items_count, total_spent, avg_order_check) "
            "VALUES ('phone:+79110001122', 'Иванов Иван (Ручная)', '+79110001122', 'B2C', 2023, 2023, 1, 1, 55000, 55000)"
        )
        conn.execute(
            "INSERT INTO raw_rows (source_year, source_file, excel_row, row_type, is_exact_duplicate, order_date, order_month, contract_raw, contract_norm, fio_raw, fio_norm, client_type, phone_raw, phone_norm, phone_kind, address_raw, door_series, ext_finish_group, int_finish_group, lock_brand, delivery_mode, street_norm, district, amount_rub, prepay_rub, client_key, order_key) "
            "VALUES (2023, '2023.xlsx', 2, 'order_item', 0, '2023-06-01', 6, '77', '77', 'Иванов Иван (Ручная)', 'иванов иван', 'B2C', '+79110001122', '+79110001122', 'mobile', 'ул. Ленина 5', 'Д=80', 'Антик чёрный', 'МДФ / панель', 'Меттем', 'Доставка и установка', 'ул. Ленина', 'Индустриальный', 55000, 0, 'phone:+79110001122', '2023|seed:2')"
        )
        conn.execute(
            "INSERT INTO orders (order_key, source_year, order_date, order_month, contract_norm, client_id, client_type, items_count, total_amount, total_prepay, prepay_share_pct) "
            "VALUES ('2023|seed:2', 2023, '2023-06-01', 6, '77', 1, 'B2C', 1, 55000, 0, NULL)"
        )
        conn.executescript(etl.MARTS_SQL_PATH.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()
    crm_storage.ensure_crm_schema(db)
    llm_adapter.save_profile(db, name="Test Lite", provider="rules_lite", activate=True)
    return db


def test_profile_and_sqlite_wal_atomic_backup(tmp_path: Path) -> None:
    prof = crm_storage.load_company_profile()
    assert prof["company_id"] == "krepkiy_oreshek"
    assert prof["auth_mode"] == "roles"

    db = _create_mini_db(tmp_path)
    conn = crm_storage.open_db(db, readonly=False)
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        conn.close()
    assert mode == "wal"

    bkp = crm_storage.create_atomic_backup(db, label="unit", backups_dir=tmp_path / "backups")
    assert bkp.is_file() and bkp.stat().st_size > 0


def test_ingest_1c_cp1251_state_hash_idempotent_manual_lock_and_rollback(tmp_path: Path) -> None:
    db = _create_mini_db(tmp_path)
    inbox = tmp_path / "inbox_1c"
    inbox.mkdir()
    backups = tmp_path / "backups"

    crm_storage.lock_manual_fields(db, "phone:+79110001122", ["fio_raw", "phone_raw"])

    csv_path = inbox / "orders_1c.csv"
    csv_text = (
        "Дата;Договор;Контрагент;Телефон;Адрес;Дверь;Сумма;Предоплата\n"
        "2026-12-01;901;Сидоров Пётр;+79213334455;ул. Раахе 10;Д=100 Термо;78000;30000\n"
        "2026-12-02;902;Иванов Переписанный;+79110001122;ул. Победы 1;Д=80;49000;10000\n"
    )
    csv_path.write_bytes(csv_text.encode("cp1251"))

    # 1. Dry-Run
    dr = ingest_1c.dry_run_ingest(csv_path, db)
    assert dr["ok"]
    assert dr["preview"]["new_orders_count"] == 2
    assert dr["preview"]["protected_conflicts_count"] == 1

    # 2. NVIDIA NOCA Observation-Bound: меняем файл после Dry-Run -> commit обязан отказать!
    csv_path.write_bytes((csv_text + "2026-12-03;903;Новый;+79210009988;ул. Ленина 2;Д=60;41000;0\n").encode("cp1251"))
    rejected = ingest_1c.commit_ingest(dr["approval_id"], db, backups_dir=backups)
    assert not rejected["ok"]
    assert "State Hash" in rejected["error"]

    # 3. Повторный Dry-Run и успешный Commit
    csv_path.write_bytes(csv_text.encode("cp1251"))
    dr2 = ingest_1c.dry_run_ingest(csv_path, db)
    cm = ingest_1c.commit_ingest(dr2["approval_id"], db, backups_dir=backups)
    assert cm["ok"] and cm["inserted_rows"] == 2

    # 4. Защита ручных полей: display_name существующего клиента не перезатёрт
    conn = crm_storage.open_db(db, readonly=True)
    try:
        cname = str(conn.execute("SELECT display_name FROM clients WHERE client_key='phone:+79110001122'").fetchone()[0])
        total_orders = int(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
    finally:
        conn.close()
    assert cname == "Иванов Иван (Ручная)"
    assert total_orders == 3

    # 5. Идемпотентность: повторный Dry-Run даёт 0 новых и 2 дубля
    dr3 = ingest_1c.dry_run_ingest(csv_path, db)
    assert dr3["preview"]["new_orders_count"] == 0
    assert dr3["preview"]["skipped_dups"] == 2

    # 6. Откат через Connection.backup() возвращает 1 заказ
    rb = ingest_1c.rollback_last_ingest(db)
    assert rb["ok"]
    conn2 = crm_storage.open_db(db, readonly=True)
    try:
        after_rb = int(conn2.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
    finally:
        conn2.close()
    assert after_rb == 1


def test_catalog_sync_from_real_site_repo(tmp_path: Path) -> None:
    site_dir = (Path(__file__).resolve().parent / ".." / "krepky-new").resolve()
    if not site_dir.is_dir():
        pytest.skip("Репозиторий сайта krepky-new отсутствует рядом")
    db = _create_mini_db(tmp_path)
    res = catalog_sync.sync_site_catalog(site_dir, db_path=db)
    assert res["ok"]
    assert res["categories_count"] == 5
    assert res["items_count"] >= 10

    hits = catalog_sync.search_catalog(db, "терморазрыв")
    assert any("уличн" in (h["title"] + " " + h["body"]).lower() for h in hits)
    hits_fire = catalog_sync.search_catalog(db, "EI-60")
    assert any("противопожар" in (h["title"] + " " + h["body"]).lower() for h in hits_fire)


def test_web_analytics_mock_sync_and_secret_isolation(tmp_path: Path) -> None:
    db = _create_mini_db(tmp_path)
    fake_env = tmp_path / ".env"
    secret_val = "y0__SUPER_SECRET_TEST_TOKEN_99999999"
    fake_env.write_text(
        f"YANDEX_METRIKA_TOKEN={secret_val}\n"
        "YANDEX_METRIKA_COUNTER_ID=108408772\n"
        "YANDEX_WEBMASTER_USER_ID=101399958\n"
        "YANDEX_SITE_HOST=https:krepkii-oreshek.ru:443\n",
        encoding="utf-8",
    )

    def fake_get(url: str, token: str, timeout: int = 15) -> tuple[int, dict[str, Any]]:
        import urllib.parse

        decoded_url = urllib.parse.unquote(url)
        assert token == secret_val
        if "management/v1/counter/108408772/goals" in decoded_url:
            return 200, {"goals": [{"id": 544515946, "name": "Запрос консультации", "type": "action"}]}
        if "ym:s:goal544515946reaches" in decoded_url:
            return 200, {"totals": [7.0, 17.5]}
        if "stat/v1/data" in decoded_url:
            return 200, {
                "totals": [41.0, 39.0, 80.0, 36.6, 135.8],
                "data": [{"dimensions": [{"name": "2026-12-19"}], "metrics": [41.0, 39.0, 80.0, 36.6, 135.8]}],
            }
        if "search-queries/popular" in decoded_url:
            return 200, {
                "queries": [
                    {
                        "query_text": "входные двери череповец",
                        "indicators": {"TOTAL_SHOWS": 120, "TOTAL_CLICKS": 14, "AVG_SHOW_POSITION": 6.4},
                    }
                ]
            }
        return 404, {}

    sync_res = web_analytics.sync_yandex_analytics(db, days=30, env_file=fake_env, http_get=fake_get)
    assert sync_res["ok"]
    assert sync_res["metrika"]["days_saved"] == 1
    assert sync_res["metrika"]["goals_saved"] == 1
    assert sync_res["webmaster"]["queries_saved"] == 1

    summary = web_analytics.get_marketing_summary(db)
    assert summary["kpi"]["visits_30d"] == 41
    assert summary["kpi"]["goal_reaches_30d"] == 7
    assert summary["kpi"]["webmaster_impressions"] == 120
    # Separation of Authority: токен НИГДЕ не утек в JSON-ответ или БД
    assert secret_val not in json.dumps(sync_res)
    assert secret_val not in json.dumps(summary)


def test_llm_adapter_profiles_and_json_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _create_mini_db(tmp_path)
    p = llm_adapter.save_profile(db, name="DeepSeek Local", provider="ollama", model="deepseek-v4.1-flash", activate=True)
    assert p.model == "deepseek-v4.1-flash"
    assert llm_adapter.get_active_profile(db).name == "DeepSeek Local"

    # Нельзя положить реальный sk-ключ в поле api_key_env
    with pytest.raises(ValueError):
        llm_adapter.save_profile(db, name="Bad", provider="openai_compat", base_url="https://api.openai.com/v1", api_key_env="sk-1234567890")

    # Проверяем 1-шаговый авто-ремонт JSON
    calls = {"n": 0}

    def fake_chat(profile: Any, messages: Any, **kwargs: Any) -> llm_adapter.LLMResponse:
        calls["n"] += 1
        if calls["n"] == 1:
            return llm_adapter.LLMResponse("сломанный ответ без json", "ollama", "test", 5)
        return llm_adapter.LLMResponse('{"specialist": "marketer"}', "ollama", "test", 5)

    monkeypatch.setattr(llm_adapter, "chat_completion", fake_chat)
    obj, _ = llm_adapter.chat_json_with_repair(
        p, [{"role": "user", "content": "hi"}], json_schema={"type": "object"}, max_repair=1
    )
    assert calls["n"] == 2
    assert obj["specialist"] == "marketer"


def test_swarm_rbac_skills_critic_and_audit(tmp_path: Path) -> None:
    db = _create_mini_db(tmp_path)
    # 1. Гостю видны только 2 специалиста и скиллы min_role=guest
    assert crm_swarm.allowed_specialists_for_role("guest") == ["bi_analyst", "marketer"]
    guest_skills = crm_swarm.load_crm_skills(role="guest")
    assert all(s["min_role"] == "guest" for s in guest_skills)

    # 2. Блок попытки гостя запросить ПДн или скилл CRM
    r_pii = crm_swarm.ask_crm_swarm("Дай телефоны клиентов", db_path=db, role="guest")
    assert r_pii["blocked"]
    r_sk = crm_swarm.ask_crm_swarm("", db_path=db, role="guest", skill_id="stalled_orders")
    assert r_sk["blocked"]

    # 3. Менеджер получает зависшие заказы и аудит-запись
    r_mgr = crm_swarm.ask_crm_swarm("", db_path=db, role="manager", skill_id="stalled_orders")
    assert r_mgr["ok"] and r_mgr["specialist"] == "crm_manager"
    assert len(r_mgr["rows"]) == 1
    assert crm_storage.list_audit_log(db, limit=10)

    # 4. Критик заменяет сырой JSON на чистую русскую сводку
    c_fix = crm_swarm.assess_answer(
        role="guest",
        specialist="marketer",
        question="Воронка",
        reply='```json\n{"business_conclusion": "ok"}\n```',
        rows=[],
        evidence={"metrika_kpi_30d": {"visits_30d": 34}},
        fallback_reply="Сайт: 34 визита за 30 дней.",
    )
    assert c_fix["verdict"] == "fixed"
    assert not c_fix["reply"].startswith("```json")
    assert "34 визита" in c_fix["reply"]


def test_control_plane_devices_heartbeat_and_evals(tmp_path: Path) -> None:
    db = _create_mini_db(tmp_path)
    reg = control_plane.register_device(db, name="ПК Офис 1", role="office")
    dev_id = reg["device_id"]
    raw_tok = reg["token_once"]

    st1, body1 = control_plane.verify_and_record_heartbeat(db, device_id=dev_id, raw_token=raw_tok, health={"db_size_mb": 1.2})
    assert st1 == 200 and body1["status"] == "active"

    st_bad, _ = control_plane.verify_and_record_heartbeat(db, device_id=dev_id, raw_token="wrong-token", health={})
    assert st_bad == 401

    control_plane.update_device(db, dev_id, status="revoked")
    st_rev, _ = control_plane.verify_and_record_heartbeat(db, device_id=dev_id, raw_token=raw_tok, health={})
    assert st_rev == 403

    ev = crm_evals.run_offline_evals(save_to_db=db)
    assert ev["ok"] and ev["passed"] == ev["total"] == 12
    assert len(crm_evals.list_eval_runs(db)) == 1


def test_http_endpoints_rbac_and_admin_control_plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _create_mini_db(tmp_path)
    monkeypatch.setattr(dashboard, "DB_PATH", db)
    monkeypatch.setattr(dashboard, "SHARE_READONLY", False)
    monkeypatch.setattr(dashboard, "ADMIN_PIN", "admin-test-777")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # 1. Без Admin PIN -> 401
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/api/admin/status", timeout=5)
        assert exc.value.code == 401

        # 2. С валидным Admin PIN -> 200
        req_adm = urllib.request.Request(f"{base}/api/admin/status", headers={"X-Admin-Pin": "admin-test-777"})
        with urllib.request.urlopen(req_adm, timeout=5) as resp:
            adm = json.loads(resp.read().decode("utf-8"))
        assert adm["ok"] and len(adm["llm_profiles"]) >= 1

        # 3. POST /api/swarm (менеджер)
        req_sw = urllib.request.Request(
            f"{base}/api/swarm",
            data=json.dumps({"question": "Покажи выручку по годам"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_sw, timeout=5) as resp:
            sw = json.loads(resp.read().decode("utf-8"))
        assert sw["ok"] and sw["specialist"] == "bi_analyst"

        # 4. Проверяем, что в гостевом режиме --share-readonly админка и 1С возвращают 403, а HTML вырезает ADMIN_ONLY
        monkeypatch.setattr(dashboard, "SHARE_READONLY", True)
        monkeypatch.setattr(dashboard, "SHARE_USER", "demo")
        monkeypatch.setattr(dashboard, "SHARE_PIN", "pin-42")
        auth = "Basic " + base64.b64encode(b"demo:pin-42").decode("ascii")

        req_root = urllib.request.Request(f"{base}/", headers={"Authorization": auth})
        with urllib.request.urlopen(req_root, timeout=5) as resp:
            html_guest = resp.read().decode("utf-8")
        assert 'id="view-crm"' not in html_guest
        assert 'id="view-admin"' not in html_guest
        assert 'id="view-marketing"' in html_guest

        for blocked_path in ("/api/ingest/inbox", "/api/admin/status"):
            req_b = urllib.request.Request(f"{base}{blocked_path}", headers={"Authorization": auth})
            with pytest.raises(urllib.error.HTTPError) as exc2:
                urllib.request.urlopen(req_b, timeout=5)
            assert exc2.value.code == 403

        # 5. Снимок тоже не содержит view-admin и view-crm
        snap = snapshot_export.build_snapshot_html(db)
        assert 'id="view-admin"' not in snap
        assert 'id="view-crm"' not in snap
    finally:
        srv.shutdown()
        srv.server_close()
