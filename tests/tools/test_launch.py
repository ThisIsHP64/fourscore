from __future__ import annotations

import errno
import json
import os
import struct
from pathlib import Path

import pytest

from fourscore_tools import cli, devices, launch
from fourscore_tools.devices import DEVICES, IPHONE5, Device


def _sparse_file(path: Path, size: int, chunks: dict[int, bytes]) -> None:
    with open(path, "wb") as f:
        f.truncate(size)
        for off, data in chunks.items():
            f.seek(off)
            f.write(data)


def test_sparse_copy_keeps_content_and_holes(tmp_path: Path) -> None:
    src = tmp_path / "base.img"
    size = 64 << 20
    chunks = {0: b"\xa5" * 4096, 32 << 20: b"meta" * 1024, size - 4096: b"\xff" * 4096}
    _sparse_file(src, size, chunks)
    dst = tmp_path / "copy.img"
    seen: list[tuple[int, int]] = []
    launch.sparse_copy(src, dst, lambda d, t: seen.append((d, t)))
    assert dst.read_bytes() == src.read_bytes()
    # the copy must stay sparse, far below its apparent size
    assert os.stat(dst).st_blocks * 512 < size // 4
    assert seen and seen[-1][0] == seen[-1][1]
    assert not (tmp_path / "copy.img.partial").exists()


def test_sparse_copy_falls_back_when_kernel_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.img"
    _sparse_file(src, 4 << 20, {0: b"head", 3 << 20: b"tail"})
    calls: list[int] = []

    def refuse(*args: object) -> int:
        calls.append(1)
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "copy_file_range", refuse)
    dst = tmp_path / "dst.img"
    launch.sparse_copy(src, dst)
    assert dst.read_bytes() == src.read_bytes()
    # the kernel path is tried once, not once per chunk
    assert len(calls) == 1


def test_sparse_copy_all_hole(tmp_path: Path) -> None:
    src = tmp_path / "empty.img"
    _sparse_file(src, 1 << 20, {})
    dst = tmp_path / "copy.img"
    launch.sparse_copy(src, dst)
    assert dst.stat().st_size == 1 << 20
    assert dst.read_bytes() == bytes(1 << 20)


def test_ensure_state_image_creates_once_and_resets(tmp_path: Path) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    state = tmp_path / "state"
    image, fresh = launch.ensure_state_image(base, state)
    assert fresh and image == state / launch.STATE_IMAGE_NAME
    # guest writes land in the state image and survive the next launch
    with open(image, "r+b") as f:
        f.write(b"user")
    again, fresh = launch.ensure_state_image(base, state)
    assert again == image and not fresh
    assert again.read_bytes()[:4] == b"user"
    _, fresh = launch.ensure_state_image(base, state, reset=True)
    assert fresh and image.read_bytes()[:4] == b"base"
    assert base.read_bytes()[:4] == b"base"


def test_ensure_state_image_missing_base(tmp_path: Path) -> None:
    with pytest.raises(launch.LaunchError, match="not found"):
        launch.ensure_state_image(tmp_path / "missing.img", tmp_path / "state")


def test_ensure_state_image_rejects_directory(tmp_path: Path) -> None:
    (tmp_path / "state" / launch.STATE_IMAGE_NAME).mkdir(parents=True)
    with pytest.raises(launch.LaunchError, match="not a regular file"):
        launch.ensure_state_image(tmp_path / "base.img", tmp_path / "state")


def test_build_argv_window_shows_cursor(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path)
    argv = launch.build_argv(cfg)
    assert argv[argv.index("-display") + 1] == "sdl,show-cursor=on"
    drive = argv[argv.index("-drive") + 1]
    assert drive == f"if=mtd,file={tmp_path / 'n.img'},format=raw,discard=unmap"
    assert "-qmp" not in argv
    # a guest restart ends the run like a power off instead of hanging the window
    assert "-no-reboot" in argv


