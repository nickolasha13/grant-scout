import json
import re
import ssl
from urllib.parse import urlsplit

import certifi
import httpx
from pydantic import BaseModel, ValidationError

from .models import LLMSettings


class ModelError(ValueError):
    def __init__(self, message, *, usage=None, reason=None):
        super().__init__(message)
        self.usage = usage or {}
        self.reason = reason


async def ollama_metadata(http, settings):
    try:
        response = await http.post(settings.ollama_url + "/api/show", json={"model": settings.model}, timeout=8)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        if settings.ollama_thinking != "auto":
            raise ModelError("Не вдалося перевірити режим thinking моделі.")
        return {}


def model_size_billions(metadata, model):
    size = (metadata.get("details") or {}).get("parameter_size") or model
    match = re.search(r"(?<![0-9.])(\d+(?:\.\d+)?)B\b", str(size), re.I)
    return float(match[1]) if match else 0


def choose_thinking(settings, metadata, size):
    controls = metadata.get("thinking") or {}
    values = controls.get("values", [])
    capable = "thinking" in (metadata.get("capabilities") or [])
    if settings.ollama_thinking == "off":
        if False in values or (capable and not values):
            return False
        if values:
            raise ModelError("Ця модель не дозволяє вимкнути thinking.")
        return None

    enable = settings.ollama_thinking == "on" or size >= 20
    if enable:
        if True in values:
            return True
        default = controls.get("default")
        levels = ("low", "medium", default, "high", "xhigh")
        if settings.ollama_thinking == "on":
            levels = (default, *levels)
        for level in levels:
            if isinstance(level, str) and level in values:
                return level
        if capable and not values:
            return True
        if settings.ollama_thinking == "on":
            raise ModelError("Модель не повідомляє про підтримку thinking.")
    if False in values or (capable and not values):
        return False
    if "low" in values:
        return "low"
    return None


async def ollama_thinking(http, settings):
    metadata = await ollama_metadata(http, settings)
    return choose_thinking(settings, metadata, model_size_billions(metadata, settings.model))


