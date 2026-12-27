"""Application configuration and defaults."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Hardware display dimensions for GxEPD2_730c (800x480 7-color ACeP)
DISPLAY_WIDTH = 800
DISPLAY_HEIGHT = 480
IMAGE_PART_COUNT = 8
IMAGE_PART_HEX_LENGTH = 48_000  # 24,000 bytes per part -> 192,000 bytes total

# Calibrated 7-color ACeP palette in standard RGB order (index 0..6 matches GxEPD2_730c).
# Converted from the legacy OpenCV BGR values in config/imageProcessing.json.
PALETTE_COLOR_NAMES = (
    "black",
    "white",
    "green",
    "blue",
    "red",
    "yellow",
    "orange",
)

DEFAULT_PALETTE_RGB: dict[str, list[int]] = {
    "black": [0, 0, 0],
    "white": [255, 255, 255],
    "green": [25, 250, 38],
    "blue": [0, 89, 255],
    "red": [255, 13, 13],
    "yellow": [255, 200, 0],
    "orange": [255, 53, 10],
}


@dataclass(frozen=True)
class MqttConfig:
    broker: str
    port: int = 1883
    tls: bool = False
    user: str = ""
    password: str = ""
    ca_certs: str | None = None


@dataclass
class AppConfig:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "./data")))
    config_dir: Path = field(default_factory=lambda: Path(os.environ.get("CONFIG_DIR", "./config")))
    legacy_panel_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("LEGACY_PANEL_DIR", "./eink_panel_storage"))
    )
    host: str = field(default_factory=lambda: os.environ.get("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.environ.get("PORT", "8081")))
    admin_password: str = field(default_factory=lambda: os.environ.get("ADMIN_PASSWORD", ""))
    default_timezone: str = field(default_factory=lambda: os.environ.get("TZ", "UTC"))
    mqtt_enabled: bool = field(
        default_factory=lambda: os.environ.get("MQTT_ENABLED", "true").lower() not in ("0", "false", "no")
    )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "photoframe.db"

    @property
    def originals_dir(self) -> Path:
        return self.data_dir / "originals"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def synology_cache_dir(self) -> Path:
        return self.data_dir / "synology_cache"

    @property
    def synology_connection_path(self) -> Path:
        return self.data_dir / "synology_connection.json"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.synology_cache_dir.mkdir(parents=True, exist_ok=True)

    def load_mqtt_config(self) -> MqttConfig | None:
        """Load MQTT settings from environment variables or config/mqtt_config1.cfg."""
        env_broker = os.environ.get("MQTT_BROKER", "").strip()
        file_data: dict[str, Any] = {}
        cfg_file = self.config_dir / "mqtt_config1.cfg"
        if cfg_file.is_file():
            try:
                file_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                file_data = {}

        broker = env_broker or str(file_data.get("broker", "")).strip()
        if not broker:
            return None

        port = int(os.environ.get("MQTT_PORT", file_data.get("port", 1883)))
        tls_env = os.environ.get("MQTT_TLS")
        if tls_env is not None:
            tls = tls_env.lower() in ("1", "true", "yes")
        else:
            tls = bool(file_data.get("tls", False))

        user = os.environ.get("MQTT_USER", str(file_data.get("user", "")))
        password = os.environ.get("MQTT_PASSWORD", str(file_data.get("password", "")))
        ca_certs = os.environ.get("MQTT_CA_CERTS", file_data.get("ca_certs"))
        return MqttConfig(
            broker=broker,
            port=port,
            tls=tls,
            user=user,
            password=password,
            ca_certs=ca_certs or None,
        )


def normalize_palette(raw: dict[str, Any] | None) -> dict[str, list[int]]:
    """Validate and normalize a 7-color RGB palette dictionary."""
    result: dict[str, list[int]] = {}
    source = raw if isinstance(raw, dict) else {}
    for name in PALETTE_COLOR_NAMES:
        default_rgb = DEFAULT_PALETTE_RGB[name]
        val = source.get(name, default_rgb)
        if isinstance(val, (list, tuple)) and len(val) == 3:
            rgb = [max(0, min(255, int(c))) for c in val]
        else:
            rgb = list(default_rgb)
        result[name] = rgb
    return result