def test_build_argv_ephemeral_headless_qmp(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, ephemeral=True, display="none", qmp=tmp_path / "s",
                              extra=["-d", "unimp"])
    argv = launch.build_argv(cfg)
    assert argv[argv.index("-display") + 1] == "none"
    assert argv[argv.index("-drive") + 1].endswith(",snapshot=on")
    assert argv[argv.index("-qmp") + 1] == f"unix:{tmp_path / 's'},server,nowait"
    assert argv[-2:] == ["-d", "unimp"]


def test_check_inputs_reports_missing_qemu(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b", nand=tmp_path / "n")
    with pytest.raises(launch.LaunchError, match="qemu binary"):
        launch.check_inputs(cfg)


def test_check_inputs_long_qmp_path(tmp_path: Path) -> None:
    for name in ("q", "b", "n"):
        (tmp_path / name).write_bytes(b"")
    (tmp_path / "q").chmod(0o755)
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b", nand=tmp_path / "n",
                              qmp=tmp_path / ("x" * 120))
    with pytest.raises(launch.LaunchError, match="107 byte"):
        launch.check_inputs(cfg)


def test_cli_run_passes_extra_args_and_persists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    captured: list[launch.LaunchConfig] = []

    def fake_run(cfg: launch.LaunchConfig) -> int:
        captured.append(cfg)
        return 0

    monkeypatch.setattr(launch, "run", fake_run)
    state = tmp_path / "state"
    rc = cli.main(["run", "--base", str(base), "--state-dir", str(state), "--", "-d", "unimp"])
    assert rc == 0
    cfg = captured[0]
    assert cfg.nand == state / launch.STATE_IMAGE_NAME and not cfg.ephemeral
    assert cfg.extra == ["-d", "unimp"]
    rc = cli.main(["run", "--base", str(base), "--state-dir", str(state), "--ephemeral"])
    assert rc == 0 and captured[1].nand == base and captured[1].ephemeral


def test_cli_run_rejects_reset_with_ephemeral(tmp_path: Path) -> None:
    assert cli.main(["run", "--reset", "--ephemeral", "--state-dir", str(tmp_path)]) == 1


def test_build_argv_attaches_slirp_to_wifi_by_default(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, extra=["-d", "unimp"])
    argv = launch.build_argv(cfg)
    assert argv[argv.index("-nic") + 1] == "user,model=bcm4329-sdio"
    # extra arguments still come last so they can override anything before them
    assert argv[-2:] == ["-d", "unimp"]


def test_build_argv_names_the_wifi_chip_of_the_iphone5(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, device=devices.IPHONE5)
    argv = launch.build_argv(cfg)
    assert argv[argv.index("-nic") + 1] == "user,model=bcm4334-usb"


def test_build_argv_net_none_disables_default_nic(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, net="none")
    argv = launch.build_argv(cfg)
    assert argv[argv.index("-nic") + 1] == "none"


def test_build_argv_hostfwd_defaults_to_loopback(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, hostfwd=["tcp::2222-:22", "udp:0.0.0.0:5353-10.0.2.15:53"])
    argv = launch.build_argv(cfg)
    assert argv[argv.index("-nic") + 1] == ("user,model=bcm4329-sdio,hostfwd=tcp:127.0.0.1:2222-:22,"
                                           "hostfwd=udp:0.0.0.0:5353-10.0.2.15:53")


@pytest.mark.parametrize("rule", [
    "tcp::2222-:22,smb=/",       # option injection through a comma
    "tcp::0-:22",                # port out of range
    "tcp::2222-:70000",
    "sctp::1-:2",                # unknown protocol
    "tcp:host.example:22-:22",   # host names are not addresses
    "tcp:300.1.1.1:22-:22",
    "2222:22",
])
def test_normalize_hostfwd_rejects(rule: str) -> None:
    with pytest.raises(launch.LaunchError):
        launch.normalize_hostfwd(rule)


def test_nic_option_rejects_unknown_mode() -> None:
    with pytest.raises(launch.LaunchError, match="network mode"):
        launch.nic_option(launch.LaunchConfig(net="tap"))


