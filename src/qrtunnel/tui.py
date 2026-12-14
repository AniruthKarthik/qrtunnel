"""Interactive terminal UI."""

import os
import platform
import sys

from .constants import (
    CLEAR,
    CLR_B,
    CLR_BLD,
    CLR_C,
    CLR_DIM,
    CLR_G,
    CLR_M,
    CLR_R,
    CLR_RST,
    CLR_W,
    CLR_Y,
    HIDE_CURSOR,
    SHOW_CURSOR,
    W,
    __version__,
)
from .keyboard import read_key
from .utils import find_available_port, format_size, parse_port

# ─────────────────────────────────────────────────────────
#  TUI  –  the interactive arrow-key interface
# ─────────────────────────────────────────────────────────
# Screen IDs
SCR_MAIN = 0  # SEND / RECEIVE / EXIT
SCR_FILES = 1  # file-picker (SEND only)
SCR_MODE = 2  # tunnel-mode picker
SCR_PORT = 3  # port picker
SCR_CONFIRM = 4  # final review before launch


def _top_bar():
    """Return the shared top banner lines."""
    return [
        f"{CLR_DIM}{'─' * W}{CLR_RST}",
        f"  {CLR_B}{CLR_BLD}qrtunnel{CLR_RST}  {CLR_DIM}v{__version__}  •  cross-platform file transfer{CLR_RST}",
        f"{CLR_DIM}{'─' * W}{CLR_RST}",
    ]


def _nav_hint(back=True, fwd=True, search=False):
    """Small navigation hint line."""
    parts = []
    if back:
        parts.append(f"{CLR_DIM}← back{CLR_RST}")
    if fwd:
        parts.append(f"{CLR_DIM}→ proceed{CLR_RST}")
    parts.append(f"{CLR_DIM}↑↓ move{CLR_RST}")
    if search:
        parts.append(f"{CLR_C}/ search{CLR_RST}")
    parts.append(f"{CLR_R}q quit{CLR_RST}")
    return "  " + "   ".join(parts)


# ── Screen 0 – Main ──────────────────────────────────────
def draw_main(cursor):
    items = ["SEND", "RECEIVE", "EXIT"]
    icons = [CLR_G, CLR_B, CLR_R]
    lines = _top_bar()
    lines.append("")
    for i, (label, clr) in enumerate(zip(items, icons)):
        if i == cursor:
            lines.append(f"  {clr}{CLR_BLD}▸ {label}{CLR_RST}")
        else:
            lines.append(f"  {CLR_DIM}  {label}{CLR_RST}")
    lines.append("")
    lines.append(_nav_hint(back=False, fwd=True))
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    return lines


# ── Screen 1 – File Picker ────────────────────────────────
def _list_dir(path):
    """Return sorted (dirs first, then files) entries of *path*."""
    dirs, files = [], []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir():
                        dirs.append(entry.name)
                    elif entry.is_file():
                        files.append(entry.name)
                except OSError:
                    continue
    except OSError:
        pass
    return sorted(dirs, key=str.casefold), sorted(files, key=str.casefold)


def visible_size(path):
    try:
        return format_size(os.path.getsize(path))
    except OSError:
        return "unavailable"


