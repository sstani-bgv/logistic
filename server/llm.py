import asyncio
import json
import logging
import os

import httpx

log = logging.getLogger("llm")
TRANSPORT = None
USAGE_HOOK = None
RETRY_DELAY = 1.0


class LLMError(RuntimeError):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


DEAD_MODEL = {401, 402, 403, 404}


def cfg():
    e = os.environ
    return {
        "base_url": e.get("LLM_BASE_URL", "http://127.0.0.1:8011/v1").rstrip("/"),
        "model": e.get("LLM_MODEL", "codex"),
        "key": e.get("LLM_API_KEY", ""),
        "json_mode": e.get("LLM_JSON_MODE", "json_object"),
        "timeout": float(e.get("LLM_TIMEOUT", "90")),
        "temperature": float(e.get("LLM_TEMPERATURE", "0.3")),
        "rub_in": float(e.get("LLM_RUB_PER_1K_IN", "0")),
        "rub_out": float(e.get("LLM_RUB_PER_1K_OUT", "0")),
    }


def fast():
    m = os.environ.get("LLM_FAST_MODEL", "").strip()
    return {"model": m, "timeout": 25.0} if m else {}


def fallback_model():
    return os.environ.get("LLM_FALLBACK_MODEL", "").strip()


async def complete(prompt, schema, **over):
    c = {**cfg(), **over}
    url = f"{c['base_url']}/chat/completions"
    headers = {"Authorization": f"Bearer {c['key']}"} if c["key"] else {}
    try:
        data = await post(url, payload(prompt, schema, c), headers, c["timeout"])
    except LLMError as e:
        fb = fallback_model()
        if not fb or fb == c["model"] or not (e.status in DEAD_MODEL or "Failed to get model" in str(e)):
            raise
        log.warning("LLM %s недоступна (%s), пробую запасную %s", c["model"], e, fb)
        c = {**c, "model": fb}
        data = await post(url, payload(prompt, schema, c), headers, c["timeout"])
    try:
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        raise LLMError(f"Неожиданный ответ LLM: {str(data)[:300]}")
    if isinstance(data.get("usage"), dict):
        u = data["usage"]
        pin, pout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        rub = round(pin / 1000 * c["rub_in"] + pout / 1000 * c["rub_out"], 4)
        log.info("LLM %s: %s → %s токенов, %.2f ₽", c["model"], pin, pout, rub)
        if USAGE_HOOK:
            USAGE_HOOK(c["model"], pin, pout, rub)
    return check(normalize(parse(text), schema), schema)


def payload(prompt, schema, c):
    system = "Отвечай строго одним JSON-объектом, без пояснений и markdown."
    if c["json_mode"] == "json_schema":
        fmt = {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}}
    else:
        fmt = {"type": "json_object"}
        system += " JSON должен соответствовать схеме:\n" + json.dumps(schema, ensure_ascii=False)
    return {"model": c["model"], "temperature": c["temperature"], "response_format": fmt,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}


async def post(url, body, headers, timeout):
    last = None
    async with httpx.AsyncClient(timeout=timeout, transport=TRANSPORT) as client:
        for attempt in range(2):
            try:
                r = await client.post(url, json=body, headers=headers)
            except httpx.TimeoutException:
                last = LLMError(f"LLM не ответила за {timeout:.0f} с")
            except httpx.TransportError as e:
                last = LLMError(f"LLM недоступна ({url}): {e}")
            else:
                if r.status_code < 400:
                    try:
                        return r.json()
                    except ValueError:
                        raise LLMError(f"LLM вернула не JSON: {r.text[:200]}")
                last = LLMError(f"LLM HTTP {r.status_code}: {r.text[:300]}", r.status_code)
                if r.status_code != 429 and r.status_code < 500:
                    raise last
            if attempt == 0:
                await asyncio.sleep(RETRY_DELAY)
    raise last


def parse(text):
    if text.startswith("```"):
        text = text.strip("`").strip().removeprefix("json").strip()
    try:
        res = json.loads(text)
    except json.JSONDecodeError:
        raise LLMError(f"LLM вернула невалидный JSON: {text[:200]}")
    if not isinstance(res, dict):
        raise LLMError(f"LLM вернула не объект: {text[:200]}")
    return res


def normalize(v, schema):
    if isinstance(v, dict) and "properties" in schema:
        for k, sub in schema["properties"].items():
            t = sub.get("type")
            if k not in v and isinstance(t, list) and "null" in t:
                v[k] = None
            elif k in v:
                normalize(v[k], sub)
    return v


PY = {"string": str, "object": dict, "boolean": bool, "null": type(None), "array": list, "number": (int, float)}


def _is(v, t):
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    return t in PY and isinstance(v, PY[t])


def check(v, schema, path="$"):
    types = schema.get("type")
    types = types if isinstance(types, list) else [types] if types else []
    if types and not any(_is(v, t) for t in types):
        raise LLMError(f"Ответ LLM не по схеме: {path} — ожидался {'/'.join(types)}, получено {v!r}"[:250])
    if "enum" in schema and v not in schema["enum"]:
        raise LLMError(f"Ответ LLM не по схеме: {path} = {v!r}, допустимо {schema['enum']}")
    if isinstance(v, dict) and "properties" in schema:
        for k in schema.get("required", []):
            if k not in v:
                raise LLMError(f"Ответ LLM не по схеме: нет поля {path}.{k}")
        for k, sub in schema["properties"].items():
            if k in v:
                check(v[k], sub, f"{path}.{k}")
        if schema.get("additionalProperties") is False:
            for k in [k for k in v if k not in schema["properties"]]:
                v.pop(k)
    return v
