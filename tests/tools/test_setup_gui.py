from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from fourscore_tools import cli, jailbreak, launch, paths, setup, setup_gui
from fourscore_tools.devices import DEVICES, IPHONE4, IPHONE5

PLENTY = 1 << 40


def _keys_file(path: Path) -> Path:
    entries = []
    for image in setup.REQUIRED_KEY_IMAGES:
        if image == "RootFS":
            entries.append({"image": image, "filename": "038-5508-003.dmg", "key": "11" * 36})
        else:
            name = IPHONE4.firmware.kernelcache_name if image == "Kernelcache" else f"{image}.img3"
            entries.append({"image": image, "filename": name, "iv": "22" * 16, "key": "33" * 32})
    path.write_text(json.dumps({"identifier": "iPhone3,1", "buildid": "9B208", "keys": entries}))
    return path


def _payload(root: Path) -> Path:
    payload = root / "payload"
    (payload / jailbreak.CYDIA_TAR).parent.mkdir(parents=True)
    (payload / jailbreak.CYDIA_TAR).write_bytes(b"tar")
    (payload / jailbreak.DEBS_DIR).mkdir()
    for name in jailbreak.AUTOINSTALL_DEBS:
        (payload / jailbreak.DEBS_DIR / name).write_bytes(b"deb")
    return root


@pytest.fixture
def downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "Downloads"
    d.mkdir()
    ipsw = d / IPHONE4.firmware.ipsw_name
    ipsw.write_bytes(b"stand in firmware")
    # a test file cannot carry the real hash, so the expected value follows the stand in
    firmware = replace(IPHONE4.firmware, ipsw_sha1=hashlib.sha1(ipsw.read_bytes()).hexdigest())
    monkeypatch.setitem(DEVICES, "iphone4", replace(IPHONE4, firmware=firmware))
    (d / "notes.json").write_text('{"not": "keys"}')
    _keys_file(d / "keys.json")
    _payload(d / "g1lbertJB-main")
    return d


def _model(home: Path, free: int = PLENTY,
           runner: Callable[[list[str]], int] | None = None) -> setup_gui.SetupModel:
    return setup_gui.SetupModel(home, free_bytes=lambda p: free,
                                make_runner=(lambda on_line: runner) if runner is not None else None)


def _settle(model: setup_gui.SetupModel) -> list[setup_gui.Event]:
    model.wait()
    return model.pump()


class FakeRunner:
    """stands in for the child processes: writes the outputs and can block on one step."""

    def __init__(self, fail_on: str | None = None, block_on: str | None = None) -> None:
        self.ran: list[str] = []
        self.fail_on = fail_on
        self.block_on = block_on
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.cancelled = False

    def __call__(self, argv: list[str]) -> int:
        self.ran.append(argv[0])
        if argv[0] in ("kernel-prep", "nand-build"):
            Path(argv[argv.index("--out") + 1]).write_bytes(argv[0].encode())
        if argv[0] == self.block_on:
            self.blocked.set()
            self.release.wait(10)
            if self.cancelled:
                return -15
        return 1 if argv[0] == self.fail_on else 0

    def cancel(self) -> None:
        self.cancelled = True
        self.release.set()


