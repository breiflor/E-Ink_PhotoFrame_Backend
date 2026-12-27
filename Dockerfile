FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data \
    CONFIG_DIR=/app/config \
    LEGACY_PANEL_DIR=/app/eink_panel_storage \
    PORT=8081

# Minimal runtime libs for Pillow / pillow-heif
RUN apt-get update && \
    apt-get install -y --no-install-recommends libheif1 libde265-0 libjpeg62-turbo libwebp7 && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend

RUN mkdir -p /app/data /app/config /app/eink_panel_storage

EXPOSE 8081

CMD ["python3", "-m", "backend.main"]
