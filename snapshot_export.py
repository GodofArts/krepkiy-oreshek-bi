"""Экспорт автономного офлайн HTML-снимка дашборда «Крепкий Орешек» строго без ПДн."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import dashboard

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "krepkiy_oreshek.db"
DEFAULT_SNAPSHOT_PATH = PROJECT_DIR / "output" / "krepkiy_oreshek_snapshot.html"
TEMPLATE_HTML = PROJECT_DIR / "dashboard.html"

SAFE_SNAPSHOT_KEYS = (
    "kpi",
    "insights",
    "yearly",
    "monthly",
    "prepay",
    "client_summary",
    "client_yearly",
    "dq_summary",
    "reconciliation",
    "product_doors",
    "product_finishes",
    "product_locks",
    "geo_districts",
    "geo_streets",
)

LIVE_ONLY_RE = re.compile(r"<!--\s*LIVE_ONLY_START\s*-->.*?<!--\s*LIVE_ONLY_END\s*-->", re.DOTALL)


def _sanitize_overview_for_snapshot(overview: dict[str, Any]) -> dict[str, Any]:
    """Оставляет строго агрегированные витрины без ФИО, телефонов, квартир и настроек локальной модели."""
    sanitized: dict[str, Any] = {k: overview.get(k) for k in SAFE_SNAPSHOT_KEYS if k in overview}
    sanitized["snapshot_mode"] = True
    sanitized["geo_map_points"] = []
    sanitized["dups_audit"] = []
    return sanitized


def build_snapshot_html(db_path: Path = DEFAULT_DB_PATH, template_path: Path = TEMPLATE_HTML) -> str:
    if not db_path.exists():
        raise FileNotFoundError(f"База данных не найдена: {db_path}. Сначала запустите etl.py.")
    overview = dashboard.get_overview_payload(db_path)
    safe_payload = _sanitize_overview_for_snapshot(overview)
    html = template_path.read_text(encoding="utf-8")

    # Вырезаем всё, что относится к живому серверу, CRM с ПДн и внешним CDN
    html = LIVE_ONLY_RE.sub("", html)

    # Безопасная сериализация JSON внутрь <script> (защита от закрывающего </script>)
    json_blob = json.dumps(safe_payload, ensure_ascii=False).replace("</", "<\\/")
    injection = f"<script>window.__SNAPSHOT_DATA__ = {json_blob};</script>"
    if "<!-- SNAPSHOT_DATA_SLOT -->" not in html:
        raise ValueError("В шаблоне dashboard.html отсутствует маркер <!-- SNAPSHOT_DATA_SLOT -->.")
    return html.replace("<!-- SNAPSHOT_DATA_SLOT -->", injection, 1)


def export_snapshot_html(
    db_path: Path = DEFAULT_DB_PATH,
    output_path: Path = DEFAULT_SNAPSHOT_PATH,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    html = build_snapshot_html(db_path)
    output_path.write_text(html, encoding="utf-8")
    return output_path


def main() -> None:
    db = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DB_PATH
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_SNAPSHOT_PATH
    path = export_snapshot_html(db, out)
    print(f"Автономный офлайн HTML-снимок (0% ПДн) создан: {path}")


if __name__ == "__main__":
    main()
