"""HTTP handlers for file download and upload."""

import errno
import hashlib
import hmac
import http.cookies
import io
import json
import mimetypes
import os
import platform
import queue
import secrets
import socket
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, quote, unquote, urlparse

from .config import Config
from .constants import ERR, INFO, OK, WRN
from .downloads import ActiveTransferTracker as ActiveTransferTracker
from .downloads import (
    file_identity,
    open_regular_file,
    parse_byte_range,
    write_file_span,
)
from .history import log_transfer
from .qr import generate_qr_svg
from .streams import RequestBodyError, body_length, read_body
from .sync import TransferConfig, remove_dir_force, sender_sync
from .ui import (
    render_dashboard,
    render_download_page,
    render_login_page,
    render_receiver_session_script,
    render_upload_page,
    render_upload_success_page,
)
from .uploads import MultiFileTarget as MultiFileTarget
from .uploads import multipart_boundary, receive_and_publish
from .utils import (
    format_progress,
    get_lan_ip,
    is_same_lan,
    parse_port,
    sha256_file,
    store_cached_checksum,
)
from .zip_stream import (
    collect_zip_entries,
    prepare_zip_manifest,
    stream_zip_archive,
)

_stdout_lock = threading.Lock()


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    MAX_CLIENTS = 48
    MAX_TRANSFERS = 16
    MAX_EVENT_STREAMS = 8

    def __init__(self, address, handler, bind_and_activate=True, *, admin=False, session=None):
        if admin and address[0] != "127.0.0.1":
            raise ValueError("The dashboard listener must bind to IPv4 loopback.")
        super().__init__(address, handler, bind_and_activate)
        self.session = session
        self.accepting_transfers = True
        self._slots = threading.BoundedSemaphore(self.MAX_CLIENTS)
        self._channels = {
            "events": threading.BoundedSemaphore(self.MAX_EVENT_STREAMS),
            "file": threading.BoundedSemaphore(self.MAX_TRANSFERS),
        }
        self._transfer_lock = threading.Lock()
        self._active_transfers = 0
        self._clients = set()
        self._busy_clients = set()
        self._retirement_callbacks = []
        self.admin_origin = None
        self.admin_token = None
        if admin:
            host, port = self.server_address
            self.admin_origin = f"http://{host}:{port}"
            self.admin_token = secrets.token_urlsafe(32)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    @contextmanager
    def channel(self, name):
        slots = self._channels[name]
        accepted = slots.acquire(blocking=False)
        try:
            yield accepted
        finally:
            if accepted:
                slots.release()

    @contextmanager
    def transfer_request(self, request=None):
        with self._transfer_lock:
            accepted = self.accepting_transfers
            if accepted:
                self._active_transfers += 1
                if request is not None:
                    self._busy_clients.add(request)
        try:
            yield accepted
        finally:
            if accepted:
                with self._transfer_lock:
                    self._active_transfers -= 1
                    self._busy_clients.discard(request)
                    callbacks = self._retirement_callbacks if self._active_transfers == 0 else []
                    if callbacks:
                        self._retirement_callbacks = []
                for callback in callbacks:
                    callback()

    def after_transfers(self, callback):
        with self._transfer_lock:
            if self._active_transfers:
                self._retirement_callbacks.append(callback)
                return
        callback()

    def stop_accepting_transfers(self):
        with self._transfer_lock:
            self.accepting_transfers = False

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(Config.SOCKET_TIMEOUT)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        with self._transfer_lock:
            self._clients.add(sock)
        return sock, addr

    def shutdown_request(self, request):
        with self._transfer_lock:
            self._clients.discard(request)
        super().shutdown_request(request)

    def abort_clients(self, *, idle_only=False):
        with self._transfer_lock:
            clients = self._clients - self._busy_clients if idle_only else self._clients.copy()
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle_error(self, request, client_address):
        """Suppress benign client disconnect tracebacks (BrokenPipe, ConnectionReset)."""
        exc_type, exc_val, _ = sys.exc_info()
        if exc_type in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        if isinstance(exc_val, (socket.error, OSError)) and getattr(exc_val, "errno", None) in (
            32,
            104,
            107,
        ):
            return
        super().handle_error(request, client_address)


def transfer_for(handler):
    snapshot = getattr(handler, "_transfer_snapshot", None)
    if snapshot is not None:
        return snapshot
    session = getattr(getattr(handler, "server", None), "session", None)
    if isinstance(getattr(session, "transfer", None), TransferConfig):
        return session.transfer
    return TransferConfig(
        paths=tuple(handler.file_paths or ()),
        upload_mode=handler.upload_mode,
        lan_ip=handler.server_lan_ip,
        lan_url=handler.lan_url,
        public_url=handler.public_url,
    )


