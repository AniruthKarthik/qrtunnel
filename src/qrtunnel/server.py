"""HTTP handlers for file download and upload."""

import errno
import hmac
import http.cookies
import io
import json
import mimetypes
import os
import platform
import queue
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, quote, unquote, urlparse

from .config import Config
from .constants import ERR, INFO, OK, WRN
from .history import log_transfer
from .qr import generate_qr_svg
from .streams import RequestBodyError, body_length, read_body
from .sync import remove_dir_force, sender_sync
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
    format_size,
    get_lan_ip,
    is_same_lan,
    is_same_network,
    sha256_file,
    store_cached_checksum,
)
from .zip_stream import (
    calculate_zip_size,
    collect_zip_entries,
    stream_zip_archive,
)

_stdout_lock = threading.Lock()


class ActiveTransferTracker:
    """Thread-safe transfer coordinator aggregating parallel range and multi-stream transfers."""

    def __init__(self):
        self._lock = threading.Lock()
        self._transfers = {}

    def start_stream(self, client_ip, path, file_size, is_range, stream_id=None):
        with self._lock:
            key = (
                (client_ip, str(path), stream_id)
                if not is_range and stream_id is not None
                else (client_ip, str(path))
            )
            if key not in self._transfers:
                self._transfers[key] = {
                    "sent": 0,
                    "file_size": file_size,
                    "streams": 1,
                    "is_range": is_range,
                }
            else:
                self._transfers[key]["streams"] += 1

    def update_sent(self, client_ip, path, n_bytes, stream_id=None):
        with self._lock:
            key = (
                (client_ip, str(path), stream_id)
                if stream_id is not None
                else (client_ip, str(path))
            )
            if key not in self._transfers and stream_id is not None:
                key = (client_ip, str(path))
            if key in self._transfers:
                self._transfers[key]["sent"] += n_bytes
                return min(
                    self._transfers[key]["file_size"], self._transfers[key]["sent"]
                ), self._transfers[key]["file_size"]
            return n_bytes, 0

    def finish_stream(self, client_ip, path, stream_id=None):
        with self._lock:
            key = (
                (client_ip, str(path), stream_id)
                if stream_id is not None
                else (client_ip, str(path))
            )
            if key not in self._transfers and stream_id is not None:
                key = (client_ip, str(path))
            if key in self._transfers:
                self._transfers[key]["streams"] -= 1
                if self._transfers[key]["streams"] <= 0:
                    del self._transfers[key]
                    return True
            return False


