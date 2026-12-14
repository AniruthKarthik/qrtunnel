"""Wi-Fi hotspot QR configuration helpers."""

import getpass

from .config import Config
from .constants import ERR, OK
from .settings import HotspotSettings, LocalSettings


# ─────────────────────────────────────────────────────────
#  HOTSPOT HELPER  (preserved)
# ─────────────────────────────────────────────────────────
class HotspotHelper:
    def __init__(self):
        self.config_file = Config.CONFIG_FILE

    def load_config(self):
        return LocalSettings(self.config_file).read()

    def save_config(self, config):
        LocalSettings(self.config_file).save(config)

    def setup_interactive(self):
        print("\n" + "=" * 60)
        print("WI-FI HOTSPOT SETUP")
        print("=" * 60)
        try:
            ssid = input("SSID (Network Name): ").strip()
            if not ssid:
                print(f"{ERR} SSID cannot be empty.")
                return
            print("\nSecurity Type:")
            print("  1. WPA/WPA2/WPA3 (Most common)")
            print("  2. WEP (Old)")
            print("  3. None (Open)")
            sec_choice = input("Select [1-3] (default 1): ").strip()
            security = "WPA"
            if sec_choice == "2":
                security = "WEP"
            elif sec_choice == "3":
                security = "nopass"
            password = ""
            if security != "nopass":
                password = getpass.getpass("Password: ")
            LocalSettings(self.config_file).save_hotspot(HotspotSettings(ssid, password, security))
            print(f"\n{OK} Hotspot configuration saved.")
        except (EOFError, KeyboardInterrupt):
            print("\n\n[*] Setup cancelled.")

    def get_qr_data(self):
        hotspot = LocalSettings(self.config_file).hotspot()
        if hotspot is None:
            return None
        ssid, password, security = hotspot.ssid, hotspot.password, hotspot.security

        def escape(s):
            return (
                s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace(":", "\\:")
            )

        qr_str = f"WIFI:T:{security};S:{escape(ssid)};"
        if security != "nopass":
            qr_str += f"P:{escape(password)};"
        qr_str += "H:false;;"
        return qr_str, ssid, password
