"""CLI parsing and server launch orchestration."""

import argparse
import os
import platform
import re
import secrets
import signal
import stat
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .browser import open_browser
from .config import Config
from .constants import (
    CLEAR,
    CLR_B,
    CLR_BLD,
    CLR_C,
    CLR_G,
    CLR_M,
    CLR_RST,
    CLR_Y,
    ERR,
    INFO,
    OK,
    WRN,
    __version__,
)
from .history import print_history
from .hotspot import HotspotHelper
from .keyboard import read_key, stdin_is_terminal
from .qr import generate_qr_code, generate_qr_svg
from .server import FileTransferHandler, ThreadingHTTPServer
from .sync import sender_sync
from .tui import run_tui
from .tunnels import NgrokAuth, TunnelManager
from .utils import find_available_port, format_size, get_lan_ip, parse_port


# ─────────────────────────────────────────────────────────
#  POST-TUI LAUNCH  (server + QR)
# ─────────────────────────────────────────────────────────
@contextmanager
def managed_session():
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        sender_sync.shutdown_all_servers()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def wait_for_session(expire_seconds):
    deadline = time.monotonic() + expire_seconds if expire_seconds is not None else None
    try:
        while not sender_sync.is_closed():
            if deadline is not None and time.monotonic() >= deadline:
                print("\n[*] Expiration reached. Shutting down…")
                return
            if not stdin_is_terminal():
                remaining = None if deadline is None else max(0, deadline - time.monotonic())
                sender_sync.shutdown_event.wait(remaining)
                continue
            key = read_key()
            if key is None:
                sender_sync.shutdown_event.wait(0.02)
            if key and (key.lower() == "q" or key == "CTRL_C"):
                return
    except KeyboardInterrupt:
        print("\n[*] Ctrl+C pressed. Shutting down…")


def start_listener(address, *, admin=False):
    server = ThreadingHTTPServer(address, FileTransferHandler, admin=admin)
    try:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    except BaseException:
        server.server_close()
        raise
    sender_sync.register_server(server, recipient=not admin)
    return server


def start_host_listener():
    return start_listener(("127.0.0.1", 0), admin=True)