_transfer_tracker = ActiveTransferTracker()


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, bind_and_activate=True, *, admin=False):
        if admin and address[0] != "127.0.0.1":
            raise ValueError("The dashboard listener must bind to IPv4 loopback.")
        super().__init__(address, handler, bind_and_activate)
        self.admin_origin = None
        self.admin_token = None
        if admin:
            host, port = self.server_address
            self.admin_origin = f"http://{host}:{port}"
            self.admin_token = secrets.token_urlsafe(32)

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(Config.SOCKET_TIMEOUT)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        return sock, addr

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
        except Exception:
            self.close_connection = True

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

    def print_progress(self, label, transferred, total, force=False, last_update=0):
        now = time.monotonic()
        if not force and now - last_update < 0.25:
            return last_update
        with _stdout_lock:
            # \033[K clears from cursor position to the end of the line
            print(f"\r\033[K[*] {label}: {format_progress(transferred, total)}", end="", flush=True)
        try:
            sender_sync.update_progress(label, transferred, total)
        except Exception:
            pass
        return now

    def is_local_request(self):
        return self.client_address[0] in ("127.0.0.1", "::1") and not self.is_tunnel_request()

    # ── auth ──
    def check_auth(self):
        try:
            cookies = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return False
        cookie = cookies.get("qrtunnel_recipient")
        return cookie is not None and sender_sync.recipient_auth.authorizes(cookie.value)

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
        auth = sender_sync.recipient_auth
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
        public = urlparse(self.public_url or "")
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
        return has_proxy_headers or (
            bool(getattr(self, "public_url", None)) and not is_loopback_host
        )

    def is_request_from_same_lan(self):
        lan_ip = str(self.server_lan_ip) if self.server_lan_ip else ""
        if not lan_ip or lan_ip in ("None", "127.0.0.1"):
            return False
        real_ip = self.get_real_client_ip()
        return is_same_network(real_ip, lan_ip)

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
            elif self.server_lan_ip and is_same_lan(client_ip, self.server_lan_ip):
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

    def do_GET(self):
        path = urlparse(self.path).path
        if self.admin_origin:
            if not self.is_admin_host():
                self.send_error(403)
                return
            if path in ("/", "/index.html", "/sender", "/sender/", "/sender.html"):
                if path in ("/", "/index.html") and self.upload_mode:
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
                handler()
            return

        if path == "/ping":
            self.send_ping_gif()
        elif path == "/api/session/status":
            self.handle_session_status()
        elif path == "/api/receiver/events":
            if self.check_auth():
                self.handle_receiver_events()
            else:
                self.send_error(403)
        elif path in ("/", "/index.html") or (
            not self.upload_mode and path.startswith("/download/")
        ):
            if not self.check_auth():
                self.send_login_page()
            elif self.upload_mode:
                self.send_upload_page()
            elif path.startswith("/download/"):
                self.serve_single_file(unquote(path[len("/download/") :]))
            else:
                self.send_download_page()
        else:
            self.send_error(404)

    def do_OPTIONS(self):
        self.send_error(405)

    def do_POST(self):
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
                handler()
            return

        if path == "/login":
            self.handle_login()
        elif path != "/upload":
            self.send_error(404)
        elif not self.check_auth():
            self.send_error(403)
        elif not self.upload_mode:
            self.send_error(405)
        else:
            self.handle_upload()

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
                Path.cwd(),
                Config.MAX_UPLOAD_FILES,
                progress,
            )
        except (RequestBodyError, OSError) as error:
            self.send_upload_error(error)
            return

        saved_files = []
        for path, size, checksum in committed:
            saved_files.append((path.name, size))
            sender_sync.record_received_file(path.name, size)
            store_cached_checksum(path, checksum)
            print(f"{OK} File '{path.name}' received and saved to {path}")
            print(f"{OK} SHA256: {checksum}")
            try:
                log_transfer(path.name, size, self.client_address[0], "receive")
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
        current_lan_ip = self.server_lan_ip or get_lan_ip()
        has_lan = bool(
            current_lan_ip and current_lan_ip not in ("None", "127.0.0.1", "localhost", "")
        )
        pin_str = str(Config.OTP or "----")
        port_val = str(Config.LOCAL_PORT or 6969)
        rec_init_mode = "LAN"
        state = sender_sync.get_state()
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
        cwd_name = os.path.basename(os.getcwd()) or "workspace"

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
        from .history import load_history

        entries = load_history()
        resp = json.dumps({"history": entries}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(resp)

    def handle_history_clear(self):
        from .history import clear_history

        clear_history()
        resp = json.dumps({"success": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(resp)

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
        lan_ip = self.server_lan_ip or get_lan_ip()
        if lan_ip in ("None", "127.0.0.1", "localhost", ""):
            lan_ip = None
        if mode_name == "LAN" and not lan_ip:
            self.send_connection_error(
                409, "No LAN address available. Check your network or select a public mode."
            )
            return False, None
        return True, lan_ip

    def stop_public_tunnel(self):
        sender_sync.stop_tunnel()
        FileTransferHandler.public_url = None

    def handle_receiver_mode(self):
        try:
            parsed_query = parse_qs(urlparse(self.path).query)
            mode_name = "LAN"
            if "mode" in parsed_query:
                mode_name = parsed_query["mode"][0]
            port = Config.LOCAL_PORT
            if "port" in parsed_query:
                try:
                    p = int(parsed_query["port"][0])
                    if 1 <= p <= 65535:
                        port = p
                except (ValueError, TypeError):
                    pass

            body = read_body(self.rfile, self.headers, Config.MAX_CONTROL_BYTES, required=False)
            if body:
                payload = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise RequestBodyError(400, "Expected a JSON object")
                mode_name = payload.get("mode", mode_name)
                if "port" in payload:
                    port = int(payload["port"])
                    if not 1 <= port <= 65535:
                        raise RequestBodyError(400, "Invalid port number")

            valid_mode, current_lan_ip = self.connection_lan_ip(mode_name)
            if not valid_mode:
                return

            if port != Config.LOCAL_PORT:
                try:
                    new_server = ThreadingHTTPServer(("0.0.0.0", port), FileTransferHandler)
                    new_thread = threading.Thread(target=new_server.serve_forever, daemon=True)
                    new_thread.start()
                    sender_sync.register_server(new_server)
                    Config.LOCAL_PORT = port
                    sender_sync.port = port
                except Exception as pe:
                    print(f"{WRN} Could not rebind to port {port}: {pe}")

            from .tunnels import TunnelManager

            lan_notice = None
            lan_url = f"http://{current_lan_ip or 'localhost'}:{Config.LOCAL_PORT}"
            FileTransferHandler.lan_url = lan_url if current_lan_ip else None
            target_url = lan_url
            self.stop_public_tunnel()

            if mode_name != "LAN":
                tunnel_backend = (
                    mode_name.lower() if mode_name in ("Cloudflare", "Ngrok", "SSH") else None
                )
                noauth = mode_name != "Ngrok"
                tm = TunnelManager(
                    Config.LOCAL_PORT,
                    noauth=noauth,
                    lan_only=False,
                    lan_ip=current_lan_ip,
                    tunnel_backend=tunnel_backend,
                )
                tm.start()
                if tm and (tm.public_url or tm.lan_url):
                    sender_sync.tunnel_manager = tm
                    if tm.public_url:
                        target_url = tm.public_url
                        FileTransferHandler.public_url = tm.public_url
                        if (
                            getattr(tm, "fell_back_to_ssh", False) is True
                            and mode_name == "Cloudflare"
                        ):
                            mode_name = "SSH"
                            lan_notice = "Cloudflare unreachable (port 7844 blocked / Error 1033). Switched to SSH tunnel."
                        elif (
                            getattr(tm, "fell_back_to_cloudflare", False) is True
                            and mode_name == "SSH"
                        ):
                            mode_name = "Cloudflare"
                            lan_notice = "SSH tunnel unavailable. Switched to Cloudflare tunnel."
                    else:
                        target_url = tm.lan_url
                        if not lan_notice:
                            lan_notice = f"Could not establish {mode_name} tunnel, running on LAN."
                        mode_name = "LAN"

            FileTransferHandler.upload_mode = True
            FileTransferHandler.file_paths = None
            qr_svg = generate_qr_svg(target_url)

            sender_sync.set_active_transfer(
                is_send=False,
                file_paths=[],
                mode_name=mode_name,
                port=Config.LOCAL_PORT,
                target_url=target_url,
                pin=Config.OTP,
                qr_svg=qr_svg,
            )

            resp_data = {
                "success": True,
                "mode_name": mode_name,
                "target_url": target_url,
                "qr_svg": qr_svg,
                "pin": Config.OTP,
                "port": Config.LOCAL_PORT,
                "notice": lan_notice,
                "is_send": False,
                "received_files": sender_sync.received_files,
            }
            encoded = json.dumps(resp_data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            self.wfile.flush()
        except RequestBodyError as error:
            self.send_connection_error(error.status, str(error))
        except TimeoutError:
            self.send_connection_error(408, "Receive settings timed out")
        except (ValueError, TypeError):
            self.send_connection_error(400, "Invalid receive settings")
        except Exception as e:
            print(f"{ERR} Error in handle_receiver_mode: {e}")
            err_resp = json.dumps({"success": False, "error": str(e)}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_resp)))
            self.end_headers()
            self.wfile.write(err_resp)
            self.wfile.flush()

    def handle_sender_state(self):
        state = sender_sync.get_state()
        body = json.dumps(state).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_sender_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        initial_msg = f"event: state\ndata: {json.dumps(sender_sync.get_state())}\n\n".encode()
        try:
            self.wfile.write(initial_msg)
            self.wfile.flush()
        except Exception:
            return

        q = sender_sync.subscribe()
        try:
            while not sender_sync.is_closed():
                try:
                    msg = q.get(timeout=1.0)
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except Exception:
                        break
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True
            sender_sync.unsubscribe(q)

    def handle_sender_heartbeat(self):
        sender_sync.record_heartbeat()
        self.send_response(204)
        self.end_headers()

    def handle_sender_close(self):
        sender_sync.cleanup_staged_files()
        sender_sync.close_from_browser()
        self.send_response(204)
        self.end_headers()

    def handle_sender_stop(self):
        sender_sync.cleanup_staged_files()
        sender_sync.close_from_browser()
        self.send_response(204)
        self.end_headers()

    def handle_session_status(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        closed = sender_sync.is_closed()
        status_data = json.dumps({"closed": closed}).encode("utf-8")
        self.send_header("Content-Length", str(len(status_data)))
        self.end_headers()
        self.wfile.write(status_data)

    def handle_receiver_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        initial_closed = sender_sync.is_closed()
        try:
            initial_msg = (
                f"event: status\ndata: {json.dumps({'closed': initial_closed})}\n\n"
            ).encode()
            self.wfile.write(initial_msg)
            self.wfile.flush()
            if initial_closed:
                close_msg = b'event: close\ndata: {"closed": true}\n\n'
                self.wfile.write(close_msg)
                self.wfile.flush()
                return
        except Exception:
            return

        q = sender_sync.subscribe()
        try:
            while not sender_sync.is_closed() and self.check_auth():
                try:
                    msg = q.get(timeout=1.0)
                    if "event: close" in msg or not self.check_auth():
                        break
                    if "event: progress" in msg:
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                except queue.Empty:
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except Exception:
                        break
            if sender_sync.is_closed():
                self.wfile.write(b'event: close\ndata: {"closed": true}\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True
            sender_sync.unsubscribe(q)

    def handle_sender_port(self):
        try:
            body = read_body(self.rfile, self.headers, Config.MAX_CONTROL_BYTES).decode("utf-8")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = {key: values[0] for key, values in parse_qs(body).items()}
            if not isinstance(data, dict):
                raise RequestBodyError(400, "Expected port settings")
            new_port = int(data.get("port", 0))

            if new_port < 1 or new_port > 65535:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                err_resp = json.dumps(
                    {"success": False, "error": "Invalid port number. Must be between 1 and 65535."}
                ).encode("utf-8")
                self.send_header("Content-Length", str(len(err_resp)))
                self.end_headers()
                self.wfile.write(err_resp)
                return

            if new_port == Config.LOCAL_PORT:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                ok_resp = json.dumps(
                    {
                        "success": True,
                        "port": new_port,
                        "redirect_url": f"{self.admin_origin}/sender"
                        if self.admin_origin
                        else None,
                    }
                ).encode("utf-8")
                self.send_header("Content-Length", str(len(ok_resp)))
                self.end_headers()
                self.wfile.write(ok_resp)
                return

            try:
                new_server = ThreadingHTTPServer(("0.0.0.0", new_port), FileTransferHandler)
            except OSError as e:
                self.send_response(409)
                self.send_header("Content-Type", "application/json")
                err_resp = json.dumps(
                    {"success": False, "error": f"Port {new_port} is unavailable or in use: {e}"}
                ).encode("utf-8")
                self.send_header("Content-Length", str(len(err_resp)))
                self.end_headers()
                self.wfile.write(err_resp)
                return

            new_thread = threading.Thread(target=new_server.serve_forever, daemon=True)
            new_thread.start()

            sender_sync.register_server(new_server)
            Config.LOCAL_PORT = new_port
            sender_sync.port = new_port

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            ok_resp = json.dumps(
                {
                    "success": True,
                    "port": new_port,
                    "redirect_url": f"{self.admin_origin}/sender" if self.admin_origin else None,
                }
            ).encode("utf-8")
            self.send_header("Content-Length", str(len(ok_resp)))
            self.end_headers()
            self.wfile.write(ok_resp)

        except RequestBodyError as error:
            self.send_connection_error(error.status, str(error))
        except TimeoutError:
            self.send_connection_error(408, "Port settings timed out")
        except (TypeError, ValueError):
            self.send_connection_error(400, "Invalid port settings")
        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            err_resp = json.dumps({"success": False, "error": str(e)}).encode("utf-8")
            self.send_header("Content-Length", str(len(err_resp)))
            self.end_headers()
            self.wfile.write(err_resp)

    def handle_sender_share(self):
        staging_dir = None
        published = False
        try:
            length, boundary = self.upload_framing()
            parsed_query = parse_qs(urlparse(self.path).query)
            mode_name = parsed_query.get("mode", ["LAN"])[0]
            valid_mode, current_lan_ip = self.connection_lan_ip(mode_name)
            if not valid_mode:
                return

            staged_root = Config.CONFIG_DIR / "staged"
            staged_root.mkdir(parents=True, exist_ok=True)
            staging_dir = Path(tempfile.mkdtemp(dir=staged_root))
            (staging_dir / ".owner_pid").write_text(str(os.getpid()))
            payload_dir = staging_dir / "files"
            payload_dir.mkdir()
            committed = receive_and_publish(
                self.rfile, self.headers, length, boundary, payload_dir, Config.MAX_UPLOAD_FILES
            )
            saved_paths = [str(path) for path, _, _ in committed]

            if "port" in parsed_query:
                try:
                    p = int(parsed_query["port"][0])
                    if 1 <= p <= 65535 and p != Config.LOCAL_PORT:
                        try:
                            new_server = ThreadingHTTPServer(("0.0.0.0", p), FileTransferHandler)
                            new_thread = threading.Thread(
                                target=new_server.serve_forever, daemon=True
                            )
                            new_thread.start()
                            sender_sync.register_server(new_server)
                            Config.LOCAL_PORT = p
                            sender_sync.port = p
                        except Exception as pe:
                            print(
                                f"{WRN} Could not rebind to port {p}, "
                                f"continuing on {Config.LOCAL_PORT}: {pe}"
                            )
                except (ValueError, TypeError):
                    pass

            from .tunnels import TunnelManager

            lan_notice = None
            lan_url = f"http://{current_lan_ip or 'localhost'}:{Config.LOCAL_PORT}"
            FileTransferHandler.lan_url = lan_url if current_lan_ip else None
            target_url = lan_url
            self.stop_public_tunnel()
            if mode_name != "LAN":
                tunnel_backend = mode_name.lower()
                noauth = mode_name != "Ngrok"
                tm = TunnelManager(
                    Config.LOCAL_PORT,
                    noauth=noauth,
                    lan_only=False,
                    lan_ip=current_lan_ip,
                    tunnel_backend=tunnel_backend,
                )
                if not tm.start():
                    print(f"{WRN} Initial tunnel failed, trying fallback tunnel...")
                    tm = TunnelManager(
                        Config.LOCAL_PORT,
                        noauth=True,
                        lan_only=False,
                        lan_ip=current_lan_ip,
                        tunnel_backend="cloudflare" if tunnel_backend != "cloudflare" else None,
                    )
                    tm.start()

                if tm and (tm.public_url or tm.lan_url):
                    sender_sync.tunnel_manager = tm
                    if tm.public_url:
                        target_url = tm.public_url
                        FileTransferHandler.public_url = tm.public_url
                        if (
                            getattr(tm, "fell_back_to_ssh", False) is True
                            and mode_name == "Cloudflare"
                        ):
                            mode_name = "SSH"
                            lan_notice = "Cloudflare unreachable (port 7844 blocked / Error 1033). Switched to SSH tunnel."
                        elif (
                            getattr(tm, "fell_back_to_cloudflare", False) is True
                            and mode_name == "SSH"
                        ):
                            mode_name = "Cloudflare"
                            lan_notice = "SSH tunnel unavailable. Switched to Cloudflare tunnel."
                    else:
                        target_url = tm.lan_url
                        if not lan_notice:
                            lan_notice = f"Could not establish {mode_name} tunnel, running on LAN."
                        mode_name = "LAN"

            qr_svg = generate_qr_svg(target_url)

            sender_sync.cleanup_staged_files()
            sender_sync.register_staged_dir(staging_dir)
            FileTransferHandler.file_paths = saved_paths
            FileTransferHandler.upload_mode = False
            published = True
            for path, _, checksum in committed:
                store_cached_checksum(path, checksum)
            sender_sync.set_active_transfer(
                is_send=True,
                file_paths=saved_paths,
                mode_name=mode_name,
                port=Config.LOCAL_PORT,
                target_url=target_url,
                pin=Config.OTP,
                qr_svg=qr_svg,
            )

            print("\n" + "=" * 60)
            print(f"{OK} Files shared via Sender UI:")
            for fp in saved_paths:
                print(f"  - {os.path.basename(fp)} ({format_size(os.path.getsize(fp))})")
            print(f"  Mode : {mode_name}")
            print(f"  Port : {Config.LOCAL_PORT}")
            print(f"  Link : {target_url}")
            print(f"  Code : {Config.OTP}")
            print("=" * 60)

            resp_data = {
                "success": True,
                "is_send": True,
                "target_url": target_url,
                "pin": Config.OTP,
                "mode_name": mode_name,
                "port": Config.LOCAL_PORT,
                "notice": lan_notice,
                "files": [
                    {"name": os.path.basename(p), "size": os.path.getsize(p)} for p in saved_paths
                ],
                "qr_svg": qr_svg,
            }
            body = json.dumps(resp_data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (RequestBodyError, OSError) as error:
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
        html = render_download_page(self.file_paths)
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

    def parse_range_header(self, file_size):
        range_header = self.headers.get("Range")
        if not range_header:
            return None
        match = re.match(r"bytes=(\d+)-(\d+)?", range_header)
        if not match:
            return None
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else file_size - 1
        if start >= file_size or (end is not None and start > end):
            return False
        return start, min(end, file_size - 1)

    def build_zip_archive(self, file_paths=None):
        buffer = io.BytesIO()
        paths = file_paths if file_paths is not None else self.file_paths
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
            for fp in paths:
                path = Path(fp)
                if path.is_dir():
                    for child in path.rglob("*"):
                        if child.is_file():
                            archive.write(child, path.name / child.relative_to(path))
                elif path.is_file():
                    archive.write(path, path.name)
        return buffer.getvalue()

    def stream_zip_response(self, file_paths, zip_name, label=None):
        label = label or f"Download {zip_name}"
        try:
            entries = collect_zip_entries(file_paths)
            total_size = calculate_zip_size(entries)
            self.send_response(200)
            self.send_header("Content-type", "application/zip")
            self.send_attachment_header(zip_name)
            self.send_header("Content-Length", str(total_size))
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition, Content-Length")
            self.end_headers()
            self.wfile.flush()

            last_update = [0.0]

            def on_progress(sent, total):
                last_update[0] = self.print_progress(label, sent, total, last_update=last_update[0])

            stream_zip_archive(
                entries,
                self.wfile,
                chunk_size=1048576,
                progress_callback=on_progress,
            )
            self.wfile.flush()
            self.print_progress(label, total_size, total_size, force=True)
            print()
            print(f"{OK} ZIP archive '{zip_name}' served to {self.client_address[0]}")
            log_transfer(zip_name, total_size, self.client_address[0], "send")
        except BrokenPipeError:
            print(f"\n{ERR} Client disconnected during ZIP transfer of '{zip_name}'")
        except Exception as e:
            print(f"{ERR} Error serving ZIP archive '{zip_name}': {e}")
            if not self.wfile.closed:
                try:
                    self.send_error(500, "Internal Server Error")
                except Exception:
                    pass

    def serve_directory_zip(self, dir_path):
        dir_name = os.path.basename(dir_path.rstrip(os.sep))
        self.stream_zip_response(file_paths=[dir_path], zip_name=f"{dir_name}.zip")

    def serve_selected_zip(self):
        try:
            parsed = urlparse(self.path)
            from urllib.parse import parse_qs

            qs = parse_qs(parsed.query)
            file_indices = qs.get("files", [""])[0].split(",")
            selected_paths = []
            for idx_s in file_indices:
                idx_s = idx_s.strip()
                if idx_s.isdigit():
                    idx = int(idx_s)
                    if 0 <= idx < len(self.file_paths):
                        selected_paths.append(self.file_paths[idx])

            if not selected_paths:
                self.send_error(400, "No files selected")
                return

            self.stream_zip_response(file_paths=selected_paths, zip_name="qrtunnel-selected.zip")
        except Exception as e:
            print(f"{ERR} Error serving selected ZIP archive: {e}")
            if not self.wfile.closed:
                try:
                    self.send_error(500, "Internal Server Error")
                except Exception:
                    pass

    def serve_zip_archive(self, file_paths=None, zip_name="qrtunnel-files.zip"):
        paths = file_paths if file_paths is not None else self.file_paths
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
        if not self.file_paths:
            self.send_error(404, "File Not Found")
            return
        target_path = None
        if "/" in filename:
            parts = filename.split("/", 1)
            if parts[0].isdigit():
                idx = int(parts[0])
                if 0 <= idx < len(self.file_paths):
                    target_path = self.file_paths[idx]
        if not target_path:
            for fp in self.file_paths:
                if os.path.basename(fp) == filename:
                    target_path = fp
                    break
        if not target_path or not os.path.exists(target_path):
            self.send_error(404, "File Not Found")
            return
        if os.path.isdir(target_path):
            self.serve_directory_zip(target_path)
            return
        try:
            file_size = os.path.getsize(target_path)
            range_req = self.parse_range_header(file_size)
            if range_req is False:
                self.send_error(416, "Requested Range Not Satisfiable")
                return
            if range_req:
                start, end = range_req
                content_length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            else:
                start = 0
                end = file_size - 1
                content_length = file_size
                self.send_response(200)
            mtype, _ = mimetypes.guess_type(target_path)
            content_type = mtype if mtype else "application/octet-stream"
            self.send_header("Content-type", content_type)
            self.send_attachment_header(os.path.basename(target_path))
            self.send_header("Content-Length", str(content_length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition, Content-Length")
            self.end_headers()
            self.wfile.flush()
            is_range = bool(range_req)
            client_ip = self.get_real_client_ip()
            stream_id = id(self) if not is_range else None
            _transfer_tracker.start_stream(
                client_ip, target_path, file_size, is_range, stream_id=stream_id
            )
            try:
                with open(target_path, "rb") as f:
                    if start > 0:
                        f.seek(start)
                    use_sendfile = platform.system() == "Linux" and hasattr(os, "sendfile")
                    sent = 0
                    last_update = 0
                    chunk_size = 1048576  # 1 MB slice for high wire throughput & smooth progress

                    if use_sendfile:
                        try:
                            while sent < content_length:
                                to_send = min(chunk_size, content_length - sent)
                                n = os.sendfile(
                                    self.connection.fileno(),
                                    f.fileno(),
                                    start + sent,
                                    to_send,
                                )
                                if n == 0:
                                    break
                                sent += n
                                agg_sent, _ = _transfer_tracker.update_sent(
                                    client_ip, target_path, n, stream_id=stream_id
                                )
                                last_update = self.print_progress(
                                    f"Download {filename}",
                                    agg_sent,
                                    file_size,
                                    last_update=last_update,
                                )
                        except BrokenPipeError:
                            print(f"\n{ERR} Client disconnected during transfer of '{filename}'")
                        except OSError:
                            use_sendfile = False

                    if not use_sendfile and sent < content_length:
                        try:
                            f.seek(start + sent)
                            remaining = content_length - sent
                            while remaining > 0:
                                chunk = f.read(min(chunk_size, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                                sent += len(chunk)
                                agg_sent, _ = _transfer_tracker.update_sent(
                                    client_ip, target_path, len(chunk), stream_id=stream_id
                                )
                                last_update = self.print_progress(
                                    f"Download {filename}",
                                    agg_sent,
                                    file_size,
                                    last_update=last_update,
                                )
                            self.wfile.flush()
                        except BrokenPipeError:
                            print(f"\n{ERR} Client disconnected during transfer of '{filename}'")
            finally:
                is_last_stream = _transfer_tracker.finish_stream(
                    client_ip, target_path, stream_id=stream_id
                )

            if is_last_stream:
                self.print_progress(f"Download {filename}", file_size, file_size, force=True)
                print()
                print(f"{OK} File '{filename}' served to {client_ip}")
                print(f"{OK} SHA256: {sha256_file(target_path)}")
                log_transfer(filename, file_size, client_ip, "send")
        except Exception as e:
            if not isinstance(e, BrokenPipeError) and "Broken pipe" not in str(e):
                print(f"{ERR} Error serving file '{filename}': {e}")
                if not self.wfile.closed:
                    try:
                        self.send_error(500, "Internal Server Error")
                    except Exception:
                        pass
