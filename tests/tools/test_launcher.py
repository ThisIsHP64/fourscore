from __future__ import annotations

import json
import os
import struct
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fourscore_tools import cli, desktop, ios5, launch, launcher_gui, launchprefs, location, paths, remote, setup_gui
from fourscore_tools.devices import DEVICES, IPHONE4, IPHONE5


def _base(tmp_path: Path) -> Path:
    base = tmp_path / "base.img"
    with open(base, "wb") as f:
        f.truncate(1 << 20)
        f.write(b"base")
    return base


# saved options


def test_prefs_default_when_nothing_is_saved(tmp_path: Path) -> None:
    assert launchprefs.load(tmp_path) == launchprefs.LaunchPrefs()


def test_prefs_round_trip(tmp_path: Path) -> None:
    prefs = launchprefs.LaunchPrefs(renderer="cpu", skin="white", audio="none", net="none", ssh=True)
    launchprefs.save(tmp_path / "new", prefs)
    assert launchprefs.load(tmp_path / "new") == prefs
    assert not list((tmp_path / "new").glob("*.json.*")), "the temporary file must be renamed away"


@pytest.mark.parametrize("text", ["{", "[]", '{"renderer": "opengl"}', '{"ssh": "yes"}'])
def test_prefs_refuse_damaged_files(tmp_path: Path, text: str) -> None:
    launchprefs.path(tmp_path).write_text(text)
    with pytest.raises(launchprefs.PrefsError):
        launchprefs.load(tmp_path)


def test_prefs_skip_unknown_keys(tmp_path: Path) -> None:
    launchprefs.path(tmp_path).write_text(json.dumps({"skin": "white", "from_the_future": 1}))
    assert launchprefs.load(tmp_path).skin == "white"


def test_flags_override_saved_prefs() -> None:
    saved = launchprefs.LaunchPrefs(renderer="cpu", skin="white")
    merged = launchprefs.merged(saved, renderer="vulkan", net="none")
    assert (merged.renderer, merged.skin, merged.net) == ("vulkan", "white", "none")


def test_headphones_default_on_and_flag_overrides() -> None:
    assert launchprefs.LaunchPrefs().headphones
    saved = launchprefs.LaunchPrefs(headphones=False)
    assert not launchprefs.merged(saved).headphones
    assert launchprefs.merged(saved, headphones=True).headphones
    assert not launchprefs.merged(launchprefs.LaunchPrefs(), headphones=False).headphones
    with pytest.raises(launchprefs.PrefsError):
        launchprefs.LaunchPrefs(headphones="yes")  # type: ignore[arg-type]


def test_headphones_saved_and_older_file_defaults_on(tmp_path: Path) -> None:
    launchprefs.save(tmp_path, launchprefs.LaunchPrefs(headphones=False))
    assert not launchprefs.load(tmp_path).headphones
    # a launcher.json from before the switch existed has no key and gets the default
    launchprefs.path(tmp_path).write_text('{"renderer": "cpu"}')
    assert launchprefs.load(tmp_path).headphones


def test_ssh_forward_needs_a_network() -> None:
    assert launchprefs.LaunchPrefs(ssh=True).hostfwd() == [launchprefs.SSH_FORWARD]
    assert launchprefs.LaunchPrefs(ssh=True, net="none").hostfwd() == []
    assert launchprefs.LaunchPrefs().hostfwd() == []


# the state behind the options screen


def test_ephemeral_and_erase_exclude_each_other(tmp_path: Path) -> None:
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs(), reset=True)
    assert state.reset
    state.set_ephemeral(True)
    assert state.ephemeral and not state.reset
    state.set_reset(True)
    assert state.reset and not state.ephemeral
    # both from the command line cannot both stand
    assert not launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs(), ephemeral=True, reset=True).reset


