"""Replay the pilot's hash-matched evidence on the direct Claude and Gemini APIs."""

import argparse
from contextlib import closing
import csv
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from dotenv import load_dotenv
import httpx

from bench.run_single import ROOT, replay
from pipeline.extractor import LLMClient


@dataclass(frozen=True)
class Model:
    provider: str
    key_name: str
    input_rate: int  # Nanodollars per token.
    output_rate: int
    cached_input_rate: int


# Standard text rates on 2026-12-09. Reserve the paid list rate even for free keys.
# https://platform.claude.com/docs/en/about-claude/pricing
# https://aistudio.google.com/docs/pricing
MODELS = {
    "claude-haiku-5-5": Model("anthropic", "ANTHROPIC_API_KEY", 100, 500, 10),
    "claude-sonnet-5-5": Model("anthropic", "ANTHROPIC_API_KEY", 2000, 10000, 100),
    "gemini-3.5-flash-lite": Model("gemini", "GEMINI_API_KEY_FREE", 300, 2500, 30),
    "gemini-4-hydrogen": Model("gemini", "GEMINI_API_KEY_FREE", 1500, 7500, 75),
    "gemini-4-neon": Model("gemini", "GEMINI_API_KEY_PAID", 3000, 15000, 150),
}
_DOLLAR = 10**9
_CEILING = 1_500_000_000
_MAX_OUTPUT = 3072
_MAX_PAYLOAD = 24000
_OVERHEAD_TOKENS = 1024
_CLAUDE = "https://api.anthropic.com/v1/messages"
_GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/"


