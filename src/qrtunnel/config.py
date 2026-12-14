"""Runtime configuration values."""

from pathlib import Path


class Config:
    LOCAL_PORT = 8000
    OTP = None
    CONFIG_DIR = Path.home() / ".qrtunnel"
    CONFIG_FILE = CONFIG_DIR / "config.json"
    MAX_CONTROL_BYTES = 4096
    MAX_UPLOAD_BYTES = 64 * 1024**3
    MAX_UPLOAD_FILES = 4096
    SOCKET_TIMEOUT = 30
