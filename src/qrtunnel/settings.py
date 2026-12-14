"""Private, atomic storage for the existing local JSON settings."""

import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class HotspotSettings:
    ssid: str
    password: str = ""
    security: str = "WPA"


class LocalSettings:
    def __init__(self, path):
        self.path = Path(path)

    def read(self):
        try:
            with self.path.open(encoding="utf-8") as source:
                data = json.load(source)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+b") as lockfile:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    lockfile.write(b"0")
                    lockfile.flush()
                lockfile.seek(0)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            yield

    def write_locked(self, data):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                delete=False,
            ) as destination:
                temporary = Path(destination.name)
                json.dump(data, destination, indent=2)
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def save(self, data):
        with self.locked():
            self.write_locked(data)

    def set(self, key, value):
        with self.locked():
            data = self.read()
            data[key] = value
            self.write_locked(data)

    def ngrok_token(self):
        token = self.read().get("ngrok_authtoken")
        return token if isinstance(token, str) and token else None

    def hotspot(self):
        data = self.read().get("hotspot")
        if not isinstance(data, dict) or not isinstance(data.get("ssid"), str) or not data["ssid"]:
            return None
        password = data.get("password", "")
        security = data.get("security", "WPA")
        if not isinstance(password, str) or security not in ("WPA", "WEP", "nopass"):
            return None
        return HotspotSettings(data["ssid"], password, security)

    def save_hotspot(self, hotspot):
        self.set("hotspot", asdict(hotspot))