class Ledger:
    def __init__(self, connection: sqlite3.Connection, prior_cost: int):
        self.db = connection
        self.prior_cost = prior_cost
        self.db.execute("""CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY, model TEXT NOT NULL, video_id TEXT NOT NULL,
            started_at TEXT DEFAULT CURRENT_TIMESTAMP, reserved INTEGER NOT NULL,
            billed INTEGER, list_cost INTEGER, status TEXT NOT NULL,
            response TEXT
        )""")

    def reserve(self, model: str, video_id: str, amount: int) -> int:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            committed = self.db.execute(
                "SELECT COALESCE(SUM(COALESCE(list_cost, reserved)), 0) FROM requests"
            ).fetchone()[0]
            if self.prior_cost + committed + amount > _CEILING:
                raise ValueError("The shared provider benchmark budget would be exceeded")
            cursor = self.db.execute(
                "INSERT INTO requests (model, video_id, reserved, status) VALUES (?, ?, ?, 'dispatched')",
                (model, video_id, amount),
            )
            return cursor.lastrowid

    def finish(self, request_id: int, status: str, details: dict, *, billed=None, list_cost=None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE requests SET status=?, response=?, billed=?, list_cost=? WHERE id=? AND status='dispatched'",
                (status, json.dumps(details), billed, list_cost, request_id),
            )


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def evidence_dirs(pilot: Path) -> dict[str, Path]:
    matched = {}
    for row in _read_csv(pilot / "extraction_scores.csv"):
        if row["model"] != "gpt-6-luna":
            continue
        video_id = row["video_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) or video_id in matched:
            raise ValueError("Expected distinct valid video IDs in the reference scores")
        expected = row["transcript_sha256"], row["ocr_sha256"]
        transcript_name = f"transcript_{video_id}.json"
        ocr_name = f"ocr_results_{video_id}.json"
        candidates = []
        for transcript in (pilot / "evidence" / video_id).rglob(transcript_name):
            ocr = transcript.with_name(ocr_name)
            if ocr.is_file() and expected == tuple(hashlib.sha256(p.read_bytes()).hexdigest() for p in (transcript, ocr)):
                candidates.append(transcript.parent)
        if len(candidates) != 1 or (candidates[0] / f"video_info_{video_id}.json").exists():
            raise ValueError(f"Expected one exact evidence pair without metadata for {video_id}")
        matched[video_id] = candidates[0]
    if len(matched) != 7:
        raise ValueError("Expected all seven reference clips")
    return matched


class DirectClient(LLMClient):
    # Reuse the same JSON-schema generation and parser behavior as the OpenAI arm.
    provider = "openai"

    def __init__(self, model: str, video_id: str, api_key: str, http: httpx.Client, ledger: Ledger):
        self.model = model
        self.video_id = video_id
        self.service = MODELS[model]
        self.api_key = api_key
        self.http = http
        self.ledger = ledger
        self.input_tokens = self.output_tokens = self.n_calls = 0

    def completion_options(self) -> dict:
        return {"max_output_tokens": _MAX_OUTPUT, "effort": "low"}

    def complete(self, system: str, user: str, **options) -> str:
        response_format = options.get("response_format", {})
        schema = response_format.get("json_schema", {}).get("schema")
        url, headers, payload = self._request(system, user, schema, bool(response_format))
        payload_size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        # ceiling: short text/schema requests only. Token-count before dispatch for longer inputs.
        if payload_size > _MAX_PAYLOAD:
            raise ValueError("Direct provider request exceeds the 24,000-byte input limit")
        # Budget one token per body byte plus framing, with a separate output-cap allowance
        # for Gemini thinking. Carry the whole reservation when usage is unknown.
        output_bound = _MAX_OUTPUT if self.service.provider == "anthropic" else 2 * _MAX_OUTPUT
        reserved = (payload_size + _OVERHEAD_TOKENS) * self.service.input_rate + output_bound * self.service.output_rate
        request_id = self.ledger.reserve(self.model, self.video_id, reserved)
        self.n_calls += 1
        started = time.monotonic()
        try:
            response = self.http.post(url, headers=headers, json=payload)
        except httpx.TransportError as exc:
            self.ledger.finish(request_id, "transport_error", {"error_type": type(exc).__name__,
                               "elapsed_seconds": time.monotonic() - started})
            raise RuntimeError(f"Direct provider transport failed ({type(exc).__name__})") from None
        details = {
            "http_status": response.status_code,
            "request_id": response.headers.get("request-id") or response.headers.get("x-request-id"),
            "elapsed_seconds": time.monotonic() - started,
        }
        if not response.is_success:
            try:
                error = response.json().get("error", {})
                code = error.get("type") if self.service.provider == "anthropic" else error.get("status")
                if isinstance(code, str) and re.fullmatch(r"[a-zA-Z_]{1,60}", code):
                    details["error_code"] = code
            except (ValueError, AttributeError):
                pass
            self.ledger.finish(request_id, "http_error", details)
            raise RuntimeError(f"Direct provider request failed (HTTP {response.status_code})")
        try:
            data = response.json()
            prompt, output, cached, thought = self._usage(data)
            list_cost = prompt * self.service.input_rate + output * self.service.output_rate
            billed = list_cost - cached * (self.service.input_rate - self.service.cached_input_rate)
            if self.service.key_name == "GEMINI_API_KEY_FREE":
                billed = 0
            details.update(input_tokens=prompt, output_tokens=output, cached_input_tokens=cached, thinking_tokens=thought)
            self.input_tokens += prompt
            self.output_tokens += output
        except (KeyError, TypeError, ValueError, AttributeError):
            self.ledger.finish(request_id, "missing_usage", details)
            raise RuntimeError("Direct provider response lacks usable token usage") from None
        try:
            text, stop, model_version = self._content(data)
        except (TypeError, AttributeError):
            self.ledger.finish(request_id, "malformed_content", details, billed=billed, list_cost=list_cost)
            raise RuntimeError("Direct provider returned malformed content") from None
        details.update(stop_reason=stop, model_version=model_version)
        self.ledger.finish(request_id, "ok" if text else "incomplete", details, billed=billed, list_cost=list_cost)
        if not text:
            raise ValueError(f"Direct provider did not return complete text ({stop})")
        return text

    def _request(self, system, user, schema, json_output):
        if self.service.provider == "anthropic":
            config = {"effort": "low"}
            if schema is not None:
                # Anthropic's grammar rejects numeric bounds. The Lot validator still
                # enforces positivity after the response is parsed.
                quantity = schema["properties"]["lots"]["items"]["properties"]["num_animals"]
                for alternative in quantity.get("anyOf", []):
                    if alternative.pop("exclusiveMinimum", None) == 0:
                        alternative["description"] = "Número inteiro positivo."
                config["format"] = {"type": "json_schema", "schema": schema}
            return _CLAUDE, {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}, {
                "model": self.model, "system": system, "messages": [{"role": "user", "content": user}],
                "max_tokens": _MAX_OUTPUT, "thinking": {"type": "adaptive"}, "output_config": config,
            }
        config = {"maxOutputTokens": _MAX_OUTPUT, "thinkingConfig": {"thinkingLevel": "LOW"}}
        if json_output:
            config["responseMimeType"] = "application/json"
        if schema is not None:
            config["responseJsonSchema"] = schema
        return f"{_GEMINI}{self.model}:generateContent", {"x-goog-api-key": self.api_key}, {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": config,
        }

    def _usage(self, data: dict) -> tuple[int, int, int, int | None]:
        if self.service.provider == "anthropic":
            usage = data["usage"]
            cached = usage.get("cache_read_input_tokens", 0)
            return usage["input_tokens"] + cached, usage["output_tokens"], cached, None
        usage = data["usageMetadata"]
        output = usage.get("candidatesTokenCount", 0)
        thought = usage.get("thoughtsTokenCount", 0)
        return usage["promptTokenCount"], output + thought, usage.get("cachedContentTokenCount", 0), thought

    def _content(self, data: dict) -> tuple[str, str, str | None]:
        if self.service.provider == "anthropic":
            stop = data.get("stop_reason") or "missing"
            blocks = data.get("content", [])
            text = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
            return (text if stop == "end_turn" else ""), stop, data.get("model")
        candidate = next(iter(data.get("candidates", [])), {})
        stop = candidate.get("finishReason") or "missing"
        parts = candidate.get("content", {}).get("parts", [])
        text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        return (text if stop == "STOP" else ""), stop, data.get("modelVersion")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pilot", type=Path, help="Pilot evidence, scores and prior usage receipts")
    parser.add_argument("--model", action="append", choices=MODELS, required=True)
    parser.add_argument("--video-id", action="append", help="Limit to specific matched clips")
    args = parser.parse_args(argv)
    matches = evidence_dirs(args.pilot)
    video_ids = list(dict.fromkeys(args.video_id or matches))
    if any(video_id not in matches for video_id in video_ids):
        parser.error("Every requested video must belong to the matched reference")
    cost = sum(Decimal(row["estimated_usd"]) for row in _read_csv(args.pilot / "api_usage.csv"))
    load_dotenv(ROOT / ".env")
    models = list(dict.fromkeys(args.model))
    for model in models:
        if not os.environ.get(MODELS[model].key_name):
            parser.error(f"Missing {MODELS[model].key_name}")

    results = args.pilot / "direct-provider-results"
    results.mkdir(exist_ok=True)
    failed = False
    with closing(sqlite3.connect(results / "usage.sqlite3")) as db, httpx.Client(timeout=90) as http:
        ledger = Ledger(db, int(cost * _DOLLAR))
        for model in models:
            service = MODELS[model]
            for video_id in video_ids:
                client = DirectClient(model, video_id, os.environ[service.key_name], http, ledger)
                failed |= bool(replay(video_id, client, matches[video_id], results, backend_identity={
                    "name": service.provider, "credential_tier": service.key_name.removeprefix("GEMINI_API_KEY_").lower()
                    if service.provider == "gemini" else "standard",
                    "adapter_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                }))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