def test_cli_run_net_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    captured: list[launch.LaunchConfig] = []

    def fake_run(cfg: launch.LaunchConfig) -> int:
        captured.append(cfg)
        return 0

    monkeypatch.setattr(launch, "run", fake_run)
    state = tmp_path / "state"
    common = ["run", "--base", str(base), "--state-dir", str(state)]
    assert cli.main(common + ["--hostfwd", "tcp::2222-:22"]) == 0
    assert captured[0].net == "user" and captured[0].hostfwd == ["tcp::2222-:22"]
    assert cli.main(common + ["--net", "none"]) == 0
    assert captured[1].net == "none"
    # bad rules and contradictions fail before the state image is created
    other = tmp_path / "other"
    assert cli.main(["run", "--base", str(base), "--state-dir", str(other), "--hostfwd", "nope"]) == 1
    assert cli.main(["run", "--base", str(base), "--state-dir", str(other), "--net", "none",
                     "--hostfwd", "tcp::1-:2"]) == 1
    assert not (other / launch.STATE_IMAGE_NAME).exists()


def test_build_argv_renderer(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path)
    assert "-global" not in launch.build_argv(cfg)
    cfg.renderer = "vulkan"
    argv = launch.build_argv(cfg)
    assert argv[argv.index("-global") + 1] == "s5l8930-sgx535.renderer=vulkan"
    cfg.renderer = "opengl"
    with pytest.raises(launch.LaunchError):
        launch.build_argv(cfg)


def test_cli_run_renderer_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    captured: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: captured.append(cfg) or 0)
    assert cli.main(["run", "--base", str(base), "--ephemeral", "--renderer", "vulkan"]) == 0
    assert captured[0].renderer == "vulkan"
    # vulkan is the default and falls back to the cpu by itself; cpu is still there on request
    assert cli.main(["run", "--base", str(base), "--ephemeral"]) == 0
    assert captured[1].renderer == "vulkan" and captured[1].render_cache == launch.default_render_cache()
    assert cli.main(["run", "--base", str(base), "--ephemeral", "--renderer", "cpu"]) == 0
    assert captured[2].renderer == "cpu"
    with pytest.raises(SystemExit):
        cli.main(["run", "--base", str(base), "--ephemeral", "--renderer", "opengl"])


def test_build_argv_headphones(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path)
    assert "cd3282-mikey.headphones=on" not in launch.build_argv(cfg)
    cfg.headphones = True
    argv = launch.build_argv(cfg)
    assert argv[argv.index("cd3282-mikey.headphones=on") - 1] == "-global"


def test_cli_run_headphones_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    captured: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: captured.append(cfg) or 0)
    # on by default, off on request
    assert cli.main(["run", "--base", str(base), "--ephemeral"]) == 0
    assert captured[0].headphones
    assert cli.main(["run", "--base", str(base), "--ephemeral", "--no-headphones"]) == 0
    assert not captured[1].headphones
    assert cli.main(["run", "--base", str(base), "--ephemeral", "--headphones"]) == 0
    assert captured[2].headphones


def test_build_argv_render_cache(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, render_cache=tmp_path / "c" / "sgx-vk")
    # the cpu renderer has no pipelines, so the cache is not passed
    assert not any("render-cache" in a for a in launch.build_argv(cfg))
    cfg.renderer = "vulkan"
    argv = launch.build_argv(cfg)
    assert f"s5l8930-sgx535.render-cache={tmp_path / 'c' / 'sgx-vk'}" in argv
    cfg.render_cache = tmp_path / "a,b"
    with pytest.raises(launch.LaunchError):
        launch.build_argv(cfg)


def test_default_render_cache_follows_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert launch.default_render_cache() == tmp_path / "fourscore" / "sgx-vk"


def test_cli_run_render_cache_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    captured: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: captured.append(cfg) or 0)
    common = ["run", "--base", str(base), "--ephemeral", "--renderer", "vulkan"]
    assert cli.main(common + ["--render-cache", str(tmp_path / "rc")]) == 0
    assert captured[0].render_cache == tmp_path / "rc"
    assert cli.main(common + ["--render-cache", ""]) == 0
    assert captured[1].render_cache is None


