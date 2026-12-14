"""Public tunnel providers and tunnel selection."""

import getpass
import json
import os
import platform
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .config import Config
from .constants import OK
from .utils import get_lan_ip


def get_windows_ngrok_install_hint():
    if platform.system() != "Windows":
        return None
    try:
        subprocess.run(["winget", "--version"], capture_output=True, timeout=2)
        return "Install ngrok with: winget install ngrok.ngrok"
    except Exception:
        return "Download ngrok from: https://ngrok.com/download"


def print_windows_ngrok_install_hint():
    hint = get_windows_ngrok_install_hint()
    if hint:
        print(f"   {hint}")


def get_cloudflared_path():
    """Locate cloudflared binary in PATH, ~/.local/bin, or ~/.qrtunnel/bin."""
    found = shutil.which("cloudflared")
    if found:
        return found
    home = Path.home()
    is_win = platform.system() == "Windows"
    filename = "cloudflared.exe" if is_win else "cloudflared"
    candidates = [
        home / ".local" / "bin" / filename,
        home / ".qrtunnel" / "bin" / filename,
    ]
    for c in candidates:
        if c.is_file() and (is_win or os.access(str(c), os.X_OK)):
            return str(c)
    return None


def ensure_cloudflared():
    """Locate cloudflared or provide safe install hints; avoids unverified remote binary execution."""
    existing = get_cloudflared_path()
    if existing:
        return existing

    print("[!] cloudflared executable not found.")
    print("    Install via package manager (e.g. brew/apt/winget install cloudflared) or from:")
    print("    https://github.com/cloudflare/cloudflared/releases")
    return None


def get_ssh_key_args():
    """Ensure an SSH key exists for nokey SSH tunneling; generates one if missing."""
    home = Path.home()
    ssh_dir = home / ".ssh"
    default_keys = ["id_ed25519", "id_rsa", "id_ecdsa", "id_dsa"]
    for k in default_keys:
        if (ssh_dir / k).is_file():
            return []  # OpenSSH uses default key

    qrtunnel_key = home / ".qrtunnel" / "id_ed25519"
    if qrtunnel_key.is_file():
        return ["-i", str(qrtunnel_key)]

    try:
        qrtunnel_dir = home / ".qrtunnel"
        qrtunnel_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(qrtunnel_key)],
            capture_output=True,
            timeout=5,
        )
        if qrtunnel_key.is_file():
            return ["-i", str(qrtunnel_key)]
    except Exception:
        pass
    return []