def test_finders_pick_valid_files(downloads: Path, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    dirs = [empty, downloads]
    assert setup_gui.find_ipsw(dirs) == downloads / IPHONE4.firmware.ipsw_name
    assert setup_gui.find_keys(dirs) == downloads / "keys.json"
    assert setup_gui.find_payload(dirs) == downloads / "g1lbertJB-main"
    assert setup_gui.find_ipsw([empty]) is None
    assert setup_gui.find_keys([empty]) is None
    assert setup_gui.find_payload([empty]) is None


def test_prefill_finds_and_checks_everything(downloads: Path, tmp_path: Path) -> None:
    model = _model(tmp_path / "home")
    model.prefill(None, None, None, dirs=[downloads])
    assert model.rows[setup_gui.IPSW].state is setup_gui.RowState.CHECKING
    events = _settle(model)
    assert setup_gui.RowChanged(setup_gui.IPSW) in events
    assert all(r.state is setup_gui.RowState.OK for r in model.rows.values())
    assert model.cydia and model.ready() and not model.existing()
    got = model.inputs()
    assert got.ipsw == downloads / IPHONE4.firmware.ipsw_name and got.keys == downloads / "keys.json"
    assert got.payload == downloads / "g1lbertJB-main" / "payload"


def test_prefill_prefers_flags_and_leaves_missing_rows_empty(downloads: Path, tmp_path: Path) -> None:
    model = _model(tmp_path / "home")
    model.prefill(None, tmp_path / "missing.json", None, dirs=[])
    _settle(model)
    assert model.rows[setup_gui.IPSW].state is setup_gui.RowState.EMPTY
    keys = model.rows[setup_gui.KEYS]
    assert keys.state is setup_gui.RowState.BAD and "not found" in keys.message
    assert not model.cydia and not model.ready()


def test_bad_choices_report_why(downloads: Path, tmp_path: Path) -> None:
    wrong = tmp_path / "wrong.ipsw"
    wrong.write_bytes(b"other firmware")
    model = _model(tmp_path / "home")
    model.choose(setup_gui.IPSW, wrong)
    model.choose(setup_gui.KEYS, downloads / "notes.json")
    model.choose(setup_gui.PAYLOAD, tmp_path)
    _settle(model)
    assert "sha1" in model.rows[setup_gui.IPSW].message
    assert "not a usable key list" in model.rows[setup_gui.KEYS].message
    assert "not a g1lbertJB checkout" in model.rows[setup_gui.PAYLOAD].message
    assert all(r.state is setup_gui.RowState.BAD for r in model.rows.values())


def test_newer_ipsw_choice_wins_over_a_slow_older_check(downloads: Path, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    wrong = tmp_path / "wrong.ipsw"
    wrong.write_bytes(b"other firmware")
    gate = threading.Event()
    real = setup.check_ipsw

    def slow(path: Path, progress: object = None, phone: str = "iphone4") -> str:
        if path == wrong:
            gate.wait(10)
        return real(path)

    monkeypatch.setattr(setup, "check_ipsw", slow)
    model = _model(tmp_path / "home")
    model.choose(setup_gui.IPSW, wrong)
    model.choose(setup_gui.IPSW, downloads / IPHONE4.firmware.ipsw_name)
    gate.set()
    _settle(model)
    assert model.rows[setup_gui.IPSW].state is setup_gui.RowState.OK


def test_cydia_row_only_counts_when_ticked(downloads: Path, tmp_path: Path) -> None:
    model = _model(tmp_path / "home")
    model.choose(setup_gui.IPSW, downloads / IPHONE4.firmware.ipsw_name)
    model.choose(setup_gui.KEYS, downloads / "keys.json")
    _settle(model)
    assert model.ready() and model.inputs().payload is None
    model.set_cydia(True)
    assert not model.ready()
    model.choose(setup_gui.PAYLOAD, downloads / "g1lbertJB-main" / "payload")
    assert model.ready()


def test_low_disk_blocks_the_build(downloads: Path, tmp_path: Path) -> None:
    model = _model(tmp_path / "home", free=1 << 30)
    model.prefill(None, None, None, dirs=[downloads])
    _settle(model)
    assert model.space_error() is not None and "GiB free" in str(model.space_error())
    assert not model.ready()
    with pytest.raises(setup.SetupError):
        model.start_build()


def test_existing_phone_is_reported(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / paths.BASE_IMAGE_NAME).write_bytes(b"old")
    assert _model(home).existing()


def test_build_reports_steps_and_writes_the_phone(downloads: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    home = tmp_path / "home"
    model = _model(home, runner=runner)
    model.prefill(None, None, None, dirs=[downloads])
    _settle(model)
    model.start_build()
    assert model.building and not model.ready()
    events = _settle(model)
    steps = [e for e in events if isinstance(e, setup_gui.StepStarted)]
    assert [(e.number, e.total) for e in steps] == [(n, 5) for n in range(1, 6)]
    assert "with the jailbreak" in steps[-1].title
    assert isinstance(events[-1], setup_gui.BuildFinished) and events[-1].ok
    assert not model.building
    assert (home / paths.BUNDLE_NAME).read_bytes() == b"kernel-prep"
    assert json.loads((home / paths.SETUP_RECORD_NAME).read_text())["jailbreak"] is True


def test_build_failure_is_reported_and_leaves_nothing(downloads: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    model = _model(home, runner=FakeRunner(fail_on="extract"))
    model.prefill(None, None, None, dirs=[downloads])
    _settle(model)
    model.start_build()
    done = _settle(model)[-1]
    assert isinstance(done, setup_gui.BuildFinished)
    assert not done.ok and not done.cancelled and "decrypting firmware" in done.message
    assert not home.exists()


def test_cancel_stops_the_build_and_cleans_up(downloads: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    runner = FakeRunner(block_on="nand-build")
    model = _model(home, runner=runner)
    model.prefill(None, None, None, dirs=[downloads])
    _settle(model)
    model.start_build()
    assert runner.blocked.wait(10)
    model.cancel()
    done = _settle(model)[-1]
    assert isinstance(done, setup_gui.BuildFinished) and done.cancelled and not done.ok
    assert not home.exists()


def test_child_runner_streams_lines_and_progress(tmp_path: Path) -> None:
    script = tmp_path / "talk.py"
    script.write_text("import sys\nsys.stdout.write('one\\n10%\\r20%\\rtwo\\n')\nsys.exit(3)\n")
    lines: list[tuple[str, bool]] = []
    runner = setup_gui.ChildRunner(lambda text, transient: lines.append((text, transient)))
    runner.command = lambda argv: [sys.executable, str(script)]  # type: ignore[method-assign]
    assert runner([]) == 3
    assert lines == [("one", False), ("10%", True), ("20%", True), ("two", False)]


def test_child_runner_cancel_kills_the_step(tmp_path: Path) -> None:
    runner = setup_gui.ChildRunner(lambda text, transient: None)
    runner.command = lambda argv: [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"]  # type: ignore[method-assign]
    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(runner([])))
    thread.start()
    deadline = time.monotonic() + 10
    while runner._proc is None and time.monotonic() < deadline:
        time.sleep(0.01)
    runner.cancel()
    thread.join(10)
    assert result and result[0] != 0
    # a step asked for after cancel never starts
    assert runner([]) != 0


def test_child_runner_runs_the_real_cli() -> None:
    lines: list[str] = []
    runner = setup_gui.ChildRunner(lambda text, transient: lines.append(text))
    assert runner(["setup", "--help"]) == 0
    assert any("--ipsw" in line for line in lines)


def test_gui_needs_a_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    assert not setup_gui.gui_available()
    with pytest.raises(setup_gui.GuiUnavailable):
        setup_gui.open_setup(Path("/nonexistent"))


def _setup_args(ipsw: Path | None = None, keys: Path | None = None) -> argparse.Namespace:
    return argparse.Namespace(ipsw=ipsw, keys=keys, jailbreak=None, force=False, keep_work=False, phone=None)


def test_cmd_setup_without_a_display_explains_the_flags(monkeypatch: pytest.MonkeyPatch,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    assert setup.cmd_setup(_setup_args(), lambda argv: 0) == 2
    assert "--ipsw" in capsys.readouterr().err


@pytest.mark.parametrize("outcome,expected", [(setup_gui.Outcome.CLOSED, 0), (setup_gui.Outcome.BUILT, 0),
                                              (setup_gui.Outcome.START, 7)])
def test_cmd_setup_opens_the_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                    outcome: setup_gui.Outcome, expected: int) -> None:
    seen: list[tuple[object, ...]] = []

    def fake_open(home: Path, ipsw: Path | None, keys: Path | None, payload: Path | None,
                  start_after: bool, phone: str | None = None) -> setup_gui.Outcome:
        seen.append((ipsw, keys, start_after))
        return outcome

    monkeypatch.setattr(setup_gui, "open_setup", fake_open)
    given = tmp_path / "x.ipsw"
    assert setup.cmd_setup(_setup_args(ipsw=given), lambda argv: 0, start_phone=lambda: 7) == expected
    assert seen == [(given, None, False)]


def _run_args(tmp_path: Path, bundle: Path, base: Path) -> argparse.Namespace:
    return cli.build_parser().parse_args(["run", "--bundle", str(bundle), "--base", str(base),
                                          "--state-dir", str(tmp_path / "state"),
                                          "--qemu", str(tmp_path / "no-qemu")])


def test_run_opens_setup_when_the_default_phone_is_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    bundle, base = tmp_path / "boot.fsb", tmp_path / "nand-base.img"
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))
    opened: list[bool] = []

    def fake_open(home: Path, start_after: bool = False, phone: str | None = None) -> setup_gui.Outcome:
        opened.append(start_after)
        return setup_gui.Outcome.CLOSED

    monkeypatch.setattr(setup_gui, "open_setup", fake_open)
    assert cli.cmd_run(_run_args(tmp_path, bundle, base)) == 1
    assert opened == [True]
    assert "no phone built yet" in capsys.readouterr().err


def test_run_with_custom_paths_skips_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail_open(*a: object, **k: object) -> setup_gui.Outcome:
        raise AssertionError("setup must not open for custom paths")

    monkeypatch.setattr(setup_gui, "open_setup", fail_open)
    assert cli.cmd_run(_run_args(tmp_path, tmp_path / "mine.fsb", tmp_path / "mine.img")) == 1


def test_run_goes_on_after_setup_builds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bundle, base = tmp_path / "boot.fsb", tmp_path / "nand-base.img"
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))

    def fake_open(home: Path, start_after: bool = False, phone: str | None = None) -> setup_gui.Outcome:
        bundle.write_bytes(b"bundle")
        base.write_bytes(b"base")
        return setup_gui.Outcome.START

    started: list[launch.LaunchConfig] = []
    monkeypatch.setattr(setup_gui, "open_setup", fake_open)
    def fake_run(cfg: launch.LaunchConfig) -> int:
        started.append(cfg)
        return 0

    monkeypatch.setattr(launch, "run", fake_run)
    assert cli.cmd_run(_run_args(tmp_path, bundle, base)) == 0
    assert started and started[0].nand.read_bytes() == b"base"


def _app() -> Any:
    from fourscore_tools import ios5

    try:
        app = ios5.App("test")
    except Exception as exc:
        pytest.skip(f"no window: {exc}")
    app.root.withdraw()
    return app


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="needs a display")
def test_window_builds_and_draws(downloads: Path, tmp_path: Path) -> None:
    model = _model(tmp_path / "home")
    model.prefill(None, None, None, dirs=[downloads])
    app = _app()
    try:
        flow = setup_gui.SetupFlow(app, model, lambda: None, "hint")
        model.wait()
        flow.poll()
        review = setup_gui.ReviewScreen(flow)
        screens = [setup_gui.WelcomeScreen(flow), setup_gui.FileScreen(flow, setup_gui.IPSW),
                   setup_gui.FileScreen(flow, setup_gui.KEYS), setup_gui.JailbreakScreen(flow), review]
        for screen in screens:
            app.push(screen, animate=False)
            app.root.update()
        assert review.right_button().enabled
        assert model.rows[setup_gui.IPSW].message.endswith("verified")
        flow.append_log("10%", True)
        flow.append_log("20%", True)
        flow.append_log("done", False)
        assert flow.log_text() == "done\n"
        flow.details = True
        app.push(setup_gui.BuildingScreen(flow), animate=False)
        app.root.update()
        flow.result = setup_gui.BuildFinished(False, False, "it broke")
        app.push(setup_gui.FailedScreen(flow), animate=False)
        app.root.update()
        log = next(w for w in flow._logs if w.winfo_exists())
        assert log.text.get("1.0", "end-1c") == "done\n"
    finally:
        app.close()


