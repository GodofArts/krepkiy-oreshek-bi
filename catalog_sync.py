"""Read-only парсер каталога сайта krepky-new (Astro/TypeScript) в локальную FTS5-базу знаний CRM."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import crm_storage


def _extract_ts_string(block: str, field: str) -> str:
    m = re.search(rf"\b{field}\s*:\s*['\"`](.*?)['\"`]", block, flags=re.DOTALL)
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1).replace("\\n", " ")).strip()


def _extract_ts_string_array(block: str, field: str) -> list[str]:
    m = re.search(rf"\b{field}\s*:\s*\[(.*?)\]", block, flags=re.DOTALL)
    if not m:
        return []
    return [re.sub(r"\s+", " ", s).strip() for s in re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))]


def _split_top_level_objects(array_text: str) -> list[str]:
    objs: list[str] = []
    depth = 0
    start = -1
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(array_text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            continue
        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                objs.append(array_text[start : idx + 1])
                start = -1
    return objs


def _extract_exported_array(ts_text: str, export_name: str) -> str:
    m = re.search(rf"export\s+const\s+{export_name}\b[^=]*=\s*\[", ts_text)
    if not m:
        return ""
    start = m.end() - 1
    depth = 0
    in_quote: str | None = None
    escaped = False
    for idx in range(start, len(ts_text)):
        ch = ts_text[idx]
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return ts_text[start + 1 : idx]
    return ""


def sync_site_catalog(
    site_repo_dir: Path,
    db_path: Path = crm_storage.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Читает catalog.ts, content.ts и EntranceDoorConstructor.astro строго в режиме чтения и обновляет FTS5."""
    crm_storage.ensure_crm_schema(db_path)
    if not site_repo_dir.is_dir():
        return {"ok": False, "error": f"Папка репозитория сайта не найдена: {site_repo_dir}", "items_count": 0}

    catalog_file = site_repo_dir / "src" / "data" / "catalog.ts"
    content_file = site_repo_dir / "src" / "data" / "content.ts"
    constructor_file = site_repo_dir / "src" / "components" / "catalog" / "EntranceDoorConstructor.astro"

    now = crm_storage.local_now_str()
    items: list[dict[str, Any]] = []
    cat_titles: dict[str, str] = {}

    # 1. Категории и подкатегории из catalog.ts
    if catalog_file.is_file():
        ts = catalog_file.read_text(encoding="utf-8", errors="replace")
        cat_arr = _extract_exported_array(ts, "categories")
        for block in _split_top_level_objects(cat_arr):
            cid = _extract_ts_string(block, "id")
            title = _extract_ts_string(block, "title")
            if not cid or not title:
                continue
            cat_titles[cid] = title
            desc = _extract_ts_string(block, "description")
            hero = _extract_ts_string(block, "heroText")
            href = _extract_ts_string(block, "href")
            bullets = _extract_ts_string_array(block, "bullets")
            body = " ".join(p for p in (desc, hero, "Характеристики: " + ", ".join(bullets) if bullets else "") if p)
            items.append(
                {
                    "item_id": f"cat:{cid}",
                    "item_type": "category",
                    "category_id": cid,
                    "category_title": title,
                    "title": title,
                    "url": href,
                    "body": body,
                    "meta": {"bullets": bullets},
                }
            )

        # Подкатегории
        sub_match = re.search(r"export\s+const\s+subcategories\b[^=]*=\s*\{(.*?)\n\};", ts, flags=re.DOTALL)
        if sub_match:
            sub_body = sub_match.group(1)
            for cid in list(cat_titles.keys()):
                cm = re.search(rf"\b{cid}\s*:\s*\[(.*?)\]", sub_body, flags=re.DOTALL)
                if not cm:
                    continue
                for block in _split_top_level_objects(cm.group(1)):
                    sid = _extract_ts_string(block, "id")
                    stitle = _extract_ts_string(block, "title")
                    if not sid or not stitle:
                        continue
                    sdesc = _extract_ts_string(block, "seoDescription") or _extract_ts_string(block, "description")
                    shref = _extract_ts_string(block, "href")
                    items.append(
                        {
                            "item_id": f"sub:{cid}:{sid}",
                            "item_type": "subcategory",
                            "category_id": cid,
                            "category_title": cat_titles.get(cid, cid),
                            "title": f"{cat_titles.get(cid, cid)} — {stitle}",
                            "url": shref,
                            "body": sdesc or stitle,
                            "meta": {"subcategory_id": sid},
                        }
                    )

    # 2. Преимущества, этапы, FAQ и контакты из content.ts
    if content_file.is_file():
        cts = content_file.read_text(encoding="utf-8", errors="replace")
        for idx, block in enumerate(_split_top_level_objects(_extract_exported_array(cts, "features")), start=1):
            t = _extract_ts_string(block, "title")
            d = _extract_ts_string(block, "description")
            if t and d:
                items.append(
                    {
                        "item_id": f"feature:{idx}",
                        "item_type": "service",
                        "category_id": "service",
                        "category_title": "Условия и сервис",
                        "title": t,
                        "url": "/",
                        "body": d,
                        "meta": {},
                    }
                )
        for idx, block in enumerate(_split_top_level_objects(_extract_exported_array(cts, "faq")), start=1):
            q = _extract_ts_string(block, "q")
            a = _extract_ts_string(block, "a")
            if q and a:
                items.append(
                    {
                        "item_id": f"faq:{idx}",
                        "item_type": "faq",
                        "category_id": "faq",
                        "category_title": "Частые вопросы (FAQ)",
                        "title": q,
                        "url": "/",
                        "body": a,
                        "meta": {},
                    }
                )
        address = _extract_ts_string(cts, "address")
        hours = _extract_ts_string(cts, "workHours")
        if address or hours:
            items.append(
                {
                    "item_id": "contacts:main",
                    "item_type": "service",
                    "category_id": "service",
                    "category_title": "Контакты и график",
                    "title": "Адрес офиса и график работы",
                    "url": "/contacts/",
                    "body": f"Адрес: {address}. График работы: {hours}.",
                    "meta": {"address": address, "work_hours": hours},
                }
            )

    # 3. Конструктор подъездных дверей (цвета)
    if constructor_file.is_file():
        c_text = constructor_file.read_text(encoding="utf-8", errors="replace")
        m_col = re.search(r"const\s+colorOptions\b[^=]*=\s*\[(.*?)\];", c_text, flags=re.DOTALL)
        if m_col:
            colors = [
                f"{_extract_ts_string(b, 'name')} ({_extract_ts_string(b, 'hex')})"
                for b in _split_top_level_objects(m_col.group(1))
                if _extract_ts_string(b, "name")
            ]
            if colors:
                items.append(
                    {
                        "item_id": "constructor:colors",
                        "item_type": "constructor",
                        "category_id": "entrance",
                        "category_title": "Двери в подъезд",
                        "title": "Цвета окраски конструктора подъездных дверей",
                        "url": "/doors/entrance/",
                        "body": "Доступные цвета окраски дверей на сайте: " + ", ".join(colors) + ".",
                        "meta": {"colors": colors},
                    }
                )

    conn = crm_storage.open_db(db_path, readonly=False)
    try:
        with conn:
            conn.execute("DELETE FROM site_catalog_items")
            conn.execute("DELETE FROM site_catalog_fts")
            conn.executemany(
                """
                INSERT INTO site_catalog_items
                    (item_id, item_type, category_id, category_title, title, url, body, meta_json, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        it["item_id"],
                        it["item_type"],
                        it["category_id"],
                        it["category_title"],
                        it["title"],
                        it["url"],
                        it["body"],
                        json.dumps(it["meta"], ensure_ascii=False),
                        now,
                    )
                    for it in items
                ],
            )
            conn.executemany(
                "INSERT INTO site_catalog_fts (item_id, title, category_title, body) VALUES (?,?,?,?)",
                [(it["item_id"], it["title"], it["category_title"], it["body"]) for it in items],
            )
            conn.execute(
                "INSERT OR REPLACE INTO sync_meta (source_key, last_sync_at, status, summary_json) VALUES (?,?,?,?)",
                (
                    "site_catalog",
                    now,
                    "ok",
                    json.dumps({"items_count": len(items), "categories": len(cat_titles)}, ensure_ascii=False),
                ),
            )
    finally:
        conn.close()

    return {"ok": True, "items_count": len(items), "categories_count": len(cat_titles), "synced_at": now}


def search_catalog(
    db_path: Path = crm_storage.DEFAULT_DB_PATH,
    query: str = "",
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Ищет по локальному индексу каталога сайта (FTS5 + безопасный LIKE fallback для русских окончаний)."""
    crm_storage.ensure_crm_schema(db_path)
    clean = query.strip()
    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        if not clean:
            rows = conn.execute(
                """
                SELECT item_id, item_type, category_id, category_title, title, url, body
                FROM site_catalog_items
                ORDER BY CASE item_type WHEN 'category' THEN 1 WHEN 'subcategory' THEN 2 WHEN 'constructor' THEN 3 ELSE 4 END, item_id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

        tokens = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", clean) if len(t) >= 2]
        if tokens:
            fts_q = " OR ".join(f'"{t}"*' for t in tokens[:6])
            try:
                rows = conn.execute(
                    """
                    SELECT i.item_id, i.item_type, i.category_id, i.category_title, i.title, i.url, i.body
                    FROM site_catalog_fts f
                    JOIN site_catalog_items i ON i.item_id = f.item_id
                    WHERE site_catalog_fts MATCH ?
                    ORDER BY bm25(site_catalog_fts)
                    LIMIT ?
                    """,
                    (fts_q, limit),
                ).fetchall()
                if rows:
                    return [dict(r) for r in rows]
            except Exception:
                pass

        # Мягкий fallback по корням слов (первые 5 символов русских слов)
        all_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT item_id, item_type, category_id, category_title, title, url, body FROM site_catalog_items"
            ).fetchall()
        ]
        stems = [t.lower()[:5] if len(t) >= 5 else t.lower() for t in tokens] or [clean.lower()]
        scored: list[tuple[int, dict[str, Any]]] = []
        for r in all_rows:
            hay = f"{r['title']} {r['category_title']} {r['body']}".lower()
            score = sum(1 for st in stems if st in hay)
            if score > 0:
                scored.append((score, r))
        scored.sort(key=lambda x: -x[0])
        return [x[1] for x in scored[:limit]]
    finally:
        conn.close()