class NgrokAuth:
    def __init__(self):
        self.config_dir = Config.CONFIG_DIR
        self.config_file = Config.CONFIG_FILE

    def ensure_config_dir(self):
        self.config_dir.mkdir(parents=True, exist_ok=True)

    def save_config(self, config):
        self.ensure_config_dir()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.config_file.parent, delete=False
            ) as destination:
                temporary = Path(destination.name)
                json.dump(config, destination, indent=2)
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temporary, self.config_file)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def load_config(self):
        try:
            with self.config_file.open(encoding="utf-8") as source:
                config = json.load(source)
                return config if isinstance(config, dict) else {}
        except (OSError, ValueError):
            return {}

    def get_authtoken(self):
        return os.environ.get("NGROK_AUTHTOKEN") or self.load_config().get("ngrok_authtoken")

    def save_authtoken(self, token):
        config = self.load_config()
        config["ngrok_authtoken"] = token
        self.save_config(config)

    def verify_token(self, token):
        try:
            from pyngrok import ngrok

            ngrok.set_auth_token(token)
        except Exception:
            return False
        return True

    def setup_ngrok_account(self):
        print("Get an authtoken at https://dashboard.ngrok.com/get-started/your-authtoken")
        try:
            token = getpass.getpass("Ngrok authtoken: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("Ngrok setup cancelled.")
            return None
        if not token:
            print("No authtoken entered.")
            return None
        self.save_authtoken(token)
        print("Ngrok authtoken saved.")
        return token


_ngrok_lock = threading.Lock()
_ngrok_agents = {}


class NgrokTunnel:
    def __init__(self, local_port, auth_manager):
        self.local_port = local_port
        self.auth_manager = auth_manager
        self.public_url = None
        self.tunnel = None
        self.name = "ngrok"
        self.failure_reason = None
        self.cancel_event = threading.Event()
        self._config = None

    def start(self):
        token = self.auth_manager.get_authtoken()
        if not token:
            self.failure_reason = "Ngrok credentials missing. Run qrtunnel setup ngrok on the host."
            return False
        try:
            from pyngrok import conf, ngrok, process
        except ImportError:
            self.failure_reason = "Install pyngrok to use the Ngrok provider."
            return False

        default = conf.get_default()
        executable = shutil.which("ngrok") or default.ngrok_path
        if not Path(executable).is_file():
            print_windows_ngrok_install_hint()
            self.failure_reason = "Install ngrok to use the Ngrok provider."
            return False
        config = conf.PyngrokConfig(
            ngrok_path=executable,
            config_path=default.config_path,
            auth_token=token,
            startup_timeout=8,
            request_timeout=5,
        )
        with _ngrok_lock:
            if self.cancel_event.is_set():
                return False
            count, owned = _ngrok_agents.get(
                executable, (0, not process.is_process_running(executable))
            )
            try:
                self.tunnel = ngrok.connect(self.local_port, pyngrok_config=config, bind_tls=True)
            except Exception:
                if not count and owned:
                    try:
                        ngrok.kill(config)
                    except Exception:
                        pass
                self.failure_reason = (
                    "Ngrok could not connect. Check the host authtoken and network."
                )
                return False
            self._config = config
            _ngrok_agents[executable] = count + 1, owned
            self.public_url = self.tunnel.public_url
        if not self.public_url.startswith("https://") or self.cancel_event.is_set():
            self.failure_reason = "Ngrok did not provide an active HTTPS URL."
            self.stop()
            return False
        return True

    def stop(self):
        with _ngrok_lock:
            if not self._config:
                return
            from pyngrok import ngrok

            config, self._config = self._config, None
            tunnel, self.tunnel = self.tunnel, None
            self.public_url = None
            count, owned = _ngrok_agents[config.ngrok_path]
            try:
                ngrok.disconnect(tunnel.public_url, pyngrok_config=config)
            finally:
                if count > 1:
                    _ngrok_agents[config.ngrok_path] = count - 1, owned
                else:
                    _ngrok_agents.pop(config.ngrok_path)
                    if owned:
                        ngrok.kill(config)


@dataclass
class TunnelOutput:
    url: Optional[str] = None
    registered: bool = False
    error: Optional[str] = None


class ProcessAttempt:
    """Own one child and its output reader independently of other attempts."""

    def __init__(self, command, observe):
        self.output = TunnelOutput()
        self.condition = threading.Condition()
        self._close_lock = threading.Lock()
        self.ended = False
        self.closed = False
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )

        def read():
            try:
                with self.process.stdout as stream:
                    for line in self.lines(stream):
                        with self.condition:
                            observe(re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line).strip(), self.output)
                            self.condition.notify_all()
            except OSError:
                with self.condition:
                    self.output.error = self.output.error or "Provider output could not be read."
            finally:
                with self.condition:
                    self.ended = True
                    self.condition.notify_all()

        self.reader = threading.Thread(target=read, daemon=True)
        try:
            self.reader.start()
        except BaseException:
            self.process.kill()
            self.process.wait()
            self.process.stdout.close()
            raise

    def lines(self, stream):
        if os.name == "nt":
            for line in stream:
                if self.closed:
                    break
                yield line.decode("utf-8", errors="replace")
            return

        fd = stream.fileno()
        pending = b""
        while not self.closed:
            if not select.select([fd], [], [], 0.1)[0]:
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                if pending:
                    yield pending.decode("utf-8", errors="replace")
                return
            *lines, pending = (pending + chunk).split(b"\n")
            pending = pending[-8192:]
            for line in lines:
                yield line.decode("utf-8", errors="replace")

    def wait_until(self, predicate, deadline, cancel_event):
        with self.condition:
            while not (self.ended or self.closed or cancel_event.is_set()):
                if self.process.poll() is not None:
                    break
                if predicate(self.output):
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(remaining, 0.1))
        return False

    def close(self):
        with self._close_lock:
            with self.condition:
                if self.closed:
                    return
                self.closed = True
                self.condition.notify_all()
            try:
                if self.process.poll() is None:
                    self.process.terminate()
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
            finally:
                self.reader.join(timeout=1)