def test_build_argv_skin(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, skins_dir=tmp_path / "skins")
    machine = launch.build_argv(cfg)[2]
    # the black frame is the default
    assert machine == f"fourscore-n90,boot-bundle={tmp_path / 'b.fsb'},audiodev=snd0,skin={tmp_path / 'skins' / 'black' / 'skin.json'}"
    cfg.skin = "white"
    assert launch.build_argv(cfg)[2].endswith(f",skin={tmp_path / 'skins' / 'white' / 'skin.json'}")
    cfg.skin = "none"
    assert launch.build_argv(cfg)[2] == f"fourscore-n90,boot-bundle={tmp_path / 'b.fsb'},audiodev=snd0"
    cfg.skin = "pink"
    with pytest.raises(launch.LaunchError, match="not one of"):
        launch.build_argv(cfg)


def test_build_argv_audio(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, skin="none")
    argv = launch.build_argv(cfg)
    # pipewire is the default, and the machine routes the speaker to that backend
    assert argv[argv.index("-audiodev") + 1] == "pipewire,id=snd0"
    assert argv[2].endswith(",audiodev=snd0")
    for drv in ("pa", "alsa", "sdl", "none"):
        cfg.audio = drv
        argv = launch.build_argv(cfg)
        assert argv[argv.index("-audiodev") + 1] == f"{drv},id=snd0"
    cfg.audio = "oss,id=x"
    with pytest.raises(launch.LaunchError, match="not one of"):
        launch.build_argv(cfg)


def test_build_argv_skin_refuses_comma(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, skins_dir=tmp_path / "a,b")
    with pytest.raises(launch.LaunchError, match="comma"):
        launch.build_argv(cfg)


def test_check_inputs_reports_missing_skin(tmp_path: Path) -> None:
    qemu = tmp_path / "q"
    qemu.write_bytes(b"")
    qemu.chmod(0o755)
    for name in ("b.fsb", "n.img"):
        (tmp_path / name).write_bytes(b"x")
    cfg = launch.LaunchConfig(qemu=qemu, bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, skins_dir=tmp_path / "skins")
    with pytest.raises(launch.LaunchError, match="skin layout"):
        launch.check_inputs(cfg)
    cfg.skin = "none"
    launch.check_inputs(cfg)


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
def test_shipped_skins_exist(device: Device) -> None:
    for name in launch.SKINS:
        layout = launch.LaunchConfig(device=device, skin=name).layout()
        if layout is not None:
            assert layout.is_file()
            assert (layout.parent / "frame.png").is_file()


def test_cli_run_skin_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    captured: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: captured.append(cfg) or 0)
    assert cli.main(["run", "--base", str(base), "--ephemeral"]) == 0
    assert captured[0].skin == "black"
    assert cli.main(["run", "--base", str(base), "--ephemeral", "--skin", "white"]) == 0
    assert captured[1].skin == "white"
    with pytest.raises(SystemExit):
        cli.main(["run", "--base", str(base), "--ephemeral", "--skin", "pink"])


def test_state_lock_refuses_second_holder(tmp_path: Path) -> None:
    state = tmp_path / "state"
    with launch.state_lock(state):
        with pytest.raises(launch.LaunchError, match="already running"):
            with launch.state_lock(state):
                pass
    # released on exit, so the next run gets it
    with launch.state_lock(state):
        pass


def test_cli_run_refuses_while_state_in_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    calls: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: calls.append(cfg) or 0)
    state = tmp_path / "state"
    with launch.state_lock(state):
        assert cli.main(["run", "--base", str(base), "--state-dir", str(state), "--reset"]) == 1
    # the refused reset left nothing behind and never started qemu
    assert not calls and not (state / launch.STATE_IMAGE_NAME).exists()
    assert cli.main(["run", "--base", str(base), "--state-dir", str(state)]) == 0
    # qemu inherits the lock so it stays held for as long as qemu runs
    assert len(calls[0].inherit_fds) == 1