def test_bad_port_blocks_start(tmp_path: Path) -> None:
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs())
    state.remote_on = True
    for text in ("80", "abc", "70000"):
        state.port_text = text
        assert state.port_error() is not None and not state.can_start()
    state.port_text = "9000"
    assert state.can_start()
    # an off remote does not care about the port box
    state.port_text = "nope"
    state.remote_on = False
    assert state.can_start()


def test_bad_location_blocks_start(tmp_path: Path) -> None:
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs())
    state.where.set_location_text("north of here")
    assert not state.can_start()
    with pytest.raises(ValueError):
        state.save()


def test_start_saves_what_lasts(tmp_path: Path) -> None:
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs())
    state.set(renderer="cpu", ssh=True)
    state.remote_on, state.port_text = True, "9100"
    state.where.set_location_text("48.8584, 2.2945")
    state.set_ephemeral(True)
    choice = state.save()
    assert choice == launcher_gui.Choice(launchprefs.LaunchPrefs(renderer="cpu", ssh=True), True, False)
    assert launchprefs.load(tmp_path).renderer == "cpu"
    assert remote.load(tmp_path) == remote.RemoteSettings(True, 9100)
    saved = location.load(tmp_path)
    assert saved is not None and (saved.lat, saved.lon) == (48.8584, 2.2945)
    # an emptied box clears the saved location
    state.where.set_location_text("")
    state.save()
    assert location.load(tmp_path) is None


def test_damaged_remote_file_is_reported_not_fatal(tmp_path: Path) -> None:
    remote.settings_path(tmp_path).write_text("{")
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs())
    assert state.notes and not state.remote_on


# the run command and the window


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[launch.LaunchConfig]:
    captured: list[launch.LaunchConfig] = []

    def fake_run(cfg: launch.LaunchConfig) -> int:
        captured.append(cfg)
        return 0
    monkeypatch.setattr(launch, "run", fake_run)
    return captured


def _open(monkeypatch: pytest.MonkeyPatch, answer: launcher_gui.Choice | None) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def fake(home: Path, prefs: launchprefs.LaunchPrefs, needs_setup: bool, **kw: Any) -> launcher_gui.Choice | None:
        seen.append({"prefs": prefs, "needs_setup": needs_setup, **kw})
        return answer

    monkeypatch.setattr(cli, "_shows_launcher", lambda args: True)
    monkeypatch.setattr(launcher_gui, "open_launcher", fake)
    return seen


def test_run_boots_with_the_launchers_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                             isolated_data_home: Path) -> None:
    launchprefs.save(isolated_data_home, launchprefs.LaunchPrefs(skin="white"))
    choice = launcher_gui.Choice(launchprefs.LaunchPrefs(renderer="cpu", skin="none", ssh=True), True, False)
    seen = _open(monkeypatch, choice)
    captured = _capture(monkeypatch)
    assert cli.main(["run", "--base", str(_base(tmp_path)), "--state-dir", str(tmp_path / "state"),
                     "--audio", "none"]) == 0
    # the saved skin and the audio flag both reach the window
    assert seen[0]["prefs"] == launchprefs.LaunchPrefs(skin="white", audio="none")
    cfg = captured[0]
    assert (cfg.renderer, cfg.skin, cfg.ephemeral) == ("cpu", "none", True)
    assert cfg.hostfwd == [launchprefs.SSH_FORWARD]


def test_closing_the_launcher_boots_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _open(monkeypatch, None)
    monkeypatch.setattr(launch, "run", lambda cfg: pytest.fail("the phone must not start"))
    assert cli.main(["run", "--base", str(_base(tmp_path)), "--state-dir", str(tmp_path / "state")]) == 0


def test_launcher_runs_setup_when_no_phone_is_built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, base = tmp_path / "boot.fsb", tmp_path / "nand-base.img"
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))
    seen = _open(monkeypatch, None)
    args = ["run", "--bundle", str(bundle), "--base", str(base), "--state-dir", str(tmp_path / "state")]
    assert cli.main(args) == 0
    assert seen[0]["needs_setup"] is True
    assert seen[0]["has_saved_phone"] is False


