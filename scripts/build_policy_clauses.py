"""Generate policies/<plan>/v1/clauses.json from the three policy wording PDFs."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POLICIES_DIR = ROOT / "policies"

PLAN_FILES = {
    "smart": "smart_policy_wording.pdf",
    "family": "family_policy_wording.pdf",
    "senior": "senior_policy_wording.pdf",
}

_SECTION_RE = re.compile(r"^(\d+\.\d+)\s+(.+)$")


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def build_plan_clauses(plan: str, pdf_path: Path) -> dict:
    raw_bytes = pdf_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    clauses: list[dict] = []
    try:
        import pymupdf  # type: ignore[import-not-found]

        with pymupdf.open(pdf_path) as doc:
            for page_idx, page in enumerate(doc, start=1):
                text = page.get_text("text") or ""
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                current_sec = None
                current_buf: list[str] = []
                for line in lines:
                    m = _SECTION_RE.match(line)
                    if m:
                        if current_sec and current_buf:
                            clauses.append(
                                {
                                    "document": pdf_path.name,
                                    "page": page_idx,
                                    "section": current_sec,
                                    "quote": _norm_ws(" ".join(current_buf)),
                                }
                            )
                        current_sec = m.group(1)
                        current_buf = [m.group(2)]
                    elif current_sec:
                        current_buf.append(line)
                if current_sec and current_buf:
                    clauses.append(
                        {
                            "document": pdf_path.name,
                            "page": page_idx,
                            "section": current_sec,
                            "quote": _norm_ws(" ".join(current_buf)),
                        }
                    )
    except Exception:
        pass
    return {
        "plan": plan,
        "document": pdf_path.name,
        "source_sha256": sha256,
        "clauses": clauses,
    }


def main() -> None:
    for plan, filename in PLAN_FILES.items():
        pdf_path = POLICIES_DIR / filename
        if not pdf_path.is_file():
            print(f"Skipping missing {pdf_path}")
            continue
        out_dir = POLICIES_DIR / plan / "v1"
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = build_plan_clauses(plan, pdf_path)
        out_path = out_dir / "clauses.json"
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote {out_path} ({len(payload['clauses'])} clauses)")


if __name__ == "__main__":
    main()