def launch_server(
    is_send,
    file_paths,
    mode_name,
    port,
    no_qr=False,
    expire_seconds=None,
    no_browser=False,
    existing_server=None,
):
    """Everything that happens after the user confirms in the TUI or starts CLI."""
    Config.LOCAL_PORT = port
    if not Config.OTP:
        Config.OTP = f"{secrets.randbelow(10000):04d}"

    # map mode_name → flags
    lan_only = mode_name == "LAN"
    if mode_name == "SSH":
        noauth_mode = True
    elif mode_name == "Ngrok":
        noauth_mode = False
    elif mode_name == "Cloudflare":
        noauth_mode = True
    else:  # LAN
        noauth_mode = True
    tunnel_backend = mode_name.lower() if mode_name in ("Cloudflare", "Ngrok", "SSH") else None

    # ── banner ──
    print("\n" + "=" * 60)
    print("qrtunnel - Simple File Transfer")
    print(f"Platform: {platform.system()} {platform.release()}")
    print(f"Port:     {Config.LOCAL_PORT}")
    print(f"Security: LAN Access Code -> [{CLR_G}{Config.OTP}{CLR_RST}] (valid for this session)")
    print(f"Mode:     {'Send (share)' if is_send else 'Receive (upload)'}")
    print(f"Tunnel:   {mode_name}")
    print("=" * 60)

    if is_send:
        print("Files to be shared:")
        for fp in file_paths:
            print(f"  - {os.path.basename(fp)} ({format_size(os.path.getsize(fp))})")
        print("=" * 60)
    else:
        print(f"Upload directory:\n  - {os.getcwd()}")
        print("=" * 60)

    # ── LAN / Hotspot check ──
    current_lan_ip = get_lan_ip()
    if not current_lan_ip and lan_only:
        print(f"{ERR} No LAN address available. Check your network or select a public mode.")
        sys.exit(1)
    if not current_lan_ip:
        hotspot_helper = HotspotHelper()
        qr_data = hotspot_helper.get_qr_data()
        if qr_data:
            qr_string, ssid, _ = qr_data
            print(f"\n{INFO} 📡 Faster local transfer available")
            print("Turn on your phone hotspot and scan this QR to connect automatically:")
            print("=" * 60)
            try:
                import qrcode

                qr = qrcode.QRCode()
                qr.add_data(qr_string)
                qr.make(fit=True)
                qr.print_ascii(invert=True)
            except ImportError:
                print(f"{WRN} qrcode library not installed.")
            print("=" * 60)
            print(f"SSID:     {ssid}")
            print("=" * 60)
            print(f"{INFO} Waiting for connection…")
            try:
                for _ in range(15):
                    time.sleep(2)
                    new_ip = get_lan_ip()
                    if new_ip:
                        print(f"\n{OK} LAN Connection Detected: {new_ip}")
                        current_lan_ip = new_ip
                        break
            except KeyboardInterrupt:
                print("\nSkipping LAN wait…")

    # ── tunnel manager ──
    tunnel_manager = TunnelManager(
        Config.LOCAL_PORT,
        noauth=noauth_mode,
        lan_only=lan_only,
        lan_ip=current_lan_ip,
        tunnel_backend=tunnel_backend,
        cancel_event=sender_sync.shutdown_event,
    )

    sender_sync.initialize(port=Config.LOCAL_PORT, pin=Config.OTP, lan_ip=current_lan_ip)
    with managed_session():
        FileTransferHandler.file_paths = file_paths if is_send else None
        FileTransferHandler.upload_mode = not is_send
        FileTransferHandler.server_lan_ip = current_lan_ip
        if existing_server is None:
            try:
                start_listener(("0.0.0.0", Config.LOCAL_PORT))
            except OSError as error:
                print(f"\n{ERR} Could not bind to port {Config.LOCAL_PORT}: {error}")
                sys.exit(1)
        else:
            sender_sync.register_server(existing_server, recipient=True)
        host_server = start_host_listener() if not no_browser else None

        # ── start tunnel ──
        sender_sync.tunnel_manager = tunnel_manager
        if not tunnel_manager.start():
            print(
                f"{ERR} {tunnel_manager.result.failure_reason or 'Could not start a connection.'}"
            )
            sys.exit(1)

        if tunnel_manager.fallback_to_lan is True:
            mode_name = "LAN"
        elif tunnel_manager.fell_back_to_ssh is True:
            mode_name = "SSH"
        elif tunnel_manager.fell_back_to_cloudflare is True:
            mode_name = "Cloudflare"

        # ── QR code and sync ──
        FileTransferHandler.public_url = tunnel_manager.public_url
        FileTransferHandler.lan_url = tunnel_manager.lan_url
        target_url = (
            tunnel_manager.lan_url
            if lan_only
            else (tunnel_manager.public_url or tunnel_manager.lan_url)
        )
        qr_svg = generate_qr_svg(target_url)

        sender_sync.set_active_transfer(
            is_send=is_send,
            file_paths=file_paths,
            mode_name=mode_name,
            port=Config.LOCAL_PORT,
            target_url=target_url,
            pin=Config.OTP,
            qr_svg=qr_svg,
        )

        if host_server and not sender_sync.browser_connected:
            page_route = "/sender" if is_send else "/receive"
            host_url = f"{host_server.admin_origin}{page_route}"
            if not open_browser(host_url).launched:
                print(f"[*] Open the dashboard at {host_url}")

        generate_qr_code(target_url, no_qr=no_qr)

        print("[*] Server is running. Press 'q' or Ctrl+C to stop.")
        wait_for_session(expire_seconds)
    print("[*] Server stopped. Goodbye!")