def test_qemu_env_sets_window_class_unless_given() -> None:
    env = launch.qemu_env({"PATH": "/bin"})
    assert env["SDL_VIDEO_WAYLAND_WMCLASS"] == launch.APP_ID
    assert env["SDL_VIDEO_X11_WMCLASS"] == launch.APP_ID and env["PATH"] == "/bin"
    assert launch.qemu_env({"SDL_VIDEO_WAYLAND_WMCLASS": "mine"})["SDL_VIDEO_WAYLAND_WMCLASS"] == "mine"


def test_qemu_env_uses_xwayland_on_wayland_sessions() -> None:
    env = launch.qemu_env({"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"})
    assert "WAYLAND_DISPLAY" not in env
    assert env["SDL_VIDEODRIVER"] == "x11" and env["EGL_PLATFORM"] == "x11" and env["DISPLAY"] == ":0"


def test_qemu_env_keeps_wayland_without_xwayland_or_when_chosen() -> None:
    # no xwayland to fall back to
    env = launch.qemu_env({"WAYLAND_DISPLAY": "wayland-0"})
    assert env["WAYLAND_DISPLAY"] == "wayland-0" and "SDL_VIDEODRIVER" not in env
    # the caller picked a driver, so the environment is theirs
    env = launch.qemu_env({"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0", "SDL_VIDEODRIVER": "wayland"})
    assert env["WAYLAND_DISPLAY"] == "wayland-0" and env["SDL_VIDEODRIVER"] == "wayland"
    assert "EGL_PLATFORM" not in env
    # plain x11 sessions are left alone
    env = launch.qemu_env({"DISPLAY": ":0"})
    assert "SDL_VIDEODRIVER" not in env and "EGL_PLATFORM" not in env


def test_cli_run_notify_reports_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "_notify", lambda summary, body: shown.append((summary, body)))
    state = tmp_path / "state"
    missing = tmp_path / "missing.img"
    assert cli.main(["run", "--base", str(missing), "--state-dir", str(state)]) == 1
    assert not shown
    assert cli.main(["run", "--base", str(missing), "--state-dir", str(state), "--notify"]) == 1
    assert len(shown) == 1 and "not found" in shown[0][1]


def _real_bundle(path: Path) -> Path:
    from fourscore_tools import kernelboot

    seg = kernelboot.BundleSegment(0x40010000, kernelboot.pack_boot_args(0, 0, 0, "-v serial=3"))
    path.write_bytes(kernelboot.Bundle(0x40002000, 0x40010000, [seg]).serialize())
    return path


def test_located_bundle_carries_the_location(tmp_path: Path) -> None:
    from fourscore_tools import kernelboot

    bundle = _real_bundle(tmp_path / "boot.fsb")
    out = launch.located_bundle(bundle, "1.500000,-2.500000", tmp_path / "logs")
    assert out == tmp_path / "logs" / launch.LOCATED_BUNDLE_NAME
    line = kernelboot.command_line_of(kernelboot.Bundle.parse(out.read_bytes()))[1]
    assert line == "-v serial=3 fs_location=1.500000,-2.500000"
    assert kernelboot.command_line_of(kernelboot.Bundle.parse(bundle.read_bytes()))[1] == "-v serial=3"
    with pytest.raises(launch.LaunchError, match="cannot add the location"):
        launch.located_bundle(bundle, "a b", tmp_path / "logs")


def test_cli_run_passes_the_saved_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           isolated_data_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from fourscore_tools import location

    base = tmp_path / "base.img"
    _sparse_file(base, 1 << 20, {0: b"base"})
    captured: list[launch.LaunchConfig] = []
    monkeypatch.setattr(launch, "run", lambda cfg: captured.append(cfg) or 0)
    argv = ["run", "--base", str(base), "--state-dir", str(tmp_path / "state")]
    assert cli.main(argv) == 0 and captured[-1].location is None
    location.save(isolated_data_home, location.Location(48.8584, 2.2945))
    assert cli.main(argv) == 0 and captured[-1].location == "48.858400,2.294500"
    # a damaged file warns and boots without a location instead of refusing to start
    location.path(isolated_data_home).write_text("{")
    assert cli.main(argv) == 0 and captured[-1].location is None
    assert "starting without a location" in capsys.readouterr().err