def test_install_launcher_writes_the_default_entry(tmp_path: Path) -> None:
    from fourscore_tools import desktop

    model = setup_gui.SetupModel(tmp_path / "home", apps_dir=tmp_path / "apps")
    assert not model.launcher_installed()
    path = model.install_launcher()
    assert path == tmp_path / "apps" / desktop.DESKTOP_FILE_NAME and model.launcher_installed()
    exec_line = next(line for line in path.read_text().splitlines() if line.startswith("Exec="))
    assert exec_line.endswith(" ".join(desktop.entry_args(list(desktop.DEFAULT_RUN_ARGS))))


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="needs a display")
def test_done_page_adds_to_the_app_menu(tmp_path: Path) -> None:
    model = setup_gui.SetupModel(tmp_path / "home", apps_dir=tmp_path / "apps")
    app = _app()
    try:
        flow = setup_gui.SetupFlow(app, model, lambda: None, "hint")
        thanks = setup_gui.ThankYouScreen(flow)
        app.push(thanks, animate=False)
        app.root.update()
        assert not model.launcher_installed()
        thanks.add_launcher()
        assert model.launcher_installed()
        app.root.update()
    finally:
        app.close()


def _ready_model(downloads: Path, home: Path, **kw: object) -> setup_gui.SetupModel:
    model = _model(home)
    for name, value in kw.items():
        setattr(model, name, value)
    model.prefill(None, None, None, dirs=[downloads])
    _settle(model)
    assert model.ready()
    return model


