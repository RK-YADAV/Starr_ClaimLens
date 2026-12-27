from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from eval.gold_pack import GoldClaim, load_root_gold_pack
from eval.scoring import decision_metrics, fraud_metrics, payable_metrics, score_fields


def _validate_local_base(value: str, label: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{label} must be a plain local HTTP origin/base URL")
    host = parsed.hostname.casefold()
    if host not in {"localhost"}:
        try:
            address = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError(f"{label} host must be localhost or a local IP") from exc
        if not address.is_loopback:
            raise ValueError(f"{label} must target a loopback host")
    return value.rstrip("/")


def _validate_status_url(status_url: str, api_base_url: str, claim_id: str) -> None:
    expected = urlsplit(api_base_url)
    actual = urlsplit(status_url)
    if (
        actual.scheme != expected.scheme
        or actual.netloc.casefold() != expected.netloc.casefold()
        or actual.username is not None
        or actual.password is not None
        or actual.query
        or actual.fragment
        or actual.path
        != f"/api/eval/claims/{quote(claim_id, safe='')}/status"
    ):
        raise ValueError("API returned a status_url outside its local claim status route")


def _percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = round(quantile * (len(ordered) - 1))
    return round(ordered[position], 4)


def _git_revision(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def _file_url(base: str, claim: GoldClaim, file_path: Path) -> str:
    filename = quote(file_path.name, safe="")
    claim_id = quote(claim.claim_id, safe="")
    return f"{base}/{claim_id}/{filename}"


def _submit_and_poll(
    client: httpx.Client,
    api_base_url: str,
    files_base_url: str,
    claim: GoldClaim,
    submitted_claim_id: str,
    poll_interval: float,
    timeout_seconds: float,
) -> dict[str, Any]:
    request_body = {
        "claim_id": submitted_claim_id,
        "policy_number": claim.policy_number,
        "files": [_file_url(files_base_url, claim, file) for file in claim.files],
        "network": True,
    }
    started = time.monotonic()
    response = client.post(
        f"{api_base_url}/api/eval/claims",
        json=request_body,
        timeout=min(20.0, timeout_seconds),
    )
    if response.status_code != 202:
        raise RuntimeError(f"intake_http_{response.status_code}")
    body = response.json()
    if set(body) != {"status_url"} or not isinstance(body["status_url"], str):
        raise RuntimeError("intake_response_contract_invalid")
    _validate_status_url(body["status_url"], api_base_url, submitted_claim_id)

    deadline = started + timeout_seconds
    polls = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "status": "timeout",
                "latency_seconds": round(time.monotonic() - started, 4),
                "poll_count": polls,
                "error_code": "POLL_TIMEOUT",
                "result": None,
            }
        status_response = client.get(
            body["status_url"],
            timeout=min(20.0, remaining),
        )
        polls += 1
        if status_response.status_code != 200:
            raise RuntimeError(f"status_http_{status_response.status_code}")
        payload = status_response.json()
        status = payload.get("status")
        if status == "ready":
            result = payload.get("result")
            expected_keys = {"decision", "payable_amount", "fields", "fraud_flags", "claim_type"}
            expected_fields = {
                "patient_name",
                "admission_date",
                "discharge_date",
                "diagnosis",
                "total_billed",
            }
            if (
                not isinstance(result, dict)
                or set(result) != expected_keys
                or result.get("decision") not in {"approve", "partial", "reject", "query"}
                or not isinstance(result.get("fields"), dict)
                or set(result["fields"]) != expected_fields
                or not isinstance(result.get("fraud_flags"), list)
                or result.get("claim_type") not in {"inpatient", "daycare"}
            ):
                raise RuntimeError("ready_response_contract_invalid")
            return {
                "status": "ready",
                "latency_seconds": round(time.monotonic() - started, 4),
                "poll_count": polls,
                "error_code": None,
                "result": result,
            }
        if status == "failed":
            return {
                "status": "failed",
                "latency_seconds": round(time.monotonic() - started, 4),
                "poll_count": polls,
                "error_code": payload.get("reason_code", "PIPELINE_FAILED"),
                "result": None,
            }
        if status not in {"queued", "processing"}:
            raise RuntimeError("status_response_contract_invalid")
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))