def test_saved_prefs_apply_without_the_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              isolated_data_home: Path) -> None:
    launchprefs.save(isolated_data_home, launchprefs.LaunchPrefs(renderer="cpu", net="none", ssh=True))
    captured = _capture(monkeypatch)
    assert cli.main(["run", "--base", str(_base(tmp_path)), "--ephemeral"]) == 0
    # ssh is dropped without a network rather than failing the launch
    assert (captured[0].renderer, captured[0].net, captured[0].hostfwd) == ("cpu", "none", [])


def test_damaged_prefs_fall_back_to_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                             isolated_data_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    launchprefs.path(isolated_data_home).write_text("{")
    captured = _capture(monkeypatch)
    assert cli.main(["run", "--base", str(_base(tmp_path)), "--ephemeral"]) == 0
    assert captured[0].renderer == "vulkan"
    assert "default options" in capsys.readouterr().err


def test_scripted_and_headless_runs_skip_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(setup_gui, "gui_available", lambda: True)
    parse = cli.build_parser().parse_args
    assert cli._shows_launcher(parse(["run"]))
    assert not cli._shows_launcher(parse(["run", "--no-launcher"]))
    assert not cli._shows_launcher(parse(["run", "--qmp", "/tmp/q.sock"]))
    assert not cli._shows_launcher(parse(["run", "--display", "none"]))
    monkeypatch.setattr(setup_gui, "gui_available", lambda: False)
    assert not cli._shows_launcher(parse(["run"]))


# the app menu entry


def test_old_entry_is_upgraded_once(tmp_path: Path) -> None:
    script = tmp_path / "fourscore"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    icon = tmp_path / "icon.png"
    icon.write_bytes(b"png")
    apps = tmp_path / "apps"
    assert not desktop.upgrade_old_entry(apps, script, icon)
    desktop.install(desktop.entry_args(list(desktop.OLD_DEFAULT_RUN_ARGS)), apps, script, icon)
    assert desktop.upgrade_old_entry(apps, script, icon)
    assert "--renderer" not in desktop.entry_path(apps).read_text()
    assert not desktop.upgrade_old_entry(apps, script, icon)
    # an entry with the user's own options is theirs
    desktop.install(desktop.entry_args(["--renderer", "cpu"]), apps, script, icon)
    assert not desktop.upgrade_old_entry(apps, script, icon)
    assert "--renderer cpu" in desktop.entry_path(apps).read_text()


# the raster


def _png_pixels(data: bytes) -> tuple[int, int, bytes]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    w, h, depth, kind = struct.unpack(">IIBB", data[16:26])
    assert (depth, kind) == (8, 6)
    pos, idat = 8, b""
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + n]
        assert struct.unpack(">I", data[pos + 8 + n:pos + 12 + n])[0] == zlib.crc32(tag + body) & 0xffffffff
        if tag == b"IDAT":
            idat += body
        pos += 12 + n
    raw = zlib.decompress(idat)
    rows = [raw[y * (w * 4 + 1) + 1:(y + 1) * (w * 4 + 1)] for y in range(h)]
    return w, h, b"".join(rows)


def test_png_round_trip() -> None:
    r = ios5.Raster(3, 2)
    r.blend(0, 0, (255, 0, 0), 1.0)
    r.blend(2, 1, (0, 0, 255), 0.5)
    w, h, px = _png_pixels(r.png())
    assert (w, h) == (3, 2)
    assert px[0:4] == bytes((255, 0, 0, 255))
    assert px[20:24] == bytes((0, 0, 255, 128))


