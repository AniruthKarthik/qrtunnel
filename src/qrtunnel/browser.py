"""Cross-platform browser launch with a result the caller can report."""

import os
import platform
import shutil
import subprocess
import webbrowser
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class BrowserLaunch:
    launched: bool
    process: Optional[subprocess.Popen] = None


def open_browser(url: str, *, as_tab: bool = False) -> BrowserLaunch:
    system = platform.system()
    if system == "Linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return BrowserLaunch(False)

    candidates = (
        "brave",
        "brave-browser",
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "msedge",
        "firefox",
    )
    for name in candidates:
        binary = shutil.which(name)
        if binary:
            try:
                process = subprocess.Popen(
                    [binary, *(["--new-window"] if not as_tab else []), url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                continue
            if process.poll() in (None, 0):
                return BrowserLaunch(True, process)

    if system == "Windows" and hasattr(os, "startfile"):
        try:
            os.startfile(url)
            return BrowserLaunch(True)
        except OSError:
            pass
    try:
        launched = webbrowser.open(url, new=2 if as_tab else 1)
    except (OSError, webbrowser.Error):
        launched = False
    return BrowserLaunch(launched)


def launch_browser_window(url: str, as_tab: bool = True) -> Optional[subprocess.Popen]:
    """Compatibility wrapper for callers that only use the process handle."""
    return open_browser(url, as_tab=as_tab).process


def close_browser_window():
    """Leave the user's browser and its other tabs running."""
    pass
