from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from copilot.agents import ClaimLensOrchestrator, ClaimWorkflowState, PolicyRetriever
from copilot.agents.policy_rag import chunk_text
from copilot.ocr import extract_policy_ocr
from copilot.pipeline import extract_document_with_ocr


def build_policy_retriever(policies_dir: Path) -> PolicyRetriever:
    chunks = []
    if policies_dir.is_dir():
        for pdf in sorted(policies_dir.glob("*.pdf")):
            pol = extract_policy_ocr(pdf, max_chars=80000)
            if pol.get("text"):
                chunks.extend(chunk_text(pdf.name, pol["text"]))
    return PolicyRetriever(chunks)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the Starr ClaimLens multi-agent workflow (EN/HI) on claim folders."
    )
    parser.add_argument("--claims-dir", type=Path, default=REPO_ROOT / "claims")
    parser.add_argument("--policies-dir", type=Path, default=REPO_ROOT / "policies")
    parser.add_argument("--policy-number", type=str, default="POL-DEMO")
    parser.add_argument("--language", choices=["en", "hi"], default="en")
    parser.add_argument("--claim", action="append", default=[])
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    retriever = build_policy_retriever(args.policies_dir)
    orchestrator = ClaimLensOrchestrator(retriever=retriever)
    print(f"Indexed {len(retriever.chunks)} policy chunk(s) from {args.policies_dir}")

    claim_dirs = sorted(p for p in args.claims_dir.iterdir() if p.is_dir())
    if args.claim:
        wanted = set(args.claim)
        claim_dirs = [p for p in claim_dirs if p.name in wanted]

    results = []
    for claim_dir in claim_dirs:
        docs, hashes = [], []
        for path in sorted(p for p in claim_dir.iterdir() if p.is_file()):
            ocr_doc, category = extract_document_with_ocr(path)
            docs.append(
                {
                    "file_id": ocr_doc.sha256[:12],
                    "filename": ocr_doc.filename,
                    "classification": category,
                    "avg_confidence": ocr_doc.avg_confidence,
                    "pages": ocr_doc.page_tuples,
                }
            )
            hashes.append(ocr_doc.sha256)
        state = ClaimWorkflowState(
            claim_id=claim_dir.name,
            policy_number=args.policy_number,
            language=args.language,
            documents=docs,
            file_hashes=hashes,
        )
        orchestrator.run(state)
        results.append(state.as_dict())
        decision = state.decision.decision if state.decision else "none"
        print(
            f"{state.claim_id:10s} scripts={','.join(state.detected_scripts) or '-':5s} "
            f"decision={decision:7s} risk={state.risk_score:.2f} "
            f"flags={len(state.risk_flags)} clauses={len(state.policy_chunks)}"
        )

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(results, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        print(f"Wrote multi-agent report to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
