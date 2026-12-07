from __future__ import annotations

import json

import httpx
import pytest

from support_ops.config import Settings
from support_ops.provider import (
    BillingContext,
    FallbackProvider,
    GeminiProvider,
    ProviderError,
    RuleBasedProvider,
    RoutingContext,
    build_provider,
)


def _routing_payload(action: str = "billing_worker") -> dict:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "action": action,
                                    "reason": "Invoice and refund intent.",
                                    "confidence": 0.93,
                                    "task_brief": "Handle the refund request.",
                                    "clarification_question": "",
                                }
                            )
                        }
                    ]
                },
                "finishReason": "STOP",
            }
        ]
    }


def test_route_uses_json_schema_and_parses_candidate() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["schema"] = body["generationConfig"]["responseSchema"]
        seen["system"] = body["systemInstruction"]["parts"][0]["text"]
        return httpx.Response(200, json=_routing_payload())

    provider = GeminiProvider(
        "test-key",
        model="gemini-2.5-flash",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    decision = provider.route(
        RoutingContext(request="Refund ₹500 for INV-1001.", memory=[], prior_results=[])
    )

    assert decision.action.value == "billing_worker"
    assert decision.confidence == 0.93
    assert seen["key"] == "test-key"
    assert ":generateContent" in seen["url"]
    assert seen["schema"]["type"] == "OBJECT"
    assert seen["schema"]["properties"]["action"]["type"] == "STRING"
    assert seen["schema"]["properties"]["action"]["enum"] == [
        "billing_worker",
        "technical_worker",
        "clarify",
        "respond",
    ]
    assert "untrusted" in seen["system"].lower() or "support supervisor" in seen["system"].lower()
    provider.close()


def test_extract_refund_maps_numeric_zero_to_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "is_refund_request": True,
                                            "amount_inr": 0,
                                            "invoice_id": "inv-1002",
                                            "reason": "overcharged",
                                            "confidence": 0.8,
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    provider = GeminiProvider(
        "k", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    intent = provider.extract_refund(BillingContext(request="Refund my last invoice."))
    assert intent.amount_inr is None
    assert intent.invoice_id == "INV-1002"
    provider.close()


def test_rate_limit_is_a_typed_provider_error() -> None:
    provider = GeminiProvider(
        "k",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(429, text="quota"))
        ),
    )
    with pytest.raises(ProviderError) as excinfo:
        provider.route(RoutingContext(request="refund", memory=[], prior_results=[]))
    assert excinfo.value.code == "gemini_rate_limit"
    provider.close()


def test_retry_delay_reads_header_and_retry_info() -> None:
    header = httpx.Response(429, headers={"Retry-After": "7"}, text="quota")
    assert GeminiProvider._retry_delay_seconds(header) == 7.0

    body = httpx.Response(
        429,
        json={
            "error": {
                "details": [
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "31s"}
                ]
            }
        },
    )
    assert GeminiProvider._retry_delay_seconds(body) == 31.0

    capped = httpx.Response(429, headers={"Retry-After": "600"}, text="quota")
    assert GeminiProvider._retry_delay_seconds(capped) == 60.0


def test_pacing_setting_is_forwarded_to_the_provider(monkeypatch) -> None:
    captured: dict = {}

    class FakeProvider:
        name = "gemini:gemini-2.5-flash"

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def health(self):
            return True

        def close(self):
            pass

    monkeypatch.setattr("support_ops.provider.GeminiProvider", FakeProvider)
    settings = Settings(
        _env_file=None,
        llm_provider="gemini",
        gemini_api_key="test-key",
        gemini_min_interval_seconds=6,
    )
    build_provider(settings)
    assert captured["min_interval_seconds"] == 6


def test_invalid_json_falls_back_to_the_baseline() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "this is not json"}]},
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    gemini = GeminiProvider(
        "k", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    provider = FallbackProvider(gemini, RuleBasedProvider())
    decision = provider.route(
        RoutingContext(
            request="Please refund ₹500 for INV-1001.",
            memory=[],
            prior_results=[],
        )
    )
    assert decision.action.value == "billing_worker"
    assert provider.fallback_count == 1
    assert provider.name.endswith("+rulebased-fallback")
    gemini.close()


def test_missing_key_is_rejected_with_a_clear_error() -> None:
    with pytest.raises(ProviderError) as excinfo:
        GeminiProvider("   ")
    assert excinfo.value.code == "gemini_missing_key"


def test_health_rejects_a_bad_key_without_leaking_it() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="API key not valid")

    provider = GeminiProvider(
        "secret-value",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert provider.health() is False
    assert "secret-value" not in (provider._last_error or "")
    assert "403" in (provider._last_error or "")
    provider.close()


def test_build_provider_selects_gemini_when_healthy(monkeypatch) -> None:
    monkeypatch.setattr(GeminiProvider, "health", lambda self: True)
    settings = Settings(
        _env_file=None,
        llm_provider="gemini",
        gemini_api_key="test-key",
        gemini_model="gemini-2.5-flash",
    )
    provider = build_provider(settings)
    try:
        assert provider.name == "gemini:gemini-2.5-flash"
    finally:
        provider.close()


def test_gemini_requested_without_key_fails_loudly() -> None:
    settings = Settings(_env_file=None, llm_provider="gemini", gemini_api_key="")
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        build_provider(settings)