# ─────────────────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────────────────
class StorePort(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        previous = getattr(namespace, self.dest, None)
        if previous is not None and previous != values:
            parser.error("Conflicting port options")
        setattr(namespace, self.dest, values)


def parse_args():
    """Parse shared options on either side of a subcommand."""
    clean_argv = []
    literal = False
    for arg in sys.argv[1:]:
        if arg == "--":
            literal = True
        if not literal and re.fullmatch(r"--?[0-9]+", arg) and not os.path.exists(arg):
            arg = f"--port={arg.lstrip('-')}"
        clean_argv.append(arg)

    # 2. Argparse Setup
    parser = argparse.ArgumentParser(
        description="qrtunnel: Elegant cross-platform file sharing via QR code.",
        usage="%(prog)s [send|receive|tui|history|clean] [files/dir] [options] [-PORT]",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  qrtunnel                        # Start Web UI in new browser window (default)
  qrtunnel tui                    # Start interactive TUI in terminal
  qrtunnel send photo.jpg         # Share a file on local Wi-Fi (LAN)
  qrtunnel send docs/ -cloudflare # Share directory via Cloudflare tunnel
  qrtunnel receive ./uploads      # Receive files into a specific folder
  qrtunnel receive -ngrok         # Receive files via ngrok tunnel
  qrtunnel clean                  # Clean up temporary staged files and cache
""",
    )

    # Global options for top-level (running 'qrtunnel' directly in UI mode)
    parser.add_argument(
        "--port",
        "-p",
        dest="global_port",
        type=parse_port,
        action=StorePort,
        help="Set recipient port",
    )
    parser.add_argument(
        "--no-qr",
        action="store_true",
        help="Suppress terminal QR output and print only access links",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Suppress automatic browser window opening",
    )
    parser.add_argument("--expire", type=int, help="Auto-shutdown after N seconds")
    parser.add_argument("-v", "--version", action="version", version=f"qrtunnel {__version__}")

    subparsers = parser.add_subparsers(dest="command", help="Command to execute")

    # TUI command (only 'qrtunnel tui' triggers the terminal TUI)
    p_tui = subparsers.add_parser("tui", help="Start interactive terminal TUI")

    # SEND command
    p_send = subparsers.add_parser("send", help="Share files or directories with others")
    p_send.add_argument("files", nargs="+", help="Path to files or folders to share")

    # RECEIVE command
    p_recv = subparsers.add_parser("receive", help="Receive files from others")
    p_recv.add_argument(
        "dest", nargs="?", default=".", help="Directory to save received files (default: current)"
    )

    # HISTORY command
    p_history = subparsers.add_parser("history", help="Show recent transfer history")
    p_history.add_argument("--limit", type=int, default=20, help="Number of entries to show")

    # CLEAN command
    p_clean = subparsers.add_parser(
        "clean", aliases=["cleanup"], help="Clean up temporary staged files and cache"
    )
    p_clean.add_argument(
        "--all",
        action="store_true",
        help="Also clear transfer history",
    )

    setup = subparsers.add_parser("setup", help="Configure a provider or hotspot")
    setup.add_argument("target", choices=("ngrok", "hotspot"))

    # Options for subcommands
    for p in [p_send, p_recv, p_tui]:
        g = p.add_argument_group("Tunneling Options")
        m = g.add_mutually_exclusive_group()
        m.add_argument(
            "-lan", action="store_true", help="LAN Only: Fast local transfer (same Wi-Fi) [default]"
        )
        m.add_argument(
            "-ssh", action="store_true", help="SSH Tunnel: No-auth public link (localhost.run)"
        )
        m.add_argument(
            "-ngrok",
            action="store_true",
            help="Ngrok Tunnel: Secure public link (requires account)",
        )
        m.add_argument(
            "-cloudflare",
            action="store_true",
            help="Cloudflare Tunnel: Public link via cloudflared",
        )

        p.add_argument("--port", "-p", type=parse_port, action=StorePort, help="Set recipient port")
        p.add_argument(
            "--no-qr",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Suppress terminal QR output and print only access links",
        )
        p.add_argument(
            "--no-browser",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Suppress automatic browser window opening",
        )
        p.add_argument(
            "--expire", type=int, default=argparse.SUPPRESS, help="Auto-shutdown after N seconds"
        )
        p.add_argument("-v", "--version", action="version", version=f"qrtunnel {__version__}")

    args = parser.parse_args(clean_argv)

    subcommand_port = getattr(args, "port", None)
    if subcommand_port and args.global_port and subcommand_port != args.global_port:
        parser.error("Conflicting port options")
    args.port = subcommand_port or args.global_port
    port = args.port or 6969

    if getattr(args, "expire", None) is not None and args.expire <= 0:
        parser.error("--expire must be greater than 0")

    return args, port


def validate_receive_destination(dest):
    target_dir = Path(dest).expanduser().resolve()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"{ERR} Could not create destination directory: {target_dir}\n   {e}")
        sys.exit(1)

    if not target_dir.is_dir():
        print(f"{ERR} Destination is not a directory: {target_dir}")
        sys.exit(1)
    if not os.access(target_dir, os.W_OK):
        print(f"{ERR} Destination is not writable: {target_dir}")
        sys.exit(1)
    return str(target_dir)


def validate_send_paths(paths):
    file_paths = []
    for path in paths:
        try:
            resolved = Path(path).expanduser().resolve(strict=True)
            mode = resolved.stat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise ValueError("Expected a regular file or directory")
        except (OSError, RuntimeError, ValueError) as error:
            print(f"{ERR} Cannot share {path}: {error}")
            sys.exit(1)
        file_paths.append(str(resolved))
    return file_paths


def main():
    args, cli_port = parse_args()

    if args.command == "setup":
        if not stdin_is_terminal():
            print(f"{ERR} Setup requires an interactive terminal.")
            sys.exit(1)
        if args.target == "ngrok":
            if not NgrokAuth().setup_ngrok_account():
                sys.exit(1)
        else:
            HotspotHelper().setup_interactive()
        return

    # ── CLEAN / CLEANUP COMMAND ──
    if args.command in ("clean", "cleanup"):
        from .history import clear_history
        from .sync import cleanup_stale_staging_dirs
        from .utils import format_size

        freed_bytes = cleanup_stale_staging_dirs()
        msg = f"{OK} Cleaned temporary staged files (freed {format_size(freed_bytes)})."
        if getattr(args, "all", False):
            clear_history()
            msg += " Transfer history cleared."
        print(msg)
        return

    # Background garbage collection of orphaned staging directories from prior crashes
    from .sync import cleanup_stale_staging_dirs

    cleanup_stale_staging_dirs(force=False)

    no_browser = args.no_browser
    expire_seconds = getattr(args, "expire", None)
    no_qr = getattr(args, "no_qr", False)

    # ── DEFAULT / SENDER WEB UI MODE (no command specified) ──
    if args.command is None:
        port = cli_port if cli_port else find_available_port()
        Config.LOCAL_PORT = port
        Config.OTP = f"{secrets.randbelow(10000):04d}"
        current_lan_ip = get_lan_ip()
        FileTransferHandler.server_lan_ip = current_lan_ip
        FileTransferHandler.file_paths = None
        FileTransferHandler.upload_mode = False

        sender_sync.initialize(port=port, pin=Config.OTP, lan_ip=current_lan_ip)
        with managed_session():
            try:
                start_listener(("0.0.0.0", port))
            except OSError as error:
                print(f"\n{ERR} Could not bind to port {port}: {error}")
                sys.exit(1)
            host_server = start_host_listener()
            main_url = f"{host_server.admin_origin}/"
            opened = not no_browser and open_browser(main_url).launched
            if opened:
                print("[*] Browser launched.")
            print(f"  {CLR_B}{CLR_BLD}qrtunnel{CLR_RST}")
            print(f"  Web UI        : {CLR_C}{main_url}{CLR_RST} (Send & Receive)")
            print(f"  Access Code   : {CLR_Y}{Config.OTP}{CLR_RST}")
            print("[*] Server is running. Press 'q', Ctrl+C, or Stop in the browser.")
            wait_for_session(expire_seconds)
        print("[*] Server stopped. Goodbye!")
        return

    mode_name = next(
        (
            name
            for flag, name in (("cloudflare", "Cloudflare"), ("ssh", "SSH"), ("ngrok", "Ngrok"))
            if getattr(args, flag, False)
        ),
        "LAN",
    )
    if args.command == "tui":
        if not stdin_is_terminal():
            print(f"{ERR} The file picker requires an interactive terminal.")
            sys.exit(1)
        result = run_tui(default_mode=mode_name, default_port=args.port)
        if result is None:
            print("\n[*] Exited. Goodbye!")
            return
        is_send, file_paths, mode_name, chosen_port = result
        if is_send and not file_paths:
            sys.stdout.write(CLEAR)
            print(f"\n{ERR} Select at least one file.")
            sys.exit(1)
        if is_send:
            file_paths = validate_send_paths(file_paths)
        Config.OTP = None
        launch_server(
            is_send,
            file_paths,
            mode_name,
            chosen_port,
            no_qr=no_qr,
            expire_seconds=expire_seconds,
            no_browser=True,
        )
        return

    # ── CLI MODE ──
    if args.command == "history":
        print_history(limit=args.limit)
        return

    is_send = args.command == "send"

    if is_send:
        file_paths = validate_send_paths(args.files)
    else:
        # Receive mode
        target_dir = validate_receive_destination(args.dest)
        file_paths = []

    # Confirmation
    print("\n" + "=" * 60)
    print(f"  {CLR_B}{CLR_BLD}qrtunnel CLI{CLR_RST}")
    print("=" * 60)
    print(
        f"  Direction  : {CLR_G if is_send else CLR_C}{'SEND' if is_send else 'RECEIVE'}{CLR_RST}"
    )
    print(f"  Mode       : {CLR_M}{mode_name}{CLR_RST}")
    print(f"  Port       : {CLR_Y}{cli_port}{CLR_RST}")

    if is_send:
        print(f"  Files ({len(file_paths)}):")
        for f in file_paths[:5]:
            print(f"    - {os.path.basename(f)}")
        if len(file_paths) > 5:
            print(f"    ... and {len(file_paths) - 5} more")
    else:
        print(f"  Save to    : {target_dir}")
    print("=" * 60)

    try:
        ans = input("\nProceed? [Y/n] ").strip().lower()
    except EOFError:
        ans = "y"
    except KeyboardInterrupt:
        print("\n[*] Cancelled.")
        return
    if ans not in ("", "y", "yes"):
        print("\n[*] Cancelled.")
        return

    previous_directory = os.getcwd()
    try:
        if not is_send:
            os.chdir(target_dir)
        launch_server(
            is_send,
            file_paths,
            mode_name,
            cli_port,
            no_qr=args.no_qr,
            expire_seconds=args.expire,
            no_browser=no_browser,
        )
    finally:
        if not is_send:
            os.chdir(previous_directory)


if __name__ == "__main__":
    main()