def test_run_boots_the_located_copy_only_with_a_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    qemu = tmp_path / "qemu"
    qemu.write_text("#!/bin/sh\n")
    qemu.chmod(0o755)
    nand = tmp_path / "nand.img"
    nand.write_bytes(b"n")
    bundle = _real_bundle(tmp_path / "boot.fsb")
    argvs: list[list[str]] = []

    class FakeProc:
        def __init__(self, argv: list[str], **kw: object) -> None:
            argvs.append(argv)

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(launch.subprocess, "Popen", FakeProc)
    cfg = launch.LaunchConfig(qemu=qemu, bundle=bundle, nand=nand, log_dir=tmp_path / "logs", skin="none")
    assert launch.run(cfg) == 0
    assert f"boot-bundle={bundle}," in argvs[-1][argvs[-1].index("-M") + 1]
    cfg.location = "1.000000,2.000000"
    assert launch.run(cfg) == 0
    located = tmp_path / "logs" / launch.LOCATED_BUNDLE_NAME
    assert f"boot-bundle={located}," in argvs[-1][argvs[-1].index("-M") + 1]
    # the config the caller holds still names the original bundle
    assert cfg.bundle == bundle


def _color_bundle(path: Path) -> Path:
    from fourscore_tools import devicetree, kernelboot

    memory = IPHONE5.memory
    root = devicetree.DtNode(props={"name": b"device-tree\x00"})
    root.children.append(devicetree.DtNode(props={"name": b"product\x00", "device-color-policy": bytes(4)}, parent=root))
    tree, base = devicetree.serialize(root), memory.phys_base + 0x10000
    args = kernelboot.pack_boot_args(0, kernelboot.phys_to_virt(memory, base), len(tree), "-v", device=IPHONE5)
    path.write_bytes(kernelboot.Bundle(base, base + 0x1000, [
        kernelboot.BundleSegment(base, tree), kernelboot.BundleSegment(base + 0x1000, args),
        kernelboot.BundleSegment(memory.vram_base, bytes((0, 0, 0, 0, 255, 255, 255, 0)))]).serialize())
    return path


@pytest.mark.parametrize("device, skin, white", [
    (IPHONE5, "white", True), (IPHONE5, "black", False), (IPHONE5, "none", False), (devices.IPHONE4, "white", False)])
def test_only_a_white_iphone5_boots_white(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: Device, skin: str,
                                          white: bool) -> None:
    from fourscore_tools import kernelboot

    qemu = tmp_path / "qemu"
    qemu.write_text("#!/bin/sh\nexit 0\n")
    qemu.chmod(0o755)
    nand = tmp_path / "nand.img"
    nand.write_bytes(b"n")
    bundle = _color_bundle(tmp_path / "boot.fsb")
    before = bundle.read_bytes()
    booted: list[Path] = []
    monkeypatch.setattr(launch, "build_argv", lambda cfg: booted.append(cfg.bundle) or [str(cfg.qemu)])
    cfg = launch.LaunchConfig(device=device, qemu=qemu, bundle=bundle, nand=nand, log_dir=tmp_path / "logs", skin=skin)
    assert launch.run(cfg) == 0
    if white:
        assert booted == [tmp_path / "logs" / launch.WHITE_BUNDLE_NAME]
    else:
        assert booted == [tmp_path / "logs" / launch.DEVICE_BUNDLE_NAME if device.launch_boot_args else bundle]
    # the built phone's own bundle stays black, so another frame brings the black screen back
    assert bundle.read_bytes() == before
    if white:
        # a location is added to the white copy, not to the original
        cfg.location = "1.000000,2.000000"
        assert launch.run(cfg) == 0
        both = kernelboot.Bundle.parse(booted[-1].read_bytes())
        assert kernelboot.command_line_of(both)[1] == "-v charger-sleep-interval=0 fs_location=1.000000,2.000000"
        assert both.segments[2].data == bytes((255, 255, 255, 0, 0, 0, 0, 0))