def test_location_starts_empty_and_typing_checks_it(downloads: Path, tmp_path: Path) -> None:
    from fourscore_tools import location

    model = _ready_model(downloads, tmp_path / "home")
    state, text = model.location_status()
    assert state is setup_gui.RowState.EMPTY and "No location" in text
    assert model.inputs().location is None and model.inputs().set_location
    model.set_location_text("48.8584, 2.2945")
    assert model.location_status()[0] is setup_gui.RowState.OK and model.ready()
    assert model.inputs().location == location.Location(48.8584, 2.2945)
    model.set_location_text("somewhere nice")
    assert model.location_status()[0] is setup_gui.RowState.BAD and not model.ready()
    model.set_location_text("   ")
    assert model.ready() and model.inputs().location is None


def test_location_prefills_the_saved_choice(downloads: Path, tmp_path: Path) -> None:
    from fourscore_tools import location

    home = tmp_path / "home"
    saved = location.Location(41.4, -73.3, "geoclue", 25000.0)
    location.save(home, saved)
    model = _model(home)
    model.prefill_location()
    assert model.location_text == "41.400000, -73.300000"
    # an untouched box keeps the source and accuracy the saved choice had
    assert model.chosen_location() == saved
    model.set_location_text("41.4, -73.31")
    assert model.chosen_location() == location.Location(41.4, -73.31)


