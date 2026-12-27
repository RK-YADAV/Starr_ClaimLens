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

_SECTION_RE = re.compile(r"(?<!\S)(\d+\.\d+)\s+(.+?)(?=(?:\s+\d+\.\d+\s+|$))")
_TOP_RE = re.compile(r"^\d+\.\s+[A-Z]")


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def build_plan_clauses(plan: str, pdf_path: Path) -> dict:
    raw_bytes = pdf_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    clauses: list[dict] = []
    import pypdfium2 as pdfium  # type: ignore[import-not-found]

    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        for page_idx in range(1, len(pdf) + 1):
            page = pdf[page_idx - 1]
            text_page = page.get_textpage()
            try:
                text = text_page.get_text_range() or ""
            finally:
                close = getattr(text_page, "close", None)
                if close:
                    close()
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            current_sec = None
            current_title = ""
            current_buf: list[str] = []
            def flush() -> None:
                if current_sec and current_buf:
                    quote = _norm_ws(" ".join(current_buf))
                    clauses.append({"document": pdf_path.name, "page": page_idx,
                                    "section": current_sec, "title": current_title,
                                    "quote": quote})
            for line in lines:
                if _TOP_RE.match(line):
                    flush()
                    current_sec = None
                    current_buf = []
                    current_title = ""
                    continue
                matches = list(_SECTION_RE.finditer(line))
                if matches:
                    before = line[:matches[0].start()].strip()
                    if current_sec and before:
                        current_buf.append(before)
                    flush()
                    for pos, m in enumerate(matches):
                        if pos:
                            flush()
                        current_sec = m.group(1)
                        text = m.group(2).strip()
                        current_title = text.split(".", 1)[0][:120]
                        current_buf = [text]
                elif current_sec:
                    current_buf.append(line)
            flush()
    finally:
        close = getattr(pdf, "close", None)
        if close:
            close()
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
