from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Ensure repo root is on sys.path when invoked as a script.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from copilot.llm_handoff import build_settlement_payload, hand_over_to_llm
from copilot.ocr import extract_policy_ocr
from copilot.pipeline import extract_document_with_ocr, extract_facts


def load_policies(policies_dir: Path, max_chars: int) -> dict[str, dict[str, Any]]:
    policies: dict[str, dict[str, Any]] = {}
    if not policies_dir.is_dir():
        return policies
    for pdf in sorted(policies_dir.glob("*.pdf")):
        policies[pdf.name] = extract_policy_ocr(pdf, max_chars=max_chars)
    return policies


def process_claim_dir(
    claim_dir: Path,
    policy_doc: dict[str, Any] | None,
    policy_label: str,
) -> dict[str, Any]:
    claim_id = claim_dir.name
    docs: list[dict[str, Any]] = []
    hashes: list[str] = []
    file_summaries: list[dict[str, Any]] = []

    for path in sorted(p for p in claim_dir.iterdir() if p.is_file()):
        ocr_result, category = extract_document_with_ocr(path)
        docs.append(
            {
                "file_id": ocr_result.sha256[:12],
                "filename": ocr_result.filename,
                "classification": category,
                "avg_confidence": ocr_result.avg_confidence,
                "pages": ocr_result.page_tuples,
            }
        )
        hashes.append(ocr_result.sha256)
        file_summaries.append(
            {
                "filename": ocr_result.filename,
                "engine": ocr_result.engine,
                "available": ocr_result.available,
                "classification": category,
                "avg_confidence": ocr_result.avg_confidence,
                "page_count": len(ocr_result.pages),
                "char_count": len(ocr_result.full_text),
            }
        )

    facts, details, reasons = extract_facts(docs, hashes)
    payload = build_settlement_payload(
        claim_id=claim_id,
        policy_number=policy_label,
        facts=facts,
        claim_documents=docs,
        policy_document=policy_doc,
    )
    handoff = hand_over_to_llm(payload)

    return {
        "claim_id": claim_id,
        "policy_document": policy_label,
        "file_count": len(file_summaries),
        "files": file_summaries,
        "extracted_fields": {
            k: v["value"] for k, v in details["fields"].items()
        },
        "bill_line_count": len(details["lines"]),
        "reason_codes": reasons,
        "llm_mode": handoff["llm_mode"],
        "llm_result": handoff["llm_result"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run OCR extraction and LLM settlement handoff across all claims."
    )
    parser.add_argument(
        "--claims-dir",
        type=Path,
        default=REPO_ROOT / "claims",
        help="Directory containing claim subfolders (default: ./claims)",
    )
    parser.add_argument(
        "--policies-dir",
        type=Path,
        default=REPO_ROOT / "policies",
        help="Directory containing policy PDFs (default: ./policies)",
    )
    parser.add_argument(
        "--policy-file",
        type=str,
        default="",
        help="Optional policy PDF filename inside --policies-dir (default: first PDF found)",
    )
    parser.add_argument(
        "--claim",
        action="append",
        default=[],
        help="Optional claim ID(s) to process (repeatable). Defaults to all claims.",
    )
    parser.add_argument(
        "--max-policy-chars",
        type=int,
        default=6000,
        help="Max characters to extract from the policy PDF (default: 6000)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write full JSON results.",
    )
    args = parser.parse_args()

    if not args.claims_dir.is_dir():
        print(f"Claims directory not found: {args.claims_dir}", file=sys.stderr)
        return 1

    policies = load_policies(args.policies_dir, max_chars=args.max_policy_chars)
    policy_label = args.policy_file or next(iter(policies.keys()), "none")
    policy_doc = policies.get(policy_label)

    print(
        f"Loaded {len(policies)} policy PDF(s); using '{policy_label}' "
        f"(chars={len(policy_doc['text']) if policy_doc else 0})"
    )

    claim_dirs = sorted(p for p in args.claims_dir.iterdir() if p.is_dir())
    if args.claim:
        wanted = set(args.claim)
        claim_dirs = [p for p in claim_dirs if p.name in wanted]

    if not claim_dirs:
        print("No matching claim directories found.", file=sys.stderr)
        return 1

    results: list[dict[str, Any]] = []
    for claim_dir in claim_dirs:
        summary = process_claim_dir(claim_dir, policy_doc, policy_label)
        results.append(summary)
        ok_files = sum(1 for f in summary["files"] if f["available"])
        total_chars = sum(f["char_count"] for f in summary["files"])
        print(
            f"{summary['claim_id']:10s} files={ok_files}/{summary['file_count']} "
            f"chars={total_chars:6d} lines={summary['bill_line_count']:3d} "
            f"llm={summary['llm_mode']}:{summary['llm_result'].get('status')} "
            f"reasons={','.join(summary['reason_codes'][:4])}"
        )

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(results, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        print(f"\nWrote full results to {args.output}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
