# Production x86_64 / arm64 image tuned for 1 GB RAM VPS (Oracle VM.Standard.E2.1.Micro)
FROM python:3.13-slim-bookworm

ARG UID=1000
ARG GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=UTC

WORKDIR /app

# Install timezone data, certs, and libatomic1 (required by Playwright 1.66+ bundled Node driver)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        libatomic1 \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies in a dedicated cached layer with --no-cache-dir
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /app/requirements.txt

# Install Chromium + OS dependencies for Playwright
RUN playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user matching typical Linux VPS UID/GID (1000:1000)
RUN groupadd -g "${GID}" botuser \
    && useradd -m -u "${UID}" -g "${GID}" -s /bin/bash botuser

# Copy application source only (runtime state & secrets are bind-mounted at runtime)
COPY bot/ /app/bot/
COPY scripts/ /app/scripts/
COPY schemas/ /app/schemas/
COPY guidelines.md /app/guidelines.md

RUN mkdir -p /app/data /app/audits /app/reports /app/secrets /app/backups \
    && chown -R botuser:botuser /app

USER botuser

HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import os, pathlib, sys, time; p = pathlib.Path(os.getenv('HEALTHCHECK_FILE', '/tmp/giveaway-auditor-heartbeat')); sys.exit(0 if p.exists() and (time.time() - float(p.read_text().strip())) < 120 else 1)"

CMD ["python", "-m", "bot"]