def draw_files(cursor, cwd, selected_files, scroll_offset, search_query="", is_searching=False):
    dirs, files = _list_dir(cwd)

    # Filter
    if search_query:
        q = search_query.lower()
        dirs = [d for d in dirs if q in d.lower()]
        files = [f for f in files if q in f.lower()]

    # build item list: [.. ] then dirs then files
    items = []  # (display_str,  full_path, kind)
    if os.path.dirname(cwd) != cwd and not search_query:  # Hide '..' during search
        items.append(("  ..", None, "back"))
    for d in dirs:
        items.append((f"  {d}/", os.path.join(cwd, d), "dir"))
    for f in files:
        items.append((f"  {f}", os.path.join(cwd, f), "file"))

    # viewport
    max_visible = 18
    if cursor >= len(items):
        cursor = len(items) - 1
    if cursor < 0:
        cursor = 0

    # Auto-scroll
    if cursor < scroll_offset:
        scroll_offset = cursor
    elif cursor >= scroll_offset + max_visible:
        scroll_offset = cursor - max_visible + 1

    visible_start = scroll_offset
    visible_end = min(len(items), scroll_offset + max_visible)

    lines = _top_bar()
    lines.append(f"  {CLR_M}{CLR_BLD}Select files to send{CLR_RST}")
    lines.append(f"  {CLR_DIM}{cwd}{CLR_RST}")

    # Search Bar
    if is_searching or search_query:
        prefix = "/" if is_searching else "Search:"
        cursor_char = "█" if is_searching else ""
        lines.append(f"  {CLR_Y}{prefix} {search_query}{cursor_char}{CLR_RST}")
    else:
        lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")

    if not items and search_query:
        lines.append(f"  {CLR_DIM}(No matches found){CLR_RST}")

    for idx in range(visible_start, visible_end):
        label, full, kind = items[idx]
        is_cursor = idx == cursor

        if kind == "back":
            txt = f"{CLR_Y}..{CLR_RST}"
            if is_cursor:
                lines.append(f"  {CLR_Y}{CLR_BLD}▸ {txt}{CLR_RST}")
            else:
                lines.append(f"    {txt}")
        else:
            name = os.path.basename(full)
            if kind == "dir":
                name += "/"
            detail = "" if kind == "dir" else f"  {CLR_DIM}{visible_size(full)}{CLR_RST}"
            mark = f"{CLR_G}[x]{CLR_RST}" if full in selected_files else f"{CLR_DIM}[ ]{CLR_RST}"
            pointer = f"{CLR_W}{CLR_BLD}▸ " if is_cursor else "  "
            lines.append(f"  {pointer}{mark} {name}{CLR_RST}{detail}")

    # scroll indicator
    if len(items) > max_visible:
        lines.append(f"  {CLR_DIM}({visible_start + 1}–{visible_end} / {len(items)}){CLR_RST}")

    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")

    # selected summary
    if selected_files:
        lines.append(f"  {CLR_G}Selected: {len(selected_files)} item(s){CLR_RST}")
    else:
        lines.append(f"  {CLR_DIM}No files selected{CLR_RST}")

    lines.append(_nav_hint(back=True, fwd=True, search=True))
    lines.append(
        f"  {CLR_DIM}Space = select file or folder   Enter = open folder or select file{CLR_RST}"
    )
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    return lines, items


# ── Screen 2 – Mode ───────────────────────────────────────
MODE_OPTIONS = [
    ("LAN", "Local network only   (fastest, same Wi-Fi)"),
    ("Cloudflare", "Cloudflare Tunnel  (no sign-up, cloudflared)"),
    ("SSH", "localhost.run        (no sign-up)"),
    ("Ngrok", "ngrok tunnel         (requires account)"),
]


def draw_mode(cursor):
    lines = _top_bar()
    lines.append(f"  {CLR_C}{CLR_BLD}Select tunnel mode{CLR_RST}")
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    for i, (name, desc) in enumerate(MODE_OPTIONS):
        if i == cursor:
            lines.append(f"  {CLR_M}{CLR_BLD}▸ {name:<11}{CLR_RST}  {desc}")
        else:
            lines.append(f"  {CLR_DIM}  {name:<11}  {desc}{CLR_RST}")
    lines.append("")
    lines.append(_nav_hint(back=True, fwd=True))
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    return lines


# ── Screen 3 – Port ───────────────────────────────────────
PORT_OPTIONS = [
    ("Random", "Auto-pick a safe port (20 000–60 000)"),
    ("Custom", "Type your own port number"),
]


def draw_port(cursor, custom_port_str):
    lines = _top_bar()
    lines.append(f"  {CLR_Y}{CLR_BLD}Select port{CLR_RST}")
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    for i, (name, desc) in enumerate(PORT_OPTIONS):
        if i == cursor:
            lines.append(f"  {CLR_Y}{CLR_BLD}▸ {name:<10}{CLR_RST}  {desc}")
        else:
            lines.append(f"  {CLR_DIM}  {name:<10}  {desc}{CLR_RST}")
    if cursor == 1:  # custom selected – show live input
        lines.append("")
        lines.append(f"  Port number:  {CLR_W}{CLR_BLD}{custom_port_str or '_'}{CLR_RST}")
    lines.append("")
    lines.append(_nav_hint(back=True, fwd=True))
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    return lines


# ── Screen 4 – Confirm ────────────────────────────────────
def draw_confirm(mode_name, is_send, selected_files, port_val):
    lines = _top_bar()
    lines.append(f"  {CLR_G}{CLR_BLD}Ready to launch{CLR_RST}")
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")

    action = "SEND" if is_send else "RECEIVE"
    lines.append(f"    Direction  →  {CLR_W}{action}{CLR_RST}")
    lines.append(f"    Tunnel     →  {CLR_W}{mode_name}{CLR_RST}")
    lines.append(f"    Port       →  {CLR_W}{port_val}{CLR_RST}")

    if is_send and selected_files:
        lines.append("")
        lines.append(f"    {CLR_DIM}Files:{CLR_RST}")
        for fp in selected_files[:8]:
            suffix = "/" if os.path.isdir(fp) else f" ({visible_size(fp)})"
            lines.append(f"      {CLR_DIM}{os.path.basename(fp)}{suffix}{CLR_RST}")
        if len(selected_files) > 8:
            lines.append(f"      {CLR_DIM}… and {len(selected_files) - 8} more{CLR_RST}")
    elif not is_send:
        lines.append(f"    {CLR_DIM}Receive dir  →  {os.getcwd()}{CLR_RST}")

    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    lines.append(f"  {CLR_G}{CLR_BLD}▸ LAUNCH{CLR_RST}    (Enter)")
    lines.append(f"  {CLR_DIM}  ← Back{CLR_RST}")
    lines.append(f"{CLR_DIM}{'─' * W}{CLR_RST}")
    return lines


