"""Run with QRTUNNEL_BROWSER_TESTS=1 after installing the browser extra and Chromium."""

import os
import threading
from pathlib import Path

import pytest

from qrtunnel.server import FileTransferHandler, ThreadingHTTPServer
from qrtunnel.sync import SenderSync

pytestmark = pytest.mark.skipif(
    os.environ.get("QRTUNNEL_BROWSER_TESTS") != "1",
    reason="Chromium smoke tests are opt-in",
)


def test_host_and_mobile_transfer_workflows(tmp_path):
    from playwright.sync_api import expect, sync_playwright

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    session = SenderSync(config_dir=tmp_path / "state", receive_dir=inbox)
    recipient = ThreadingHTTPServer(("127.0.0.1", 0), FileTransferHandler, session=session)
    host = ThreadingHTTPServer(("127.0.0.1", 0), FileTransferHandler, admin=True, session=session)
    recipient_port = recipient.server_address[1]
    session.initialize(recipient_port, "4321", lan_ip="192.168.1.10")
    for server in (recipient, host):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        session.register_server(server, recipient=server is recipient)

    def sign_in(page):
        page.goto(f"http://127.0.0.1:{recipient_port}/")
        page.locator("[name=password]").fill("4321")
        page.get_by_role("button", name="Verify Code").click()

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                dashboard = browser.new_page()
                dashboard.goto(host.admin_origin)
                dashboard.locator('input[type="file"]').set_input_files(
                    {"name": "all.zip", "mimeType": "application/zip", "buffer": b"original bytes"}
                )
                dashboard.get_by_role("button", name="SHARE 1 FILE").click()
                expect(dashboard.locator("#active-file-list")).to_contain_text("all.zip")

                phone = browser.new_page(
                    is_mobile=True, has_touch=True, viewport={"width": 390, "height": 844}
                )
                sign_in(phone)
                expect(phone.get_by_role("heading", name="Download Files")).to_be_visible()
                assert "user-scalable=no" not in phone.locator(
                    'meta[name="viewport"]'
                ).get_attribute("content")
                with phone.expect_download() as request:
                    phone.locator(".dl-single-btn").click()
                assert Path(request.value.path()).read_bytes() == b"original bytes"

                dashboard.get_by_role("tab", name="Send Files").focus()
                dashboard.keyboard.press("ArrowRight")
                expect(dashboard.get_by_role("tab", name="Receive Files")).to_be_focused()
                expect(dashboard.get_by_role("tab", name="Receive Files")).to_have_attribute(
                    "aria-selected", "true"
                )
                dashboard.locator('[data-mode="LAN"]').click()
                expect(dashboard.locator("#rec-target-url-text")).to_contain_text(
                    str(recipient_port)
                )

                sign_in(phone)
                phone.locator('input[type="file"]').set_input_files(
                    {"name": "mobile.txt", "mimeType": "text/plain", "buffer": b"mobile contents"}
                )
                phone.get_by_role("button", name="Upload 1 file").click()
                expect(phone.get_by_role("heading", name="Upload Complete")).to_be_visible()
                assert (inbox / "mobile.txt").read_bytes() == b"mobile contents"

                dashboard.get_by_role("tab", name="History").click()
                expect(dashboard.locator("#history-tbody")).to_contain_text("mobile.txt")
                expect(dashboard.locator("#history-tbody")).to_contain_text("all.zip")
                dashboard.get_by_role("tab", name="Receive Files").click()
                dashboard.locator("#close-session-btn").click()
                expect(dashboard.get_by_role("heading", name="Session Ended")).to_be_visible()
                expect(phone.get_by_role("heading", name="Session Closed")).to_be_visible(
                    timeout=10000
                )
            finally:
                browser.close()
    finally:
        session.shutdown_all_servers()
