from __future__ import annotations

import hashlib
import math
import os
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from copilot.extraction import (
    FoundryVisionExtractor,
    RenderedPage,
    Tier2Extractor,
    extracted_data_as_text,
)

DEFAULT_QUALITY_CONFIG: dict[str, Any] = {
    "minimum_ocr_confidence": 0.65,
    "total_mismatch_tolerance_inr": "1.00",
    "low_quality_score": 40,
    "minimum_resolution_dpi": 100,
    "minimum_embedded_text_words": 8,
}


@dataclass
class OcrPageResult:
    page: int
    text: str
    confidence: float | None = None
    quality_score: int | None = None
    quality_band: str = "unscored"
    method: str = "none"
    dpi: int | None = None
    language: str | None = None
    line_provenance: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OcrDocumentResult:
    path: str
    filename: str
    sha256: str
    pages: list[OcrPageResult] = field(default_factory=list)
    available: bool = False
    engine: str = "unavailable"

    @property
    def full_text(self) -> str:
        return "\n".join(page.text for page in self.pages if page.text)

    @property
    def page_tuples(self) -> list[tuple[int, str]]:
        return [(page.page, page.text) for page in self.pages]

    @property
    def avg_confidence(self) -> float | None:
        scores = [p.confidence for p in self.pages if p.confidence is not None]
        if not scores:
            return None
        return round(sum(scores) / len(scores), 4)

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "filename": self.filename,
            "sha256": self.sha256,
            "available": self.available,
            "engine": self.engine,
            "avg_confidence": self.avg_confidence,
            "page_count": len(self.pages),
            "pages": [p.as_dict() for p in self.pages],
        }


def load_quality_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (Path(__file__).resolve().parent.parent / "config" / "quality.yaml")
    if not path.is_file():
        return dict(DEFAULT_QUALITY_CONFIG)
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            merged = dict(DEFAULT_QUALITY_CONFIG)
            merged.update(loaded)
            return merged
    except Exception:
        pass
    return dict(DEFAULT_QUALITY_CONFIG)


def _score_quality(
    confidence: float | None,
    text: str,
    quality_config: dict[str, Any] | None = None,
) -> tuple[int | None, str]:
    if confidence is None:
        if text.strip():
            return 100, "good"
        return None, "unscored"
    cfg = quality_config or load_quality_config()
    score = max(0, min(100, int(round(confidence * 100))))
    low_score = int(cfg.get("low_quality_score", 40))
    min_conf = float(cfg.get("minimum_ocr_confidence", 0.65)) * 100
    if score < low_score:
        return score, "low"
    if score < min_conf:
        return score, "review"
    return score, "good"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _line_provenance(page: Any) -> list[dict[str, Any]]:
    provenance: list[dict[str, Any]] = []
    line_number = 0
    page_data = page.get_text("dict")
    for block in page_data.get("blocks", []):
        for line in block.get("lines", []):
            text = "".join(
                span.get("text", "") for span in line.get("spans", [])
            ).strip()
            if not text:
                continue
            line_number += 1
            bbox = line.get("bbox")
            provenance.append(
                {
                    "line": line_number,
                    "text": text,
                    "bbox": list(bbox) if bbox else None,
                }
            )
    return provenance


def _needs_tier2(
    page: Any,
    text: str,
    quality_config: dict[str, Any] | None = None,
) -> bool:
    stripped = text.strip()
    cfg = quality_config or load_quality_config()
    min_words = int(cfg.get("minimum_embedded_text_words", 8))
    if not stripped or len(stripped.split()) < min_words:
        return True
    if stripped.count("\ufffd") / len(stripped) > 0.02:
        return True

    lines = [line for line in stripped.splitlines() if line.strip()]
    amount_count = re.compile(r"(?<!\w)\d[\d,]*(?:\.\d{1,2})?(?!\w)")
    if sum(len(amount_count.findall(line)) >= 2 for line in lines) >= 3:
        return True
    if sum(bool(re.search(r"\s{3,}", line)) for line in lines) >= 3:
        return True

    form_labels = re.compile(
        r"\b(name|date|address|patient|member|signature|policy number)\s*:",
        re.IGNORECASE,
    )
    if len(form_labels.findall(stripped)) >= 4 and re.search(
        r"_{3,}|□|☐|\[\s*\]", stripped
    ):
        return True

    try:
        width = float(page.rect.width)
        left_blocks = 0
        right_blocks = 0
        for block in page.get_text("blocks"):
            if len(block) < 5 or len(str(block[4]).strip()) < 20:
                continue
            if float(block[0]) < width * 0.42:
                left_blocks += 1
            elif float(block[0]) > width * 0.58:
                right_blocks += 1
        if left_blocks >= 2 and right_blocks >= 2:
            return True
    except (AttributeError, TypeError, ValueError):
        return False
    return False