def test_rounded_rect_is_antialiased_only_at_its_edge() -> None:
    r = ios5.Raster(40, 30)
    ios5.paint_rrect(r, (0, 0, 40, 30), 8, "#808080")
    assert r.alpha_at(0, 0) == 0
    assert r.alpha_at(20, 15) == 255
    assert r.alpha_at(20, 0) == 255
    # somewhere on the corner's curve coverage is partial
    assert any(0 < r.alpha_at(x, y) < 255 for x in range(8) for y in range(8))


def test_gradient_ends_and_hard_edge() -> None:
    shade = ios5.gradient(((0.0, "#000000"), (0.5, "#808080"), (0.5, "#ff0000"), (1.0, "#ffffff")))
    assert shade(0.0) == (0, 0, 0)
    assert shade(0.25) == (64, 64, 64)
    assert shade(0.75)[0] == 255
    assert shade(1.0) == (255, 255, 255)


def test_linen_tile_is_seeded() -> None:
    assert ios5.linen_tile(16, seed=3) == ios5.linen_tile(16, seed=3)
    assert ios5.linen_tile(16, seed=3) != ios5.linen_tile(16, seed=4)


def test_scale_follows_the_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FOURSCORE_UI_SCALE", raising=False)
    assert ios5.pick_scale(800) == 1.25 and ios5.pick_scale(1080) == 1.5 and ios5.pick_scale(1600) == 2.0
    monkeypatch.setenv("FOURSCORE_UI_SCALE", "1.75")
    assert ios5.pick_scale(800) == 1.75
    monkeypatch.setenv("FOURSCORE_UI_SCALE", "nine")
    assert ios5.pick_scale(1080) == 1.5


# the window itself


@pytest.fixture
def app() -> Any:
    if not os.environ.get("DISPLAY"):
        pytest.skip("needs a display")
    try:
        window = ios5.App("test")
    except Exception as exc:
        pytest.skip(f"no window: {exc}")
    window.root.withdraw()
    yield window
    window.close()


def _settle(app: Any) -> None:
    # slides run on timers; wait them out
    while app.animating:
        app.root.update()
    app.root.update()


def test_options_screens_draw_and_navigate(app: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote, "lan_addresses", lambda: ["192.168.1.5"])
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs(), has_saved_phone=True,
                                       apps_dir=tmp_path / "apps")
    launcher = launcher_gui.Launcher(app, state, needs_setup=False)
    options = app.top
    assert isinstance(options, launcher_gui.OptionsScreen)
    assert options.right_button().enabled
    options._change(skin="white")
    options.toggle_remote()
    options.port_typed("12")
    assert not options.right_button().enabled
    options.port_typed("9000")
    options.open_qr()
    _settle(app)
    assert isinstance(app.top, launcher_gui.QrScreen) and app.top.links
    app.pop()
    _settle(app)
    options.open_location()
    _settle(app)
    assert isinstance(app.top, setup_gui.LocationScreen)
    app.pop()
    _settle(app)
    options.toggle_erase()
    assert app.alert_open() and not state.reset
    app._on_return()
    assert state.reset
    launcher.start()
    assert launcher.choice is not None and launcher.choice.prefs.skin == "white" and launcher.choice.reset
    assert launchprefs.load(tmp_path).skin == "white"


def test_choice_screen_picks_a_value(app: Any, tmp_path: Path) -> None:
    picked: list[str] = []
    screen = launcher_gui.ChoiceScreen("Audio", launcher_gui.AUDIO_LABELS, lambda: "pipewire", picked.append, "note")
    app.push(screen, animate=False)
    screen.choose("alsa")
    assert picked == ["alsa"]