def run_evaluation(
    root: Path,
    api_base_url: str,
    files_base_url: str,
    run_id: str,
    poll_interval: float = 2.0,
    timeout_seconds: float = 600.0,
    model_cost_per_1k_tokens: Decimal = Decimal("0"),
    ocr_cost_per_second: Decimal = Decimal("0"),
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    api_base_url = _validate_local_base(api_base_url, "api_base_url")
    files_base_url = _validate_local_base(files_base_url, "files_base_url")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,30}", run_id):
        raise ValueError("run_id must use 1-30 letters, digits, underscores, or hyphens")
    if poll_interval < 0 or timeout_seconds <= 0:
        raise ValueError("poll interval and timeout must be non-negative/positive")
    if model_cost_per_1k_tokens < 0 or ocr_cost_per_second < 0:
        raise ValueError("cost rates must be non-negative")

    claims = load_root_gold_pack(root)
    own_client = client is None
    api_client = client or httpx.Client(
        follow_redirects=False,
        trust_env=False,
        headers={"Accept": "application/json"},
    )
    predictions: dict[str, dict[str, Any]] = {}
    per_claim: list[dict[str, Any]] = []
    latencies: list[float] = []
    try:
        for claim in claims:
            submitted_id = f"EVAL-{run_id}-{claim.claim_id}"
            if len(submitted_id) > 80:
                raise ValueError("generated evaluation claim id exceeds API length limit")
            print(f"Submitting {claim.claim_id}", file=sys.stderr)
            try:
                processed = _submit_and_poll(
                    api_client,
                    api_base_url,
                    files_base_url,
                    claim,
                    submitted_id,
                    poll_interval,
                    timeout_seconds,
                )
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                processed = {
                    "status": "error",
                    "latency_seconds": None,
                    "poll_count": 0,
                    "error_code": str(exc)[:120],
                    "result": None,
                }
            result = processed["result"]
            if result is not None:
                predictions[claim.claim_id] = result
            if processed["latency_seconds"] is not None:
                latencies.append(processed["latency_seconds"])
            per_claim.append(
                {
                    "claim_id": claim.claim_id,
                    "submitted_claim_id": submitted_id,
                    "status": processed["status"],
                    "error_code": processed["error_code"],
                    "poll_count": processed["poll_count"],
                    "intake_to_ready_seconds": processed["latency_seconds"],
                    "decision": result.get("decision") if result else None,
                    "payable_amount": (
                        str(result["payable_amount"])
                        if result and result["payable_amount"] is not None
                        else None
                    ),
                    "fraud_flags": result.get("fraud_flags", []) if result else [],
                }
            )
    finally:
        if own_client:
            api_client.close()

    field_scores = score_fields(claims, predictions)
    payable = payable_metrics(claims, predictions)
    decisions = decision_metrics(claims, predictions)
    fraud = fraud_metrics(claims, predictions)
    by_id = {claim.claim_id: claim for claim in claims}
    payable_by_id = {item["claim_id"]: item for item in payable["per_claim"]}
    for item in per_claim:
        expected = by_id[item["claim_id"]]
        item["expected_decision"] = expected.decision
        expected_payable = payable_by_id[item["claim_id"]]["expected"]
        item["expected_payable_amount"] = expected_payable
        item["payable_absolute_error"] = payable_by_id[item["claim_id"]]["absolute_error"]
        item["payable_percentage_error"] = payable_by_id[item["claim_id"]]["percentage_error"]

    now = datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": 1,
        "run_id": run_id,
        "generated_at": now,
        "source": {
            "gold_file": "gold_set_20.json",
            "claims_index": "claims_index.json",
            "claims": len(claims),
            "git_revision": _git_revision(root),
        },
        "execution": {
            "api_base_url": api_base_url,
            "files_base_url": files_base_url,
            "timeout_seconds": timeout_seconds,
            "poll_interval_seconds": poll_interval,
            "model_mode": os.getenv("LLM_MODE", "disabled"),
            "ocr_runtime": "local_optional",
        },
        "metrics": {
            "field_f1": field_scores,
            "payable_error": payable,
            "decision_accuracy": decisions,
            "fraud_flags": fraud,
            "latency": {
                "measured_stage": "intake_to_ready",
                "per_claim": {
                    item["claim_id"]: item["intake_to_ready_seconds"]
                    for item in per_claim
                },
                "median_seconds": round(median(latencies), 4) if latencies else None,
                "p90_seconds": _percentile(latencies, 0.9),
                "pipeline_stage_breakdown": None,
                "pipeline_stage_breakdown_note": (
                    "The public eval API exposes status only; internal stage timings are not read."
                ),
            },
            "cost": {
                "rates": {
                    "model_cost_per_1k_tokens": format(model_cost_per_1k_tokens, "f"),
                    "ocr_compute_cost_per_second": format(ocr_cost_per_second, "f"),
                },
                "per_claim": {
                    item["claim_id"]: {
                        "model_tokens": None,
                        "model_cost": "0.00"
                        if os.getenv("LLM_MODE", "disabled").casefold() == "disabled"
                        else None,
                        "ocr_compute_seconds": None,
                        "ocr_compute_cost": None,
                        "estimated_total": None,
                    }
                    for item in per_claim
                },
                "note": (
                    "Token and local OCR CPU telemetry are not exposed by the eval contract; "
                    "unmeasured compute cost is null, not represented as zero."
                ),
            },
            "outcomes": {
                "ready": sum(item["status"] == "ready" for item in per_claim),
                "failed": sum(item["status"] == "failed" for item in per_claim),
                "timeout": sum(item["status"] == "timeout" for item in per_claim),
                "request_error": sum(item["status"] == "error" for item in per_claim),
            },
        },
        "claims": per_claim,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate the local claims API against root gold_set_20.json."
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--api-base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--files-base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--model-cost-per-1k-tokens", type=Decimal, default=Decimal("0"))
    parser.add_argument("--ocr-cost-per-second", type=Decimal, default=Decimal("0"))
    args = parser.parse_args(argv)

    root = args.root.resolve()
    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = args.out or (
        root / "eval" / "reports" / f"report-{run_id}.json"
    )
    report = run_evaluation(
        root=root,
        api_base_url=args.api_base_url,
        files_base_url=args.files_base_url,
        run_id=run_id,
        poll_interval=args.poll_interval,
        timeout_seconds=args.timeout,
        model_cost_per_1k_tokens=args.model_cost_per_1k_tokens,
        ocr_cost_per_second=args.ocr_cost_per_second,
    )
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Evaluation report: {output}")
    print(json.dumps(report["metrics"]["decision_accuracy"], indent=2))
    print(json.dumps(report["metrics"]["payable_error"], indent=2))
    outcomes = report["metrics"]["outcomes"]
    return 0 if not any(outcomes[key] for key in ("failed", "timeout", "request_error")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