# ── RENDER helper ─────────────────────────────────────────
def render(lines):
    """Clear screen and print all lines."""
    sys.stdout.write(CLEAR)
    # In raw mode on Unix, we need explicit carriage returns.
    sep = "\r\n" if platform.system() != "Windows" else "\n"
    sys.stdout.write(sep.join(lines))
    sys.stdout.write(sep)
    sys.stdout.flush()


class UnixRawMode:
    """Context manager to enable raw mode on Unix (no-op on Windows)."""

    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.old_settings = None

    def __enter__(self):
        if platform.system() != "Windows":
            import termios
            import tty

            try:
                self.old_settings = termios.tcgetattr(self.fd)
                # tty.setraw disables all processing (input and output)
                tty.setraw(self.fd, termios.TCSADRAIN)
            except Exception:
                pass  # e.g. not a TTY
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.old_settings:
            import termios

            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_settings)


# ── MAIN TUI LOOP ─────────────────────────────────────────
def run_tui(default_mode="LAN", default_port=None):
    """Drive the multi-screen TUI.  Returns (is_send, file_paths, mode, port) or None on exit."""
    # ── state ──
    screen = SCR_MAIN
    cursor = 0
    cwd = os.getcwd()
    selected_files = []
    initial_mode = next((i for i, (mode, _) in enumerate(MODE_OPTIONS) if mode == default_mode), 0)
    mode_cursor = initial_mode
    port_cursor = int(default_port is not None)
    custom_port = str(default_port) if default_port is not None else ""  # live typed string
    custom_port_editing = False  # are we typing?
    file_scroll = 0

    # Search state
    search_query = ""
    is_searching = False

    # for RECEIVE we skip the file-picker so we remember where to resume
    screen_is_send = True
    # history stack: each push records (screen_id, cursor) so ← pops cleanly
    history = []

    def push(scr, cur):
        history.append((scr, cur))

    sys.stdout.write(HIDE_CURSOR)
    # Enable global raw mode for the duration of the TUI
    with UnixRawMode():
        try:
            redraw = True
            while True:
                if redraw:
                    # ── DRAW ──
                    if screen == SCR_MAIN:
                        render(draw_main(cursor))

                    elif screen == SCR_FILES:
                        # Pass search state to draw_files
                        lines, items = draw_files(
                            cursor, cwd, selected_files, file_scroll, search_query, is_searching
                        )
                        render(lines)

                    elif screen == SCR_MODE:
                        render(draw_mode(mode_cursor))

                    elif screen == SCR_PORT:
                        render(draw_port(port_cursor, custom_port if port_cursor == 1 else None))

                    elif screen == SCR_CONFIRM:
                        mode_name = MODE_OPTIONS[mode_cursor][0]
                        port_val = custom_port if (port_cursor == 1 and custom_port) else "Random"
                        render(draw_confirm(mode_name, screen_is_send, selected_files, port_val))

                key = read_key()
                redraw = key is not None
                if not redraw:
                    continue
                if key == "CTRL_C":
                    return None

                # Global Quit (only if not typing text)
                if key == "q" and not custom_port_editing and not is_searching:
                    return None

                # ── HANDLE PER-SCREEN ──
                if screen == SCR_MAIN:
                    if key == "DOWN":
                        cursor = min(cursor + 1, 2)
                    elif key == "UP":
                        cursor = max(cursor - 1, 0)
                    elif key in ("ENTER", "RIGHT"):
                        if cursor == 0:  # SEND
                            screen_is_send = True
                            push(SCR_MAIN, 0)
                            screen = SCR_FILES
                            cursor = 0
                            file_scroll = 0
                            cwd = os.getcwd()
                        elif cursor == 1:  # RECEIVE
                            screen_is_send = False
                            push(SCR_MAIN, 1)
                            screen = SCR_MODE
                            mode_cursor = initial_mode
                        else:  # EXIT
                            return None

                elif screen == SCR_FILES:
                    # Search Input Handling
                    if is_searching:
                        if key == "ESC":
                            is_searching = False
                            search_query = ""
                        elif key == "ENTER":
                            is_searching = False
                        elif key == "BACKSPACE":
                            search_query = search_query[:-1]
                        elif len(key) == 1 and key.isprintable():
                            search_query += key
                            # Reset cursor/scroll on typing
                            cursor = 0
                            file_scroll = 0
                        continue

                    cursor = max(0, min(cursor, len(items) - 1))
                    total_items = len(items)

                    if key == "/":  # Enter Search Mode
                        is_searching = True
                        continue

                    if key == "DOWN":
                        if cursor < total_items - 1:
                            cursor += 1
                            if cursor >= file_scroll + 18:
                                file_scroll += 1
                    elif key == "UP":
                        if cursor > 0:
                            cursor -= 1
                            if cursor < file_scroll:
                                file_scroll -= 1
                    elif key == "LEFT":  # ← back to main
                        if search_query:  # Clear search first if active
                            search_query = ""
                            cursor = 0
                            file_scroll = 0
                        else:
                            scr, cur = history.pop() if history else (SCR_MAIN, 0)
                            screen = scr
                            cursor = cur
                    elif key == "SPACE":  # toggle file
                        if cursor < total_items:
                            _, full, kind = items[cursor]
                            if kind in ("file", "dir"):
                                if full in selected_files:
                                    selected_files.remove(full)
                                else:
                                    selected_files.append(full)
                    elif key == "ENTER":
                        if cursor < total_items:
                            _, full, kind = items[cursor]
                            if kind == "back":
                                cwd = os.path.dirname(cwd)
                                cursor = 0
                                file_scroll = 0
                                search_query = ""  # reset search on dir change
                            elif kind == "dir":
                                if os.path.isdir(full):
                                    cwd = full
                                cursor = 0
                                file_scroll = 0
                                search_query = ""  # reset search on dir change
                            else:  # file – toggle selection
                                if full in selected_files:
                                    selected_files.remove(full)
                                else:
                                    selected_files.append(full)
                    elif key == "RIGHT":  # → advance to MODE (only if files selected)
                        if selected_files:
                            push(SCR_FILES, cursor)
                            screen = SCR_MODE
                            mode_cursor = initial_mode

                elif screen == SCR_MODE:
                    if key == "DOWN":
                        mode_cursor = min(mode_cursor + 1, len(MODE_OPTIONS) - 1)
                    elif key == "UP":
                        mode_cursor = max(mode_cursor - 1, 0)
                    elif key == "LEFT":
                        scr, cur = history.pop() if history else (SCR_MAIN, 0)
                        screen = scr
                        cursor = cur
                    elif key in ("ENTER", "RIGHT"):
                        push(SCR_MODE, mode_cursor)
                        screen = SCR_PORT
                        port_cursor = int(default_port is not None)
                        custom_port = str(default_port) if default_port is not None else ""

                elif screen == SCR_PORT:
                    if custom_port_editing:
                        # capture typed digits
                        if key == "BACKSPACE":
                            custom_port = custom_port[:-1]
                        elif key in ("ENTER", "RIGHT"):
                            # validate
                            try:
                                parse_port(custom_port)
                            except ValueError:
                                continue
                            custom_port_editing = False
                            push(SCR_PORT, port_cursor)
                            screen = SCR_CONFIRM
                        elif key == "LEFT":
                            custom_port_editing = False  # cancel typing, stay on screen
                        elif key and key.isascii() and key.isdigit() and len(custom_port) < 5:
                            custom_port += key
                        continue  # skip the normal port-screen nav below

                    if key == "DOWN":
                        port_cursor = min(port_cursor + 1, 1)
                    elif key == "UP":
                        port_cursor = max(port_cursor - 1, 0)
                    elif key == "LEFT":
                        scr, cur = history.pop() if history else (SCR_MAIN, 0)
                        screen = scr
                        cursor = cur if scr != SCR_MODE else mode_cursor
                        mode_cursor = cur if scr == SCR_MODE else mode_cursor
                    elif key in ("ENTER", "RIGHT"):
                        if port_cursor == 0:  # random – go straight to confirm
                            custom_port = ""
                            push(SCR_PORT, port_cursor)
                            screen = SCR_CONFIRM
                        else:  # custom – start typing
                            custom_port_editing = True

                elif screen == SCR_CONFIRM:
                    if key in ("ENTER",):  # LAUNCH
                        break  # exit loop → caller launches
                    elif key in ("LEFT",):
                        scr, cur = history.pop() if history else (SCR_MAIN, 0)
                        screen = scr
                        # restore the right cursor variable
                        if scr == SCR_PORT:
                            port_cursor = cur
                        elif scr == SCR_MODE:
                            mode_cursor = cur
                        elif scr == SCR_FILES:
                            cursor = cur
                        else:
                            cursor = cur

        finally:
            sys.stdout.write(SHOW_CURSOR)
            sys.stdout.flush()

    # ── resolve final values ──
    mode_name = MODE_OPTIONS[mode_cursor][0]

    if port_cursor == 1 and custom_port.isdigit():
        final_port = parse_port(custom_port)
    else:
        final_port = find_available_port()

    return screen_is_send, selected_files, mode_name, final_port