def test_wizard_walks_to_the_build(app: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    d = tmp_path / "dl"
    d.mkdir()
    ipsw = d / IPHONE4.firmware.ipsw_name
    ipsw.write_bytes(b"stand in firmware")
    firmware = replace(IPHONE4.firmware, ipsw_sha1=hashlib.sha1(ipsw.read_bytes()).hexdigest())
    monkeypatch.setitem(DEVICES, "iphone4", replace(IPHONE4, firmware=firmware))
    model = setup_gui.SetupModel(tmp_path / "home", free_bytes=lambda p: 1 << 40, apps_dir=tmp_path / "apps")
    model.prefill(ipsw, None, None, dirs=[])
    done: list[bool] = []
    flow = setup_gui.SetupFlow(app, model, lambda: done.append(True), "hint")
    app.replace(flow.screens(welcome=True), animate=False)
    app.top.on_return()
    _settle(app)
    firmware = app.top
    assert isinstance(firmware, setup_gui.FileScreen)
    model.wait()
    flow.poll()
    assert firmware.right_button().enabled
    keys = setup_gui.FileScreen(flow, setup_gui.KEYS)
    app.push(keys, animate=False)
    assert not keys.right_button().enabled
    cydia = setup_gui.JailbreakScreen(flow)
    app.push(cydia, animate=False)
    cydia.pick(True)
    assert not cydia.right_button().enabled
    cydia.pick(False)
    assert cydia.right_button().enabled
    review = setup_gui.ReviewScreen(flow)
    app.push(review, animate=False)
    # the keys were never chosen, so nothing can be built yet
    assert not review.right_button().enabled
    flow.append_log("10%", True)
    flow.append_log("20%", True)
    flow.append_log("done", False)
    assert flow.log_text() == "done\n"
    flow.result = setup_gui.BuildFinished(False, False, "it broke")
    app.push(setup_gui.FailedScreen(flow), animate=False)
    flow.back_to_review()
    _settle(app)
    assert app.top is review


def test_thank_you_adds_to_the_app_menu(app: Any, tmp_path: Path) -> None:
    model = setup_gui.SetupModel(tmp_path / "home", apps_dir=tmp_path / "apps")
    done: list[bool] = []
    flow = setup_gui.SetupFlow(app, model, lambda: done.append(True), "hint")
    flow.on_finished(setup_gui.BuildFinished(True, False, ""))
    _settle(app)
    thanks = app.top
    assert isinstance(thanks, setup_gui.ThankYouScreen)
    thanks.add_launcher()
    assert model.launcher_installed()
    thanks.on_return()
    assert done == [True]


# two phones


def _build(home: Path, phone: str) -> None:
    paths.phone_home(phone, home).mkdir(parents=True, exist_ok=True)
    paths.bundle_path(phone, home).write_bytes(b"bundle")
    paths.base_image_path(phone, home).write_bytes(b"base")


def test_old_options_file_means_the_iphone4(tmp_path: Path) -> None:
    launchprefs.path(tmp_path).write_text('{"renderer": "cpu", "ssh": true}')
    prefs = launchprefs.load(tmp_path)
    assert prefs.phone == "iphone4" and prefs.hostfwd() == [launchprefs.SSH_FORWARD]
    # both phones get the ssh forward when ssh is enabled (iphone 5 installs openssh from cydia)
    assert replace(prefs, phone="iphone5").hostfwd() == [launchprefs.SSH_FORWARD]
    launchprefs.path(tmp_path).write_text('{"phone": "../x"}')
    with pytest.raises(launchprefs.PrefsError):
        launchprefs.load(tmp_path)


def test_switching_phones_follows_what_is_built(tmp_path: Path) -> None:
    _build(tmp_path, "iphone4")
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs(), reset=True)
    state.set_phone("iphone5")
    assert state.needs_setup and not state.has_saved_phone
    # erasing was asked for the other phone
    assert not state.reset
    _build(tmp_path, "iphone5")
    paths.state_dir("iphone5", tmp_path).mkdir()
    (paths.state_dir("iphone5", tmp_path) / launch.STATE_IMAGE_NAME).write_bytes(b"saved")
    state.set_phone("iphone5")
    assert not state.needs_setup and state.has_saved_phone
    assert state.save().prefs.phone == launchprefs.load(tmp_path).phone == "iphone5"