class SubprocessTunnel:
    def __init__(self, local_port):
        self.local_port = local_port
        self.public_url = None
        self.failure_reason = None
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._attempt = None
        self._stopped = False

    def begin_attempt(self, command):
        with self._lock:
            if self._stopped or self.cancel_event.is_set():
                return None
            attempt = ProcessAttempt(command, self.observe)
            self._attempt = attempt
            return attempt

    def release_attempt(self, attempt):
        with self._lock:
            if self._attempt is attempt:
                self._attempt = None
        attempt.close()

    def accept_attempt(self, attempt):
        with self._lock:
            if self._stopped or self.cancel_event.is_set() or attempt.process.poll() is not None:
                return False
            self.public_url = attempt.output.url
            return True

    def stop(self):
        with self._lock:
            self._stopped = True
            attempt, self._attempt = self._attempt, None
            self.public_url = None
        if attempt is not None:
            attempt.close()


class SSHTunnel(SubprocessTunnel):
    name = "SSH Tunnel"
    url_pattern = re.compile(
        r"https://[a-zA-Z0-9.-]+(?:\.lhr\.life|\.localhost\.run|\.free\.pinggy\.net|\.run\.pinggy-free\.link|\.pinggy\.net|\.pinggy\.link)(?![.a-zA-Z0-9-])"
    )

    def observe(self, line, output):
        url = self.url_pattern.search(line)
        if url and not output.url:
            output.url = url.group()
        if "host key verification failed" in line.lower():
            output.error = (
                "SSH host key verification failed. Check the provider in OpenSSH known_hosts."
            )

    def _try_provider(self, provider_name, command, timeout=12):
        try:
            attempt = self.begin_attempt(command)
        except OSError:
            self.failure_reason = "SSH could not be started."
            return False
        if attempt is None:
            return False
        try:
            if attempt.wait_until(
                lambda output: bool(output.url), time.monotonic() + timeout, self.cancel_event
            ) and self.accept_attempt(attempt):
                print(f"{OK} Connected via {provider_name}: {self.public_url}")
                return True
            self.failure_reason = (
                attempt.output.error or f"{provider_name} did not establish a tunnel."
            )
            return False
        finally:
            if not self.public_url:
                self.release_attempt(attempt)

    def start(self):
        if not shutil.which("ssh"):
            self.failure_reason = "OpenSSH is not available."
            return False
        common = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ConnectTimeout=10",
            "-T",
            *get_ssh_key_args(),
        ]
        primary = [*common, "-R", f"80:127.0.0.1:{self.local_port}", "nokey@localhost.run"]
        secondary = [*common, "-p", "443", f"-R0:localhost:{self.local_port}", "a.pinggy.io"]
        return self._try_provider("localhost.run", primary) or self._try_provider(
            "pinggy.io", secondary
        )


class CloudflareTunnel(SubprocessTunnel):
    name = "cloudflared"
    url_pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com(?![.a-zA-Z0-9-])")
    registered = re.compile(r"Registered tunnel connection|Connection [a-f0-9-]+ registered", re.I)
    edge_failure = re.compile(
        r"Unable to establish connection|failed to dial to edge|connection refused", re.I
    )

    def observe(self, line, output):
        match = self.url_pattern.search(line)
        if match:
            output.url = output.url or match.group()
        if self.registered.search(line):
            output.registered = True
        if self.edge_failure.search(line):
            output.error = "Cloudflare could not reach its edge."

    def start(self):
        binary = ensure_cloudflared()
        if not binary:
            self.failure_reason = "Install cloudflared to use the Cloudflare provider."
            return False
        command = [
            binary,
            "tunnel",
            "--no-autoupdate",
            "--url",
            f"http://127.0.0.1:{self.local_port}",
        ]
        try:
            attempt = self.begin_attempt(command)
        except OSError:
            self.failure_reason = "cloudflared could not be started."
            return False
        if attempt is None:
            return False
        try:
            ready = attempt.wait_until(
                lambda output: bool(output.url and output.registered),
                time.monotonic() + 20,
                self.cancel_event,
            )
            if ready and self.accept_attempt(attempt):
                print(f"{OK} Connected via {self.name}: {self.public_url}")
                return True
            self.failure_reason = attempt.output.error or "Cloudflare did not establish a tunnel."
            return False
        finally:
            if not self.public_url:
                self.release_attempt(attempt)