class FileTransferHandler(BaseHTTPRequestHandler):
    def handle(self):
        """Handle multiple requests per connection gracefully, catching socket disconnects."""
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
        except OSError as e:
            if getattr(e, "errno", None) in (32, 104, 107):
                self.close_connection = True
            else:
                raise

    def finish(self):
        """Safely release request socket resources without raising secondary broken pipe errors."""
        try:
            if not self.wfile.closed:
                try:
                    self.wfile.flush()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            super().finish()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except OSError as e:
            if getattr(e, "errno", None) in (32, 104, 107):
                pass
            else:
                raise
        except Exception:
            pass

    protocol_version = "HTTP/1.1"
    wbufsize = 65536
    file_paths = None
    upload_mode = False
    server_lan_ip = None
    public_url = None
    lan_url = None

    @property
    def bound_session(self):
        # Legacy embedded handlers can still supply class attributes explicitly.
        session = getattr(getattr(self, "server", None), "session", None)
        return (
            session
            if hasattr(session, "transfer") and isinstance(session.transfer, TransferConfig)
            else None
        )

    @property
    def session(self):
        return self.bound_session or sender_sync

    @property
    def transfer(self):
        if self.bound_session is not None:
            return getattr(self, "_transfer_snapshot", self.bound_session.transfer)
        return transfer_for(self)

    @property
    def receive_dir(self):
        return self.session.receive_dir if self.bound_session else Path.cwd()

    @property
    def recipient_port(self):
        return self.session.port if self.bound_session else Config.LOCAL_PORT

    @property
    def recipient_pin(self):
        return self.session.pin if self.bound_session else Config.OTP

    def print_progress(self, label, transferred, total, force=False, last_update=0):
        now = time.monotonic()
        if not force and now - last_update < 0.25:
            return last_update
        with _stdout_lock:
            # \033[K clears from cursor position to the end of the line
            print(f"\r\033[K[*] {label}: {format_progress(transferred, total)}", end="", flush=True)
        try:
            self.session.update_progress(
                label,
                transferred,
                total,
                complete=force and total == 0,
                transfer_id=getattr(self, "_activity_id", None),
                direction=getattr(self, "_activity_direction", None),
            )
        except Exception:
            pass
        return now

    def is_local_request(self):
        return self.client_address[0] in ("127.0.0.1", "::1") and not self.is_tunnel_request()

    # ── auth ──
    def recipient_cookie(self):
        try:
            cookies = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return None
        cookie = cookies.get("qrtunnel_recipient")
        return cookie.value if cookie else None

    def check_auth(self):
        credential = self.recipient_cookie()
        return credential is not None and self.session.recipient_auth.authorizes(credential)

    def handle_login(self):
        try:
            body = read_body(self.rfile, self.headers, Config.MAX_CONTROL_BYTES)
            password = parse_qs(body.decode("utf-8")).get("password", [""])[0]
        except RequestBodyError as error:
            self.send_error(error.status, str(error))
            return
        except UnicodeError:
            self.send_error(400, "Invalid login body")
            return
        client_ip = self.get_real_client_ip()
        auth = self.session.recipient_auth
        status, token = auth.login(client_ip, password)
        if status != 303:
            messages = {
                403: "Incorrect 4-digit code",
                429: "Too many attempts or active sessions. Try again later.",
                503: "No recipient share is available.",
            }
            self.send_login_page(error=messages[status], status_code=status)
            return

        self.send_response(303)
        self.send_header("Location", "/")
        cookie = (
            f"qrtunnel_recipient={token}; Path=/; HttpOnly; "
            f"SameSite=Lax; Max-Age={auth.token_lifetime}"
        )
        public = urlparse(self.transfer.public_url or "")
        if (
            public.scheme == "https"
            and self.client_address[0] in ("127.0.0.1", "::1")
            and self.headers.get("Host", "").lower() == public.netloc.lower()
        ):
            cookie += "; Secure"
        self.send_header("Set-Cookie", cookie)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    @staticmethod
    def get_receiver_session_script():
        return render_receiver_session_script()

    def send_login_page(self, error=None, status_code=None):
        html = render_login_page(error=error)
        encoded = html.encode("utf-8")
        code = status_code if status_code else (200 if not error else 403)
        self.send_response(code)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        try:
            self.wfile.write(encoded)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    # ── client network detection ──
    def get_real_client_ip(self):
        # The listener has no provider-verified forwarding metadata.
        return self.client_address[0]

    def is_tunnel_request(self):
        host = self.headers.get("Host", "").split(":")[0].lower() if self.headers else ""
        is_loopback_host = host in ("localhost", "127.0.0.1", "::1", "")
        has_proxy_headers = (
            bool(
                self.headers.get("CF-Connecting-IP")
                or self.headers.get("X-Forwarded-For")
                or self.headers.get("X-Real-IP")
            )
            if self.headers
            else False
        )
        return has_proxy_headers or (bool(self.transfer.public_url) and not is_loopback_host)

    def is_request_from_same_lan(self):
        lan_ip = str(self.transfer.lan_ip) if self.transfer.lan_ip else ""
        if not lan_ip or lan_ip in ("None", "127.0.0.1"):
            return False
        real_ip = self.get_real_client_ip()
        return is_same_lan(real_ip, lan_ip, strict_prefix=True)

    # ── logging ──
    def log_message(self, format, *args):
        client_ip = self.client_address[0]
        real_ip = self.get_real_client_ip()

        if self.is_tunnel_request():
            conn_type = f"{INFO} Tunnel"
            display_ip = real_ip
        else:
            is_local = client_ip in ("127.0.0.1", "::1")
            if is_local:
                conn_type = f"{OK} Local"
                display_ip = "localhost"
            elif self.transfer.lan_ip and is_same_lan(
                client_ip, self.transfer.lan_ip, strict_prefix=True
            ):
                conn_type = f"{OK} LAN"
                display_ip = client_ip
            else:
                conn_type = f"{INFO} Remote"
                display_ip = client_ip

        path = urlparse(self.path).path
        if "/download/" in path or "/upload" in path or path == "/":
            print(f"\r[*] {conn_type} request from {display_ip}: {path}")

    # ── routing ──
    @property
    def admin_origin(self):
        return getattr(getattr(self, "server", None), "admin_origin", None)

    def is_admin_host(self):
        return (
            self.client_address[0] == "127.0.0.1"
            and self.headers.get("Host") == urlparse(self.admin_origin).netloc
        )

    def has_admin_cookie(self):
        cookies = http.cookies.SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return False
        cookie = cookies.get("qrtunnel_admin")
        return cookie is not None and hmac.compare_digest(
            cookie.value.encode("utf-8"), self.server.admin_token.encode("ascii")
        )

    def channel(self, name):
        server = getattr(self, "server", None)
        if isinstance(server, ThreadingHTTPServer):
            return server.channel(name)
        return nullcontext(True)

    def dispatch(self, handler, channel=None):
        scope = self.channel(channel) if channel is not None else nullcontext(True)
        with scope as accepted:
            if not accepted:
                self.send_error(503, "Server is busy. Try again.")
                return
            with self.session.activity("stage") if channel == "file" else nullcontext():
                handler()

    def run_recipient_transfer(self, callback, *args, share_files=False, direction=None):
        server = getattr(self, "server", None)
        with ExitStack() as stack:
            if direction is not None:
                if not stack.enter_context(self.channel("file")):
                    self.send_error(503, "Too many active transfers. Try again.")
                    return
                self._activity_id = stack.enter_context(self.session.activity(direction))
                self._activity_direction = direction
                stack.callback(delattr, self, "_activity_id")
                stack.callback(delattr, self, "_activity_direction")
            with self.session.transition_lock:
                if not self.check_auth():
                    self.send_error(403)
                    return
                if share_files == self.transfer.upload_mode:
                    self.send_error(409, "Recipient mode changed")
                    return
                if server is not None and hasattr(server, "transfer_request"):
                    if not stack.enter_context(
                        server.transfer_request(getattr(self, "request", None))
                    ):
                        self.send_error(503, "Recipient listener unavailable")
                        return
                if share_files:
                    snapshot = self.transfer
                    stack.enter_context(self.session.lease_staged_files(snapshot.paths))
                    self._transfer_snapshot = snapshot
                    stack.callback(delattr, self, "_transfer_snapshot")
            callback(*args)

    def do_GET(self):
        if getattr(getattr(self, "server", None), "accepting_transfers", True) is False:
            self.send_error(503, "Recipient listener unavailable")
            return
        path = urlparse(self.path).path
        if self.admin_origin:
            if not self.is_admin_host():
                self.send_error(403)
                return
            if path in ("/", "/index.html", "/sender", "/sender/", "/sender.html"):
                if path in ("/", "/index.html") and self.transfer.upload_mode:
                    self.send_receive_page()
                else:
                    self.send_sender_page()
                return
            if path in ("/receive", "/receive/", "/receive.html"):
                self.send_receive_page()
                return
            routes = {
                "/api/sender/state": self.handle_sender_state,
                "/api/sender/events": self.handle_sender_events,
                "/api/history": self.handle_history,
            }
            handler = routes.get(path)
            if handler is None:
                self.send_error(404)
            elif not self.has_admin_cookie():
                self.send_error(403)
            else:
                self.dispatch(handler, "events" if path == "/api/sender/events" else None)
            return

        if path == "/ping":
            self.send_ping_gif()
        elif path == "/api/session/status":
            self.handle_session_status()
        elif path == "/api/receiver/events":
            if self.check_auth():
                self.dispatch(self.handle_receiver_events, "events")
            else:
                self.send_error(403)
        elif path in ("/", "/index.html") or (
            not self.transfer.upload_mode and path.startswith("/download/")
        ):
            if not self.check_auth():
                self.send_login_page()
            elif self.transfer.upload_mode:
                self.send_upload_page()
            elif path.startswith("/download/"):
                self.run_recipient_transfer(
                    self.serve_single_file,
                    unquote(path[len("/download/") :]),
                    share_files=True,
                    direction="send",
                )
            else:
                self.run_recipient_transfer(self.send_download_page, share_files=True)
        else:
            self.send_error(404)

    def do_OPTIONS(self):
        self.send_error(405)

    def do_POST(self):
        if getattr(getattr(self, "server", None), "accepting_transfers", True) is False:
            self.send_error(503, "Recipient listener unavailable")
            return
        path = urlparse(self.path).path
        if self.admin_origin:
            if (
                not self.is_admin_host()
                or self.headers.get("Origin") != self.admin_origin
                or not self.has_admin_cookie()
            ):
                self.send_error(403)
                return
            routes = {
                "/api/sender/close": self.handle_sender_close,
                "/api/sender/heartbeat": self.handle_sender_heartbeat,
                "/api/sender/share": self.handle_sender_share,
                "/api/sender/stop": self.handle_sender_stop,
                "/api/sender/port": self.handle_sender_port,
                "/api/receiver/mode": self.handle_receiver_mode,
                "/api/history/clear": self.handle_history_clear,
            }
            handler = routes.get(path)
            if handler is None:
                self.send_error(404)
            else:
                self.dispatch(handler, "file" if path == "/api/sender/share" else None)
            return

        if path == "/login":
            self.handle_login()
        elif path != "/upload":
            self.send_error(404)
        elif not self.check_auth():
            self.send_error(403)
        elif not self.transfer.upload_mode:
            self.send_error(405)
        else:
            self.run_recipient_transfer(self.handle_upload, direction="receive")

    # ── ping ──
    def send_ping_gif(self):
        gif = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
        self.send_response(200)
        self.send_header("Content-type", "image/gif")
        self.send_header("Content-Length", len(gif))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        self.wfile.write(gif)

    # ── upload handler ──
    def upload_framing(self):
        return body_length(self.headers, Config.MAX_UPLOAD_BYTES), multipart_boundary(self.headers)

    def send_upload_error(self, error):
        self.close_connection = True
        if isinstance(error, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        if isinstance(error, RequestBodyError):
            self.send_error(error.status, str(error))
        elif isinstance(error, TimeoutError):
            self.send_error(408, "Upload timed out")
        elif isinstance(error, OSError) and error.errno in (
            errno.ENOSPC,
            getattr(errno, "EDQUOT", -1),
        ):
            self.send_error(507, "Insufficient storage for upload")
        else:
            print(f"{ERR} Upload failed: {error}")
            self.send_error(500, "Could not save upload")

    def handle_upload(self):
        self.close_connection = True
        try:
            length, boundary = self.upload_framing()
            last_update = 0

            def progress(received):
                nonlocal last_update
                last_update = self.print_progress(
                    "Upload", min(received, length - 1), length, last_update=last_update
                )

            committed = receive_and_publish(
                self.rfile,
                self.headers,
                length,
                boundary,
                self.receive_dir,
                Config.MAX_UPLOAD_FILES,
                progress,
            )
        except (RequestBodyError, OSError) as error:
            self.send_upload_error(error)
            return

        saved_files = []
        for path, size, checksum in committed:
            saved_files.append((path.name, size))
            self.session.record_received_file(path.name, size)
            store_cached_checksum(path, checksum)
            print(f"{OK} File '{path.name}' received and saved to {path}")
            print(f"{OK} SHA256: {checksum}")
            try:
                self.record_transfer(path.name, size, self.client_address[0], "receive", checksum)
            except OSError as error:
                print(f"{WRN} Could not record upload in history: {error}")
        self.print_progress("Upload", length, length, force=True)
        print()

        body = self.get_upload_success_page(saved_files).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def get_upload_success_page(self, files):
        return render_upload_success_page(files)

    # ── sender & receiver unified Web UI and API ──
    def send_sender_page(self):
        self.send_unified_web_ui(default_tab="send")

    def send_receive_page(self):
        self.send_unified_web_ui(default_tab="receive")

    def send_unified_web_ui(self, default_tab="send"):
        current_lan_ip = self.transfer.lan_ip
        has_lan = bool(
            current_lan_ip and current_lan_ip not in ("None", "127.0.0.1", "localhost", "")
        )
        pin_str = str(self.recipient_pin or "----")
        port_val = str(self.recipient_port or 6969)
        rec_init_mode = "LAN"
        state = self.session.get_state()
        if not state.get("target_url") or state.get("is_send"):
            state["rec_initial"] = {
                "mode_name": rec_init_mode,
                "target_url": "",
                "qr_svg": "",
                "pin": pin_str,
                "port": int(port_val),
                "notice": None
                if has_lan
                else "No LAN address available. Select a public mode to share over the internet.",
            }

        initial_state_json = json.dumps(state)
        cwd_name = self.receive_dir.name or "workspace"

        html = render_dashboard(
            current_lan_ip=current_lan_ip,
            has_lan=has_lan,
            pin_str=pin_str,
            port_val=port_val,
            rec_init_mode=rec_init_mode,
            rec_init_url="",
            rec_init_qr_svg="",
            cwd_name=cwd_name,
            initial_state_json=initial_state_json,
            default_tab=default_tab,
        )

        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html.encode("utf-8"))))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        if self.admin_origin:
            self.send_header(
                "Set-Cookie",
                f"qrtunnel_admin={self.server.admin_token}; Path=/api; HttpOnly; SameSite=Strict",
            )
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def handle_history(self):
        try:
            query = parse_qs(urlparse(self.path).query)
            limit = min(100, max(1, int(query.get("limit", ["50"])[0])))
            before = int(query["before"][0]) if "before" in query else None
            if before is not None and not 1 <= before <= 2**63 - 1:
                raise ValueError("Invalid history cursor")
            rows, cursor = self.session.history.page(limit, before)
            self.send_json({"history": rows, "next_before": cursor})
        except ValueError as error:
            self.send_connection_error(400, str(error))
        except OSError:
            self.send_connection_error(500, "Could not load transfer history")

    def handle_history_clear(self):
        try:
            self.session.history.clear()
            self.send_json({"success": True})
        except OSError:
            self.send_connection_error(500, "Could not clear transfer history")

    def record_transfer(self, name, size, ip, direction, sha256=None):
        if self.bound_session is None:
            log_transfer(name, size, ip, direction)
        else:
            self.session.history.record(name, size, ip, direction, sha256)

    def send_connection_error(self, status, message):
        body = json.dumps({"success": False, "error": message}).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def connection_lan_ip(self, mode_name):
        if mode_name not in ("LAN", "Cloudflare", "Ngrok", "SSH"):
            self.send_connection_error(400, "Unknown connection mode.")
            return False, None
        lan_ip = self.transfer.lan_ip or get_lan_ip()
        if lan_ip in ("None", "127.0.0.1", "localhost", ""):
            lan_ip = None
        if mode_name == "LAN" and not lan_ip:
            self.send_connection_error(
                409, "No LAN address available. Check your network or select a public mode."
            )
            return False, None
        return True, lan_ip

    @staticmethod
    def read_port(value):
        if value is None:
            return None
        try:
            return parse_port(value)
        except ValueError as error:
            raise RequestBodyError(400, str(error)) from error

    def send_json(self, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def prepare_connection(self, mode, lan_ip, port, *, keep_mode=False):
        from .tunnels import TunnelManager, TunnelResult

        lan_url = f"http://{lan_ip}:{port}" if lan_ip else None
        if mode in ("LAN", None):
            return mode, lan_url, lan_url, None, None

        manager = TunnelManager(
            port,
            noauth=mode != "Ngrok",
            lan_ip=lan_ip,
            tunnel_backend=mode.lower(),
            cancel_event=self.session.shutdown_event,
            config_dir=self.bound_session.config_dir if self.bound_session else None,
        )
        keep_manager = False
        try:
            started = manager.start()
            result = getattr(manager, "result", None)
            reason = result.failure_reason if isinstance(result, TunnelResult) else None
            if not started or not (manager.public_url or manager.lan_url):
                raise RequestBodyError(
                    502, reason or f"Could not establish a {mode} tunnel or find a LAN address."
                )
            effective = mode
            if not manager.public_url:
                effective = "LAN"
            elif isinstance(result, TunnelResult) and result.backend:
                effective = result.backend
            elif manager.fell_back_to_ssh is True:
                effective = "SSH"
            elif manager.fell_back_to_cloudflare is True:
                effective = "Cloudflare"
            if keep_mode and effective != mode:
                raise RequestBodyError(
                    502, f"Could not move the active {mode} connection to port {port}."
                )
            notice = (
                None
                if effective == mode
                else f"{reason or (mode + ' unavailable.')} Using {effective}."
            )
            keep_manager = bool(manager.public_url)
            return (
                effective,
                manager.public_url or manager.lan_url,
                manager.lan_url,
                manager if keep_manager else None,
                notice,
            )
        finally:
            if not keep_manager:
                manager.stop()

    def configure_connection(
        self, port, mode=None, lan_ip=None, *, send=None, paths=(), staging_dir=None, revision=None
    ):
        with self.session.transition_lock:
            if self.session.is_closed():
                raise RequestBodyError(409, "Session has ended")
            if revision is not None and revision != self.session.revision:
                raise RequestBodyError(409, "A newer session change was applied")
            port = port if port is not None else self.recipient_port
            port_only = send is None
            if port_only and port == self.recipient_port:
                return self.session.get_state(), None

            if port_only and self.session.is_active:
                mode = self.session.mode_name
                send = self.session.is_send
                paths = tuple(self.session.file_paths)
                lan_ip = self.session.lan_ip or self.transfer.lan_ip
            old_server = self.session.recipient_server
            old_manager = self.session.tunnel_manager
            candidate = None
            manager = None
            started = False
            committed = False
            try:
                if port != self.recipient_port:
                    try:
                        candidate = ThreadingHTTPServer(
                            ("0.0.0.0", port), FileTransferHandler, session=self.bound_session
                        )
                    except OSError as error:
                        raise RequestBodyError(
                            409, f"Port {port} is unavailable: {error}"
                        ) from error
                    candidate.accepting_transfers = False
                    threading.Thread(target=candidate.serve_forever, daemon=True).start()
                    started = True
                if (
                    candidate is None
                    and mode == self.session.mode_name
                    and mode not in ("LAN", None)
                    and old_manager is not None
                    and old_manager.public_url
                ):
                    manager = old_manager
                    target_url, lan_url, notice = manager.public_url, manager.lan_url, None
                else:
                    mode, target_url, lan_url, manager, notice = self.prepare_connection(
                        mode, lan_ip, port, keep_mode=port_only
                    )
                qr = generate_qr_svg(target_url) if target_url else ""
                if self.session.is_closed():
                    raise RequestBodyError(409, "Session has ended")
                if not port_only:
                    self.session.cleanup_staged_files()
                    if staging_dir is not None:
                        self.session.register_staged_dir(staging_dir)
                public_url = manager.public_url if manager else None
                if send is not None:
                    transfer = TransferConfig(tuple(paths), not send, lan_ip, lan_url, public_url)
                    if not self.session.set_active_transfer(
                        send,
                        paths,
                        mode,
                        port,
                        target_url,
                        self.recipient_pin,
                        qr,
                        transfer=transfer,
                    ):
                        raise RequestBodyError(409, "Session has ended")
                else:
                    self.session.port = port
                    self.session.transfer = replace(
                        self.session.transfer, lan_url=lan_url, public_url=public_url
                    )
                if self.bound_session is None:
                    Config.LOCAL_PORT = port
                    if send is not None:
                        FileTransferHandler.file_paths = list(paths) if send else None
                        FileTransferHandler.upload_mode = not send
                    FileTransferHandler.lan_url = lan_url
                    FileTransferHandler.public_url = public_url
                self.session.tunnel_manager = manager
                if candidate is not None:
                    if old_server is not None:
                        old_server.stop_accepting_transfers()
                    self.session.register_server(candidate, recipient=True)
                    candidate.accepting_transfers = True
                self.session.revision += 1
                committed = True
            finally:
                if not committed:
                    if manager is not None and manager is not old_manager:
                        manager.stop()
                    if candidate is not None:
                        if started:
                            self.session.retire_server(candidate)
                        else:
                            candidate.server_close()
            if old_manager is not None and old_manager is not manager:

                def stop_previous():
                    try:
                        old_manager.stop()
                    except Exception as error:
                        print(f"{WRN} Could not stop previous tunnel: {error}")

                if candidate is not None and old_server is not None:
                    old_server.after_transfers(stop_previous)
                else:
                    stop_previous()
            if candidate is not None and old_server is not None:
                try:
                    self.session.retire_server(old_server)
                except Exception as error:
                    print(f"{WRN} Could not retire previous listener: {error}")
            return self.session.get_state(), notice

    def handle_receiver_mode(self):
        try:
            query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            payload = {"mode": query.get("mode", ["LAN"])[0], "port": query.get("port", [None])[0]}
            body = read_body(self.rfile, self.headers, Config.MAX_CONTROL_BYTES, required=False)
            if body:
                settings = json.loads(body.decode("utf-8"))
                if not isinstance(settings, dict):
                    raise RequestBodyError(400, "Expected a JSON object")
                payload.update(settings)
            mode = payload["mode"]
            valid, lan_ip = self.connection_lan_ip(mode)
            if not valid:
                return
            state, notice = self.configure_connection(
                self.read_port(payload["port"]), mode, lan_ip, send=False
            )
            self.send_json({**state, "success": True, "notice": notice})
        except RequestBodyError as error:
            self.send_connection_error(error.status, str(error))
        except TimeoutError:
            self.send_connection_error(408, "Receive settings timed out")
        except (ValueError, TypeError):
            self.send_connection_error(400, "Invalid receive settings")

    def handle_sender_state(self):
        state = self.session.get_state()
        body = json.dumps(state).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def handle_sender_events(self):
        self.stream_session_events(admin=True)

    def stream_session_events(self, *, admin):
        events, state = self.session.subscribe_snapshot()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            initial = (
                state
                if admin
                else {"closed": state["closed"], "event_version": state["event_version"]}
            )
            event_type = "state" if admin else "status"
            self.wfile.write(f"event: {event_type}\ndata: {json.dumps(initial)}\n\n".encode())
            self.wfile.flush()
            while not self.session.is_closed():
                if not admin and not self.check_auth():
                    return
                try:
                    message = events.get(timeout=1.0)
                except queue.Empty:
                    message = ": keepalive\n\n"
                if "\nevent: close\n" in message:
                    break
                if (
                    admin
                    or message.startswith(":")
                    or ("\nevent: progress\n" in message and self.check_auth())
                ):
                    self.wfile.write(message.encode())
                    self.wfile.flush()
            self.wfile.write(b'event: close\ndata: {"closed": true}\n\n')
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            pass
        finally:
            self.close_connection = True
            self.session.unsubscribe(events)

    def handle_sender_heartbeat(self):
        self.session.record_heartbeat()
        self.send_response(204)
        self.end_headers()

    def handle_sender_close(self):
        try:
            self.send_response(204)
            self.end_headers()
            self.wfile.flush()
        finally:
            self.session.close_from_browser()

    def handle_sender_stop(self):
        self.handle_sender_close()

    def handle_session_status(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        closed = self.session.is_closed()
        status_data = json.dumps({"closed": closed}).encode("utf-8")
        self.send_header("Content-Length", str(len(status_data)))
        self.end_headers()
        self.wfile.write(status_data)

    def handle_receiver_events(self):
        self.stream_session_events(admin=False)

    def handle_sender_port(self):
        try:
            body = read_body(self.rfile, self.headers, Config.MAX_CONTROL_BYTES).decode("utf-8")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = {key: values[0] for key, values in parse_qs(body).items()}
            if not isinstance(data, dict) or data.get("port") is None:
                raise RequestBodyError(400, "Expected port settings")
            state, notice = self.configure_connection(self.read_port(data["port"]))
            self.send_json(
                {
                    **state,
                    "success": True,
                    "notice": notice,
                    "redirect_url": f"{self.admin_origin}/sender" if self.admin_origin else None,
                }
            )
        except RequestBodyError as error:
            self.send_connection_error(error.status, str(error))
        except TimeoutError:
            self.send_connection_error(408, "Port settings timed out")
        except (TypeError, ValueError):
            self.send_connection_error(400, "Invalid port settings")

    def handle_sender_share(self):
        staging_dir = None
        published = False
        try:
            revision = self.session.revision
            length, boundary = self.upload_framing()
            parsed_query = parse_qs(urlparse(self.path).query)
            mode_name = parsed_query.get("mode", ["LAN"])[0]
            valid_mode, current_lan_ip = self.connection_lan_ip(mode_name)
            if not valid_mode:
                return

            staged_root = self.session.config_dir / "staged"
            staged_root.mkdir(parents=True, exist_ok=True)
            staging_dir = Path(tempfile.mkdtemp(dir=staged_root))
            (staging_dir / ".owner_pid").write_text(str(os.getpid()))
            payload_dir = staging_dir / "files"
            payload_dir.mkdir()
            committed = receive_and_publish(
                self.rfile, self.headers, length, boundary, payload_dir, Config.MAX_UPLOAD_FILES
            )
            saved_paths = [str(path) for path, _, _ in committed]

            for path, _, checksum in committed:
                store_cached_checksum(path, checksum)
            state, notice = self.configure_connection(
                self.read_port(parsed_query.get("port", [None])[0]),
                mode_name,
                current_lan_ip,
                send=True,
                paths=saved_paths,
                staging_dir=staging_dir,
                revision=revision,
            )
            published = True
            self.send_json({**state, "success": True, "notice": notice})
        except RequestBodyError as error:
            self.send_connection_error(error.status, str(error))
        except OSError as error:
            if not published:
                self.send_upload_error(error)
            else:
                self.close_connection = True
        except Exception as error:
            print(f"{ERR} Error preparing share: {error}")
            if not published:
                self.send_error(500, "Could not prepare share")
            else:
                self.close_connection = True
        finally:
            if staging_dir is not None and not published:
                remove_dir_force(staging_dir)

    def send_upload_page(self):
        html = render_upload_page()
        encoded = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        try:
            self.wfile.write(encoded)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    # ── download page ──
    def send_download_page(self):
        html = render_download_page(transfer_for(self).paths)
        encoded = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        try:
            self.wfile.write(encoded)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    # ── range / serve ──
    def send_attachment_header(self, filename):
        safe_name = "".join(c if c.isprintable() and c not in "/\\" else "_" for c in filename)
        fallback = "".join(c if c.isascii() and c != '"' else "_" for c in safe_name)
        encoded = quote(safe_name, safe="", errors="replace")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}",
        )
        self.send_header("X-Content-Type-Options", "nosniff")

    def build_zip_archive(self, file_paths=None):
        buffer = io.BytesIO()
        paths = file_paths if file_paths is not None else transfer_for(self).paths
        stream_zip_archive(collect_zip_entries(paths or []), buffer)
        return buffer.getvalue()

    def stream_zip_response(self, file_paths, zip_name, label=None):
        label = label or f"Download {zip_name}"
        headers_committed = False
        try:
            manifest = prepare_zip_manifest(collect_zip_entries(file_paths))
            total_size = manifest.total_size
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_attachment_header(zip_name)
            self.send_header("Content-Length", str(total_size))
            self.send_header("Cache-Control", "private, no-store")
            headers_committed = True
            self.end_headers()
            self.wfile.flush()

            last_update = 0

            def on_progress(sent, total):
                nonlocal last_update
                if sent < total:
                    last_update = self.print_progress(label, sent, total, last_update=last_update)

            sent = stream_zip_archive(manifest, self.wfile, progress_callback=on_progress)
            if sent != total_size:
                raise EOFError("ZIP length differs from its manifest.")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            return
        except (OSError, EOFError, ValueError) as error:
            print(f"{ERR} ZIP archive '{zip_name}' could not be served: {error}")
            if headers_committed:
                self.close_connection = True
            elif isinstance(error, FileNotFoundError):
                self.send_error(404, "An archive source no longer exists")
            else:
                self.send_error(500, "Could not prepare archive")
            return

        self.print_progress(label, total_size, total_size, force=True)
        print()
        print(f"{OK} ZIP archive '{zip_name}' served to {self.client_address[0]}")
        try:
            self.record_transfer(zip_name, total_size, self.get_real_client_ip(), "send")
        except OSError as error:
            print(f"{WRN} Could not record ZIP download in history: {error}")

    def serve_directory_zip(self, dir_path):
        dir_name = os.path.basename(dir_path.rstrip(os.sep))
        self.stream_zip_response(file_paths=[dir_path], zip_name=f"{dir_name}.zip")

    def serve_selected_zip(self):
        paths = tuple(transfer_for(self).paths or ())
        query = parse_qs(urlparse(self.path).query)
        selected = {}
        for value in query.get("files", [""])[0].split(","):
            index = value.strip()
            if len(index) <= 9 and index.isascii() and index.isdigit():
                idx = int(index)
                if idx < len(paths):
                    selected[idx] = paths[idx]

        if not selected:
            self.send_error(400, "No files selected")
            return
        self.stream_zip_response(
            file_paths=list(selected.values()), zip_name="qrtunnel-selected.zip"
        )

    def serve_zip_archive(self, file_paths=None, zip_name="qrtunnel-files.zip"):
        paths = file_paths if file_paths is not None else transfer_for(self).paths
        if not paths:
            self.send_error(404, "No files to download")
            return
        self.stream_zip_response(file_paths=paths, zip_name=zip_name)

    def serve_single_file(self, filename):
        if filename == "all.zip":
            self.serve_zip_archive()
            return
        if filename == "selected.zip":
            self.serve_selected_zip()
            return
        paths = tuple(transfer_for(self).paths or ())
        if not paths:
            self.send_error(404, "File Not Found")
            return
        target_path = None
        if "/" in filename:
            index, _ = filename.split("/", 1)
            if len(index) <= 9 and index.isascii() and index.isdigit():
                idx = int(index)
                if idx < len(paths):
                    target_path = paths[idx]
        if not target_path:
            target_path = next((path for path in paths if os.path.basename(path) == filename), None)
        if not target_path or not os.path.exists(target_path):
            self.send_error(404, "File Not Found")
            return
        if os.path.isdir(target_path):
            self.serve_directory_zip(target_path)
            return
        headers_committed = False
        label = f"Download {os.path.basename(target_path)}"
        try:
            with open_regular_file(target_path) as (source, info):
                identity = file_identity(info)
                size = info.st_size
                etag = '"' + hashlib.sha256(repr(identity).encode("ascii")).hexdigest() + '"'
                if_range = self.headers.get("If-Range")
                byte_range = None
                if not if_range or if_range == etag:
                    byte_range = parse_byte_range(self.headers.get("Range"), size)
                if byte_range is False:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return

                start, end = byte_range if byte_range else (0, size - 1)
                length = end - start + 1
                self.send_response(206 if byte_range else 200)
                if byte_range:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                content_type = mimetypes.guess_type(target_path)[0] or "application/octet-stream"
                self.send_header("Content-Type", content_type)
                self.send_attachment_header(os.path.basename(target_path))
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, no-store")
                headers_committed = True
                self.end_headers()
                self.wfile.flush()

                last_update = 0

                def progress(sent):
                    nonlocal last_update
                    if sent < size:
                        last_update = self.print_progress(
                            label, sent, size, last_update=last_update
                        )

                fd = None
                if length and platform.system() == "Linux" and hasattr(os, "sendfile"):
                    fd = self.connection.fileno()
                write_file_span(
                    source,
                    start,
                    length,
                    self.wfile,
                    progress,
                    output_fd=fd,
                    timeout=Config.SOCKET_TIMEOUT,
                )
                if file_identity(os.fstat(source.fileno())) != identity:
                    raise EOFError("File changed during download.")

                if byte_range:
                    # The authenticated recipient and exact file version identify a resumed download.
                    key = (self.recipient_cookie(), target_path, etag)
                    covered, complete = self.session.range_tracker.record_range(
                        key, start, end, size
                    )
                    if not complete:
                        if covered < size:
                            self.print_progress(label, covered, size, force=True)
                        return

                self.print_progress(label, size, size, force=True)
                print()
                client_ip = self.get_real_client_ip()
                name = os.path.basename(target_path)
                print(f"{OK} File '{name}' served to {client_ip}")
                try:
                    digest = sha256_file(target_path, source=source)
                    print(f"{OK} SHA256: {digest}")
                except (OSError, ValueError) as error:
                    digest = None
                    print(f"{WRN} Could not calculate checksum: {error}")
                try:
                    self.record_transfer(name, size, client_ip, "send", digest)
                except OSError as error:
                    print(f"{WRN} Could not record download in history: {error}")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except (OSError, EOFError) as error:
            if headers_committed:
                self.close_connection = True
                print(f"{ERR} Download ended before completion: {error}")
            elif isinstance(error, (FileNotFoundError, IsADirectoryError)):
                self.send_error(404, "File Not Found")
            elif isinstance(error, PermissionError):
                self.send_error(403, "File is not readable")
            else:
                self.send_error(500, "Could not open download")