def test_geoclue_lookup_fills_the_box(downloads: Path, tmp_path: Path) -> None:
    from fourscore_tools import location

    found = location.Location(41.4141, -73.3036, "geoclue", 25000.0)
    release = threading.Event()

    def here() -> location.Location:
        release.wait(10)
        return found

    model = _ready_model(downloads, tmp_path / "home", locate_here=here)
    model.start_lookup(setup_gui.HERE)
    assert model.location_status()[0] is setup_gui.RowState.CHECKING and not model.ready()
    release.set()
    assert setup_gui.LocationChanged() in _settle(model)
    assert model.looking_up is None and model.location_text == "41.414100, -73.303600"
    state, text = model.location_status()
    assert state is setup_gui.RowState.OK and "from this computer" in text and "25 km" in text
    assert model.inputs().location == found and not model.offer_ip


def test_failed_geoclue_offers_the_ip_lookup(downloads: Path, tmp_path: Path) -> None:
    from fourscore_tools import location

    def here() -> location.Location:
        raise location.LocationError("geoclue gave no location: denied")

    ip = location.Location(10.0, 20.0, "ip")
    model = _ready_model(downloads, tmp_path / "home", locate_here=here, locate_by_ip=lambda: ip)
    model.start_lookup(setup_gui.HERE)
    _settle(model)
    assert model.offer_ip and model.location_text == ""
    assert "denied" in model.location_status()[1] and model.ready()
    model.start_lookup(setup_gui.BY_IP)
    _settle(model)
    assert model.inputs().location == ip and location.IP_SERVICE in model.location_status()[1]


