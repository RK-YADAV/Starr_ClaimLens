from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_QUALITY_CONFIG: dict[str, Any] = {
    "minimum_ocr_confidence": 0.65,
    "total_mismatch_tolerance_inr": "1.00",
    "low_quality_score": 40,
    "minimum_resolution_dpi": 100,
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


def preprocess_image(image: Any) -> Any:
    """Apply lightweight OpenCV preprocessing if installed; otherwise return image."""
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return image

    try:
        arr = np.array(image.convert("RGB"))
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
        denoised = cv2.medianBlur(gray, 3)
        thresh = cv2.adaptiveThreshold(
            denoised,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            31,
            11,
        )
        return Image.fromarray(thresh)
    except Exception:
        return image


def _ocr_pil_image(
    image: Any,
    lang: str = "eng+hin",
    preprocess: bool = True,
    timeout: int = 30,
) -> tuple[str, float | None, str]:
    import pytesseract  # type: ignore[import-not-found]

    target = preprocess_image(image) if preprocess else image
    used_lang = lang
    try:
        data = pytesseract.image_to_data(
            target,
            lang=lang,
            output_type=pytesseract.Output.DICT,
            timeout=timeout,
        )
    except Exception:
        used_lang = "eng"
        data = pytesseract.image_to_data(
            target,
            lang="eng",
            output_type=pytesseract.Output.DICT,
            timeout=timeout,
        )

    words: list[str] = []
    confs: list[float] = []
    texts = data.get("text", [])
    raw_confs = data.get("conf", [])
    for word, raw_conf in zip(texts, raw_confs):
        if word and str(word).strip():
            words.append(str(word).strip())
        try:
            c = float(raw_conf)
            if c >= 0:
                confs.append(c / 100.0)
        except (TypeError, ValueError):
            continue

    text = " ".join(words)
    if not text.strip():
        try:
            text = pytesseract.image_to_string(target, lang=used_lang, timeout=timeout)
        except Exception:
            text = ""
    confidence = round(sum(confs) / len(confs), 4) if confs else None
    return text, confidence, used_lang


def _ocr_pdf(
    path: Path,
    lang: str = "eng+hin",
    dpi: int = 200,
    preprocess: bool = True,
    quality_config: dict[str, Any] | None = None,
) -> OcrDocumentResult:
    cfg = quality_config or load_quality_config()
    render_dpi = max(dpi, int(cfg.get("minimum_resolution_dpi", 100)))
    digest = _sha256(path)
    try:
        import fitz  # type: ignore[import-not-found]

        pages: list[OcrPageResult] = []
        used_ocr = False
        with fitz.open(path) as document:
            for index, page in enumerate(document):
                text = page.get_text("text") or ""
                if text.strip():
                    score, band = _score_quality(None, text, cfg)
                    pages.append(
                        OcrPageResult(
                            page=index + 1,
                            text=text,
                            confidence=None,
                            quality_score=score,
                            quality_band=band,
                            method="embedded_text",
                            dpi=None,
                            language=None,
                        )
                    )
                    continue
                try:
                    from PIL import Image  # type: ignore[import-not-found]

                    pixmap = page.get_pixmap(dpi=render_dpi, alpha=False)
                    image = Image.open(io.BytesIO(pixmap.tobytes("png")))
                    ocr_text, confidence, used_lang = _ocr_pil_image(
                        image, lang=lang, preprocess=preprocess
                    )
                    used_ocr = True
                    score, band = _score_quality(confidence, ocr_text, cfg)
                    pages.append(
                        OcrPageResult(
                            page=index + 1,
                            text=ocr_text,
                            confidence=confidence,
                            quality_score=score,
                            quality_band=band,
                            method="pytesseract",
                            dpi=render_dpi,
                            language=used_lang,
                        )
                    )
                except (ImportError, OSError, RuntimeError):
                    pages.append(
                        OcrPageResult(
                            page=index + 1,
                            text="",
                            confidence=None,
                            quality_score=None,
                            quality_band="unscored",
                            method="unavailable",
                            dpi=render_dpi,
                            language=None,
                        )
                    )
        if pages:
            engine = "pymupdf+pytesseract" if used_ocr else "pymupdf"
            return OcrDocumentResult(
                path=str(path),
                filename=path.name,
                sha256=digest,
                pages=pages,
                available=True,
                engine=engine,
            )
    except (ImportError, RuntimeError, ValueError):
        pass

    binary = shutil.which("pdftotext")
    if binary:
        try:
            completed = subprocess.run(
                [binary, "-layout", str(path), "-"],
                check=True,
                capture_output=True,
                timeout=20,
            )
            text = completed.stdout.decode("utf-8", "replace")
            score, band = _score_quality(None, text, cfg)
            return OcrDocumentResult(
                path=str(path),
                filename=path.name,
                sha256=digest,
                pages=[
                    OcrPageResult(
                        page=1,
                        text=text,
                        confidence=None,
                        quality_score=score,
                        quality_band=band,
                        method="pdftotext",
                    )
                ],
                available=True,
                engine="pdftotext",
            )
        except (OSError, subprocess.SubprocessError):
            pass

    return OcrDocumentResult(
        path=str(path),
        filename=path.name,
        sha256=digest,
        pages=[],
        available=False,
        engine="unavailable",
    )


def _ocr_image(
    path: Path,
    lang: str = "eng+hin",
    preprocess: bool = True,
    quality_config: dict[str, Any] | None = None,
) -> OcrDocumentResult:
    cfg = quality_config or load_quality_config()
    digest = _sha256(path)
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(path) as image:
            text, confidence, used_lang = _ocr_pil_image(
                image, lang=lang, preprocess=preprocess
            )
        score, band = _score_quality(confidence, text, cfg)
        return OcrDocumentResult(
            path=str(path),
            filename=path.name,
            sha256=digest,
            pages=[
                OcrPageResult(
                    page=1,
                    text=text,
                    confidence=confidence,
                    quality_score=score,
                    quality_band=band,
                    method="pytesseract",
                    language=used_lang,
                )
            ],
            available=True,
            engine="pytesseract",
        )
    except (ImportError, OSError, RuntimeError):
        pass

    binary = shutil.which("tesseract")
    if binary:
        try:
            completed = subprocess.run(
                [binary, str(path), "stdout", "-l", "eng"],
                check=True,
                capture_output=True,
                timeout=30,
            )
            text = completed.stdout.decode("utf-8", "replace")
            score, band = _score_quality(None, text, cfg)
            return OcrDocumentResult(
                path=str(path),
                filename=path.name,
                sha256=digest,
                pages=[
                    OcrPageResult(
                        page=1,
                        text=text,
                        confidence=None,
                        quality_score=score,
                        quality_band=band,
                        method="tesseract_cli",
                        language="eng",
                    )
                ],
                available=True,
                engine="tesseract_cli",
            )
        except (OSError, subprocess.SubprocessError):
            pass

    return OcrDocumentResult(
        path=str(path),
        filename=path.name,
        sha256=digest,
        pages=[],
        available=False,
        engine="unavailable",
    )


def run_ocr(
    path: Path,
    lang: str | None = None,
    dpi: int = 200,
    preprocess: bool = True,
    quality_config: dict[str, Any] | None = None,
) -> OcrDocumentResult:
    """Run OCR / text extraction on a claim or policy document (PDF or image)."""
    target_lang = lang or os.getenv("OCR_LANG", "eng+hin")
    if path.suffix.casefold() == ".pdf":
        return _ocr_pdf(
            path,
            lang=target_lang,
            dpi=dpi,
            preprocess=preprocess,
            quality_config=quality_config,
        )
    return _ocr_image(
        path,
        lang=target_lang,
        preprocess=preprocess,
        quality_config=quality_config,
    )


def extract_policy_ocr(path: Path, max_chars: int = 40000) -> dict[str, Any]:
    """Extract policy wording text from a policy PDF for LLM settlement handoff."""
    result = run_ocr(path, preprocess=False)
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