def test_device_bundle_keeps_an_iphone5_from_system_sleep(tmp_path: Path) -> None:
    from fourscore_tools import kernelboot

    bundle = _real_bundle(tmp_path / "boot.fsb")
    out = launch.device_bundle(bundle, IPHONE5, tmp_path / "logs")
    assert out == tmp_path / "logs" / launch.DEVICE_BUNDLE_NAME
    line = kernelboot.command_line_of(kernelboot.Bundle.parse(out.read_bytes()))[1]
    assert line == "-v serial=3 charger-sleep-interval=0"
    # a second pass over its own result adds nothing
    again = launch.device_bundle(out, IPHONE5, tmp_path / "again")
    assert again.read_bytes() == out.read_bytes()
    bundle.write_bytes(b"junk")
    with pytest.raises(launch.LaunchError, match="cannot add boot arguments"):
        launch.device_bundle(bundle, IPHONE5, tmp_path / "logs")


def test_white_bundle_reports_a_damaged_bundle(tmp_path: Path) -> None:
    bundle = tmp_path / "boot.fsb"
    bundle.write_bytes(b"junk")
    with pytest.raises(launch.LaunchError, match="truncated"):
        launch.white_bundle(bundle, IPHONE5, tmp_path / "logs")


def test_build_argv_remote(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, skin="none")
    # off by default: the machine gets no remote options at all
    assert ",remote-port=" not in launch.build_argv(cfg)[2]
    cfg.remote_port = 8064
    cfg.remote_code_file = tmp_path / "remote-code"
    assert launch.build_argv(cfg)[2].endswith(f",remote-port=8064,remote-token-file={tmp_path / 'remote-code'}")


def test_build_argv_remote_refuses_comma_and_missing_code(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(qemu=tmp_path / "q", bundle=tmp_path / "b.fsb", nand=tmp_path / "n.img",
                              log_dir=tmp_path, skin="none", remote_port=8064)
    with pytest.raises(launch.LaunchError, match="access code"):
        launch.build_argv(cfg)
    cfg.remote_code_file = tmp_path / "a,b"
    with pytest.raises(launch.LaunchError, match="comma"):
        launch.build_argv(cfg)


def test_build_argv_names_the_iphone5s_devices(tmp_path: Path) -> None:
    cfg = launch.LaunchConfig(device=IPHONE5, renderer="vulkan", render_cache=tmp_path / "rc", headphones=True,
                              skins_dir=tmp_path)
    argv = launch.build_argv(cfg)
    assert "s5l8950-sgx543.renderer=vulkan" in argv and f"s5l8950-sgx543.render-cache={tmp_path / 'rc'}" in argv
    assert argv[2].endswith(f",skin={tmp_path / 'iphone5' / 'black' / 'skin.json'}")
    # it has no model of a headset chip, and qemu would complain about the unknown device
    assert not any("headphones" in arg or "sgx535" in arg for arg in argv)


@pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
@pytest.mark.parametrize("skin", [name for name in launch.SKINS if name != "none"])
def test_shipped_layouts_fit_their_picture_and_panel(device: Device, skin: str) -> None:
    path = launch.LaunchConfig(device=device, skin=skin).layout()
    assert path is not None
    table = json.loads(path.read_text())
    width, height = table["size"]
    # the size in the picture's own header, which qemu compares with the layout
    assert (path.parent / table["frame"]).read_bytes()[16:24] == struct.pack(">II", width, height)
    x, y = table["screen"]
    screen = (x, y, device.panel.width, device.panel.height)
    buttons = table["buttons"]
    assert set(buttons) == {"home", "power", "ringer", "volume-up", "volume-down"}
    for left, top, w, h in (screen, *buttons.values()):
        assert left >= 0 and top >= 0 and left + w <= width and top + h <= height
    for left, top, w, h in buttons.values():
        # a button over the panel would take its touches
        assert left + w <= x or left >= x + device.panel.width or top + h <= y or top >= y + device.panel.height