def _cell_labels(monkeypatch: pytest.MonkeyPatch, screen: ios5.Screen) -> list[str]:
    seen: list[str] = []
    real = ios5.Form.group
    with monkeypatch.context() as m:
        m.setattr(ios5.Form, "group", lambda form, cells: (seen.extend(c.label for c in cells), real(form, cells))[1])
        screen.refresh()
    return seen


def test_options_fit_the_chosen_phone(app: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _build(tmp_path, "iphone4")
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs(), apps_dir=tmp_path / "apps")
    launcher_gui.Launcher(app, state, needs_setup=False)
    options = app.top
    labels = _cell_labels(monkeypatch, options)
    assert labels[0] == "iPhone" and {"Headphones", "SSH Access", "Rebuild iPhone"} <= set(labels)
    assert options.right_button().label == "Start"
    options.open_phones()
    _settle(app)
    app.top.choose("iphone5")
    app.pop()
    _settle(app)
    # iphone 5 is now jailbreakable; ssh access is offered (as on the iphone 4)
    assert "SSH Access" in _cell_labels(monkeypatch, options)
    assert options.right_button().label == "Set Up"
    options.right_button().action()
    _settle(app)
    # the phone is already chosen, so its wizard starts with the firmware
    assert isinstance(app.top, setup_gui.FileScreen) and app.top.model.phone == "iphone5"


def test_first_launch_asks_which_phone(app: Any, tmp_path: Path) -> None:
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs(), needs_setup=True)
    launcher = launcher_gui.Launcher(app, state, needs_setup=True)
    assert isinstance(app.top, setup_gui.WelcomeScreen)
    app.top.on_return()
    _settle(app)
    assert isinstance(app.top, setup_gui.PhoneScreen)
    app.top.pick("iphone5")
    assert launcher.flow is not None and launcher.flow.model.phone == "iphone5"
    _build(tmp_path, "iphone5")
    launcher.after_setup()
    assert state.prefs.phone == "iphone5" and not state.needs_setup


def test_flags_that_name_files_fix_the_phone(app: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = launcher_gui.LauncherState(tmp_path, launchprefs.LaunchPrefs(), fixed_phone=True)
    launcher_gui.Launcher(app, state, needs_setup=False)
    assert "iPhone" not in _cell_labels(monkeypatch, app.top)


def test_iphone5_shows_the_jailbreak_step(app: Any, tmp_path: Path) -> None:
    model = setup_gui.SetupModel(tmp_path, "iphone5")
    model.rows[setup_gui.KEYS].state = setup_gui.RowState.OK
    flow = setup_gui.SetupFlow(app, model, lambda: None, "hint")
    keys = setup_gui.FileScreen(flow, setup_gui.KEYS)
    app.push(keys, animate=False)
    keys.right_button().action()
    _settle(app)
    assert isinstance(app.top, setup_gui.JailbreakScreen)
    app.push(setup_gui.ReviewScreen(flow), animate=False)


def test_run_starts_the_chosen_phone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     isolated_data_home: Path) -> None:
    for phone in DEVICES:
        _build(isolated_data_home, phone)
    captured = _capture(monkeypatch)
    assert cli.main(["run", "--phone", "iphone5"]) == 0
    assert cli.main(["run"]) == 0
    launchprefs.save(isolated_data_home, launchprefs.LaunchPrefs(phone="iphone5"))
    assert cli.main(["run"]) == 0
    five = isolated_data_home / "iphone5"
    assert [cfg.device for cfg in captured] == [IPHONE5, IPHONE4, IPHONE5]
    assert captured[0].bundle == five / "boot.fsb" and captured[0].nand == five / "state" / "nand.img"
    assert captured[0].log_dir == five / "state" and captured[1].log_dir == isolated_data_home / "state"
    assert captured[0].render_cache != captured[1].render_cache
