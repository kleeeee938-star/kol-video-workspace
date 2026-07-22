FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_ROOT=/app/app/data \
    KB_ROOT=/app/knowledge-base \
    BLOGGER_DISTILLER_DIR=/app/blogger-distiller \
    HOME=/app/app/data/runtime-home

WORKDIR /app

ARG BLOGGER_DISTILLER_COMMIT=167f21baadcb4b614a9a25268df8ca1e23e48ae7
COPY patches/blogger-distiller-economy.patch /tmp/blogger-distiller-economy.patch
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg git \
    && git clone https://github.com/otter1101/blogger-distiller.git /app/blogger-distiller \
    && cd /app/blogger-distiller \
    && git checkout "$BLOGGER_DISTILLER_COMMIT" \
    && find scripts -type f -name '*.py' -exec sed -i 's/\r$//' {} + \
    && git apply --check /tmp/blogger-distiller-economy.patch \
    && git apply /tmp/blogger-distiller-economy.patch \
    && rm -rf /app/blogger-distiller/.git \
    && apt-get purge -y git \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY alembic.ini ./alembic.ini
COPY knowledge-base/ ./knowledge-base/
COPY app/ ./app/
COPY entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh && mkdir -p /app/app/data/uploads /app/app/data/models /app/app/data/runtime-home

EXPOSE 8000
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
