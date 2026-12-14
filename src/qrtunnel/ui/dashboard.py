"""Render the host dashboard with packaged HTML, CSS, and JavaScript."""

import re
from html import escape

from ..constants import __version__
from .assets import asset
from .theme import BAUHAUS_CSS, ICONS

_PLACEHOLDER = re.compile(r"@@[A-Z0-9_]+@@|__INITIAL_STATE__|__DEFAULT_TAB__|__PORT_VAL__")


def render_dashboard(
    current_lan_ip: str,
    has_lan: bool,
    pin_str: str,
    port_val: str,
    rec_init_mode: str,
    rec_init_url: str,
    rec_init_qr_svg: str,
    cwd_name: str,
    initial_state_json: str,
    default_tab: str = "send",
) -> str:
    ip = escape(current_lan_ip or "", quote=True)
    port = str(int(port_val))
    pin = str(pin_str)
    source = (
        asset("dashboard.html")
        .replace("@@DASHBOARD_CSS@@", asset("dashboard.css"))
        .replace("@@DASHBOARD_JS@@", asset("dashboard.js"))
        .replace("@@COMMON_JS@@", asset("common.js"))
    )
    fields = {
        "@@THEME_CSS@@": BAUHAUS_CSS,
        "@@NETWORK_LABEL@@": f"LAN: {ip}:{port}" if has_lan else f"PORT {port}",
        "@@VERSION@@": escape(__version__),
        "@@PORT_VAL@@": port,
        "@@CWD_NAME@@": escape(cwd_name, quote=True),
        "@@REC_INIT_QR_SVG@@": rec_init_qr_svg,
        "@@REC_INIT_URL@@": escape(rec_init_url, quote=True),
        "@@PIN_STR@@": escape(pin, quote=True),
        "__INITIAL_STATE__": initial_state_json.translate(
            {ord(char): f"\\u{ord(char):04x}" for char in "<>&\u2028\u2029"}
        ),
        "__DEFAULT_TAB__": default_tab if default_tab in ("send", "receive") else "send",
        "__PORT_VAL__": port,
    }
    fields.update(
        {f"@@PIN_D{i}@@": escape(char, quote=True) for i, char in enumerate(pin.ljust(4, "-")[:4])}
    )
    fields.update({f"@@ICON_{name.upper()}@@": svg for name, svg in ICONS.items()})
    return _PLACEHOLDER.sub(lambda match: fields[match[0]], source)
