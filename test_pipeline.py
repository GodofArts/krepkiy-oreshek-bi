import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

import dashboard
import etl
import insights
import mcp_server
import report_excel
import snapshot_export
import sql_agent


def build_synthetic_excels(root: Path) -> None:
    """Создаёт 2 синтетических Excel-файла с реальными ловушками (итоги, дубли, мульти-дверь, предоплата)."""
    wb1 = Workbook()
    ws1 = wb1.active
    ws1.append([
        "Дата заказа", "Дата готовности ", "№ договора", "Ф.И.О. заказчика", "Адрес установки",
        "Толщина двери", "№ контактного телефона", "Цена двери", "Наружная оттделка",
        "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл",
    ])
    # 1) Обычный клиент B2C (2 двери в одном договоре 101; предоплата записана общей суммой на 1-ю дверь!)
    ws1.append([datetime(2019, 1, 10), datetime(2019, 1, 25), 101, "Иванов И.И.", "ул. Ленина 1", "70", "89211112233", "960*2050", "МДФ", "МДФ", "Гардиан", 30000, 40000])
    ws1.append([datetime(2019, 1, 10), datetime(2019, 1, 25), 101, "Иванов И.И.", "ул. Ленина 1", "70", "89211112233", "860*2050", "МДФ", "МДФ", "Гардиан", 30000, None])
    # 2) Полный дубль строки (договор 102)
    ws1.append([datetime(2019, 2, 5), datetime(2019, 2, 20), 102, "Петров П.П.", "пр. Победы 5", "80", "554433", "960*2080", "Порошок", "МДФ", "Меттем", 25000, 15000])
    ws1.append([datetime(2019, 2, 5), datetime(2019, 2, 20), 102, "Петров П.П.", "пр. Победы 5", "80", "554433", "960*2080", "Порошок", "МДФ", "Меттем", 25000, 15000])
    # 3) Строка-итог Excel (=SUM) — должна быть исключена!
    ws1.append([None, None, None, None, None, None, None, None, None, None, None, 110000, None])
    wb1.save(root / "clients_2019.xlsx")

    wb2 = Workbook()
    ws2 = wb2.active
    ws2.append([
        "Дата заказа", "Дата готовности ", "№ договора", "Ф.И.О. заказчика", "Адрес установки",
        "Толщина двери", "№ контактного телефона", "Размер двери", "Наружная оттделка",
        "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл",
    ])
    # Повторный клиент Иванов И.И. в 2020 (телефон в другом формате +7) + аномалия готовность < заказ
    ws2.append(["15,03,2020", datetime(2020, 3, 10), 201, "Иванов Иван", "ул. Ленина 1", "80", "+7 (921) 111-22-33", "960*2050", "МДФ", "МДФ", "Кале", 40000, 20000])
    # Клиент B2B (счёт)
    ws2.append([datetime(2020, 4, 1), datetime(2020, 4, 15), "сч 12", "ООО СтройДом", "пр. Строителей 9", "70", "89219998877", "1000*2100", "Порошок", "Порошок", "Апекс", 100000, 100000])
    wb2.save(root / "clients_2020.xlsx")


