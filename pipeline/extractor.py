import hashlib
import json
import os
import re
import statistics
from pathlib import Path

from pydantic import ValidationError

from models.lot import Lot, coerce_price_value, lot_number_sort_key, price_to_cents
from pipeline.aggregator import Window
from pipeline.board_evidence import (
    apply_stamped_sales, collect_boards, filter_unmarked_lot_ids,
    finalize_board_evidence, group_offerings, offering_key,
)
from pipeline.checkpoint import write_json
from pipeline.settlement import reconcile_settlements

# Number of windows from the start to scan for auction metadata
_METADATA_WINDOWS = 3


_DEFAULT_MODELS = {
    "openai": "gpt-6-luna",
    "openrouter": "google/gemini-2.5-flash-lite",
}


class LLMClient:
    def __init__(self, provider: str, model: str | None = None, *, reasoning_effort: str | None = None):
        self.provider = provider
        provider_default = default_model(provider)
        self.model = model or provider_default
        self.reasoning_effort = reasoning_effort
        # Running token-usage counters. Callers can read these after
        # processing (e.g. to estimate $ cost from published per-token prices).
        self.input_tokens = 0
        self.output_tokens = 0
        self.n_calls = 0

        if provider == "openai":
            import openai
            self._client = openai.OpenAI()

        elif provider == "openrouter":
            import openai
            api_key = os.environ.get("OPENROUTER_API_KEY")
            if not api_key:
                raise EnvironmentError("OPENROUTER_API_KEY environment variable is not set.")
            self._client = openai.OpenAI(
                api_key=api_key,
                base_url="https://openrouter.ai/api/v1",
            )

    def complete_lots(self, system: str, user: str) -> str:
        if self.provider != "openai":
            return self.complete(system, user)
        schema = Lot.model_json_schema()
        for field in ("offering_index", "bid_received"):
            schema["properties"].pop(field)
        for field_schema in schema["properties"].values():
            field_schema.pop("default", None)
        schema["required"] = list(schema["properties"])
        schema["additionalProperties"] = False
        return self.complete(
            system + '\nNesta chamada, retorne o array dentro de um objeto {"lots": [...]} conforme o esquema.',
            user,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "lot_window",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"lots": {"type": "array", "items": schema}},
                        "required": ["lots"],
                        "additionalProperties": False,
                    },
                },
            },
        )

    def complete_settlements(self, system: str, user: str) -> str:
        options = {"response_format": {"type": "json_object"}} if self.provider == "openai" else {}
        return self.complete(system, user, **options)

    def complete(self, system: str, user: str, max_retries: int = 3, **request_options) -> str:
        import time as _time

        # openai and openrouter share the same SDK interface.
        for attempt in range(max_retries + 1):
            try:
                resp = self._client.chat.completions.create(
                    model=self.model,
                    **self.completion_options(),
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    **request_options,
                )
                # Track usage — both providers return `usage` in the response.
                # Missing usage (rare) → count the call but no token delta.
                self.n_calls += 1
                if resp.usage is not None:
                    self.input_tokens += resp.usage.prompt_tokens or 0
                    self.output_tokens += resp.usage.completion_tokens or 0
                choice = resp.choices[0]
                if choice.finish_reason != "stop" or getattr(choice.message, "refusal", None):
                    raise ValueError(f"LLM did not provide a complete response ({choice.finish_reason})")
                if not choice.message.content:
                    raise ValueError("LLM response has no text")
                return choice.message.content
            except Exception as e:
                if "429" in str(e) and attempt < max_retries:
                    wait = 2 ** attempt * 5  # 5s, 10s, 20s
                    print(f"    Rate limited, retrying in {wait}s...")
                    _time.sleep(wait)
                    continue
                raise

    def completion_options(self) -> dict:
        if self.provider == "openai" and (self.model == "gpt-6-luna" or self.reasoning_effort):
            # This cap includes reasoning tokens and visible output.
            return {"max_completion_tokens": 8192, "reasoning_effort": self.reasoning_effort or "medium"}
        if self.provider == "openai":
            return {"max_completion_tokens": 4096}
        return {"max_tokens": 4096}


# Heuristic for catching runaway hallucinations in a single window.
# Real 10-minute auction segments rarely produce more than ~10 new lots.
# When the LLM returns more, it's almost always inventing sequential entries.
_MAX_NEW_LOTS_PER_WINDOW = 12


