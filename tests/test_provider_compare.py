import json
import sqlite3

import httpx
import pytest

from bench.provider_compare import DirectClient, Ledger, _CEILING


@pytest.mark.parametrize(
    ("model", "host", "header", "result", "expected_output", "expected_list", "expected_bill"),
    [
        (
            "claude-sonnet-5-5", "api.anthropic.com", "x-api-key",
            {"usage": {"input_tokens": 100, "output_tokens": 20},
             "stop_reason": "end_turn", "content": [{"type": "thinking"}, {"type": "text", "text": "{}"}]},
            20, 400_000, 400_000,
        ),
        (
            "gemini-3.5-flash-lite", "generativelanguage.googleapis.com", "x-goog-api-key",
            {"usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20, "thoughtsTokenCount": 7},
             "candidates": [{"finishReason": "STOP", "content": {"parts": [{"thought": True, "text": "hidden"},
                                                                            {"text": "{}"}]}}]},
            27, 97_500, 0,
        ),
        (
            "gemini-4-neon", "generativelanguage.googleapis.com", "x-goog-api-key",
            {"usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 30,
                               "candidatesTokenCount": 20, "thoughtsTokenCount": 7},
             "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}]},
            27, 705_000, 619_500,
        ),
    ],
)
def test_direct_request_uses_schema_and_preserves_usage_receipt(
    tmp_path, model, host, header, result, expected_output, expected_list, expected_bill,
):
    database = tmp_path / "usage.sqlite3"
    db = sqlite3.connect(database)
    ledger = Ledger(db, 0)

    def provider(request):
        assert request.url.host == host
        assert request.headers[header] == "test-key"
        assert not request.url.query
        # A separate connection can already see a committed reservation.
        with sqlite3.connect(database) as observer:
            assert observer.execute("SELECT status FROM requests").fetchone() == ("dispatched",)
        body = json.loads(request.content)
        if model.startswith("claude"):
            schema = body["output_config"]["format"]["schema"]
        else:
            schema = body["generationConfig"]["responseJsonSchema"]
        assert "lot_number" in schema["properties"]["lots"]["items"]["required"]
        return httpx.Response(200, json=result)

    try:
        with httpx.Client(transport=httpx.MockTransport(provider)) as http:
            client = DirectClient(model, "C0QdqdVPPPQ", "test-key", http, ledger)
            assert client.complete_lots("prompt", "evidence") == "{}"
        status, billed, list_cost, details = db.execute("SELECT status, billed, list_cost, response FROM requests").fetchone()
        assert (status, billed, list_cost) == ("ok", expected_bill, expected_list)
        assert json.loads(details)["output_tokens"] == expected_output
        assert (client.n_calls, client.input_tokens, client.output_tokens) == (1, 100, expected_output)
    finally:
        db.close()


def test_failed_request_reservation_survives_restart(tmp_path):
    database = tmp_path / "usage.sqlite3"

    def provider(request):
        return httpx.Response(429, json={"error": "test-key"})

    db = sqlite3.connect(database)
    try:
        with httpx.Client(transport=httpx.MockTransport(provider)) as http:
            client = DirectClient("gemini-4-neon", "C0QdqdVPPPQ", "test-key", http, Ledger(db, 0))
            with pytest.raises(RuntimeError, match="HTTP 429"):
                client.complete("prompt", "evidence")
    finally:
        db.close()

    db = sqlite3.connect(database)
    try:
        reserved, status, detail = db.execute("SELECT reserved, status, response FROM requests").fetchone()
        assert status == "http_error"
        assert "test-key" not in detail
        with pytest.raises(ValueError, match="benchmark budget"):
            Ledger(db, _CEILING - reserved).reserve("claude-haiku-5-5", "C0QdqdVPPPQ", 1)
    finally:
        db.close()
