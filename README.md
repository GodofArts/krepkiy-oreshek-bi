# Аналитика и SSOT-база «Крепкий Орешек» (Череповец, 2015–2023)

Учебный и практический проект по дата-аналитике (SQL + Python + локальный BI-дашборд + локальный SQL-агент на `qwen3.5:4b`).

> **Конфиденциальность:** исходные файлы клиентов, SQLite-база (`data/`) и Excel-отчёты (`output/`) строго исключены из Git через `.gitignore`. В репозитории хранится только код, SQL-витрины и тесты на синтетических данных.

## Архитектура
1. **`etl.py`** — читает Excel-файлы (`clients_2015.xlsx` – `clients_2023.xlsx`) в режиме **только чтение**, приводит форматы дат/телефонов/договоров/колонок к единому виду, отделяет строки Excel-итогов (`subtotal`), помечает полные дубли (`is_exact_duplicate`), группирует многопозиционные договоры в `orders`, объединяет клиентов в `clients` и собирает SQLite-базу `data/krepkiy_oreshek.db`.
2. **`marts.sql`** — 8 SQL-витрин (Single Source of Truth):
   - `v_yearly_kpi` — годовая выручка, заказы, заказчики, средний чек, срок изготовления, отсечённые итоги и дубли.
   - `v_monthly_kpi` — помесячная динамика (выручка, заказы, чек, доля предоплаты).
   - `v_prepayment_yearly` — доля предоплаты по годам на уровне договоров + аудит аномалий.
   - `v_client_summary` / `v_client_yearly` — сегменты B2C / B2B, повторные клиенты, LTV.
   - `v_dq_summary` / `v_duplicates_audit` / `v_reconciliation` — аудит качества данных и сверка с наивной суммой Excel.
3. **`report_excel.py`** — выгружает все 8 витрин в отформатированный Excel-отчёт `output/krepkiy_oreshek_analytics.xlsx`.
4. **`sql_agent.py`** — локальный SQL-агент (Ollama `qwen3.5:4b`) с защитой только-чтение (`validate_readonly_sql`) и **детектором вранья ИИ** (`verify_reply_numbers`), который сверяет каждое число в тексте модели с реальными числами SQL.
5. **`dashboard.py` + `dashboard.html`** — локальный BI-дашборд (`http://127.0.0.1:8780`) с графиками, таблицами и конструктором витрин по запросу.

## Запуск
```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -X utf8 etl.py
.\.venv\Scripts\python.exe -X utf8 report_excel.py
.\.venv\Scripts\python.exe -X utf8 dashboard.py
```

## Тесты
```powershell
.\.venv\Scripts\pytest.exe -v
```
