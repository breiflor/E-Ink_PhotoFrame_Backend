FROM python:3.10-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

# Minimal runtime dependency required by opencv-python-headless
RUN apt-get update && \
    apt-get install -y --no-install-recommends libglib2.0-0 && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Runtime directories (mount host volumes here for persistence and configuration):
#   /app/config             - JSON configs and mqtt_config1.cfg
#   /app/storage            - Processed PNG and CSV image files
#   /app/eink_panel_storage - Per-panel state JSON files
#   /app/sync_folder        - Source photos synced by ImageHandler
RUN mkdir -p storage eink_panel_storage sync_folder

CMD ["python3", "Configurator.py"]
