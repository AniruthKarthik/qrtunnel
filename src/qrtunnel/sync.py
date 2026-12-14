"""Synchronization manager between Terminal and Sender Web UI."""

import atexit
import json
import os
import queue
import shutil
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .auth import RecipientAuth
from .config import Config
from .downloads import ActiveTransferTracker
from .history import HistoryStore


def is_pid_alive(pid: int) -> bool:
    """Check whether a process with the given PID is currently alive across all platforms."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if h:
                exit_code = ctypes.c_ulong()
                # 259 is STILL_ACTIVE
                if kernel32.GetExitCodeProcess(h, ctypes.byref(exit_code)):
                    kernel32.CloseHandle(h)
                    return exit_code.value == 259
                kernel32.CloseHandle(h)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_subpath(child: Path, parent: Path) -> bool:
    """Check if child path is strictly inside parent path, cross-platform."""
    try:
        c = child.resolve()
        p = parent.resolve()
        if sys.platform == "win32":
            c_str = str(c).lower().replace("/", "\\")
            p_str = str(p).lower().replace("/", "\\")
            if not p_str.endswith("\\"):
                p_str += "\\"
            return c_str.startswith(p_str) and c_str != p_str.rstrip("\\")
        else:
            c.relative_to(p)
            return c != p
    except (ValueError, OSError):
        return False


def remove_dir_force(path: Path):
    """Safely and recursively remove a directory, handling read-only files on Windows."""

    def _handle_remove_readonly(func, p, excinfo):
        try:
            import stat

            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    try:
        shutil.rmtree(path, onerror=_handle_remove_readonly)
    except Exception:
        shutil.rmtree(path, ignore_errors=True)


def cleanup_stale_staging_dirs(force: bool = False) -> int:
    """Reap abandoned staging and report verified deletions."""
    root = Config.CONFIG_DIR / "staged"
    if root.is_symlink() or not root.is_dir():
        return 0
    reclaimed = 0
    for entry in root.iterdir():
        try:
            if entry.is_symlink() or not is_subpath(entry, root):
                continue
            if not force:
                pid_file = entry / ".owner_pid"
                try:
                    pid = int(pid_file.read_text().strip())
                except (ValueError, OSError):
                    if time.time() - entry.stat().st_mtime <= 900:
                        continue
                else:
                    if pid == os.getpid() or is_pid_alive(pid):
                        continue
            if entry.is_dir():
                size = sum(
                    child.stat().st_size
                    for child in entry.rglob("*")
                    if not child.is_symlink() and child.is_file()
                )
                remove_dir_force(entry)
            elif entry.is_file():
                size = entry.stat().st_size
                entry.unlink()
            else:
                continue
            if not entry.exists():
                reclaimed += size
        except (OSError, ValueError) as error:
            print(f"Could not clean staged path {entry}: {error}", file=sys.stderr)
    return reclaimed


class EventQueue(queue.Queue):
    """Keep a bounded queue with replaceable updates and guaranteed close delivery."""

    def publish(self, message, *, coalesce=None, expendable=False, close=False):
        with self.not_empty:
            if close:
                self.queue.clear()
            elif coalesce is not None:
                pending = next((item for item in self.queue if item[0] == coalesce), None)
                if pending is not None:
                    self.queue.remove(pending)
            if self._qsize() >= self.maxsize:
                disposable = next((item for item in self.queue if item[1]), None)
                if disposable is not None:
                    self.queue.remove(disposable)
                else:
                    if expendable:
                        return
                    self.queue.popleft()
            self._put((coalesce, expendable, message))
            self.not_empty.notify()

    def get(self, block=True, timeout=None):
        return super().get(block=block, timeout=timeout)[2]


@dataclass(frozen=True)
class TransferConfig:
    paths: Tuple[str, ...] = ()
    upload_mode: bool = False
    lan_ip: Optional[str] = None
    lan_url: Optional[str] = None
    public_url: Optional[str] = None


class SenderSync:
    HEARTBEAT_TIMEOUT = 60

    """Thread-safe synchronization hub between TUI and Sender Web UI."""

    def __init__(self, *, config_dir=None, receive_dir=None):
        self._config_dir = Path(config_dir) if config_dir is not None else None
        self.receive_dir = Path.cwd() if receive_dir is None else Path(receive_dir).resolve()
        self.transfer = TransferConfig()
        self._lock = threading.RLock()
        self.transition_lock = threading.RLock()
        self.revision = 0
        self.event_version = 0
        self.transfers = {}
        self._active_work = set()
        self._last_activity = 0.0
        self._samples = {}
        self.port: int = 6969
        self.pin: str = ""
        self.recipient_auth = RecipientAuth()
        self.range_tracker = ActiveTransferTracker()
        self.lan_ip: str = ""
        self.mode_name: str = "LAN"
        self.is_send: bool = True
        self.is_active: bool = False
        self.file_paths: List[str] = []
        self.staged_dirs: List[Path] = []
        self._stage_readers: Dict[Path, int] = {}
        self._retired_stages = set()
        self.target_url: str = ""
        self.qr_svg: str = ""
        self.status: str = "idle"  # idle, waiting, transferring, completed, stopped
        self.received_files: List[Dict[str, Any]] = []

        # Progress tracking
        self.progress: Dict[str, Any] = {
            "status": "idle",
            "label": "",
            "transferred": 0,
            "total": 0,
            "pct": 0.0,
            "speed": 0.0,
        }

        # Close and lifecycle synchronization
        self.closed_by_browser = threading.Event()
        self.closed_by_terminal = threading.Event()
        self.shutdown_event = threading.Event()
        self.transfer_started_event = threading.Event()

        # Heartbeat monitoring
        self.browser_connected = False
        self.last_heartbeat_time: float = 0.0
        self._watchdog_thread: Optional[threading.Thread] = None
        self._watchdog_stop = threading.Event()

        # SSE subscriber queues
        self._subscribers: List[queue.Queue] = []

        # Server instance reference
        self.server = None
        self.recipient_server = None
        self.servers: List[Any] = []
        self._draining_servers = set()
        self.tunnel_manager = None

    @property
    def config_dir(self):
        return self._config_dir if self._config_dir is not None else Config.CONFIG_DIR

    @property
    def history(self):
        return HistoryStore(self.config_dir)

    def stop_tunnel(self):
        with self._lock:
            manager = self.tunnel_manager
            self.tunnel_manager = None
        if manager:
            manager.stop()

    def register_server(self, server: Any, *, recipient=False):
        with self._lock:
            self.server = server
            if recipient:
                self.recipient_server = server
            if server and server not in self.servers:
                self.servers.append(server)

    def retire_server(self, server):
        server.stop_accepting_transfers()
        server.abort_clients(idle_only=True)
        try:
            server.shutdown()
        finally:
            try:
                server.server_close()
            finally:
                with self._lock:
                    if server in self.servers:
                        self.servers.remove(server)
                    if self.server is server:
                        self.server = self.servers[-1] if self.servers else None
                    if self.recipient_server is server:
                        self.recipient_server = None
                    self._draining_servers.add(server)

                def forget():
                    with self._lock:
                        self._draining_servers.discard(server)

                server.after_transfers(forget)

    def register_staged_dir(self, staging_dir: Any):
        """Register a staging directory for automatic lifecycle cleanup."""
        path = Path(staging_dir)
        with self._lock:
            if path not in self.staged_dirs:
                self.staged_dirs.append(path)

    @contextmanager
    def lease_staged_files(self, paths):
        with self._lock:
            leased = [
                stage
                for stage in self.staged_dirs
                if any(is_subpath(Path(path), stage) for path in paths)
            ]
            for stage in leased:
                self._stage_readers[stage] = self._stage_readers.get(stage, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                for stage in leased:
                    self._stage_readers[stage] -= 1
                    if not self._stage_readers[stage]:
                        del self._stage_readers[stage]
            self.reap_retired_stages()

    def reap_retired_stages(self):
        root = self.config_dir / "staged"
        with self.transition_lock:
            with self._lock:
                ready = self._retired_stages.difference(self._stage_readers)
            for stage in ready:
                if not root.is_symlink() and not stage.is_symlink() and is_subpath(stage, root):
                    remove_dir_force(stage)
                    if stage.exists():
                        continue
                with self._lock:
                    self._retired_stages.discard(stage)

    def cleanup_staged_files(self):
        """Retire the current staging generation and keep open reads valid."""
        root = self.config_dir / "staged"

        def original_paths(paths):
            return [p for p in paths if not is_subpath(Path(p), root)]

        with self.transition_lock:
            with self._lock:
                self._retired_stages.update(self.staged_dirs)
                self.staged_dirs.clear()
                self.file_paths = original_paths(self.file_paths)
                self.transfer = replace(
                    self.transfer, paths=tuple(original_paths(self.transfer.paths))
                )
                if self is sender_sync:
                    from .server import FileTransferHandler

                    FileTransferHandler.file_paths = (
                        original_paths(FileTransferHandler.file_paths or []) or None
                    )
            self.reap_retired_stages()

    def shutdown_all_servers(self):
        self.close_from_terminal()
        with self.transition_lock:
            with self._lock:
                servers = list(dict.fromkeys([*self.servers, *self._draining_servers]))
                if self.server is not None and self.server not in servers:
                    servers.append(self.server)
                self.servers.clear()
                self._draining_servers.clear()
                self.server = self.recipient_server = None
                watchdog, self._watchdog_thread = self._watchdog_thread, None
                self._watchdog_stop.set()
                self._subscribers.clear()
            self._cleanup_call(self.stop_tunnel)
            for server in servers:
                self._cleanup_call(server.stop_accepting_transfers)
                self._cleanup_call(server.shutdown)
                self._cleanup_call(server.abort_clients)
                self._cleanup_call(server.server_close)
            self._cleanup_call(self.cleanup_staged_files)
        if watchdog is not None and watchdog is not threading.current_thread():
            watchdog.join(timeout=1)

    @staticmethod
    def _cleanup_call(operation):
        try:
            operation()
        except Exception as error:
            print(f"Session cleanup failed: {error}", file=sys.stderr)

    def initialize(self, port: int, pin: str, lan_ip: Optional[str] = None):
        with self.transition_lock, self._lock:
            self.port = port
            self.pin = pin
            self.recipient_auth.reset(pin)
            self.range_tracker = ActiveTransferTracker()
            self.lan_ip = lan_ip or ""
            self.mode_name = "LAN"
            self.is_send = True
            self.is_active = False
            self.file_paths = []
            self.target_url = self.qr_svg = ""
            self.transfer = TransferConfig(lan_ip=lan_ip)
            if self is sender_sync:
                from .server import FileTransferHandler

                FileTransferHandler.public_url = FileTransferHandler.lan_url = None
            self.status = "idle"
            self.progress = dict(
                status="idle", label="", transferred=0, total=0, pct=0.0, speed=0.0
            )
            self.received_files = []
            self.event_version = 0
            self.transfers.clear()
            self._samples.clear()
            self._active_work.clear()
            self._last_activity = 0.0
            self.closed_by_browser.clear()
            self.closed_by_terminal.clear()
            self.shutdown_event.clear()
            self.transfer_started_event.clear()
            self.browser_connected = False
            self.last_heartbeat_time = 0.0
            self.revision += 1
            self._start_watchdog()

    def set_active_transfer(
        self,
        is_send: bool,
        file_paths: List[str],
        mode_name: str,
        port: int,
        target_url: str,
        pin: str,
        qr_svg: str = "",
        *,
        transfer: Optional[TransferConfig] = None,
    ):
        with self._lock:
            if self.shutdown_event.is_set():
                return False
            self.is_active = True
            self.is_send = is_send
            self.file_paths = list(file_paths)
            self.transfer = transfer or replace(
                self.transfer, paths=tuple(file_paths), upload_mode=not is_send
            )
            self.mode_name = mode_name
            self.port = port
            self.target_url = target_url
            self.pin = pin
            self.recipient_auth.reset(pin)
            self.qr_svg = qr_svg
            self.status = "waiting"
            self.transfer_started_event.set()

        self.broadcast_event("state", self.get_state())
        return True

    @contextmanager
    def activity(self, direction):
        identifier = uuid.uuid4().hex
        with self._lock:
            self._active_work.add(identifier)
        try:
            yield identifier
        finally:
            with self._lock:
                self._active_work.discard(identifier)
                self._samples.pop(identifier, None)
                self._last_activity = time.monotonic()
                progress = self.transfers.get(identifier)
                if progress and progress["status"] == "transferring":
                    updated = {**progress, "status": "ended"}
                    self.transfers[identifier] = updated
                    if self.progress.get("id") == identifier:
                        self.progress = updated
                    self.broadcast_event("progress", updated)

    def update_progress(
        self, label, transferred, total, *, complete=False, transfer_id=None, direction=None
    ):
        now = time.monotonic()
        identity = transfer_id or "local"
        with self._lock:
            started, previous, speed = self._samples.get(identity, (now, transferred, 0.0))
            if now - started >= 0.2:
                speed = max(0.0, (transferred - previous) / (now - started))
                started, previous = now, transferred
            self._samples[identity] = started, previous, speed
            done = complete or (total > 0 and transferred >= total)
            pct = (
                100.0
                if done
                else (min(99.9, round(transferred * 100 / total, 1)) if total > 0 else 0.0)
            )
            self.progress = {
                "status": "completed" if done else "transferring",
                "label": label,
                "transferred": transferred,
                "total": total,
                "pct": pct,
                "speed": speed,
                "id": identity,
                "direction": direction or ("send" if self.is_send else "receive"),
            }
            self.transfers.pop(identity, None)
            self.transfers[identity] = self.progress
            if len(self.transfers) > 64:
                self.transfers.pop(next(iter(self.transfers)))
            self.broadcast_event("progress", self.progress)

    def record_received_file(self, name: str, size: int):
        with self._lock:
            entry = {"name": name, "size": size, "time": time.time()}
            self.received_files.append(entry)
            self.received_files = self.received_files[-256:]
        self.broadcast_event("received", entry)

    def record_heartbeat(self):
        with self._lock:
            self.browser_connected = True
            self.last_heartbeat_time = time.monotonic()

    def close_from_browser(self):
        self._request_close("browser", self.closed_by_browser)

    def close_from_terminal(self):
        self._request_close("terminal", self.closed_by_terminal)

    def _request_close(self, source, reason):
        with self._lock:
            if self.shutdown_event.is_set():
                return
            reason.set()
            self.shutdown_event.set()
            self._watchdog_stop.set()
            self.recipient_auth.reset(None)
            self.status = "stopped"
            self.is_active = False
        self.broadcast_event("close", {"source": source, "closed": True})
        self._cleanup_call(self.cleanup_staged_files)

    def is_closed(self) -> bool:
        return self.closed_by_browser.is_set() or self.shutdown_event.is_set()

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            file_info = []
            for fp in self.file_paths:
                try:
                    sz = os.path.getsize(fp) if os.path.exists(fp) else 0
                except OSError:
                    sz = 0
                file_info.append({"name": os.path.basename(fp), "size": sz, "path": fp})

            return {
                "is_active": self.is_active,
                "is_send": self.is_send,
                "mode_name": self.mode_name,
                "port": self.port,
                "pin": self.pin,
                "lan_ip": self.lan_ip,
                "target_url": self.target_url,
                "qr_svg": self.qr_svg,
                "status": self.status,
                "files": file_info,
                "received_files": list(self.received_files),
                "progress": dict(self.progress),
                "transfers": {key: dict(value) for key, value in self.transfers.items()},
                "event_version": self.event_version,
                "closed": self.is_closed(),
            }

    def subscribe(self):
        return self.subscribe_snapshot()[0]

    def subscribe_snapshot(self):
        with self._lock:
            events = EventQueue(maxsize=64)
            self._subscribers.append(events)
            return events, self.get_state()

    def unsubscribe(self, events):
        with self._lock:
            if events in self._subscribers:
                self._subscribers.remove(events)

    def broadcast_event(self, event_type, data):
        with self._lock:
            self.event_version += 1
            payload = {**data, "event_version": self.event_version}
            expendable = event_type == "progress" and data.get("status") != "completed"
            key = (
                data.get("id")
                if event_type == "progress"
                else ("state" if event_type == "state" else None)
            )
            msg = f"id: {self.event_version}\nevent: {event_type}\ndata: {json.dumps(payload)}\n\n"
            for events in self._subscribers:
                events.publish(
                    msg, coalesce=key, expendable=expendable, close=event_type == "close"
                )

    def _start_watchdog(self):
        if self._watchdog_thread and not self._watchdog_stop.is_set():
            return
        self._watchdog_stop = stop = threading.Event()

        def watchdog():
            while not stop.wait(0.5):
                with self._lock:
                    expired = (
                        self.browser_connected
                        and not self._active_work
                        and time.monotonic() - max(self.last_heartbeat_time, self._last_activity)
                        > self.HEARTBEAT_TIMEOUT
                    )
                if expired and not stop.is_set():
                    self.close_from_browser()
                    return

        self._watchdog_thread = threading.Thread(target=watchdog, daemon=True)
        self._watchdog_thread.start()


sender_sync = SenderSync()
atexit.register(sender_sync.shutdown_all_servers)