def extract_lots(
    windows: list[Window],
    client: LLMClient,
    prompt_path: Path,
    output_path: Path,
    verify_prompt_path: Path | None = None,
    settlement_prompt_path: Path | None = None,
) -> list[Lot]:
    """Process each window with the LLM, deduplicate, and save lots.json.

    If `verify_prompt_path` is provided, lots whose unit_price falls outside
    the statistical bounds (Tukey fence) get a focused second-pass LLM call
    against their source evidence — either confirming, correcting, or
    discarding the price.
    """
    system_prompt = prompt_path.read_text(encoding="utf-8")
    quality_path = output_path.with_suffix(".quality.json")
    if not windows:
        write_json(quality_path, {"status": "missing_evidence", "windows": []})
        raise RuntimeError("Lot extraction incomplete: no audio or OCR evidence windows.")
    verify_prompt = (
        verify_prompt_path.read_text(encoding="utf-8")
        if verify_prompt_path is not None
        else None
    )
    settlement_prompt = (settlement_prompt_path.read_text(encoding="utf-8")
                         if settlement_prompt_path is not None else None)
    options = {"verify_prompt": verify_prompt, "settlement_prompt": settlement_prompt, "window_validation": 8}
    if settlement_prompt is not None:
        options["settlement_evidence"] = 2
    provenance = _stage_provenance("lots", client, system_prompt, windows, extra=options)
    cached = _load_cached_checkpoint(output_path, provenance, _load, "Lots", allow_legacy=False)
    try:
        cached_quality = _load_metadata_checkpoint(quality_path) if cached is not None else None
    except (OSError, ValueError):
        cached_quality = None
    if (cached is not None and cached_quality and cached_quality.get("provenance") == provenance
            and cached_quality.get("status") == "complete"):
        return cached

    lots_by_number: dict[str, Lot] = {}
    total = len(windows)
    failed_windows = 0
    window_report = []

    # Per-window results survive a failed run, so a retry only pays for the
    # windows that did not finish. They are bound to the same provenance as
    # the final checkpoint and replayed in order, which reproduces the merge.
    progress_path = _window_progress_path(output_path)
    completed = _load_window_progress(progress_path, provenance)
    if completed:
        print(f"  Resuming lot extraction: {len(completed)}/{total} window(s) already done.")

    for i, window in enumerate(windows, 1):
        if i in completed:
            for lot in completed[i]:
                _merge(lots_by_number, lot)
            print(f"  Window {i}/{total}: {window.label} (saved), {len(lots_by_number)} total so far.")
            window_report.append({"index": i, "label": window.label,
                                  "status": "complete" if completed[i] else "empty"})
            continue

        record = {"index": i, "label": window.label}
        window_report.append(record)
        if not window.combined_text.strip() or window.combined_text.strip() == "(sem conteúdo)":
            record["status"] = "missing_evidence"
            failed_windows += 1
            continue

        user_content = (
            f"Segmento [{window.label}]:\n\n"
            f"{window.combined_text}"
        )

        print(f"  Extracting window {i}/{total}: {window.label}")

        try:
            complete = getattr(client, "complete_lots", client.complete)
            response = complete(system_prompt, user_content)
            try:
                new_lots = _parse_response(response)
            except ValueError as exc:
                if "invalid lot_number" not in str(exc):
                    raise
                # An invalid identifier rejects the entire window, including valid lots.
                # Retry once against the original evidence and keep normal validation.
                record["retried_invalid_id"] = True
                correction = ("\nA resposta incluiu um identificador inválido. Confira os rótulos na "
                              "evidência original. Preserve zeros e sufixos. Omita entradas sem rótulo "
                              "identificável; se não houver nenhuma, retorne a lista vazia.")
                new_lots = _parse_response(complete(system_prompt + correction, user_content))
            for lot in new_lots:
                if lot.raw_category:
                    match = re.search(r"(?<![^\W\d_])" + re.escape(lot.raw_category) + r"(?![^\W\d_])",
                                      window.combined_text, re.IGNORECASE)
                    lot.raw_category = match.group() if match else None
        except Exception as e:
            print(f"  WARNING: LLM call failed for window {i}: {e}")
            record["status"] = "rejected" if isinstance(e, ValueError) else "failed"
            record["error"] = str(e)[:400] if isinstance(e, ValueError) else type(e).__name__
            failed_windows += 1
            continue

        # Guard against hallucination bursts (LLM inventing sequential lot numbers).
        # Keep entries that either reference an existing lot number or have direct
        # support in this window's transcript/OCR evidence.
        if len(new_lots) > _MAX_NEW_LOTS_PER_WINDOW:
            print(
                f"  WARNING: window {i} returned {len(new_lots)} lots "
                f"(>{_MAX_NEW_LOTS_PER_WINDOW}); likely hallucination burst. "
                f"Keeping only lots with existing or direct window evidence."
            )
            existing = set(lots_by_number.keys())
            new_lots = [
                l for l in new_lots
                if l.lot_number in existing or _lot_has_window_support(l.lot_number, window)
            ]
            if not new_lots:
                print("    All were unsupported new numbers; extraction must retry this window.")
                record.update(status="rejected", error="All candidate lots lacked evidence in this window.")
                failed_windows += 1
                continue

        record["status"] = "complete" if new_lots else "empty"
        completed[i] = new_lots
        _save_window_progress(progress_path, provenance, completed)
        for lot in new_lots:
            _merge(lots_by_number, lot)

        print(f"    -> {len(new_lots)} lot(s) found, {len(lots_by_number)} total so far.")

    write_json(quality_path, {
        "status": "incomplete" if failed_windows or settlement_prompt else "complete",
        "provenance": provenance,
        "windows": window_report,
    })
    if failed_windows:
        raise RuntimeError(
            f"Lot extraction incomplete: {failed_windows} of {total} window(s) failed; "
            f"see {quality_path.name}. No final checkpoint was written. Finished windows are saved and "
            "will not be re-sent on the next run."
        )

    observations_by_offering = {}
    boards_by_offering = {}
    if settlement_prompt is not None:
        observations = [lot for i in sorted(completed) for lot in completed[i]]
        boards = collect_boards(windows, set(lots_by_number), discover=True)
        observations_by_offering, boards_by_offering = group_offerings(observations, boards)
        lots_by_number = {}
        for offering in observations_by_offering.values():
            for lot in offering:
                _merge(lots_by_number, lot)

    before_marker_check = len(lots_by_number)
    lots_by_number = filter_unmarked_lot_ids(lots_by_number, windows)
    rejected_unmarked = before_marker_check - len(lots_by_number)
    if rejected_unmarked:
        print(f"  Filtered {rejected_unmarked} OCR lot ID(s) with no board or audio support.")

    stamped_sales = apply_stamped_sales(lots_by_number, boards_by_offering) if settlement_prompt else set()

    # Finalize: apply statistical outlier filter + re-check invariants
    # + fill any missing total deterministically.
    #
    # Per-lot sanity in `_validate_lots` already ran the shape invariants on
    # each incoming lot, but two things can still produce bad values here:
    #   1. Cross-window stitching: merge takes num_animals from window A
    #      and total_price from window B, so the merged lot becomes internally
    #      inconsistent even though each observation was consistent.
    #   2. Self-consistent hallucinations: the LLM emits unit=30000 *and*
    #      total=900000 for a bezerro; shape invariants pass because
    #      30000 × 30 = 900000, but the magnitude is absurd.
    #
    # The statistical bounds catch (2). The re-run of invariants catches (1).
    # Bounds are computed from all unit_prices surviving the merge, so they
    # represent the auction's own distribution — no hard-coded reference.
    observed_prices = [
        lot.unit_price for lot in lots_by_number.values()
        if lot.unit_price and (settlement_prompt is None or (lot.sold is True and not lot.price_needs_review))
    ]
    bounds = _compute_price_bounds(observed_prices)
    lo, hi = bounds
    import math
    if math.isfinite(hi) and len(observed_prices) >= 4:
        q1, median, q3 = statistics.quantiles(observed_prices, n=4)
        iqr = q3 - q1
        print(
            f"  Statistical price bounds (Tukey {_IQR_MULTIPLIER}·IQR): "
            f"R$ {lo:,.0f} – R$ {hi:,.0f}  "
            f"[n={len(observed_prices)}, median=R${median:,.0f}, IQR=R${iqr:,.0f}]"
        )

    # Focused re-verification of outliers against source evidence.
    # Instead of silently nulling every price that falls outside the Tukey
    # fence, we give the LLM a second chance to either confirm or correct
    # the outlier by re-examining the transcript+OCR around that lot's
    # timestamp. This recovers legitimate high-priced touros that the
    # statistical filter would otherwise discard.
    if settlement_prompt is None and verify_prompt is not None and math.isfinite(hi):
        flagged = [
            (num, lot) for num, lot in lots_by_number.items()
            if lot.unit_price is not None and (lot.unit_price < lo or lot.unit_price > hi)
        ]
        if flagged:
            print(
                f"  Verifying {len(flagged)} outlier(s) against source evidence..."
            )
            for lot_number, lot in flagged:
                verdict = _verify_lot(lot, windows, client, verify_prompt)
                if verdict == "confirm":
                    # Keep existing unit_price. The post-merge sanity pass
                    # skips the bounds check for confirmed lots so it isn't
                    # re-flagged and nulled.
                    print(f"    Lot {lot_number}: confirmed at R$ {lot.unit_price:,.0f}")
                elif isinstance(verdict, (int, float)):
                    # Price corrected — but re-check the correction against the
                    # Tukey bounds. If the LLM's "fix" is still an outlier, it's
                    # not a trustworthy correction (observed in practice: lots
                    # corrected to R$ 42 or R$ 14,000 with no basis in evidence).
                    # Discard in that case rather than accept a bad correction.
                    if lo <= verdict <= hi:
                        data = lot.model_dump()
                        data["unit_price"] = float(verdict)
                        data["total_price"] = None  # recomputed below
                        lots_by_number[lot_number] = Lot(**data)
                        print(f"    Lot {lot_number}: corrected R$ {lot.unit_price:,.0f} → R$ {verdict:,.0f}")
                    else:
                        data = lot.model_dump()
                        data["unit_price"] = None
                        data["total_price"] = None
                        lots_by_number[lot_number] = Lot(**data)
                        print(
                            f"    Lot {lot_number}: correction rejected "
                            f"(R$ {lot.unit_price:,.0f} → R$ {verdict:,.0f} still outside "
                            f"R$ {lo:,.0f}–R$ {hi:,.0f}); discarded"
                        )
                else:  # "discard" or None on failure
                    data = lot.model_dump()
                    data["unit_price"] = None
                    data["total_price"] = None
                    lots_by_number[lot_number] = Lot(**data)
                    print(f"    Lot {lot_number}: discarded (was R$ {lot.unit_price:,.0f})")

    # Post-merge sanity re-check + deterministic total from unit × num_animals.
    # Confirmed outliers that exceed the Tukey bounds would be nulled here by
    # `_sanity_check(lot, bounds=bounds)`, undoing the verification. So for
    # lots that survived verification, skip the bounds check — they're trusted.
    confirmed_lot_numbers = set(stamped_sales)
    if settlement_prompt is None and verify_prompt is not None:
        confirmed_lot_numbers = {
            num for num, lot in lots_by_number.items()
            if lot.unit_price is not None and (lot.unit_price < lo or lot.unit_price > hi)
        }

    settlement_path = output_path.with_suffix(".settlement.json")
    if settlement_prompt is not None:
        disputed = {
            key for key, observations in observations_by_offering.items()
            if key in lots_by_number and len({lot.sold for lot in observations if lot.sold is not None}) > 1
        } - stamped_sales
        frame_owners = {}
        for key, frames in boards_by_offering.items():
            if key in lots_by_number:
                for board in frames:
                    if board.live:
                        owner = frame_owners.setdefault(board.time, key)
                        if owner != key:
                            frame_owners[board.time] = None
        live_frames = {time: key for time, key in frame_owners.items() if key is not None}
        updates = reconcile_settlements(lots_by_number, windows, client, settlement_prompt,
                                        bounds, settlement_path, provenance, disputed,
                                        confirmed=stamped_sales, live_frames=live_frames,
                                        boards=boards_by_offering)
        lots_by_number.update(updates)
        confirmed_lot_numbers.update(updates)
        for label in disputed - updates.keys():
            lots_by_number[label] = lots_by_number[label].model_copy(update={
                "sold": None, "sale_timestamp": None, "price_needs_review": True,
            })

    for lot_number, lot in lots_by_number.items():
        applied_bounds = None if lot_number in confirmed_lot_numbers else bounds
        checked = _sanity_check(lot, bounds=applied_bounds)
        if settlement_prompt is not None:
            if checked.sold is not True:
                checked = checked.model_copy(update={
                    "unit_price": None, "total_price": None, "raw_price": None,
                    "price_timestamp": None, "price_basis": None,
                })
        if checked.unit_price is not None and checked.num_animals and checked.num_animals > 0:
            data = checked.model_dump()
            data["total_price"] = price_to_cents(checked.unit_price) * checked.num_animals / 100
            checked = Lot(**data)
        lots_by_number[lot_number] = checked

    if settlement_prompt is not None:
        lots_by_number = finalize_board_evidence(lots_by_number, windows, boards=boards_by_offering,
                                                 stamped_sales=stamped_sales)
        for key, lot in lots_by_number.items():
            if lot.price_needs_review or lot.unit_price == 0:
                lots_by_number[key] = lot.model_copy(update={
                    "unit_price": None, "total_price": None, "raw_price": None, "price_basis": None,
                    "price_timestamp": None, "price_needs_review": True,
                })
    lots = sorted(lots_by_number.values(), key=lambda lot: (lot_number_sort_key(lot.lot_number), lot.offering_index))
    _save(lots, output_path)
    _save_checkpoint_provenance(provenance, _checkpoint_meta_path(output_path))
    write_json(quality_path, {"status": "complete", "provenance": provenance, "windows": window_report,
                              "rejected_unmarked_ocr_ids": rejected_unmarked})
    progress_path.unlink(missing_ok=True)
    if settlement_prompt is not None:
        settlement_path.unlink(missing_ok=True)
    return lots


