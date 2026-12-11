from __future__ import annotations

from typing import Any

import httpx

from app.config.settings import settings
from app.utils.http import AppError, fail


async def infer(
    options: dict[str, Any],
    messages: list[dict[str, Any]],
    json_mode: bool = False,
    response_schema: dict[str, Any] | None = None,
) -> str:
    provider = options.get("provider")
    model = options.get("model")
    api_key = options.get("apiKey")
    if (
        provider not in ("openai", "ollama")
        or not isinstance(model, str)
        or not model.strip()
        or len(model) > 120
    ):
        fail(400, "Choose a provider and enter its model name.")

    cloud = provider == "openai"
    key = api_key or settings.ai.openai_api_key
    if cloud and not key:
        fail(422, "Enter an API key in Settings or set OPENAI_API_KEY on the server.")

    endpoint = settings.ai.openai_base_url if cloud else settings.ai.ollama_url
    body: dict[str, Any] = {
        "model": model.strip(),
        "messages": messages,
        "stream": False,
    }
    if json_mode:
        if cloud:
            body["response_format"] = {"type": "json_object"}
        else:
            schema = response_schema or options.get("responseSchema")
            body["format"] = schema if isinstance(schema, dict) else "json"

    headers = {"Content-Type": "application/json"}
    if cloud:
        headers["Authorization"] = f"Bearer {key}"

    target_url = endpoint + ("/chat/completions" if cloud else "/api/chat")
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(target_url, headers=headers, json=body)
    except httpx.TimeoutException:
        fail(504, "The model provider timed out. Check the service and retry.")
    except httpx.HTTPError:
        fail(
            503,
            "Cannot reach the model provider. Check its address and that the service is running.",
        )

    if not response.is_success:
        model_missing = False
        try:
            err_payload = response.json()
            raw_msg = (
                err_payload.get("error", {}).get("message")
                if isinstance(err_payload.get("error"), dict)
                else err_payload.get("error")
            )
            if isinstance(raw_msg, str):
                normalized = raw_msg.lower()
                model_missing = (
                    not cloud
                    and "model" in normalized
                    and ("not found" in normalized or "does not exist" in normalized)
                )
        except Exception:
            pass
        if model_missing:
            fail(
                422,
                "The selected Ollama model is no longer available. Refresh installed models and select a tag.",
            )
        fail(
            502,
            f"Model provider returned HTTP {response.status_code}. Check credentials, model availability and quota.",
        )

    result = response.json()
    if cloud:
        choices = result.get("choices") or []
        answer = (
            choices[0].get("message", {}).get("content")
            if choices and isinstance(choices[0], dict)
            else None
        )
    else:
        answer = (
            result.get("message", {}).get("content")
            if isinstance(result.get("message"), dict)
            else None
        )
    if not isinstance(answer, str) or not answer.strip():
        fail(502, "Provider returned no text.")
    return answer[:32000]


async def list_ollama_models(timeout_seconds: float = 2.5) -> list[str]:
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.get(f"{settings.ai.ollama_url}/api/tags")
    except httpx.TimeoutException:
        fail(504, "Timed out while checking Ollama. Check the service and retry.")
    except httpx.HTTPError:
        fail(503, "Cannot reach Ollama. Check OLLAMA_URL and that Ollama is running.")

    if not response.is_success:
        fail(
            502,
            f"Ollama returned HTTP {response.status_code} while listing installed models.",
        )
    try:
        payload = response.json()
    except ValueError:
        fail(502, "Ollama returned an invalid installed-model list.")
    raw_models = payload.get("models") if isinstance(payload, dict) else None
    if raw_models is None:
        raw_models = []
    if not isinstance(raw_models, list):
        fail(502, "Ollama returned an invalid installed-model list.")
    return [
        tag
        for item in raw_models
        if isinstance(item, dict)
        for tag in [item.get("name") or item.get("model")]
        if isinstance(tag, str) and tag
    ]


async def check_ollama_status(timeout_seconds: float = 2.5) -> dict[str, Any]:
    try:
        models = await list_ollama_models(timeout_seconds)
        return {"reachable": True, "models": models, "error": None}
    except AppError as exc:
        return {
            "reachable": False,
            "models": [],
            "error": exc.message,
        }


def default_cloud_model() -> str:
    """Return the default cloud model identifier matching OPENAI_BASE_URL."""
    base_url = settings.ai.openai_base_url.lower()
    if "googleapis.com" in base_url:
        return "gemini-3.5-flash-lite"
    return "gpt-4o-mini"


def default_ai_config() -> tuple[str, str]:
    """Return (provider, model) defaults for newly created projects."""
    if settings.ai.openai_api_key:
        return ("openai", default_cloud_model())
    return ("ollama", "llama3.2")


def check_openai_status() -> dict[str, Any]:
    return {
        "baseUrl": settings.ai.openai_base_url,
        "hasServerKey": bool(settings.ai.openai_api_key),
        "defaultModel": default_cloud_model(),
    }


async def get_ai_status() -> dict[str, Any]:
    return {
        "ollama": await check_ollama_status(),
        "openai": check_openai_status(),
    }