def test_typing_during_a_lookup_wins(downloads: Path, tmp_path: Path) -> None:
    from fourscore_tools import location

    release = threading.Event()

    def here() -> location.Location:
        release.wait(10)
        return location.Location(1.0, 1.0, "geoclue")

    model = _ready_model(downloads, tmp_path / "home", locate_here=here)
    model.start_lookup(setup_gui.HERE)
    model.set_location_text("5, 6")
    release.set()
    _settle(model)
    assert model.inputs().location == location.Location(5.0, 6.0)


def test_build_saves_the_chosen_location(downloads: Path, tmp_path: Path) -> None:
    from fourscore_tools import location

    home = tmp_path / "home"
    runner = FakeRunner()
    model = _model(home, runner=runner)
    model.prefill(None, None, None, dirs=[downloads])
    _settle(model)
    model.set_location_text("48.8584, 2.2945")
    model.start_build()
    events = _settle(model)
    assert any(isinstance(e, setup_gui.BuildFinished) and e.ok for e in events)
    assert location.load(home) == location.Location(48.8584, 2.2945)


def test_picking_a_phone_looks_for_its_own_files(downloads: Path, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    ipsw = downloads / IPHONE5.firmware.ipsw_name
    ipsw.write_bytes(b"other stand in")
    firmware = replace(IPHONE5.firmware, ipsw_sha1=hashlib.sha1(ipsw.read_bytes()).hexdigest())
    monkeypatch.setitem(DEVICES, "iphone5", replace(IPHONE5, firmware=firmware))
    keys = downloads / "other.json"
    keys.write_text((downloads / "keys.json").read_text().replace(IPHONE4.firmware.kernelcache_name,
                                                                  IPHONE5.firmware.kernelcache_name))
    model = _model(tmp_path / "home")
    model.prefill(None, None, None, dirs=[downloads])
    # the first phone's check is still running or unread when the choice changes
    model.set_phone("iphone5")
    _settle(model)
    got = model.inputs()
    assert model.ready() and (got.phone, got.ipsw, got.keys, got.payload) == ("iphone5", ipsw, keys, None)
    assert "7.0.6" in model.rows[setup_gui.IPSW].message
    model.set_phone("iphone4")
    _settle(model)
    assert model.inputs().keys == downloads / "keys.json" and model.cydia


def test_remember_phone_keeps_the_other_options(tmp_path: Path) -> None:
    from fourscore_tools import launchprefs

    launchprefs.save(tmp_path, launchprefs.LaunchPrefs(renderer="cpu"))
    setup_gui.remember_phone(tmp_path, "iphone5")
    assert launchprefs.load(tmp_path) == launchprefs.LaunchPrefs(phone="iphone5", renderer="cpu")
