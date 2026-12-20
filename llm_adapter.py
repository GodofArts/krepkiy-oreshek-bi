"""Универсальный LLM-адаптер для автономной ИИ-CRM (0 сторонних зависимостей, динамический Ollama + облачные API + CPU-only)."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import crm_storage

THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
SUPPORTED_PROVIDERS = ("rules_lite", "ollama", "openai_compat", "anthropic", "gemini")


class LLMError(RuntimeError):
    """Базовая ошибка взаимодействия с LLM."""


@dataclass(frozen=True)
class LLMProfile:
    name: str
    provider: str
    base_url: str = ""
    model: str = ""
    api_key_env: str = ""
    num_ctx: int = 4096
    timeout_sec: int = 90
    id: int | None = None
    is_active: bool = False

    def to_public_dict(self, *, env_file: Path = crm_storage.DEFAULT_ENV_PATH) -> dict[str, Any]:
        key_env = (self.api_key_env or "").strip()
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "api_key_env": key_env,
            "has_api_key": bool(crm_storage.get_secret(key_env, env_file=env_file)) if key_env else True,
            "num_ctx": int(self.num_ctx),
            "timeout_sec": int(self.timeout_sec),
            "is_active": bool(self.is_active),
        }


@dataclass(frozen=True)
class LLMResponse:
    content: str
    provider: str
    model: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_per_sec: float = 0.0
    reasoning: str = ""


def strip_think_tags(text: str) -> tuple[str, str]:
    raw = text or ""
    blocks = [m.strip() for m in THINK_TAG_RE.findall(raw) if m.strip()]
    clean = THINK_TAG_RE.sub("", raw).strip()
    return clean, "\n".join(blocks)


def _validate_base_url(provider: str, url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if provider == "rules_lite":
        return ""
    if not clean:
        if provider == "ollama":
            return "http://127.0.0.1:11434"
        raise ValueError("Укажите корректный http:// или https:// URL сервера модели.")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL должен начинаться с http:// или https://.")
    return clean


def _validate_env_name(env_name: str) -> str:
    clean = (env_name or "").strip()
    if not clean:
        return ""
    if clean.lower().startswith(("sk-", "gsk_", "xai-", "y0__")) or not crm_storage.ENV_NAME_RE.match(clean):
        raise ValueError("Указывайте только ИМЯ переменной окружения (напр. OPENAI_API_KEY), а сам ключ храните в .env.")
    return clean


def list_profiles(db_path: Path = crm_storage.DEFAULT_DB_PATH) -> list[LLMProfile]:
    crm_storage.ensure_crm_schema(db_path)
    conn = crm_storage.open_db(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT id, name, provider, base_url, model, api_key_env, num_ctx, timeout_sec, is_active "
            "FROM crm_llm_profiles ORDER BY is_active DESC, id ASC"
        ).fetchall()
        return [
            LLMProfile(
                id=int(r["id"]),
                name=str(r["name"]),
                provider=str(r["provider"]),
                base_url=str(r["base_url"] or ""),
                model=str(r["model"] or ""),
                api_key_env=str(r["api_key_env"] or ""),
                num_ctx=int(r["num_ctx"] or 4096),
                timeout_sec=int(r["timeout_sec"] or 90),
                is_active=bool(r["is_active"]),
            )
            for r in rows
        ]
    finally:
        conn.close()


def get_active_profile(db_path: Path = crm_storage.DEFAULT_DB_PATH) -> LLMProfile:
    profiles = list_profiles(db_path)
    for p in profiles:
        if p.is_active:
            return p
    return profiles[0] if profiles else LLMProfile(name="Lite / CPU-only", provider="rules_lite", model="deterministic-rules", is_active=True)


def save_profile(
    db_path: Path,
    *,
    name: str,
    provider: str,
    base_url: str = "",
    model: str = "",
    api_key_env: str = "",
    num_ctx: int = 4096,
    timeout_sec: int = 90,
    activate: bool = True,
) -> LLMProfile:
    crm_storage.ensure_crm_schema(db_path)
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Укажите название профиля LLM.")
    clean_prov = (provider or "").strip().lower()
    if clean_prov not in SUPPORTED_PROVIDERS:
        raise ValueError(f"Неподдерживаемый провайдер: {clean_prov}. Доступны: {', '.join(SUPPORTED_PROVIDERS)}")
    clean_url = _validate_base_url(clean_prov, base_url)
    clean_env = _validate_env_name(api_key_env)
    clean_model = (model or "").strip() or ("deterministic-rules" if clean_prov == "rules_lite" else "qwen3.5:4b")
    ctx = max(1024, min(int(num_ctx or 4096), 131072))
    tmo = max(5, min(int(timeout_sec or 90), 300))

    conn = crm_storage.open_db(db_path, readonly=False)
    try:
        with conn:
            if activate:
                conn.execute("UPDATE crm_llm_profiles SET is_active = 0")
            conn.execute(
                """
                INSERT INTO crm_llm_profiles (name, provider, base_url, model, api_key_env, num_ctx, timeout_sec, is_active)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET
                    provider = excluded.provider,
                    base_url = excluded.base_url,
                    model = excluded.model,
                    api_key_env = excluded.api_key_env,
                    num_ctx = excluded.num_ctx,
                    timeout_sec = excluded.timeout_sec,
                    is_active = CASE WHEN excluded.is_active = 1 THEN 1 ELSE crm_llm_profiles.is_active END
                """,
                (clean_name, clean_prov, clean_url, clean_model, clean_env, ctx, tmo, 1 if activate else 0),
            )
    finally:
        conn.close()
    for p in list_profiles(db_path):
        if p.name == clean_name:
            return p
    return get_active_profile(db_path)


def activate_profile(db_path: Path, profile_id: int) -> LLMProfile:
    crm_storage.ensure_crm_schema(db_path)
    conn = crm_storage.open_db(db_path, readonly=False)
    try:
        row = conn.execute("SELECT id FROM crm_llm_profiles WHERE id = ?", (int(profile_id),)).fetchone()
        if not row:
            raise ValueError(f"Профиль LLM #{profile_id} не найден.")
        with conn:
            conn.execute("UPDATE crm_llm_profiles SET is_active = 0")
            conn.execute("UPDATE crm_llm_profiles SET is_active = 1 WHERE id = ?", (int(profile_id),))
    finally:
        conn.close()
    return get_active_profile(db_path)


def list_ollama_models(base_url: str = "http://127.0.0.1:11434", timeout: int = 5) -> dict[str, Any]:
    """Динамически запрашивает список ВСЕХ установленных моделей из Ollama (/api/tags)."""
    url = _validate_base_url("ollama", base_url) + "/api/tags"
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        models = []
        for m in data.get("models") or []:
            size_gb = round(float(m.get("size") or 0) / (1024**3), 2)
            models.append(
                {
                    "name": str(m.get("name", "")),
                    "size_gb": size_gb,
                    "family": str((m.get("details") or {}).get("family", "")),
                    "parameter_size": str((m.get("details") or {}).get("parameter_size", "")),
                }
            )
        return {"ok": True, "base_url": base_url, "models": models}
    except Exception as err:
        return {"ok": False, "base_url": base_url, "models": [], "error": f"{type(err).__name__}: {err}"}


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:300]
        raise LLMError(f"HTTP {e.code}: {body}") from e
    except Exception as e:
        raise LLMError(f"{type(e).__name__}: {e}") from e


def chat_completion(
    profile: LLMProfile,
    messages: list[dict[str, str]],
    *,
    json_schema: dict[str, Any] | None = None,
    temperature: float = 0.0,
    env_file: Path = crm_storage.DEFAULT_ENV_PATH,
) -> LLMResponse:
    """Единый вызов активной модели для любого из 5 провайдеров."""
    if profile.provider == "rules_lite":
        raise LLMError("Активен профиль rules_lite (CPU-only без LLM).")

    t0 = time.perf_counter()
    api_key = crm_storage.get_secret(profile.api_key_env, env_file=env_file) if profile.api_key_env else ""
    if profile.api_key_env and not api_key and profile.provider in ("anthropic", "gemini"):
        raise LLMError(f"Отсутствует ключ {profile.api_key_env} в локальном .env.")

    if profile.provider == "ollama":
        url = _validate_base_url("ollama", profile.base_url) + "/api/chat"
        payload: dict[str, Any] = {
            "model": profile.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {"temperature": temperature, "num_ctx": int(profile.num_ctx)},
        }
        if json_schema is not None:
            payload["format"] = json_schema
        data = _http_post_json(url, payload, {}, int(profile.timeout_sec))
        raw = str((data.get("message") or {}).get("content", ""))
        clean, reasoning = strip_think_tags(raw)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        p_tok = int(data.get("prompt_eval_count") or 0)
        c_tok = int(data.get("eval_count") or 0)
        eval_ns = int(data.get("eval_duration") or 0)
        sec = (eval_ns / 1e9) if eval_ns > 0 else max(latency_ms / 1000.0, 0.001)
        tok_s = round(c_tok / sec, 1) if c_tok > 0 else 0.0
        return LLMResponse(clean, profile.provider, profile.model, latency_ms, p_tok, c_tok, tok_s, reasoning)

    if profile.provider == "openai_compat":
        base = _validate_base_url("openai_compat", profile.base_url)
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        payload = {
            "model": profile.model,
            "messages": messages,
            "temperature": temperature,
        }
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "crm_output", "strict": True, "schema": json_schema},
            }
        data = _http_post_json(url, payload, headers, int(profile.timeout_sec))
        choice = (data.get("choices") or [{}])[0]
        raw = str((choice.get("message") or {}).get("content", ""))
        clean, reasoning = strip_think_tags(raw)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        usage = data.get("usage") or {}
        c_tok = int(usage.get("completion_tokens") or 0)
        tok_s = round(c_tok / max(latency_ms / 1000.0, 0.001), 1) if c_tok > 0 else 0.0
        return LLMResponse(
            clean, profile.provider, profile.model, latency_ms,
            int(usage.get("prompt_tokens") or 0), c_tok, tok_s, reasoning,
        )

    if profile.provider == "anthropic":
        base = _validate_base_url("anthropic", profile.base_url or "https://api.anthropic.com")
        url = f"{base}/v1/messages"
        sys_text = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")
        user_msgs = [m for m in messages if m.get("role") != "system"]
        payload = {
            "model": profile.model,
            "max_tokens": 1024,
            "temperature": temperature,
            "messages": user_msgs,
        }
        if sys_text:
            payload["system"] = sys_text
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        data = _http_post_json(url, payload, headers, int(profile.timeout_sec))
        blocks = data.get("content") or []
        raw = "\n".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
        clean, reasoning = strip_think_tags(raw)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        usage = data.get("usage") or {}
        c_tok = int(usage.get("output_tokens") or 0)
        tok_s = round(c_tok / max(latency_ms / 1000.0, 0.001), 1) if c_tok > 0 else 0.0
        return LLMResponse(
            clean, profile.provider, profile.model, latency_ms,
            int(usage.get("input_tokens") or 0), c_tok, tok_s, reasoning,
        )

    if profile.provider == "gemini":
        base = _validate_base_url("gemini", profile.base_url or "https://generativelanguage.googleapis.com")
        url = f"{base}/v1beta/models/{urllib.parse.quote(profile.model, safe='')}:generateContent"
        prompt_text = "\n\n".join(f"[{m.get('role', 'user')}]\n{m.get('content', '')}" for m in messages)
        payload = {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {"temperature": temperature},
        }
        if json_schema is not None:
            payload["generationConfig"]["responseMimeType"] = "application/json"
        data = _http_post_json(url, payload, {"x-goog-api-key": api_key}, int(profile.timeout_sec))
        cand = (data.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        raw = "\n".join(str(p.get("text", "")) for p in parts)
        clean, reasoning = strip_think_tags(raw)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return LLMResponse(clean, profile.provider, profile.model, latency_ms, 0, 0, 0.0, reasoning)

    raise LLMError(f"Неизвестный провайдер: {profile.provider}")


def _extract_json_obj(text: str) -> dict[str, Any]:
    clean = re.sub(r"^```(?:json)?\s*", "", (text or "").strip(), flags=re.IGNORECASE)
    clean = re.sub(r"\s*```$", "", clean).strip()
    try:
        obj = json.loads(clean)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", clean, flags=re.DOTALL)
    if m:
        obj = json.loads(m.group(0))
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"Не удалось разобрать JSON из ответа модели: {clean[:160]}")


def chat_json_with_repair(
    profile: LLMProfile,
    messages: list[dict[str, str]],
    *,
    json_schema: dict[str, Any],
    max_repair: int = 1,
    env_file: Path = crm_storage.DEFAULT_ENV_PATH,
) -> tuple[dict[str, Any], LLMResponse]:
    """
    Вызывает LLM со строгой плоской JSON-схемой и до `max_repair` шагов авто-ремонта
    (паттерн Qwen/DeepSeek для стабильного structured output на 4B-8B моделях).
    """
    resp = chat_completion(profile, messages, json_schema=json_schema, temperature=0.0, env_file=env_file)
    try:
        return _extract_json_obj(resp.content), resp
    except Exception as first_err:
        if max_repair <= 0:
            raise
        repair_msgs = list(messages) + [
            {"role": "assistant", "content": resp.content[:500]},
            {
                "role": "user",
                "content": f"Предыдущий ответ нарушил JSON-схему ({first_err}). Верни ТОЛЬКО валидный JSON-объект без пояснений.",
            },
        ]
        resp2 = chat_completion(profile, repair_msgs, json_schema=json_schema, temperature=0.0, env_file=env_file)
        return _extract_json_obj(resp2.content), resp2


def test_profile_connection(
    profile: LLMProfile,
    *,
    env_file: Path = crm_storage.DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    if profile.provider == "rules_lite":
        return {
            "ok": True,
            "provider": "rules_lite",
            "model": profile.model,
            "latency_ms": 1,
            "reply": "Режим Lite / CPU-only активен (работает 100% без GPU).",
        }
    try:
        resp = chat_completion(
            profile,
            [
                {"role": "system", "content": "Ответь ровно одним словом: OK"},
                {"role": "user", "content": "Проверка связи"},
            ],
            temperature=0.0,
            env_file=env_file,
        )
        return {
            "ok": True,
            "provider": resp.provider,
            "model": resp.model,
            "latency_ms": resp.latency_ms,
            "tokens_per_sec": resp.tokens_per_sec,
            "reply": resp.content[:120],
        }
    except Exception as err:
        return {
            "ok": False,
            "provider": profile.provider,
            "model": profile.model,
            "error": str(err),
        }
