from __future__ import annotations

import stat
from pathlib import Path

import pytest

from fourscore_tools import cli, launch, remote


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_settings_default_off_and_round_trip(tmp_path: Path) -> None:
    assert remote.load(tmp_path) == remote.RemoteSettings(False, remote.DEFAULT_PORT)
    remote.save(tmp_path, remote.RemoteSettings(True, 9000))
    assert remote.load(tmp_path) == remote.RemoteSettings(True, 9000)
    assert _mode(remote.settings_path(tmp_path)) == 0o600


@pytest.mark.parametrize("text", ["{", "[]", '{"port": 8064}', '{"enabled": "yes"}', '{"enabled": true, "port": "x"}',
                                  '{"enabled": true, "port": 80}', '{"enabled": true, "port": true}'])
def test_settings_refuse_damaged_files(tmp_path: Path, text: str) -> None:
    remote.settings_path(tmp_path).write_text(text)
    with pytest.raises(remote.RemoteError):
        remote.load(tmp_path)


def test_check_port_range() -> None:
    remote.check_port(1024)
    remote.check_port(65535)
    for bad in (0, 80, 1023, 65536):
        with pytest.raises(remote.RemoteError):
            remote.check_port(bad)


def test_code_is_private_url_safe_and_kept(tmp_path: Path) -> None:
    code = remote.ensure_code(tmp_path)
    assert remote.CODE_PATTERN.fullmatch(code) and len(code) >= 40
    assert _mode(remote.code_path(tmp_path)) == 0o600
    # the same code comes back, so links given out keep working across launches
    assert remote.ensure_code(tmp_path) == code
    renewed = remote.ensure_code(tmp_path, renew=True)
    assert renewed != code and remote.ensure_code(tmp_path) == renewed


def test_code_readable_by_others_is_replaced(tmp_path: Path) -> None:
    code = remote.ensure_code(tmp_path)
    remote.code_path(tmp_path).chmod(0o644)
    fresh = remote.ensure_code(tmp_path)
    assert fresh != code and _mode(remote.code_path(tmp_path)) == 0o600


def test_code_that_is_not_valid_is_replaced(tmp_path: Path) -> None:
    file = remote.code_path(tmp_path)
    file.write_text("short\n")
    file.chmod(0o600)
    code = remote.ensure_code(tmp_path)
    assert code != "short" and remote.CODE_PATTERN.fullmatch(code)


def test_home_addresses() -> None:
    for addr in ("192.168.1.4", "10.1.2.3", "172.16.0.9", "172.31.255.1"):
        assert remote.is_home_address(addr)
    for addr in ("127.0.0.1", "8.8.8.8", "172.32.0.1", "100.64.0.1", "fe80::1", "not an address"):
        assert not remote.is_home_address(addr)


def test_link_carries_the_code_in_the_fragment() -> None:
    url = remote.link("192.168.1.4", 8064, "abc_DEF-123")
    # the fragment never leaves the browser in a request
    assert url == "http://192.168.1.4:8064/#k=abc_DEF-123"


def test_qr_png_is_a_png() -> None:
    pytest.importorskip("segno")
    assert remote.qr_png("http://192.168.1.4:8064/#k=x").startswith(b"\x89PNG\r\n\x1a\n")


def test_cli_remote_on_off_and_new_code(isolated_data_home: Path, monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(remote, "lan_addresses", lambda: ["192.168.1.4"])
    assert cli.main(["remote", "--no-window"]) == 0
    assert "is off" in capsys.readouterr().out

    assert cli.main(["remote", "on", "--port", "9000", "--no-window"]) == 0
    out = capsys.readouterr().out
    code = remote.ensure_code(isolated_data_home)
    assert remote.load(isolated_data_home) == remote.RemoteSettings(True, 9000)
    assert f"http://192.168.1.4:9000/#k={code}" in out

    assert cli.main(["remote", "--new-code", "--no-window"]) == 0
    assert remote.ensure_code(isolated_data_home) != code
    # the port is kept when the remote is turned off and on again
    assert cli.main(["remote", "off"]) == 0
    assert remote.load(isolated_data_home) == remote.RemoteSettings(False, 9000)
    assert cli.main(["remote", "on", "--no-window"]) == 0
    assert remote.load(isolated_data_home).port == 9000

    assert cli.main(["remote", "on", "--port", "80"]) == 1
    assert cli.main(["remote", "--port", "9001", "--no-window"]) == 1


def _sparse_base(path: Path) -> Path:
    with open(path, "wb") as f:
        f.truncate(1 << 20)
        f.write(b"base")
    return path


def test_cli_run_passes_the_remote_when_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           isolated_data_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    captured: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: captured.append(cfg) or 0)
    monkeypatch.setattr(remote, "lan_addresses", lambda: ["192.168.1.4"])
    monkeypatch.setattr(remote, "port_free", lambda port: True)
    monkeypatch.setattr(cli, "_open_remote_window", lambda args: None)
    argv = ["run", "--base", str(_sparse_base(tmp_path / "base.img")), "--state-dir", str(tmp_path / "state")]

    assert cli.main(argv) == 0 and captured[-1].remote_port is None

    remote.save(isolated_data_home, remote.RemoteSettings(True, 8064))
    assert cli.main(argv) == 0
    assert captured[-1].remote_port == 8064
    assert captured[-1].remote_code_file == remote.code_path(isolated_data_home)
    assert "http://192.168.1.4:8064/#k=" in capsys.readouterr().err


def test_cli_run_starts_without_the_remote_on_problems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                       isolated_data_home: Path,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    captured: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: captured.append(cfg) or 0)
    monkeypatch.setattr(cli, "_open_remote_window", lambda args: None)
    argv = ["run", "--base", str(_sparse_base(tmp_path / "base.img")), "--state-dir", str(tmp_path / "state")]

    remote.save(isolated_data_home, remote.RemoteSettings(True, 8064))
    monkeypatch.setattr(remote, "port_free", lambda port: False)
    assert cli.main(argv) == 0 and captured[-1].remote_port is None
    assert "in use" in capsys.readouterr().err

    remote.settings_path(isolated_data_home).write_text("{")
    assert cli.main(argv) == 0 and captured[-1].remote_port is None
    assert "without the web remote" in capsys.readouterr().err


def test_port_free_sees_a_listener() -> None:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))
        s.listen(1)
        assert not remote.port_free(s.getsockname()[1])