@dataclass(frozen=True)
class TunnelResult:
    backend: Optional[str]
    public_url: Optional[str]
    lan_url: Optional[str]
    failure_reason: Optional[str] = None


class TunnelCancellation:
    def __init__(self, parent):
        self.parent = parent
        self.local = threading.Event()

    def is_set(self):
        return self.local.is_set() or (self.parent is not None and self.parent.is_set())


class TunnelManager:
    def __init__(
        self,
        local_port,
        noauth=False,
        lan_only=False,
        lan_ip=None,
        tunnel_backend=None,
        cancel_event=None,
    ):
        self.local_port = local_port
        self.active_tunnel = None
        self.public_url = None
        self.lan_url = None
        self.lan_ip = lan_ip
        self.auth_manager = NgrokAuth()
        self.noauth = noauth
        self.lan_only = lan_only
        self.tunnel_backend = tunnel_backend.lower() if tunnel_backend else None
        self.fallback_to_lan = False
        self.fell_back_to_ssh = False
        self.fell_back_to_cloudflare = False
        self.cancel_event = TunnelCancellation(cancel_event)
        self.result = TunnelResult(None, None, None)

    def start(self):
        self.lan_ip = self.lan_ip or get_lan_ip()
        self.lan_url = f"http://{self.lan_ip}:{self.local_port}" if self.lan_ip else None
        if self.lan_only:
            if self.lan_url:
                self.result = TunnelResult("LAN", None, self.lan_url)
                return True
            self.result = TunnelResult(None, None, None, "No LAN address available.")
            return False

        providers = {
            "SSH": lambda: SSHTunnel(self.local_port),
            "Cloudflare": lambda: CloudflareTunnel(self.local_port),
            "Ngrok": lambda: NgrokTunnel(self.local_port, self.auth_manager),
        }
        routes = {
            "ssh": ("SSH", "Cloudflare"),
            "cloudflare": ("Cloudflare", "SSH"),
            "ngrok": ("Ngrok",),
        }
        sequence = routes.get(
            self.tunnel_backend, ("SSH", "Cloudflare", "Ngrok") if self.noauth else ("Ngrok",)
        )
        reasons = []
        for backend in sequence:
            if self.cancel_event.is_set():
                break
            tunnel = providers[backend]()
            tunnel.cancel_event = self.cancel_event
            started = False
            try:
                started = tunnel.start()
            except Exception:
                reasons.append(f"{backend} could not start.")
            finally:
                if not started:
                    try:
                        tunnel.stop()
                    except Exception:
                        reasons.append(f"{backend} cleanup failed.")
            if started and not self.cancel_event.is_set():
                self.active_tunnel = tunnel
                self.public_url = tunnel.public_url
                self.fell_back_to_ssh = self.tunnel_backend == "cloudflare" and backend == "SSH"
                self.fell_back_to_cloudflare = (
                    self.tunnel_backend == "ssh" and backend == "Cloudflare"
                )
                self.result = TunnelResult(
                    backend, self.public_url, self.lan_url, " ".join(reasons) or None
                )
                return True
            if started:
                tunnel.stop()
            reasons.append(getattr(tunnel, "failure_reason", None) or f"{backend} unavailable.")

        reason = "Connection setup cancelled." if self.cancel_event.is_set() else " ".join(reasons)
        self.fallback_to_lan = bool(self.lan_url and not self.cancel_event.is_set())
        self.result = TunnelResult(
            "LAN" if self.fallback_to_lan else None, None, self.lan_url, reason
        )
        return self.fallback_to_lan

    def stop(self):
        self.cancel_event.local.set()
        tunnel, self.active_tunnel = self.active_tunnel, None
        self.public_url = None
        if tunnel:
            tunnel.stop()
