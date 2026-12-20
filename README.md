# Автономная нишевая ИИ-CRM и BI-аналитика «Крепкий Орешек» (v4.0)

Автономная локальная ИИ-CRM и система управленческой аналитики для производственного бизнеса (Python + SQLite WAL/FTS5 + сменный LLM-адаптер + Оркестратор с 4 специалистами + Admin Control Plane).

> **Конфиденциальность:** исходные файлы клиентов, локальные секреты (`.env`), SQLite-база и бэкапы (`data/`), выгрузки 1С (`data/inbox_1c/`) и отчёты (`output/`) строго исключены из Git через `.gitignore`. В репозитории хранится только код, шаблон `company_profile.json`, скиллы и тесты.

## Ключевые модули
- **`company_profile.json` + `crm_storage.py`** — тиражируемый профиль компании, SQLite в режиме `WAL`, атомарные бэкапы через `sqlite3.Connection.backup()`, Exact-Call Approvals со `State Hash` (NVIDIA NOCA), защита ручных полей менеджера и единый `audit_log`.
- **`etl.py` + `marts.sql` + `insights.py`** — SSOT-конвейер Excel → SQLite, 13 аналитических SQL-витрин `v_*`, детерминированные «говорящие» выводы (`zlab-princeton` · `IBCS` · Яндекс DataLens/ШАД · AvitoTech).
- **`ingest_1c.py`** — безопасный идемпотентный импорт выгрузок 1С (CSV `cp1251`/`utf-8-sig` и XLSX) из `data/inbox_1c/`: `Dry-Run → State Hash → Подтверждение → Автобэкап → UPSERT → Откат в 1 клик`.
- **`web_analytics.py` + `catalog_sync.py`** — read-only pull-синхронизация Яндекс Метрики (визиты и 5 целей), Яндекс Вебмастера (SEO-запросы) и каталога сайта `krepky-new` в локальный индекс `FTS5` (токены `.env` изолированы от LLM — `Separation of Authority`).
- **`llm_adapter.py`** — универсальный сменный LLM-адаптер (0 сторонних зависимостей): `rules_lite` (CPU-only без GPU), `ollama` с динамическим списком `/api/tags`, `openai_compat`, `anthropic`, `gemini` + 1 шаг авто-ремонта JSON.
- **`crm_swarm.py` + `skills_crm/*.md` + `sql_agent.py`** — Оркестратор с Tool-Level RBAC (`guest` / `manager` / `admin`), 4 бизнес-специалиста (`BI-Аналитик`, `Маркетолог / Сайт & SEO`, `Менеджер CRM`, `Контролёр 1С`), 5 редактируемых `.md`-скиллов и независимый Критик (`Assessor` без инструментов).
- **`control_plane.py` + `crm_evals.py`** — гибридный **Admin Control Plane** (реестр устройств, `SHA-256` токены, `heartbeat` с 0% ПДн, статусы `active/paused/revoked`, готовность к Timeweb) и встроенный Авто-Экзамен качества (12 offline code-graders + live LLM).
- **`dashboard.py` + `dashboard.html` + `snapshot_export.py` + `report_excel.py` + `mcp_server.py`** — единый веб-интерфейс (включая гостевой режим `--share-readonly` с 0% ПДн), автономный офлайн HTML-снимок, Excel-отчёт с живыми формулами и графиками, Read-Only MCP-сервер.

## Запуск
```powershell
# Офисный режим (CRM + 1С + ИИ-Рой + Admin Control Plane по PIN)
.\.venv\Scripts\python.exe -X utf8 dashboard.py

# Гостевой режим для руководства с телефона (Basic Auth, 0% ПДн, CRM/1С/Админ заблокированы)
.\.venv\Scripts\python.exe -X utf8 dashboard.py --share-readonly --no-browser
```

## Тесты и Авто-Экзамен
```powershell
.\.venv\Scripts\python.exe -m pytest test_pipeline.py test_crm_step64.py -v
.\.venv\Scripts\python.exe crm_evals.py --offline --no-save
```