def _verify_lot(
    lot: Lot,
    windows: list[Window],
    client: LLMClient,
    verify_prompt: str,
) -> str | float | None:
    """
    Re-examine evidence for a flagged outlier lot.

    Returns:
      - "confirm"  → evidence supports the current unit_price; keep it
      - float      → evidence supports a different price; use this instead
      - "discard"  → evidence doesn't support any specific price; null it
      - None       → verification failed (LLM error / parse error); null it
    """
    price_timestamp = lot.price_timestamp or lot.timestamp_start
    if not price_timestamp:
        return None

    # Find the window whose interval contains this lot's timestamp.
    try:
        ts_sec = _parse_hhmmss(price_timestamp)
    except (TypeError, ValueError):
        return None
    window = next(
        (w for w in windows if w.window_start <= ts_sec <= w.window_end),
        None,
    )
    if window is None:
        return None

    lines = [
        "Lote a verificar:",
        f"- Número: {lot.lot_number}",
        f"- Categoria: {lot.category}",
        f"- Sexo: {lot.sex}",
        f"- Quantidade: {lot.num_animals}",
    ]
    if lot.age_months is not None:
        lines.append(f"- Idade: {lot.age_months} meses")
    lines += [
        f"- Raça: {lot.breed}",
        f"- Preço por cabeça extraído: R$ {lot.unit_price:,.2f}",
        f"- Timestamp: {price_timestamp}",
        "",
        f"Evidências da janela [{window.label}]:",
        "",
        window.combined_text,
    ]
    user_content = "\n".join(lines)

    try:
        response = client.complete(verify_prompt, user_content)
    except Exception as e:
        print(f"    verify lot {lot.lot_number}: LLM error ({e})")
        return None

    # Tolerate extra text around the JSON
    match = re.search(r"\{.*\}", response, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group())
    except json.JSONDecodeError:
        return None

    confirmed = data.get("confirmed") is True
    correct_price = data.get("correct_unit_price")

    if confirmed:
        return "confirm"
    if correct_price is None:
        return "discard"
    try:
        price = coerce_price_value(correct_price)
    except (TypeError, ValueError):
        return "discard"
    if price is None:
        return "discard"
    if isinstance(correct_price, (int, float)) and 0 < price < 100:
        return "discard"  # could be a BR thousands separator lost in JSON
    # If the LLM says confirmed=false but returns the same price, it's effectively
    # a confirm — collapse to the cleaner verdict so the log reads correctly.
    if lot.unit_price is not None and abs(price - lot.unit_price) < 0.01:
        return "confirm"
    return price


