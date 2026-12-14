import sys

from qrtunnel.app import parse_args
from qrtunnel.qr import generate_qr_code


def test_parse_no_qr_flag(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["qrtunnel", "send", "photo.jpg", "--no-qr"])

    args, port = parse_args()

    assert args.command == "send"
    assert args.no_qr is True
    assert port == 6969


def test_parse_expire_flag(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["qrtunnel", "receive", "--expire", "30"])

    args, port = parse_args()

    assert args.command == "receive"
    assert args.expire == 30
    assert port == 6969


def test_generate_qr_code_no_qr_skips_ascii_qr(capsys):
    generate_qr_code("https://example.test/share", no_qr=True)

    output = capsys.readouterr().out
    assert "https://example.test/share" in output
    assert "SCAN THIS QR CODE" not in output


def test_global_flags_survive_the_subcommand(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["qrtunnel", "-p", "8080", "--no-qr", "--expire", "15", "send", "pic.jpg"]
    )
    args, port = parse_args()
    assert (port, args.no_qr, args.expire) == (8080, True, 15)


def test_conflicting_ports_and_invalid_ports_are_rejected(monkeypatch):
    import pytest

    for options in (["-p", "8080", "receive", "-9000"], ["receive", "--port", "0"]):
        monkeypatch.setattr(sys, "argv", ["qrtunnel", *options])
        with pytest.raises(SystemExit) as error:
            parse_args()
        assert error.value.code == 2