def test_etl_ssot_dedup_subtotals_and_marts(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"

    stats = etl.run_etl(src_dir, db_path)
    assert stats["raw_rows"] == 7
    assert stats["clean_items"] == 5  # 1 subtotal + 1 exact duplicate исключены
    assert stats["orders"] == 4       # 101 (2 двери=1 договор), 102, 201, сч 12
    assert stats["clients"] == 3      # Иванов (повторный!), Петров, ООО СтройДом

    overview = dashboard.get_overview_payload(db_path)
    assert overview["kpi"]["total_revenue"] == 225000.0  # 60k + 25k + 40k + 100k (без 110k итога и без 25k дубля!)
    assert overview["kpi"]["excluded_subtotals"] == 110000.0
    assert overview["kpi"]["excluded_dups"] == 25000.0
    assert overview["kpi"]["repeat_clients"] == 1        # Иванов

    # Проверка, что предоплата по мульти-дверному договору 101 (40k / 60k) НЕ попала в аномалию > 100%
    prepay_2019 = [r for r in overview["prepay"] if r["year"] == 2019][0]
    assert prepay_2019["prepay_gt_order_anomalies"] == 0
    assert prepay_2019["avg_prepay_share_pct"] == pytest.approx(64.7, abs=0.1)  # (40k + 15k) / (60k + 25k) = 64.7%


def test_excel_report_export(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    out_xlsx = tmp_path / "analytics.xlsx"
    report_excel.export_analytics_workbook(db_path, out_xlsx)
    assert out_xlsx.exists()
    wb = load_workbook(out_xlsx)
    assert "Годовая сводка" in wb.sheetnames
    assert "Серии дверей" in wb.sheetnames
    assert "Улицы Череповца" in wb.sheetnames
    assert "Сверка с сырым Excel" in wb.sheetnames
    wb.close()


def test_product_geography_normalizers_and_crm_search(tmp_path: Path) -> None:
    assert etl.normalize_door_series("д=60 прот") == ("Д=60 Противопожарная", 1, 0)
    assert etl.normalize_door_series("д=100 с терморазрывом") == ("Д=100 Терморазрыв", 0, 1)
    assert etl.normalize_finish_group("К-03 RAL 8017") == "RAL 8017"
    assert etl.normalize_finish_group("ЛДСП Дуб Паллада", is_internal=True) == "ЛДСП"
    assert etl.normalize_lock_brand("Меттем 3х риг, доводчик") == ("Меттем", 1)
    assert etl.normalize_street_and_delivery("без уст/без дост")[0] == "Самовывоз / без установки"
    assert etl.normalize_street_and_delivery("пр. Победы 45, кв 12") == ("Установка / доставка", "пр. Победы", "Заягорбский")

    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    by_phone = dashboard.search_clients("2233", db_path=db_path)
    assert len(by_phone) >= 2
    by_street = dashboard.search_clients("Победы", db_path=db_path)
    assert any(r["contract"] == "102" for r in by_street)


def test_create_manual_order_updates_ssot_and_repeat_client(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    before = dashboard.get_overview_payload(db_path)["kpi"]
    # Новый заказ для существующего клиента Петрова (телефон 554433 -> станет повторным!)
    res = dashboard.create_manual_order(
        {
            "order_date": "2026-12-15",
            "ready_date": "2026-12-30",
            "contract": "3001",
            "fio": "Петров П.П.",
            "phone": "554433",
            "address": "ул. Раахе 10",
            "door_thickness": "д=80",
            "ext_finish": "RAL 8017",
            "int_finish": "МДФ",
            "locks_config": "Cisa + доводчик",
            "amount": 60000,
            "prepay": 30000,
        },
        db_path=db_path,
    )
    assert res["ok"] is True
    assert res["district"] == "Зашекснинский"
    assert res["door_series"] == "Д=80"
    assert res["prepay_share_pct"] == 50.0

    after = dashboard.get_overview_payload(db_path)["kpi"]
    assert after["total_orders"] == before["total_orders"] + 1
    assert after["total_revenue"] == before["total_revenue"] + 60000.0
    assert after["total_clients"] == before["total_clients"]  # клиент не продублировался!
    assert after["repeat_clients"] == before["repeat_clients"] + 1

    with pytest.raises(ValueError):
        dashboard.create_manual_order({"fio": "Тест", "amount": -100}, db_path=db_path)


def test_analytics_audit_fixes_date_range_weighted_avg_and_partial_year(tmp_path: Path) -> None:
    # 1) Год 0201 отклоняется как OUT_OF_RANGE_DATE
    iso, flag = etl.parse_date(datetime(201, 1, 21))
    assert iso is None
    assert flag == "OUT_OF_RANGE_DATE"

    # 2) Проверка взвешенного среднего чека (SUM/SUM, не AVG of AVG) и is_partial_year
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)
    ov = dashboard.get_overview_payload(db_path)
    y2019 = [r for r in ov["yearly"] if r["year"] == 2019][0]
    assert y2019["months_covered"] == 2
    assert y2019["is_partial_year"] == 1
    b2c = [r for r in ov["client_summary"] if r["client_type"] == "B2C"][0]
    # B2C: 125 000 ₽ / 3 заказа = 41 666.67 ₽ (взвешенно), а не среднее от (50k и 25k) = 37.5k!
    assert b2c["weighted_avg_order_check"] == pytest.approx(41666.67, abs=0.01)


def test_readonly_sql_guard_blocks_mutations() -> None:
    assert sql_agent.validate_readonly_sql("SELECT * FROM v_yearly_kpi;").endswith("LIMIT 100")
    for bad_sql in (
        "DELETE FROM orders",
        "DROP TABLE clients",
        "SELECT 1; DROP TABLE orders",
        "PRAGMA table_info(orders)",
        "UPDATE orders SET total_amount = 0",
    ):
        with pytest.raises(ValueError):
            sql_agent.validate_readonly_sql(bad_sql)


def test_lie_detector_catches_hallucinated_numbers() -> None:
    rows = [[2019, 13063330.0, 295], [2020, 8284894.0, 237]]
    honest = sql_agent.verify_reply_numbers("В 2019 году выручка составила 13 063 330 ₽ по 295 заказам.", rows)
    assert honest["verified"] is True
    assert honest["suspicious_numbers"] == []

    hallucinated = sql_agent.verify_reply_numbers("В 2019 году выручка составила 99 500 000 ₽ по 295 заказам.", rows)
    assert hallucinated["verified"] is False
    assert "99 500 000" in hallucinated["suspicious_numbers"]


def test_mcp_server_protocol_and_safety(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    # 1) Проверка протокола MCP через реальный Stdio (stdin -> stdout)
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_marts", "arguments": {}}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "query_readonly", "arguments": {"sql": "SELECT year, total_revenue FROM v_yearly_kpi"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "query_readonly", "arguments": {"sql": "DELETE FROM orders"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "query_readonly", "arguments": {"sql": "SELECT * FROM clients"}},
        },
    ]
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(Path(mcp_server.__file__)), str(db_path)],
        input="\n".join(json.dumps(m) for m in messages) + "\n",
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )
    responses = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(responses) == 6  # уведомление без id не генерирует ответ
    assert responses[0]["result"]["serverInfo"]["name"] == "krepkiy-oreshek-readonly"
    tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
    assert tool_names == ["list_marts", "query_readonly"]

    marts = json.loads(responses[2]["result"]["content"][0]["text"])
    assert any(m["view"] == "v_yearly_kpi" for m in marts)

    kpi_data = json.loads(responses[3]["result"]["content"][0]["text"])
    assert kpi_data["row_count"] >= 1
    assert responses[3]["result"]["isError"] is False

    # DELETE и доступ к таблице clients (PII) обязаны блокироваться
    assert responses[4]["result"]["isError"] is True
    assert responses[5]["result"]["isError"] is True

    # Проверка официальных MCP Tool Annotations (Anthropic MCP Spec 2025/2026)
    for tool_def in responses[1]["result"]["tools"]:
        ann = tool_def.get("annotations") or {}
        assert ann.get("readOnlyHint") is True
        assert ann.get("destructiveHint") is False


