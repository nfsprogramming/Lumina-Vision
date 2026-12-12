# syntax=docker/dockerfile:1

FROM python:3.12.8-slim-bookworm AS builder

ARG REQUIREMENTS_FILE=requirements-render.txt

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements-render.txt requirements.txt ./
RUN pip install --upgrade pip && \
    pip install -r "${REQUIREMENTS_FILE}"

# Pre-download NLTK data so runtime stays read-only and offline-ready
RUN mkdir -p /opt/nltk_data && \
    python -c "import nltk; nltk.download('punkt', download_dir='/opt/nltk_data', quiet=True); nltk.download('stopwords', download_dir='/opt/nltk_data', quiet=True)"


FROM python:3.12.8-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    NLTK_DATA="/opt/nltk_data" \
    PORT="8001"

RUN apt-get update && \
    apt-get install -y --no-install-recommends libglib2.0-0 && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --gid 10001 appgroup && \
    useradd --uid 10001 --gid appgroup --shell /usr/sbin/nologin --create-home appuser

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/nltk_data /opt/nltk_data
COPY --chown=appuser:appgroup main.py ./

USER appuser

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=3)" || exit 1

CMD ["gunicorn", "main:app", "-k", "uvicorn.workers.UvicornWorker", "--bind", "0.0.0.0:8001", "--workers", "2", "--timeout", "120", "--access-logfile", "-"]