def _lot_has_window_support(lot_number: str, window: Window) -> bool:
    """Return whether the window text directly mentions this lot number."""
    text = window.combined_text
    label = re.escape(str(lot_number))
    patterns = [
        rf"\b(?i:LOTE)\s*[:#-]?\s*{label}(?![\w/-]|\.[A-Za-z0-9]| [A-Za-z]\s*(?:[-|]|$))",
        rf"\b(?i:LOTE)\s*\|(?:[^|\n]*\|)*?\s*{label}\s*(?:\||$)",
    ]
    return any(re.search(pattern, text, re.MULTILINE) for pattern in patterns)


def _parse_hhmmss(ts: str) -> int:
    """Parse 'HH:MM:SS' to integer seconds. Tolerates minor variation."""
    parts = ts.split(":")
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + int(s)
    raise ValueError(f"Invalid timestamp: {ts!r}")


def _parse_response(response: str) -> list[Lot]:
    """Parse JSON array from LLM response, tolerating extra text."""
    text = response.strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(data, dict) and isinstance(data.get("lots"), list):
            return _validate_lots(data["lots"])
        if isinstance(data, list):
            return _validate_lots(data)
        raise ValueError("LLM response did not contain a valid JSON array")

    decoder = json.JSONDecoder()
    # Try every array start so bracketed prose such as "Summary [done]" does
    # not hide a valid payload later in the response. raw_decode also handles
    # brackets inside JSON strings correctly.
    for match in re.finditer(r"\[", text):
        try:
            data, _ = decoder.raw_decode(text[match.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            return _validate_lots(data)

    raise ValueError("LLM response did not contain a valid JSON array")


# How far `unit_price * num_animals` can drift from `total_price` before we
# distrust total_price. 20% tolerates LLM rounding / display formatting drift
# but reliably catches cross-window stitching where num_animals came from one
# window and total_price from another (e.g. merged num=10 but total implies
# num=20 — rel_err = 0.5 exactly, caught by any tolerance < 0.5).
_PRICE_PRODUCT_TOLERANCE = 0.2

# Statistical outlier parameters — Tukey's 1.5·IQR fence.
# Bounds are `[Q1 − 1.5·IQR, Q3 + 1.5·IQR]` computed on the auction's own
# price distribution. Tukey fences are the classical boxplot outlier rule:
# quartiles are resistant to outliers (they don't move when extreme values
# are added), so the bounds remain meaningful even when hallucinations
# contaminate the input — up to the 25% breakdown point.
#
# Compared empirically on real data against mean ± kσ at 90/95/99.7% CI:
# mean/stdev get pulled up by the very hallucinations we're filtering,
# producing useless bounds (R$ 26k–R$ 42k upper). Tukey IQR gave a clean
# R$ 5,425 upper on the same 61-price sample — because the three R$ 55k
# outliers couldn't move Q3 beyond R$ 3,790.
_IQR_MULTIPLIER = 1.5      # classical Tukey fence
_MIN_SAMPLE_FOR_STATS = 5  # below this, bounds are disabled


def _compute_price_bounds(prices: list[float]) -> tuple[float, float]:
    """
    Per-head price bounds via Tukey's 1.5·IQR fence on observed prices.

    Returns (lower, upper). Below `_MIN_SAMPLE_FOR_STATS` observations,
    returns (0, +inf) — quartile-based bounds need enough data to be meaningful.
    """
    valid = [p for p in prices if p is not None and p > 0]
    if len(valid) < _MIN_SAMPLE_FOR_STATS:
        return (0.0, float("inf"))

    q1, _, q3 = statistics.quantiles(valid, n=4)
    iqr = q3 - q1
    lower = max(0.0, q1 - _IQR_MULTIPLIER * iqr)
    upper = q3 + _IQR_MULTIPLIER * iqr
    return (lower, upper)


def _sanity_check(lot: Lot, bounds: tuple[float, float] | None = None) -> Lot:
    """
    Enforce invariants on a lot's fields. Bad values are nulled out rather
    than propagated — null is recoverable from later windows, but a corrupt
    number poisons the downstream merge permanently.

    Two kinds of checks:
      - **Shape invariants** (always applied): `unit ≤ total`, `unit × n ≈ total`.
        These are physical relationships that must hold regardless of scale.
      - **Statistical outlier check** (only when `bounds` supplied): reject
        unit_price values outside the auction's own distribution. Per-window
        calls don't pass bounds because the distribution isn't known yet;
        bounds are applied post-merge once all prices have been observed.

    Checks are ordered so that the least-destructive action wins. When the
    `unit × n ≈ total` relationship is violated, we trust unit_price (the
    hammer price is the primary auction datum) and clear total_price only.
    """
    data = lot.model_dump()
    u = data.get("unit_price")
    t = data.get("total_price")
    n = data.get("num_animals")

    # 1. Statistical outlier bounds on unit_price — only when bounds provided
    #    (post-merge). Unreasonable values vs the auction's own distribution
    #    are cleared. No category-specific logic needed: a touro at the top
    #    of the auction's distribution naturally gets more slack than a
    #    bezerro because the distribution includes both.
    if bounds is not None and u is not None:
        lo, hi = bounds
        if u < lo or u > hi:
            data["unit_price"] = None
            u = None

    # 2. Product-consistency: trust unit_price, clear mismatched total.
    #    Example (lot 10 failure): unit=55000, total=2920, n=50 →
    #    expected=2.75M, rel_err ≈ 1.0 → clear total.
    if u is not None and t is not None and n and n > 0:
        expected = u * n
        denom = max(expected, t)
        if denom > 0:
            rel_err = abs(expected - t) / denom
            if rel_err > _PRICE_PRODUCT_TOLERANCE:
                data["total_price"] = None
                t = None

    # 3. Fallback inversion: unit > total is impossible. Only fires when
    #    num_animals is missing so the product check couldn't run.
    if u is not None and t is not None and u > t:
        data["unit_price"] = None
        data["total_price"] = None
        u = t = None

    # 4. If only total_price survived, cross-check its implied per-head
    #    against the statistical bounds (if available). Catches the case
    #    where unit was nulled in step 1 but total carries the same garbage
    #    scaled by num_animals.
    if bounds is not None and u is None and t is not None and n and n > 0:
        lo, hi = bounds
        implied = t / n
        if implied < lo or implied > hi:
            data["total_price"] = None

    return Lot(**data)


def _validate_lots(data: list[dict]) -> list[Lot]:
    """
    Parse and shape-check lots from a single LLM response. Statistical bounds
    are NOT applied here — we need all windows' prices to compute them.
    """
    lots = []
    rejected = []
    for index, item in enumerate(data, 1):
        if not isinstance(item, dict):
            rejected.append(f"row {index}: expected an object")
            continue
        try:
            values = dict(item)
            for field in ("offering_index", "bid_received"):
                values.pop(field, None)  # Set during evidence reconciliation.
            basis = values.get("price_basis")
            if basis in ("per_arroba", "unknown"):
                fields = ("unit_price", "total_price")
            elif basis == "lot_total":
                fields = ("unit_price",)
            else:
                fields = ()
            for field in fields:
                if values.get(field) is not None and not values.get("raw_price"):
                    values["raw_price"] = str(values[field])
                values[field] = None
            if basis == "unknown" and values.get("raw_price"):
                values["price_needs_review"] = True
            for field in ("unit_price", "total_price"):
                raw = values.get(field)
                try:
                    amount = coerce_price_value(raw)
                except ValueError:
                    amount = None
                    values["price_needs_review"] = True
                if isinstance(raw, (int, float)) and amount is not None and 0 < amount < 100:
                    amount = None
                    values["price_needs_review"] = True
                if (raw is not None and amount is None
                        and values.get("price_needs_review") and not values.get("raw_price")):
                    values["raw_price"] = str(raw)
                values[field] = amount
            lot = Lot(**values)
            lots.append(_sanity_check(lot))  # no bounds → shape invariants only
        except ValidationError as exc:
            fields = ", ".join(str(error["loc"][0]) for error in exc.errors(include_input=False))
            rejected.append(f"row {index}: invalid {fields}")
    if rejected:
        raise ValueError("Rejected lot rows: " + "; ".join(rejected))
    return lots


def _merge(lots_by_number: dict[str, Lot], new_lot: Lot) -> None:
    key = offering_key(new_lot)
    if key not in lots_by_number:
        lots_by_number[key] = new_lot
        return

    existing = lots_by_number[key]
    existing_data = existing.model_dump()
    new_data = new_lot.model_dump()

    price_fields = ("unit_price", "total_price", "raw_price", "price_basis",
                    "price_needs_review", "price_timestamp")
    state_rank = {None: 0, False: 1, True: 2}
    old_rank, new_rank = state_rank[existing.sold], state_rank[new_lot.sold]
    observation = existing_data
    if new_rank > old_rank:
        observation = new_data
    elif new_rank == old_rank:
        old_price_time = existing.price_timestamp or ""
        new_price_time = new_lot.price_timestamp or ""
        if (any(new_data[field] is not None for field in price_fields[:3])
                and (not new_price_time or not old_price_time or new_price_time >= old_price_time)):
            observation = new_data

    merged = {field: existing_data[field] if existing_data[field] is not None else new_data[field]
              for field in existing_data}
    for field in (*price_fields, "sold", "sale_timestamp"):
        merged[field] = observation[field]

    if existing.sold is new_lot.sold:
        merged["sale_timestamp"] = max(filter(None, (existing.sale_timestamp, new_lot.sale_timestamp)), default=None)

    # Keep disagreements visible and out of confirmed-price statistics.
    if existing.sold is True and new_lot.sold is True:
        prices_conflict = (existing.unit_price is not None and new_lot.unit_price is not None
                           and existing.unit_price != new_lot.unit_price)
        merged["price_needs_review"] = bool(
            prices_conflict or existing.price_needs_review or new_lot.price_needs_review
        )

    lots_by_number[key] = Lot(**merged)


def _save(lots: list[Lot], path: Path) -> None:
    write_json(path, [lot.model_dump() for lot in lots])


def _checkpoint_meta_path(path: Path) -> Path:
    return path.with_suffix(".meta.json")


def _window_progress_path(path: Path) -> Path:
    return path.with_suffix(".windows.json")


def _load_window_progress(path: Path, provenance: dict) -> dict[int, list[Lot]]:
    """Return saved per-window lots for this exact provenance, else nothing."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("provenance") != provenance:
            return {}
        return {
            int(index): [Lot(**item) for item in lots]
            for index, lots in saved["windows"].items()
        }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print("  Saved window progress is unreadable, starting lot extraction over.")
        return {}


def _save_window_progress(path: Path, provenance: dict, completed: dict[int, list[Lot]]) -> None:
    write_json(path, {
        "provenance": provenance,
        "windows": {
            str(index): [lot.model_dump() for lot in lots]
            for index, lots in sorted(completed.items())
        },
    })


def _stage_provenance(
    stage: str,
    client,
    prompt: str,
    windows: list[Window],
    *,
    extra: dict | None = None,
) -> dict:
    payload = {
        "stage": stage,
        "client": {
            "provider": getattr(client, "provider", type(client).__name__),
            "model": getattr(client, "model", None),
            "request_options": getattr(client, "completion_options", dict)(),
        },
        "prompt": prompt,
        "windows": [
            {
                "window_start": window.window_start,
                "window_end": window.window_end,
                "label": window.label,
                "combined_text": window.combined_text,
            }
            for window in windows
        ],
        "extra": extra or {},
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return {
        "version": 1,
        "stage": stage,
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _load_cached_checkpoint(path: Path, provenance: dict, loader, label: str, *, allow_legacy=True):
    try:
        has_checkpoint = path.is_file() and path.stat().st_size > 0
    except OSError:
        has_checkpoint = False
    if not has_checkpoint:
        return None

    metadata_path = _checkpoint_meta_path(path)
    if not metadata_path.exists():
        if not allow_legacy:
            print(f"  {label} checkpoint has no provenance; rebuilding.")
            return None
        try:
            value = loader(path)
        except (OSError, ValueError, TypeError):
            return None
        if value is None:
            return None
        print(f"  {label} checkpoint has no provenance; adopting legacy cache.")
        _save_checkpoint_provenance(provenance, metadata_path)
        return value

    try:
        cached_provenance = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        cached_provenance = None
    if cached_provenance == provenance:
        print(f"  {label} already extracted, loading from cache.")
        try:
            return loader(path)
        except (OSError, ValueError, TypeError):
            print(f"  {label} checkpoint is unreadable, re-extracting.")
            return None

    print(f"  {label} provenance changed, re-extracting.")
    return None


def _save_checkpoint_provenance(provenance: dict, path: Path) -> None:
    write_json(path, provenance)


def _load(path: Path) -> list[Lot]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Lot(**d) for d in data]


def extract_metadata(
    windows: list[Window],
    client: LLMClient,
    prompt_path: Path,
    output_path: Path,
    video_info: dict | None = None,
) -> dict:
    """Extract auction-level metadata (date, city, auctioneer, etc.) from the first windows."""
    system_prompt = prompt_path.read_text(encoding="utf-8")

    # Prepend video title/description as the most reliable source for city and event name
    header = ""
    if video_info:
        parts = []
        if video_info.get("title"):
            parts.append(f"Título do vídeo: {video_info['title']}")
        if video_info.get("description"):
            parts.append(f"Descrição do vídeo:\n{video_info['description']}")
        if parts:
            header = "\n".join(parts) + "\n\n---\n\n"

    # Combine first N windows for metadata context
    combined = header + "\n\n".join(
        f"[{w.label}]\n{w.combined_text}" for w in windows[:_METADATA_WINDOWS]
    )
    provenance = _stage_provenance(
        "metadata",
        client,
        system_prompt,
        windows[:_METADATA_WINDOWS],
        extra={"video_info": video_info or {}},
    )
    cached = _load_cached_checkpoint(
        output_path,
        provenance,
        _load_metadata_checkpoint,
        "Auction metadata",
    )
    if cached is not None:
        return _normalize_metadata(cached)

    checkpointable = False
    try:
        response = client.complete(system_prompt, combined)
        text = response.strip()
        decoder = json.JSONDecoder()
        metadata = None
        # Try every object start so unrelated braces in a preamble do not make
        # an otherwise valid metadata object unparsable.
        for match in re.finditer(r"\{", text):
            try:
                candidate, _ = decoder.raw_decode(text[match.start():])
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                metadata = candidate
                checkpointable = True
                break
        if metadata is None:
            metadata = {}
    except Exception as e:
        print(f"  WARNING: Metadata extraction failed: {e}")
        metadata = {}

    if checkpointable:
        write_json(output_path, metadata)
        _save_checkpoint_provenance(provenance, _checkpoint_meta_path(output_path))
    return _normalize_metadata(metadata)


def _load_metadata_checkpoint(path: Path) -> dict | None:
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else None


# String fields of AuctionResult that are filled from the metadata response.
_METADATA_TEXT_FIELDS = ("date", "city", "auctioneer", "farm", "auction_type", "notes")


def _normalize_metadata(metadata: dict) -> dict:
    """Coerce LLM metadata values to the text AuctionResult requires.

    The prompt invites "uma frase ou lista curta" for notes, and models also
    return bare numbers for dates. Left raw, either fails AuctionResult
    validation after every paid stage has run - and the checkpoint replays
    the same value on resume - so lists are joined and scalars stringified.
    """
    normalized = dict(metadata)
    for field in _METADATA_TEXT_FIELDS:
        if field in normalized:
            normalized[field] = _metadata_text(normalized[field])
    return normalized


def _metadata_text(value) -> str | None:
    if isinstance(value, (list, tuple)):
        parts = [_metadata_text(item) for item in value]
        return "; ".join(part for part in parts if part) or None
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False) if value else None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def default_model(provider: str) -> str:
    if provider not in _DEFAULT_MODELS:
        raise ValueError(
            f"Unknown provider: {provider!r}. Use 'openrouter' or 'openai'."
        )
    return _DEFAULT_MODELS[provider]