_local_ocr_lock = threading.Lock()
_local_ocr_engine: Any = None
_local_ocr_engine_name: str | None = None


def _get_local_ocr_engine() -> tuple[str | None, Any]:
    """Lazily initialise the lock-guarded local OCR engine (default: rapidocr)."""
    engine_name = os.getenv("OCR_LOCAL_ENGINE", "rapidocr").strip().casefold()
    if engine_name in {"off", "none", "disabled", ""}:
        return None, None
    global _local_ocr_engine, _local_ocr_engine_name
    with _local_ocr_lock:
        if _local_ocr_engine is not None and _local_ocr_engine_name == engine_name:
            return engine_name, _local_ocr_engine
        if engine_name == "rapidocr":
            try:
                from rapidocr import RapidOCR  # type: ignore[import-not-found]
            except ImportError:
                try:
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
                except ImportError:
                    return None, None
            _local_ocr_engine = RapidOCR(params={"Global.use_cls": False})
            _local_ocr_engine_name = engine_name
            return engine_name, _local_ocr_engine
    return None, None


def _quad_to_bbox_and_angle(quad: Any) -> tuple[list[float], list[float], float, float]:
    """Return (bbox [x0,y0,x1,y1], center [cx,cy], angle_rad, length) from a 4-point quad."""
    pts = [(float(p[0]), float(p[1])) for p in quad]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    bbox = [min(xs), min(ys), max(xs), max(ys)]
    cx = sum(xs) / len(xs)
    cy = sum(ys) / len(ys)
    dx = pts[1][0] - pts[0][0]
    dy = pts[1][1] - pts[0][1]
    length = math.hypot(dx, dy)
    angle = math.atan2(dy, dx) if length > 0 else 0.0
    return bbox, [cx, cy], angle, length


