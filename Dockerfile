FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    DATA_REGION=IN \
    SOAP_MODE=mock \
    LLM_MODE=disabled

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-eng \
        tesseract-ocr-hin \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 copilot \
    && useradd --system --uid 10001 --gid copilot --home-dir /home/copilot copilot \
    && mkdir -p /data \
    && chown copilot:copilot /data

WORKDIR /app

COPY pyproject.toml ./
COPY copilot ./copilot
RUN pip install --no-cache-dir ".[ocr]" \
    && pip check

COPY scripts ./scripts
COPY config ./config
COPY policies ./policies

USER 10001:10001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()" || exit 1

CMD ["uvicorn", "copilot.main:app", "--host", "0.0.0.0", "--port", "8000"]