def test_sqlite_engine_authorizer_hardening_and_row_cap(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    # 1) Агрегирующие витрины v_yearly_kpi и v_client_summary (читающие raw_rows/clients внутри VIEW)
    #    обязаны свободно работать через set_authorizer!
    _, _, kpi_rows = sql_agent.run_readonly_sql(db_path, "SELECT * FROM v_yearly_kpi")
    assert len(kpi_rows) >= 1
    _, _, cli_sum_rows = sql_agent.run_readonly_sql(db_path, "SELECT * FROM v_client_summary")
    assert len(cli_sum_rows) >= 1

    # 2) Прямые запросы к clients, raw_rows и sqlite_master обязаны блокироваться движком SQLite
    for blocked in (
        "SELECT * FROM clients",
        'SELECT * FROM "clients"',
        "SELECT * FROM raw_rows",
        "SELECT name FROM sqlite_master",
    ):
        with pytest.raises(ValueError, match="политикой безопасности"):
            sql_agent.run_readonly_sql(db_path, blocked)

    # 3) Обход потолка строк через LIMIT 999999 режется через fetchmany(100)
    _, _, capped = sql_agent.run_readonly_sql(
        db_path,
        "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 500) SELECT x FROM cnt LIMIT 999999",
    )
    assert len(capped) == 100


def test_insights_dynamic_period_ibcs_comparable_and_hypotheses(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    ov = dashboard.get_overview_payload(db_path)
    ins = ov["insights"]
    assert ins["period"]["min_year"] == 2019
    assert ins["period"]["max_year"] == 2020
    assert ins["period"]["label"] == "2019–2020"
    assert ins["period"]["partial_year"] == 2020
    assert ins["trust_passport"]["privacy_status"].startswith("0% ПДн")
    for key in ("yearly", "monthly", "clients", "prepay", "product", "geography"):
        assert ins["chart_titles"][key]["title"]
        assert ins["chart_titles"][key]["subtitle"]
    assert len(ins["executive_takeaways"]) >= 2
    assert len(ins["hypotheses"]) >= 1
    assert ins["hypotheses"][0]["verdict_code"] in {"confirmed", "refuted", "external_needed"}


def test_snapshot_html_export_offline_and_zero_pii(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    snap_path = tmp_path / "snapshot.html"
    snapshot_export.export_snapshot_html(db_path, snap_path)
    assert snap_path.exists()
    html = snap_path.read_text(encoding="utf-8")

    # Встроенные данные есть, внешних CDN и live-вкладок нет
    assert "window.__SNAPSHOT_DATA__" in html
    assert "unpkg.com/leaflet" not in html
    assert 'id="view-crm"' not in html
    assert 'id="view-agent"' not in html

    # Железная проверка приватности: 0% ФИО и телефонов из синтетических Excel
    for pii_marker in ("Иванов", "Петров", "ООО СтройДом", "89211112233", "9211112233", "554433", "9219998877"):
        assert pii_marker not in html


def test_excel_executive_summary_live_formulas_and_charts(tmp_path: Path) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    out_xlsx = tmp_path / "analytics.xlsx"
    report_excel.export_analytics_workbook(db_path, out_xlsx)
    wb = load_workbook(out_xlsx, data_only=False)
    try:
        assert wb.sheetnames[0] == "Сводка для руководителя"
        ws_sum = wb["Сводка для руководителя"]
        # Живые Excel-формулы на титульном листе (никаких хардкод-итогов!)
        assert str(ws_sum["B6"].value).startswith("=SUM('Годовая сводка'!")
        assert str(ws_sum["B9"].value).startswith("=IFERROR(")
        # 3 встроенных «говорящих» графика
        assert len(ws_sum._charts) == 3

        # Живая строка Итого на листе «Годовая сводка»
        ws_y = wb["Годовая сводка"]
        last_row = ws_y.max_row
        assert ws_y.cell(row=last_row, column=1).value == "Итого"
        formulas_in_total = [
            str(ws_y.cell(row=last_row, column=c).value or "")
            for c in range(1, ws_y.max_column + 1)
            if str(ws_y.cell(row=last_row, column=c).value or "").startswith("=")
        ]
        assert len(formulas_in_total) >= 5
        # Нет ошибок формул и нет ПДн
        all_text = "\n".join(
            str(cell.value)
            for s in wb.worksheets
            for row in s.iter_rows()
            for cell in row
            if cell.value is not None
        )
        for bad in ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "Иванов", "Петров", "89211112233"):
            assert bad not in all_text
    finally:
        wb.close()


def test_sql_agent_hypothesis_check_readonly_and_fact_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    # Имитируем офлайн Ollama, чтобы проверить детерминированный безопасный цикл проверки гипотез
    def _offline_ollama(*args, **kwargs):
        raise TimeoutError("offline test")

    monkeypatch.setattr(sql_agent, "_call_ollama", _offline_ollama)
    res = sql_agent.ask_sql_agent(
        "Почему изменилась выручка по годам?",
        db_path=db_path,
        check_hypothesis=True,
    )
    assert res["source"] == "rules"
    assert res["fact_check"]["verified"] is True
    assert res["hypothesis"] is not None
    hyp = res["hypothesis"]
    assert hyp["verdict_code"] in {"confirmed", "refuted", "external_needed"}
    assert hyp["sql"].upper().startswith("SELECT")
    assert hyp["fact_check"]["verified"] is True


def test_share_readonly_mode_auth_blocks_crm_and_allows_sql_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    src_dir = tmp_path / "excels"
    src_dir.mkdir()
    build_synthetic_excels(src_dir)
    db_path = tmp_path / "test.db"
    etl.run_etl(src_dir, db_path)

    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    monkeypatch.setattr(dashboard, "SHARE_READONLY", True)
    monkeypatch.setattr(dashboard, "SHARE_USER", "demo")
    monkeypatch.setattr(dashboard, "SHARE_PIN", "test-pin-991")
    dashboard.AUTH_FAILS.clear()
    monkeypatch.setattr(sql_agent, "_call_ollama", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("offline")))

    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    auth_ok = "Basic " + base64.b64encode(b"demo:test-pin-991").decode("ascii")
    auth_bad = "Basic " + base64.b64encode(b"demo:wrong").decode("ascii")

    try:
        # 1) Без пароля и с неверным паролем -> 401
        for hdrs in ({}, {"Authorization": auth_bad}):
            req = urllib.request.Request(f"{base}/", headers=hdrs)
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req, timeout=5)
            assert exc.value.code == 401

        # 2) С верным паролем: главная открывается, CRM вырезана, SQL-Агент на месте, заголовки безопасности стоят
        req = urllib.request.Request(f"{base}/", headers={"Authorization": auth_ok})
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "noindex" in (resp.headers.get("X-Robots-Tag") or "")
            assert 'id="view-crm"' not in html
            assert 'id="view-agent"' in html

        # 3) /api/overview без ПДн и без dups_audit
        req = urllib.request.Request(f"{base}/api/overview", headers={"Authorization": auth_ok})
        with urllib.request.urlopen(req, timeout=5) as resp:
            ov = json.loads(resp.read().decode("utf-8"))
            assert ov["dups_audit"] == []
            raw_ov = json.dumps(ov, ensure_ascii=False)
            for pii in ("Иванов", "Петров", "89211112233"):
                assert pii not in raw_ov

        # 4) /api/search и POST /api/orders физически заблокированы (403)
        with pytest.raises(urllib.error.HTTPError) as exc_s:
            urllib.request.urlopen(
                urllib.request.Request(f"{base}/api/search?q=2233", headers={"Authorization": auth_ok}),
                timeout=5,
            )
        assert exc_s.value.code == 403

        with pytest.raises(urllib.error.HTTPError) as exc_o:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/orders",
                    data=json.dumps({"fio": "Хакер", "amount": 100}).encode("utf-8"),
                    headers={"Authorization": auth_ok, "Content-Type": "application/json"},
                    method="POST",
                ),
                timeout=5,
            )
        assert exc_o.value.code == 403

        # 5) SQL-Агент (/api/ask) работает и проверяет цифры
        req = urllib.request.Request(
            f"{base}/api/ask",
            data=json.dumps({"question": "Покажи выручку по годам", "check_hypothesis": True}).encode("utf-8"),
            headers={"Authorization": auth_ok, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            ask_data = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert ask_data["fact_check"]["verified"] is True
            assert ask_data["hypothesis"] is not None
    finally:
        server.shutdown()
        server.server_close()


def test_2024_channels_swapped_headers_sasha_cashbox_and_reserved_layer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет все 6 ловушек 2024 года + Adjustment Layer (reserved_contracts переживают пересборку ETL)."""
    import crm_storage
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    src_dir = tmp_path / "excels_2024"
    src_dir.mkdir()

    # 1) Архивный 2022 (только НАЛ -> cash_only_suspected)
    wb22 = Workbook()
    ws22 = wb22.active
    ws22.append([
        "Дата заказа", "Дата готовности", "№ договора", "Ф.И.О. заказчика", "Адрес установки",
        "Толщина двери", "№ контактного телефона", "Размер двери", "Наружная оттделка",
        "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл",
    ])
    for m in range(1, 13):
        ws22.append([datetime(2022, m, 10), datetime(2022, m, 25), 2300 + m, f"Клиент {m}", "ул. Ленина 1", "д=80", f"892100000{m:02d}", "960*2050", "RAL 8017", "МДФ", "Кале", 50000, 25000])
    wb22.save(src_dir / "clients_2022.xlsx")

    # 2) 2024 НАЛ (пустой резерв 2687, затёртый формулой 2649, пропуск 2686, сдвинутый «Сашин заказ» 2684, рассрочка/взаимозачёт)
    wb_cash = Workbook()
    ws_c = wb_cash.active
    ws_c.append([
        "Дата Заказа", "Дата готовности", "№ договора", "Ф.И.О. заказчика", "Адрес установки",
        "Толщина двери", "№ контактного телефона", "Размер двери", "Наружная оттделка",
        "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл",
    ])
    for m in range(1, 13):
        ws_c.append([datetime(2024, m, 5), datetime(2024, m, 20), 2680 + m if m <= 3 else 2685 + m, f"Розница {m}", "пр. Победы 10", "д=80", f"892111100{m:02d}", "960*2050", "RAL 8019", "МДФ", "Меттем", 40000, 20000])
    # Сашин заказ №2684: сумма и предоплата сдвинуты в колонки 14-15, заметка в 16
    ws_c.append([datetime(2024, 7, 29), datetime(2024, 9, 3), 2684, "Клиент Саши", "ул. Раахе 5", "д=80", "89212223344", "860*2040", "RAL 8019", "МДФ", "Кале", None, None, 59000, 30000, "Это Сашин Заказ"])
    # Зарезервированная пустая строка (№2687)
    ws_c.append([datetime(2024, 8, 2), None, 2687, None, None, None, None, None, None, None, None, None, None])
    # Договор 2685 с затёртой формулой =SUM поверх цены
    ws_c.append([datetime(2024, 4, 27), datetime(2024, 5, 30), 2685, "Затёртый Клиент", "ул. Ленина 2", "д=80", None, None, None, None, None, "=SUM(L2:L5)", None])
    # Взаимозачёт и рассрочка
    ws_c.append([datetime(2024, 9, 10), datetime(2024, 10, 15), "б/д", "Клиент Рассрочка", "без уст", "д=40", "89213334455", "850*1950", "RAL 8019", "RAL 8019", "Кале", 25750, 15000, 10750, "рассрочка"])
    ws_c.append([datetime(2024, 9, 12), datetime(2024, 10, 16), "б/д", "Клиент Бартер", "без уст", "д=60", "89214445566", "900*2000", "RAL 7024", "RAL 7004", "Кале", 74150, "взаимочет+ 10000"])
    wb_cash.save(src_dir / "clients_cash_2024.xlsx")

    # 3) 2024 БЕЗНАЛ: ПЕРЕСТАВЛЕНЫ колонки 7 ('Размеры') и 8 ('№ контактного телефона'), ИП vs ООО, 2 одинаковые двери, строка-продолжение, ручной итог без формулы, долг
    wb_cl = Workbook()
    ws_cl = wb_cl.active
    ws_cl.append([
        "Дата заказа", "Дата готовности", "№ счета", "Ф.И.О. заказчика", "Адрес установки",
        "Толщина двери", "Размеры", "№ контактного телефона", "Наружная отделка",
        "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл",
    ])
    # Счёт ИП: 2 идентичные противопожарные двери (НЕ дубли!) + предоплата = 100%
    ws_cl.append([datetime(2024, 5, 16), datetime(2024, 6, 16), "22 от ИП", "ООО ПожарСтрой", "без уст", "д=60", "950*2040 пр.", "89215556677", "RAL 7040 прот", "RAL 7040", "противопожарный замок", 33100, None])
    ws_cl.append([datetime(2024, 5, 16), datetime(2024, 6, 16), "22 от ИП", "ООО ПожарСтрой", "без уст", "д=60", "950*2040 пр.", "89215556677", "RAL 7040 прот", "RAL 7040", "противопожарный замок", 33100, None])
    # Счёт ООО + строка-продолжение без ФИО (2-я дверь 36 000 ₽)
    ws_cl.append([datetime(2024, 9, 24), datetime(2024, 11, 10), "83 от ООО", "ООО Металл", "без уст", "д=60", "1000*2100", "89216667788", "RAL 8017", "RAL 8017", "Меттем", 95000, 131000])
    ws_cl.append([None, None, None, None, None, "д=60", None, None, "RAL 7040 прот", "RAL 7040", "противопожарный замок", 36000, None])
    # Ручной итог без формулы (должен отсекаться!)
    ws_cl.append([None, None, None, None, None, None, None, None, None, None, None, 197200, None])
    # Работа в долг (архив 2024 -> historical_closed) + произведение в предоплате
    ws_cl.append([datetime(2024, 9, 30), datetime(2024, 11, 8), "48 от ИП", "ООО Должник", "без уст", "д=40", "960*2080", "89217778899", "RAL 7040", "RAL 7040", "Меттем", 100000, "долг"])
    ws_cl.append([datetime(2024, 10, 1), datetime(2024, 11, 1), "160 от ООО", "ООО Партия", "без уст", "д=40", "960*2080", "89218889900", "RAL 7040", "RAL 7040", "Меттем", 156650, "31330*5"])
    wb_cl.save(src_dir / "clients_cashless_2024.xlsx")

    db_path = tmp_path / "test_2024.db"
    stats = etl.run_etl(src_dir, db_path)
    assert stats["reconciliation_variance"] == 0.0

    ov = dashboard.get_overview_payload(db_path)
    y2024 = [r for r in ov["yearly"] if r["year"] == 2024][0]
    assert y2024["data_scope"] == "cash_and_cashless"
    assert y2024["is_comparable_yoy"] == 0
    # НАЛ = 12*40000 + 59000 (Сашин) + 25750 + 74150 = 638900
    assert y2024["cash_revenue"] == 638900.0
    assert y2024["direct_cashbox_revenue"] == 59000.0
    # БЕЗНАЛ = 33100*2 + (95000 + 36000) + 100000 + 156650 = 453850 (ручной итог 197200 исключён!)
    assert y2024["cashless_revenue"] == 453850.0
    assert y2024["total_revenue"] == 1092750.0

    # Проверка честного сравнения НАЛ 2024 vs НАЛ 2022 в insights (структурный разрыв не искажает YoY!)
    comp = ov["insights"]["comparable_yoy"]
    assert comp["is_structural_break"] is True
    assert comp["label"] == "НАЛ 2024 vs НАЛ 2022"
    assert comp["current_revenue"] == 638900.0
    assert comp["prev_revenue"] == 600000.0

    # Проверка перестановки колонок: телефон клиента из Безнала распознан корректно
    found_b2b = dashboard.search_clients("6677", db_path=db_path)
    assert any(r["phone_norm"] == "+79215556677" and r["door_size"] == "950*2040 пр." for r in found_b2b)

    # Проверка условий оплаты и архивного статуса (2024 -> historical_closed)
    pt = ov["payment_terms"]
    debt_row = [r for r in pt if r["year"] == 2024 and r["payment_terms"] == "postpay_debt"][0]
    assert debt_row["total_revenue"] == 100000.0
    assert debt_row["payment_status"] == "historical_closed"
    assert any(r["payment_terms"] == "installment" and r["total_revenue"] == 25750.0 for r in pt)
    assert any(r["payment_terms"] == "barter" and r["total_revenue"] == 74150.0 for r in pt)

    # Проверка реестра резервов (2687 blank, 2685 needs_amount, 2686 gap)
    res_list = ov["reserved_contracts"]
    by_num = {r["contract_num"]: r for r in res_list if r["year"] == 2024}
    assert by_num["2687"]["reserve_reason"] == "reserved_blank"
    assert by_num["2685"]["reserve_reason"] == "needs_amount"
    assert by_num["2686"]["reserve_reason"] == "missing_gap"

    # Проверка Adjustment Layer + HTTP API /api/reserved & /api/reserved/resolve + выживание после пересборки ETL!
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    monkeypatch.setattr(dashboard, "SHARE_READONLY", False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/reserved", timeout=5) as resp:
            r_data = json.loads(resp.read().decode("utf-8"))
            assert r_data["ok"] and r_data["count"] >= 3

        # Заполняем 2687 вручную на 45 000 ₽ и аннулируем пропуск 2686
        for payload in (
            {
                "year": 2024, "payment_channel": "cash", "contract_num": "2687", "status": "filled",
                "order_date": "2024-08-02", "fio": "Бумажный Клиент", "amount": 45000, "prepay": 20000,
                "adjustment_reason": "Внесено с бумажного договора №2687",
            },
            {
                "year": 2024, "payment_channel": "cash", "contract_num": "2686", "status": "voided",
                "adjustment_reason": "Бланк испорчен",
            },
        ):
            req = urllib.request.Request(
                f"{base}/api/reserved/resolve",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200 and body["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()

    ov_after = dashboard.get_overview_payload(db_path)
    y24_after = [r for r in ov_after["yearly"] if r["year"] == 2024][0]
    assert y24_after["total_revenue"] == 1092750.0 + 45000.0

    # Пересобираем ETL с нуля -> ручные правки 2687 (filled) и 2686 (voided) ОБЯЗАНЫ сохраниться!
    etl.run_etl(src_dir, db_path)
    ov_rebuilt = dashboard.get_overview_payload(db_path)
    y24_rebuilt = [r for r in ov_rebuilt["yearly"] if r["year"] == 2024][0]
    assert y24_rebuilt["total_revenue"] == 1092750.0 + 45000.0
    by_num_rebuilt = {r["contract_num"]: r for r in ov_rebuilt["reserved_contracts"] if r["year"] == 2024}
    assert by_num_rebuilt["2687"]["effective_status"] == "filled"
    assert by_num_rebuilt["2687"]["is_manual_override"] == 1
    assert by_num_rebuilt["2686"]["effective_status"] == "voided"


def test_2025_multipliers_balance_col_entity_names_and_comparable_yoy(tmp_path: Path) -> None:
    """Проверяет особенности 2025: колонка 'остаток', 'Наименование предприятия', 'a*b' + units_count, одинаковые строки с предоплатой, ООО ГордСавер / ИП Белоярова, порог 20 млн."""
    src_dir = tmp_path / "excels_2025"
    src_dir.mkdir()

    # Минимальный полный 2024 (НАЛ + БЕЗНАЛ) для проверки is_comparable_yoy = 1 в 2025
    wb24c = Workbook()
    ws24c = wb24c.active
    ws24c.append(["Дата Заказа", "Дата готовности", "№ договора", "Ф.И.О. заказчика", "Адрес установки", "Толщина двери", "№ контактного телефона", "Размер двери", "Наружная отделка", "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл"])
    for m in range(1, 13):
        ws24c.append([datetime(2024, m, 5), datetime(2024, m, 20), 2600 + m, f"Клиент24 {m}", "ул. Ленина 1", "д=80", f"892100100{m:02d}", "960*2050", "RAL 8017", "МДФ", "Кале", 50000, 25000])
    wb24c.save(src_dir / "clients_cash_2024.xlsx")

    wb24cl = Workbook()
    ws24cl = wb24cl.active
    ws24cl.append(["Дата заказа", "Дата готовности", "№ счета", "Ф.И.О. заказчика", "Адрес установки", "Толщина двери", "Размеры", "№ контактного телефона", "Наружная отделка", "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл"])
    for m in range(2, 13):
        ws24cl.append([datetime(2024, m, 10), datetime(2024, m, 25), f"{m} от ООО", "ООО Клиент24", "без уст", "д=60", "960*2050", f"892100200{m:02d}", "RAL 7040", "RAL 7040", "Меттем", 100000, 100000])
    wb24cl.save(src_dir / "clients_cashless_2024.xlsx")

    # 2025 НАЛ с колонкой 14 'остаток' (не должна считываться как сдвинутая сумма!) + многострочный договор без повтора даты/номера
    wb25c = Workbook()
    ws25c = wb25c.active
    ws25c.append(["Дата Заказа", "Дата готовности", "№ договора", "Ф.И.О. заказчика", "Адрес установки", "Толщина двери", "№ контактного телефона", "Размер двери", "Наружная отделка", "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предоплата", "остаток"])
    for m in range(1, 13):
        ws25c.append([datetime(2025, m, 5), datetime(2025, m, 20), 2734 + m, f"Клиент25 {m}", "пр. Победы 2", "д=80", f"892100300{m:02d}", "960*2050", "RAL 8019", "МДФ", "Кале", 40000, 20000, 20000])
    # Строка без суммы, но с колонкой 'остаток' = 15000 -> НЕ должна восстановить 15000 как сумму!
    ws25c.append([datetime(2025, 7, 21), datetime(2025, 8, 10), 2779, "Пустая Сумма", "ул. Ленина 3", "д=60", "89219991122", "900*2050", "RAL 8017", "МДФ", "Кале", None, None, 15000])
    wb25c.save(src_dir / "clients_cash_2025.xlsx")

    # 2025 БЕЗНАЛ: 'Наименование предприятия', 2 одинаковые двери с предоплатой, '86200*12' + дочерняя строка-спецификация, '42360*2' продолжение, 'ГордСавер' без ООО
    wb25cl = Workbook()
    ws25cl = wb25cl.active
    ws25cl.append(["Дата заказа", "Дата готовности", "№ счета", "Наименование предприятия", "Адрес установки", "Толщина двери", "Размеры", "№ контактного телефона", "Наружная отделка", "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл"])
    ws25cl.append([datetime(2025, 2, 10), datetime(2025, 2, 28), "11 от ИП Белоярова Т.Ю.", "ООО Заказчик1", "без уст", "д=60", "900*2100 левая", "89215551111", "RAL 9006", "RAL 9006", "противопожарный", 49040, 49040])
    ws25cl.append([datetime(2025, 2, 10), datetime(2025, 2, 28), "11 от ИП Белоярова Т.Ю.", "ООО Заказчик1", "без уст", "д=60", "900*2100 левая", "89215551111", "RAL 9006", "RAL 9006", "противопожарный", 49040, 49040])
    ws25cl.append([datetime(2025, 11, 12), datetime(2025, 12, 20), "86 от ИП Белояровой Т.Ю.", "ООО Заказчик2", "без уст", "д=60", "1270*2410", "89215552222", "RAL 8017", "RAL 8017", "скоба", "86200*12", 530000])
    ws25cl.append([None, None, None, None, None, "д=60", "1310*2390", None, "RAL 8017", "RAL 8017", None, None, None])
    ws25cl.append([None, None, None, None, None, None, None, None, None, None, None, "42360*2", None])
    ws25cl.append([datetime(2025, 6, 5), datetime(2025, 6, 25), "57 ГордСавер", "ООО Заказчик3", "без уст", "д=60", "980*2080", "89215553333", "RAL 7040", "RAL 7040", "Меттем", 100000, "долг"])
    wb25cl.save(src_dir / "clients_cashless_2025.xlsx")

    db_path = tmp_path / "test_2025.db"
    stats = etl.run_etl(src_dir, db_path)
    assert stats["reconciliation_variance"] == 0.0

    ov = dashboard.get_overview_payload(db_path)
    y25 = [r for r in ov["yearly"] if r["year"] == 2025][0]
    assert y25["data_scope"] == "cash_and_cashless"
    assert y25["is_comparable_yoy"] == 1
    # НАЛ 2025 = 12 * 40000 = 480000 (15000 из 'остаток' НЕ попали в выручку!)
    assert y25["cash_revenue"] == 480000.0
    # БЕЗНАЛ 2025 = 49040*2 + 86200*12 + 42360*2 + 100000 = 98080 + 1034400 + 84720 + 100000 = 1317200
    assert y25["cashless_revenue"] == 1317200.0

    ec25 = [r for r in ov["entity_channel"] if r["year"] == 2025]
    ip_cl = [r for r in ec25 if r["payment_channel"] == "cashless" and r["legal_entity"] == "ИП"][0]
    assert ip_cl["units_count"] == 16  # 2 + 12 + 2 (пустая строка-спецификация не удвоила штуки!)
    assert ip_cl["usn_threshold_rub"] == 20000000.0
    ooo_cl = [r for r in ec25 if r["payment_channel"] == "cashless" and r["legal_entity"] == "ООО"][0]
    assert ooo_cl["gross_revenue"] == 100000.0
    assert "ООО ГордСавер" in ooo_cl["entity_names"]

    # Долг 2025 помечен historical_closed
    debt25 = [r for r in ov["payment_terms"] if r["year"] == 2025 and r["payment_terms"] == "postpay_debt"][0]
    assert debt25["payment_status"] == "historical_closed"
    assert debt25["total_revenue"] == 100000.0


def test_2026_open_vs_paid_debt_shifted_lock_row_and_outlier_contract(tmp_path: Path) -> None:
    """Проверяет особенности живого 2026: open_debt vs paid_after_debt, сдвиг строки на 1 столбец, выброс 2283 и 'остаток:долг'."""
    src_dir = tmp_path / "excels_2026"
    src_dir.mkdir()

    wb_c = Workbook()
    ws_c = wb_c.active
    ws_c.append(["Дата Заказа", "Дата готовности", "№ договора", "Ф.И.О. заказчика", "Адрес установки", "Толщина двери", "№ контактного телефона", "Размер двери", "Наружная отделка", "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предоплата", "остаток"])
    for n in (2870, 2871, 2873, 2874, 2875):
        ws_c.append([datetime(2026, 9, 10), datetime(2026, 10, 10), n, f"Клиент {n}", "ул. Ленина 1", "д=80", f"8921000{n}", "960*2050", "RAL 8017", "МДФ", "Кале", 50000, 25000, 25000])
    # Долг в колонке 'остаток' (живой 2026 -> open_debt!)
    ws_c.append([datetime(2026, 9, 28), datetime(2026, 10, 28), 2872, "Должник НАЛ", "пр. Победы 1", "д=60", "89210009999", "950*2050", "RAL 8017", "RAL 8017", "Кале", 58000, None, "долг"])
    # Опечатка-выброс 2283 (не должна плодить 500 пропусков!)
    ws_c.append([datetime(2026, 11, 13), datetime(2026, 12, 14), 2283, "Опечатка Номера", "ул. Раахе 1", "д=80", "89210008888", "890*2080", "RAL 7024", "ЛДСП", "Кале", 56000, 40000, 16000])
    wb_c.save(src_dir / "clients_cash_2026.xlsx")

    wb_cl = Workbook()
    ws_cl = wb_cl.active
    ws_cl.append(["Дата заказа", "Дата готовности", "№ счета", "Наименование предприятия", "Адрес установки", "Толщина двери", "Размеры", "№ контактного телефона", "Наружная отделка", "Внутренняя отделка", "Конфигурация замков", "Сумма заказа", "предопл"])
    # Открытый долг 2026 (prepay='долг')
    ws_cl.append([datetime(2026, 7, 13), datetime(2026, 7, 28), "69 ООО ГОРДСАВЕР", "ООО Должник26", "без уст", "д=60", "930*2020", "89217771111", "RAL 7040", "RAL 7040", "прот", 41470, "долг"])
    # Погашенный долг 2026 (col 14='долг', но prepay == amount -> paid_after_debt!)
    ws_cl.append([datetime(2026, 7, 21), datetime(2026, 8, 5), "35 от ИП Белоярова Т.Ю.", "ООО Оплативший", "без уст", "д=60", "900*2000", "89217772222", "RAL 7040", "RAL 7040", "прот", "25440*3", 76320, "долг"])
    # Сдвиг на 1 столбец вправо (замок в сумме, 49280 в предоплате, 49280 в col 14)
    ws_cl.append([datetime(2026, 4, 1), datetime(2026, 4, 17), "31 от ООО ГОРДСАВЕР", "ООО Сдвиг", "без уст", "д=60", "840*1650", "89217773333", "RAL 8017", "RAL 8017", "RAL 9006", "противопожарный замок", 49280, 49280])
    wb_cl.save(src_dir / "clients_cashless_2026.xlsx")

    db_path = tmp_path / "test_2026.db"
    stats = etl.run_etl(src_dir, db_path)
    assert stats["reconciliation_variance"] == 0.0
    assert stats["reserved_contracts"] == 0  # 2283 не создал 500 ложных пропусков!

    ov = dashboard.get_overview_payload(db_path)
    pt26 = [r for r in ov["payment_terms"] if r["year"] == 2026]
    assert any(r["payment_channel"] == "cash" and r["payment_status"] == "open_debt" and r["total_revenue"] == 58000.0 for r in pt26)
    assert any(r["payment_channel"] == "cashless" and r["payment_status"] == "open_debt" and r["total_revenue"] == 41470.0 for r in pt26)
    assert any(r["payment_channel"] == "cashless" and r["payment_status"] == "paid_after_debt" and r["total_revenue"] == 76320.0 for r in pt26)

    y26 = [r for r in ov["yearly"] if r["year"] == 2026][0]
    # Безнал = 41470 + 76320 + 49280 (восстановленный сдвиг!) = 167070
    assert y26["cashless_revenue"] == 167070.0







