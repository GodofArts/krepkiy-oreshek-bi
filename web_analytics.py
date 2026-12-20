"""Read-only синхронизатор Яндекс Метрики и Яндекс Вебмастера (Separation of Authority: 0 утечек токена)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import crm_storage

METRIKA_API = "https://api-metrika.yandex.net"
WEBMASTER_API = "https://api.webmaster.yandex.net"


def _http_get_json(url: str, token: str, timeout: int = 15) -> tuple[int, dict[str, Any] | str]:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"OAuth {token}",
            "Accept": "application/json",
            "User-Agent": "KrepkiyOreshekCRM/4.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return int(e.code), json.loads(raw)
        except Exception:
            return int(e.code), raw[:300]
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def sync_yandex_analytics(
    db_path: Path = crm_storage.DEFAULT_DB_PATH,
    *,
    days: int = 30,
    env_file: Path = crm_storage.DEFAULT_ENV_PATH,
    http_get: Callable[[str, str, int], tuple[int, dict[str, Any] | str]] | None = None,
) -> dict[str, Any]:
    """
    Pull-синхронизация Яндекс Метрики и Яндекс Вебмастера в локальный SQLite.
    Токен читается только из .env/os.environ и НИКОГДА не сохраняется в БД и не возвращается наружу.
    """
    crm_storage.ensure_crm_schema(db_path)
    getter = http_get or _http_get_json

    token = crm_storage.get_secret("YANDEX_METRIKA_TOKEN", env_file=env_file)
    counter_id = crm_storage.get_secret("YANDEX_METRIKA_COUNTER_ID", env_file=env_file)
    wm_user_id = crm_storage.get_secret("YANDEX_WEBMASTER_USER_ID", env_file=env_file)
    wm_host = crm_storage.get_secret("YANDEX_SITE_HOST", env_file=env_file) or "https:krepkii-oreshek.ru:443"

    if not token:
        return {
            "ok": False,
            "error": "Токен YANDEX_METRIKA_TOKEN не задан в локальном .env.",
            "metrika": {"ok": False},
            "webmaster": {"ok": False},
        }

    now = crm_storage.local_now_str()
    metrika_res: dict[str, Any] = {"ok": False, "counter_id": counter_id, "days_saved": 0, "goals_saved": 0}
    wm_res: dict[str, Any] = {"ok": False, "host_id": wm_host, "queries_saved": 0}

    # --- 1. Яндекс Метрика ---
    if not counter_id:
        st, data = getter(f"{METRIKA_API}/management/v1/counters", token, 15)
        if st == 200 and isinstance(data, dict):
            counters = data.get("counters") or []
            for c in counters:
                if "krepkii-oreshek" in str(c.get("site", "")).lower():
                    counter_id = str(c.get("id"))
                    break
            if not counter_id and counters:
                counter_id = str(counters[0].get("id"))
            metrika_res["counter_id"] = counter_id

    if counter_id:
        # 1a. Дневная статистика
        q_daily = urllib.parse.urlencode(
            {
                "ids": counter_id,
                "dimensions": "ym:s:date",
                "metrics": "ym:s:visits,ym:s:users,ym:s:pageviews,ym:s:bounceRate,ym:s:avgVisitDurationSeconds",
                "date1": f"{max(1, int(days))}daysAgo",
                "date2": "today",
                "sort": "ym:s:date",
                "limit": "100",
            }
        )
        st_d, d_data = getter(f"{METRIKA_API}/stat/v1/data?{q_daily}", token, 15)
        if st_d == 200 and isinstance(d_data, dict):
            rows_to_save: list[tuple[Any, ...]] = []
            for item in d_data.get("data") or []:
                dims = item.get("dimensions") or []
                mets = item.get("metrics") or []
                day_str = str(dims[0].get("name", "")) if dims else ""
                if not day_str or len(mets) < 5:
                    continue
                rows_to_save.append(
                    (
                        counter_id,
                        day_str,
                        int(round(float(mets[0] or 0))),
                        int(round(float(mets[1] or 0))),
                        int(round(float(mets[2] or 0))),
                        round(float(mets[3] or 0), 2),
                        round(float(mets[4] or 0), 2),
                    )
                )
            conn = crm_storage.open_db(db_path, readonly=False)
            try:
                with conn:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO web_metrika_daily
                            (counter_id, day, visits, users, pageviews, bounce_rate, avg_duration_sec)
                        VALUES (?,?,?,?,?,?,?)
                        """,
                        rows_to_save,
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO sync_meta (source_key, last_sync_at, status, summary_json) VALUES (?,?,?,?)",
                        (
                            "yandex_metrika",
                            now,
                            "ok",
                            json.dumps(
                                {
                                    "counter_id": counter_id,
                                    "days": len(rows_to_save),
                                    "totals": d_data.get("totals") or [],
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    )
            finally:
                conn.close()
            metrika_res["ok"] = True
            metrika_res["days_saved"] = len(rows_to_save)
        else:
            metrika_res["error"] = f"HTTP {st_d}"

        # 1b. Цели и их достижения за 30 дней
        st_g, g_data = getter(f"{METRIKA_API}/management/v1/counter/{counter_id}/goals", token, 15)
        if st_g == 200 and isinstance(g_data, dict):
            goals = g_data.get("goals") or []
            reaches_map: dict[str, tuple[int, float]] = {}
            goal_ids = [str(g.get("id")) for g in goals[:10] if g.get("id")]
            if goal_ids:
                metric_parts: list[str] = []
                for gid in goal_ids:
                    metric_parts.append(f"ym:s:goal{gid}reaches")
                    metric_parts.append(f"ym:s:goal{gid}conversionRate")
                q_goals = urllib.parse.urlencode(
                    {
                        "ids": counter_id,
                        "metrics": ",".join(metric_parts),
                        "date1": f"{max(1, int(days))}daysAgo",
                        "date2": "today",
                    }
                )
                st_gs, gs_data = getter(f"{METRIKA_API}/stat/v1/data?{q_goals}", token, 15)
                if st_gs == 200 and isinstance(gs_data, dict):
                    totals = gs_data.get("totals") or []
                    for idx, gid in enumerate(goal_ids):
                        pos = idx * 2
                        if pos + 1 < len(totals):
                            reaches_map[gid] = (
                                int(round(float(totals[pos] or 0))),
                                round(float(totals[pos + 1] or 0), 2),
                            )
            goal_rows = []
            for g in goals:
                gid = str(g.get("id", ""))
                if not gid:
                    continue
                reaches, conv = reaches_map.get(gid, (0, 0.0))
                goal_rows.append((counter_id, gid, str(g.get("name", "")), str(g.get("type", "")), reaches, conv, now))
            conn = crm_storage.open_db(db_path, readonly=False)
            try:
                with conn:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO web_metrika_goals
                            (counter_id, goal_id, goal_name, goal_type, reaches_30d, conversion_rate_30d, updated_at)
                        VALUES (?,?,?,?,?,?,?)
                        """,
                        goal_rows,
                    )
            finally:
                conn.close()
            metrika_res["goals_saved"] = len(goal_rows)

    # --- 2. Яндекс Вебмастер ---
    if not wm_user_id:
        st_u, u_data = getter(f"{WEBMASTER_API}/v4/user", token, 15)
        if st_u == 200 and isinstance(u_data, dict) and u_data.get("user_id"):
            wm_user_id = str(u_data["user_id"])

    if wm_user_id:
        wm_host_enc = urllib.parse.quote(wm_host, safe="")
        q_wm = urllib.parse.urlencode(
            {
                "order_by": "TOTAL_SHOWS",
                "query_indicator": "TOTAL_SHOWS",
                "limit": "30",
            }
        )
        # Добавляем второй индикатор TOTAL_CLICKS и AVG_SHOW_POSITION
        url_wm = (
            f"{WEBMASTER_API}/v4/user/{wm_user_id}/hosts/{wm_host_enc}/search-queries/popular"
            f"?{q_wm}&query_indicator=TOTAL_CLICKS&query_indicator=AVG_SHOW_POSITION"
        )
        st_w, w_data = getter(url_wm, token, 15)
        if st_w == 200 and isinstance(w_data, dict):
            queries = w_data.get("queries") or []
            q_rows = []
            for item in queries:
                q_text = str(item.get("query_text", "")).strip()
                if not q_text:
                    continue
                ind = item.get("indicators") or {}
                q_rows.append(
                    (
                        wm_host,
                        q_text,
                        int(round(float(ind.get("TOTAL_SHOWS") or 0))),
                        int(round(float(ind.get("TOTAL_CLICKS") or 0))),
                        round(float(ind.get("AVG_SHOW_POSITION") or 0), 1),
                        now,
                    )
                )
            conn = crm_storage.open_db(db_path, readonly=False)
            try:
                with conn:
                    conn.execute("DELETE FROM web_webmaster_queries WHERE host_id = ?", (wm_host,))
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO web_webmaster_queries
                            (host_id, query_text, impressions, clicks, avg_position, updated_at)
                        VALUES (?,?,?,?,?,?)
                        """,
                        q_rows,
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO sync_meta (source_key, last_sync_at, status, summary_json) VALUES (?,?,?,?)",
                        (
                            "yandex_webmaster",
                            now,
                            "ok",
                            json.dumps({"host_id": wm_host, "queries": len(q_rows)}, ensure_ascii=False),
                        ),
                    )
            finally:
                conn.close()
            wm_res["ok"] = True
            wm_res["queries_saved"] = len(q_rows)
        else:
            wm_res["error"] = f"HTTP {st_w}"

    return {
        "ok": bool(metrika_res["ok"] or wm_res["ok"]),
        "synced_at": now,
        "metrika": metrika_res,
        "webmaster": wm_res,
    }


def get_marketing_summary(db_path: Path = crm_storage.DEFAULT_DB_PATH) -> dict[str, Any]:
    """Возвращает офлайн-сводку Метрики, Вебмастера и каталога из локального SQLite (0% ПДн)."""
    crm_storage.ensure_crm_schema(db_path)
    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        daily = [
            dict(r)
            for r in conn.execute(
                "SELECT counter_id, day, visits, users, pageviews, bounce_rate, avg_duration_sec "
                "FROM web_metrika_daily ORDER BY day DESC LIMIT 31"
            ).fetchall()
        ]
        daily.reverse()

        goals = [
            dict(r)
            for r in conn.execute(
                "SELECT counter_id, goal_id, goal_name, goal_type, reaches_30d, conversion_rate_30d, updated_at "
                "FROM web_metrika_goals ORDER BY reaches_30d DESC, goal_name ASC"
            ).fetchall()
        ]

        queries = [
            dict(r)
            for r in conn.execute(
                "SELECT host_id, query_text, impressions, clicks, avg_position, updated_at "
                "FROM web_webmaster_queries ORDER BY impressions DESC, clicks DESC LIMIT 30"
            ).fetchall()
        ]

        meta = {
            str(r["source_key"]): {
                "last_sync_at": r["last_sync_at"],
                "status": r["status"],
                "summary": json.loads(r["summary_json"] or "{}"),
            }
            for r in conn.execute("SELECT source_key, last_sync_at, status, summary_json FROM sync_meta").fetchall()
        }

        catalog_cnt = int(conn.execute("SELECT COUNT(*) FROM site_catalog_items").fetchone()[0])
    finally:
        conn.close()

    total_visits = sum(int(d["visits"]) for d in daily)
    total_users = sum(int(d["users"]) for d in daily)
    total_pageviews = sum(int(d["pageviews"]) for d in daily)
    weighted_bounce = (
        round(sum(float(d["bounce_rate"]) * int(d["visits"]) for d in daily) / total_visits, 1)
        if total_visits > 0
        else 0.0
    )
    weighted_duration = (
        round(sum(float(d["avg_duration_sec"]) * int(d["visits"]) for d in daily) / total_visits, 1)
        if total_visits > 0
        else 0.0
    )
    total_goal_reaches = sum(int(g["reaches_30d"]) for g in goals)
    total_impressions = sum(int(q["impressions"]) for q in queries)
    total_clicks = sum(int(q["clicks"]) for q in queries)

    return {
        "has_metrika_data": bool(daily or goals),
        "has_webmaster_data": bool(queries),
        "kpi": {
            "visits_30d": total_visits,
            "users_30d": total_users,
            "pageviews_30d": total_pageviews,
            "bounce_rate_pct": weighted_bounce,
            "avg_duration_sec": weighted_duration,
            "goal_reaches_30d": total_goal_reaches,
            "webmaster_impressions": total_impressions,
            "webmaster_clicks": total_clicks,
            "catalog_items_count": catalog_cnt,
        },
        "daily": daily,
        "goals": goals,
        "webmaster_queries": queries,
        "sync_meta": meta,
    }