def _deskew_and_group_rows(tokens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute skew from median angle of long quads, deskew centres, and assign row indices."""
    if not tokens:
        return []
    angles = sorted(t["_angle"] for t in tokens if t["_len"] > 20)
    skew = angles[len(angles) // 2] if angles else 0.0
    cos_a = math.cos(-skew)
    sin_a = math.sin(-skew)
    for t in tokens:
        cx, cy = t["center"]
        rx = cx * cos_a - cy * sin_a
        ry = cx * sin_a + cy * cos_a
        t["center"] = [round(rx, 4), round(ry, 4)]
        t.pop("_angle", None)
        t.pop("_len", None)
    heights = sorted(
        max(1e-4, t["bbox"][3] - t["bbox"][1]) for t in tokens if t.get("bbox")
    )
    med_h = heights[len(heights) // 2] if heights else 0.02
    row_tol = max(0.005, med_h * 0.6)
    tokens.sort(key=lambda t: (t["center"][1], t["center"][0]))
    row_idx = 0
    row_y: float | None = None
    for idx, t in enumerate(tokens, start=1):
        cy = t["center"][1]
        if row_y is None:
            row_y = cy
            row_idx = 1
        elif abs(cy - row_y) > row_tol:
            row_idx += 1
            row_y = cy
        t["row"] = row_idx
    tokens.sort(key=lambda t: (t["row"], t["center"][0]))
    for idx, t in enumerate(tokens, start=1):
        t["line"] = idx
    return tokens


def _rows_to_text(tokens: list[dict[str, Any]], gap: float = 0.08) -> str:
    out: list[str] = []
    row = None
    prev = None
    for index, token in enumerate(tokens):
        token_row = token.get("row", index + 1)
        if token_row is None:
            token_row = index + 1
        if token_row != row:
            out.append(str(token.get("text", "")))
            row = token_row
        else:
            bbox, prev_bbox = token.get("bbox") or [0, 0, 0, 0], (prev or {}).get("bbox") or [0, 0, 0, 0]
            sep = " | " if prev and bbox[0] - prev_bbox[2] > gap else " "
            out[-1] += sep + str(token.get("text", ""))
        prev = token
    return "\n".join(out)


def _is_weak_page(
    lines: list[dict[str, Any]],
    quality_config: dict[str, Any] | None = None,
) -> bool:
    """Weak-page rule: no lines, <3 lines, mean conf < min_conf+0.15, or >25% lines <0.6."""
    if not lines or len(lines) < 3:
        return True
    cfg = quality_config or load_quality_config()
    min_conf = float(cfg.get("minimum_ocr_confidence", 0.65))
    confs = [float(l["confidence"]) for l in lines if l.get("confidence") is not None]
    if not confs:
        return True
    mean_conf = sum(confs) / len(confs)
    if mean_conf < min_conf + 0.15:
        return True
    below = sum(1 for c in confs if c < 0.6)
    if below / len(confs) > 0.25:
        return True
    return False


def _run_local_ocr_on_bytes(
    image_bytes: bytes,
    page_width: float = 1.0,
    page_height: float = 1.0,
) -> tuple[str | None, list[dict[str, Any]]]:
    engine_name, engine = _get_local_ocr_engine()
    if engine is None:
        return None, []
    try:
        raw = engine(image_bytes)
    except Exception:
        return engine_name, []
    # Support both rapidocr>=3 (object with .boxes/.txts/.scores) and tuple return
    items: list[tuple[Any, str, float]] = []
    if hasattr(raw, "boxes") and hasattr(raw, "txts") and hasattr(raw, "scores"):
        boxes = raw.boxes if raw.boxes is not None else []
        txts = raw.txts if raw.txts is not None else []
        scores = raw.scores if raw.scores is not None else []
        for b, t, s in zip(boxes, txts, scores):
            items.append((b, str(t).strip(), float(s)))
    elif isinstance(raw, tuple) and raw and isinstance(raw[0], list):
        for entry in raw[0]:
            if len(entry) >= 3:
                items.append((entry[0], str(entry[1]).strip(), float(entry[2])))
    elif isinstance(raw, list):
        for entry in raw:
            if len(entry) >= 3:
                items.append((entry[0], str(entry[1]).strip(), float(entry[2])))
    w = max(1.0, page_width)
    h = max(1.0, page_height)
    tokens: list[dict[str, Any]] = []
    for quad, text, conf in items:
        if not text:
            continue
        bbox, center, angle, length = _quad_to_bbox_and_angle(quad)
        norm_bbox = [
            round(bbox[0] / w, 4),
            round(bbox[1] / h, 4),
            round(bbox[2] / w, 4),
            round(bbox[3] / h, 4),
        ]
        norm_center = [center[0] / w, center[1] / h]
        tokens.append(
            {
                "text": text,
                "confidence": round(max(0.0, min(1.0, conf)), 4),
                "bbox": norm_bbox,
                "center": norm_center,
                "_angle": angle,
                "_len": length,
            }
        )
    grouped = _deskew_and_group_rows(tokens)
    return engine_name, grouped


def _render_pdf_with_pypdfium2(path: Path, dpi: int = 200) -> list[tuple[int, bytes, int, int]]:
    import pypdfium2 as pdfium  # type: ignore[import-not-found]

    doc = pdfium.PdfDocument(str(path))
    rendered: list[tuple[int, bytes, int, int]] = []
    scale = dpi / 72.0
    for idx in range(len(doc)):
        page = doc[idx]
        bitmap = page.render(scale=scale)
        pil_img = bitmap.to_pil()
        import io

        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        rendered.append((idx + 1, buf.getvalue(), pil_img.width, pil_img.height))
    return rendered


def _ocr_pdf(
    path: Path,
    dpi: int = 200,
    quality_config: dict[str, Any] | None = None,
    tier2_extractor: Tier2Extractor | None = None,
) -> OcrDocumentResult:
    cfg = quality_config or load_quality_config()
    render_dpi = max(dpi, int(cfg.get("minimum_resolution_dpi", 100)))
    digest = _sha256(path)

    try:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
        document = pdfium.PdfDocument(str(path))
    except Exception:
        if tier2_extractor is not None:
            raise
        return OcrDocumentResult(
            path=str(path), filename=path.name, sha256=digest,
            pages=[], available=False, engine="unavailable",
        )

    pages: list[OcrPageResult] = []
    used_text = False
    used_rapidocr = False
    rapidocr_attempted = False
    used_vision = False

    try:
        for index in range(len(document)):
            page = document[index]
            page_number = index + 1
            text = ""
            try:
                text_page = page.get_textpage()
                text = text_page.get_text_range() or ""
                if hasattr(text_page, "close"):
                    text_page.close()
            except (AttributeError, TypeError, ValueError, RuntimeError):
                text = ""

            if text.strip() and not _needs_tier2(page, text, cfg):
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                score, band = _score_quality(None, text, cfg)
                pages.append(OcrPageResult(
                    page=page_number,
                    text=text,
                    confidence=None,
                    quality_score=score,
                    quality_band=band,
                    method="embedded_text",
                    dpi=None,
                    line_provenance=[
                        {"line": line_number, "text": line, "bbox": None}
                        for line_number, line in enumerate(lines, start=1)
                    ],
                ))
                used_text = True
                continue

            bitmap = page.render(scale=render_dpi / 72.0)
            pil_img = bitmap.to_pil()
            import io
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG")
            image_bytes = buf.getvalue()
            eng, rapid_lines = _run_local_ocr_on_bytes(
                image_bytes, float(pil_img.width), float(pil_img.height)
            )
            if eng:
                rapidocr_attempted = True

            if eng and rapid_lines and not _is_weak_page(rapid_lines, cfg):
                confs = [float(line["confidence"]) for line in rapid_lines if line.get("confidence") is not None]
                mean_conf = sum(confs) / len(confs) if confs else None
                page_text = _rows_to_text(rapid_lines)
                score, band = _score_quality(mean_conf, page_text, cfg)
                pages.append(OcrPageResult(
                    page=page_number,
                    text=page_text,
                    confidence=round(mean_conf, 4) if mean_conf is not None else None,
                    quality_score=score,
                    quality_band=band,
                    method=f"local_{eng}",
                    dpi=render_dpi,
                    line_provenance=rapid_lines,
                ))
                used_rapidocr = True
                continue

            if tier2_extractor is not None:
                extracted = tier2_extractor.extract_batch([
                    RenderedPage(page_number=page_number, image=image_bytes)
                ])
                if set(extracted) != {page_number}:
                    raise ValueError("Tier 2 extractor returned incomplete page results")
                page_text = extracted_data_as_text(extracted[page_number])
                used_vision = True
                pages.append(OcrPageResult(
                    page=page_number,
                    text=page_text,
                    confidence=None,
                    quality_score=None,
                    quality_band="review",
                    method="gpt-4.1-mini-vision",
                    dpi=render_dpi,
                    line_provenance=[
                        {"line": line_number, "text": line, "bbox": None}
                        for line_number, line in enumerate(page_text.splitlines(), start=1)
                        if line.strip()
                    ],
                ))
            else:
                pages.append(OcrPageResult(
                    page=page_number,
                    text=_rows_to_text(rapid_lines),
                    confidence=None,
                    quality_score=None,
                    method="local_rapidocr_weak" if rapid_lines else "tier2_unavailable",
                    quality_band="low" if rapid_lines else "unscored",
                    dpi=render_dpi,
                    line_provenance=rapid_lines,
                ))
    finally:
        close = getattr(document, "close", None)
        if close:
            close()

    parts = ["pdfium"]
    if used_text:
        parts.append("text")
    if used_rapidocr or rapidocr_attempted:
        parts.append("rapidocr")
    if used_vision:
        parts.append("llm-vision")
    if not used_text and not used_rapidocr and not used_vision:
        parts.append("tier2_unavailable")

    return OcrDocumentResult(
        path=str(path), filename=path.name, sha256=digest,
        pages=pages, available=bool(pages) and any(page.text.strip() for page in pages),
        engine="+".join(parts),
    )

def _ocr_image(
    path: Path,
    tier2_extractor: Tier2Extractor | None = None,
) -> OcrDocumentResult:
    digest = _sha256(path)
    img_bytes = path.read_bytes()
    # Try local RapidOCR first for images
    try:
        from PIL import Image  # type: ignore[import-not-found]
        import io
        with Image.open(io.BytesIO(img_bytes)) as im:
            w, h = im.size
    except Exception:
        w, h = 1, 1
    eng, lines = _run_local_ocr_on_bytes(img_bytes, float(w), float(h))
    if eng and lines and not _is_weak_page(lines):
        confs = [float(l["confidence"]) for l in lines if l.get("confidence") is not None]
        mean_conf = (sum(confs) / len(confs)) if confs else None
        page_text = _rows_to_text(lines)
        score, band = _score_quality(mean_conf, page_text)
        return OcrDocumentResult(
            path=str(path),
            filename=path.name,
            sha256=digest,
            pages=[
                OcrPageResult(
                    page=1,
                    text=page_text,
                    confidence=round(mean_conf, 4) if mean_conf is not None else None,
                    quality_score=score,
                    quality_band=band,
                    method=f"local_{eng}",
                    line_provenance=lines,
                )
            ],
            available=True,
            engine=eng,
        )
    if tier2_extractor is not None:
        image_type = "image/png" if path.suffix.casefold() == ".png" else "image/jpeg"
        extracted = tier2_extractor.extract_batch(
            [RenderedPage(page_number=1, image=path.read_bytes(), mime_type=image_type)]
        )
        if set(extracted) != {1}:
            raise ValueError("Tier 2 extractor returned incomplete image results")
        text = extracted_data_as_text(extracted[1])
        return OcrDocumentResult(
            path=str(path),
            filename=path.name,
            sha256=digest,
            pages=[
                OcrPageResult(
                    page=1,
                    text=text,
                    confidence=None,
                    quality_score=None,
                    quality_band="review",
                    method="gpt-4.1-mini-vision",
                    line_provenance=[
                        {"line": line_number, "text": line, "bbox": None}
                        for line_number, line in enumerate(text.splitlines(), start=1)
                    ],
                )
            ],
            available=True,
            engine="gpt-4.1-mini-vision",
        )
    return OcrDocumentResult(
        path=str(path),
        filename=path.name,
        sha256=digest,
        pages=[
            OcrPageResult(
                page=1,
                text="",
                confidence=None,
                quality_score=None,
                quality_band="unscored",
                method="tier2_unavailable",
            )
        ],
        available=False,
        engine="tier2_unavailable",
    )


def run_ocr(
    path: Path,
    dpi: int = 200,
    quality_config: dict[str, Any] | None = None,
    tier2_extractor: Tier2Extractor | None = None,
) -> OcrDocumentResult:
    """Extract clean PDF text locally and escalate only flagged pages."""
    extractor = tier2_extractor or FoundryVisionExtractor.from_environment()
    if path.suffix.casefold() == ".pdf":
        return _ocr_pdf(
            path,
            dpi=dpi,
            quality_config=quality_config,
            tier2_extractor=extractor,
        )
    return _ocr_image(
        path,
        tier2_extractor=extractor,
    )


def extract_policy_ocr(path: Path, max_chars: int = 40000) -> dict[str, Any]:
    """Extract policy wording text from a policy PDF for LLM settlement handoff."""
    result = run_ocr(path)
    text = result.full_text[:max_chars]
    return {
        "filename": result.filename,
        "sha256": result.sha256,
        "available": result.available,
        "engine": result.engine,
        "avg_confidence": result.avg_confidence,
        "page_count": len(result.pages),
        "text": text,
    }