def ollama_output_limits(settings, size, reasoning, instruction, prompt):
    if not settings.ollama_output_auto:
        return settings.max_output_tokens, settings.max_output_tokens
    if reasoning:
        target, retry_ceiling = (12288, 24576) if size >= 20 else (8192, 16384)
    else:
        target, retry_ceiling = (3072, 8192) if size < 9 else (4096, 8192)
    # Ollama accepts a generation limit rather than separate JSON and thinking budgets.
    # Keep room in num_ctx for the prompt, schema, and chat template. Tokenization varies.
    input_bytes = len(instruction.encode("utf-8")) + len(prompt.encode("utf-8"))
    input_reserve = max(2048, (input_bytes + 2) // 3 + 512)
    available = max(128, settings.context_tokens - input_reserve)
    return min(target, available), min(retry_ceiling, available)


def ollama_request_timeout(settings, limit, reasoning):
    if settings.ollama_output_auto and reasoning:
        return max(settings.timeout_seconds, min(900, 30 + (limit + 19) // 20))
    return settings.timeout_seconds


def client(**kwargs):
    return httpx.AsyncClient(verify=ssl.create_default_context(cafile=certifi.where()), **kwargs)


def transport_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return {
            401: "Ключ API не прийнято (401). Перевірте ключ і провайдера.",
            403: "Провайдер відмовив у доступі (403). Перевірте права моделі.",
            404: "Модель або endpoint не знайдено (404). Перевірте назву та адресу.",
            429: "Досягнуто ліміту запитів або балансу (429).",
        }.get(code, f"Сервіс повернув HTTP {code}. Перевірте модель та параметри підключення.")
    if isinstance(exc, httpx.TimeoutException):
        return "Час очікування минув. Спробуйте меншу модель або збільште timeout у налаштуваннях."
    return "Немає з'єднання із сервісом. Перевірте адресу, мережу та чи запущено Ollama."


def require_key(settings: LLMSettings, key: str):
    local = urlsplit(settings.base_url).hostname in {"localhost", "127.0.0.1", "::1"}
    if settings.mode == "api" and not key and not (settings.provider == "compatible" and local):
        raise ModelError("Додайте API-ключ у налаштуваннях або задайте змінну середовища.")


def strict_schema(schema: dict) -> dict:
    schema = json.loads(json.dumps(schema))
    def walk(obj):
        if not isinstance(obj, dict):
            return
        obj.pop("default", None)
        if obj.get("type") == "object":
            obj["additionalProperties"] = False
            obj["required"] = list(obj.get("properties", {}))
        for value in obj.values():
            if isinstance(value, dict):
                walk(value)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
    walk(schema)
    return schema


def parse_json(text: str, schema: type[BaseModel]):
    # Some local models wrap valid JSON in a markdown fence or a thinking block.
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        raise ModelError("Модель повернула неповну або невалідну картку JSON. Збільште ліміт виходу або виберіть іншу модель. Дані не збережено.") from exc


async def complete_json(settings: LLMSettings, key: str, system: str, prompt: str, schema: type[BaseModel]):
    if not settings.model.strip():
        raise ModelError("Спочатку виберіть модель у налаштуваннях.")
    require_key(settings, key)
    definition = strict_schema(schema.model_json_schema())
    instruction = system + "\nПоверни лише JSON за цією схемою:\n" + json.dumps(definition, ensure_ascii=False)
    messages = [{"role": "system", "content": instruction}, {"role": "user", "content": prompt}]
    headers = {}
    if settings.mode == "ollama":
        url = settings.ollama_url + "/api/chat"
        payload = {"model": settings.model, "messages": messages, "format": definition, "stream": False,
                   "options": {"num_ctx": settings.context_tokens, "num_predict": settings.max_output_tokens, "temperature": 0}}
    elif settings.provider == "anthropic":
        url = settings.base_url + "/messages"
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        payload = {"model": settings.model, "system": instruction, "messages": messages[1:], "max_tokens": settings.max_output_tokens}
    elif settings.provider == "openai":
        url = settings.base_url + "/responses"
        headers = {"Authorization": f"Bearer {key}"}
        payload = {"model": settings.model, "instructions": instruction, "input": prompt,
                   "max_output_tokens": settings.max_output_tokens, "store": False,
                   "text": {"format": {"type": "json_schema", "name": "grant_scout_result", "strict": True, "schema": strict_schema(definition)}}}
    else:
        url = settings.base_url + "/chat/completions"
        if key:
            headers = {"Authorization": f"Bearer {key}"}
        payload = {"model": settings.model, "messages": messages, "stream": False,
                   "max_tokens": settings.max_output_tokens, "response_format": {"type": "json_object"}}
    usage = {}
    try:
        async with client(timeout=httpx.Timeout(settings.timeout_seconds, connect=8)) as http:
            if settings.mode == "ollama":
                metadata = await ollama_metadata(http, settings)
                size = model_size_billions(metadata, settings.model)
                thinking = choose_thinking(settings, metadata, size)
                if thinking is not None:
                    payload["think"] = thinking
                reasoning = bool(thinking) or (thinking is None and bool(metadata.get("thinking")))
                initial, retry_ceiling = ollama_output_limits(settings, size, reasoning, instruction, prompt)
                retry_limit = min(initial * 2, retry_ceiling)
                budgets = (initial, retry_limit) if retry_limit > initial else (initial,)
                usage = {"input_tokens": 0, "output_tokens": 0, "generation_limits": [], "thinking": thinking}
                for limit in budgets:
                    payload["options"]["num_predict"] = limit
                    usage["generation_limits"].append(limit)
                    timeout = ollama_request_timeout(settings, limit, reasoning)
                    response = await http.post(url, json=payload, headers=headers,
                                               timeout=httpx.Timeout(timeout, connect=8))
                    response.raise_for_status()
                    data = response.json()
                    usage["input_tokens"] += data.get("prompt_eval_count", 0)
                    usage["output_tokens"] += data.get("eval_count", 0)
                    if data.get("done_reason") != "length":
                        break
            else:
                response = await http.post(url, json=payload, headers=headers)
                response.raise_for_status()
                data = response.json()
    except httpx.HTTPError as exc:
        raise ModelError(transport_error(exc), usage=usage) from exc
    except ModelError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise ModelError("Сервіс повернув відповідь невідомого формату.", usage=usage) from exc

    if settings.mode != "ollama":
        raw_usage = data.get("usage", {})
        usage = {"input_tokens": raw_usage.get("input_tokens", raw_usage.get("prompt_tokens", 0)),
                 "output_tokens": raw_usage.get("output_tokens", raw_usage.get("completion_tokens", 0))}
    try:
        if settings.mode == "ollama":
            if data.get("done_reason") == "length":
                raise ModelError("Модель вичерпала ліміт виходу. Перевірте thinking та ліміт токенів у налаштуваннях.", reason="output_limit")
            text = data["message"]["content"]
        elif settings.provider == "anthropic":
            if data.get("stop_reason") == "max_tokens":
                raise ModelError("Модель вичерпала ліміт виходу. Збільште його в налаштуваннях.")
            text = "".join(p.get("text", "") for p in data["content"] if p.get("type") == "text")
            usage = data.get("usage", {})
        elif settings.provider == "openai":
            if data.get("status") == "incomplete":
                raise ModelError("Неповна відповідь API. Перевірте ліміт виходу.")
            text = "".join(c.get("text", "") for o in data.get("output", []) for c in o.get("content", []) if c.get("type") == "output_text")
            usage = data.get("usage", {})
        else:
            if data["choices"][0].get("finish_reason") == "length":
                raise ModelError("Модель вичерпала ліміт виходу. Збільште його в налаштуваннях.")
            text = data["choices"][0]["message"]["content"]
            raw = data.get("usage", {})
            usage = {"input_tokens": raw.get("prompt_tokens", 0), "output_tokens": raw.get("completion_tokens", 0)}
        if not isinstance(text, str) or not text.strip():
            raise ModelError("Модель не повернула JSON: можлива відмова або весь ліміт витрачено на thinking.")
        result = parse_json(text, schema)
    except (KeyError, TypeError, IndexError) as exc:
        raise ModelError("Відповідь не відповідає формату вибраного провайдера.") from exc
    except ModelError as exc:
        exc.usage = usage
        raise
    if settings.mode != "ollama":
        usage = {key: usage.get(key, 0) for key in ("input_tokens", "output_tokens")}
    return result, usage


async def ollama_models(base_url: str):
    try:
        async with client(timeout=5) as http:
            response = await http.get(base_url + "/api/tags")
            response.raise_for_status()
            models = response.json()["models"]
        return [{"name": m["name"], "size": m.get("size", 0), "details": m.get("details", {}), "modified_at": m.get("modified_at")} for m in models]
    except httpx.HTTPError as exc:
        raise ModelError(transport_error(exc)) from exc
    except (KeyError, ValueError, TypeError) as exc:
        raise ModelError("Ця адреса не повертає список моделей Ollama.") from exc
