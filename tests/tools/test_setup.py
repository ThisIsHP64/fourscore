from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from fourscore_tools import cli, jailbreak, launch, paths, setup
from fourscore_tools.devices import DEVICES, IPHONE4, IPHONE5

PLENTY = 1 << 40


def _keys_file(path: Path, images: tuple[str, ...] = setup.REQUIRED_KEY_IMAGES) -> Path:
    entries = []
    for image in images:
        if image == "RootFS":
            entries.append({"image": image, "filename": "038-5508-003.dmg", "key": "11" * 36})
        else:
            name = IPHONE4.firmware.kernelcache_name if image == "Kernelcache" else f"{image}.img3"
            entries.append({"image": image, "filename": name, "iv": "22" * 16, "key": "33" * 32})
    path.write_text(json.dumps({"identifier": "iPhone3,1", "buildid": "9B208", "keys": entries}))
    return path


def _payload(root: Path) -> Path:
    (root / jailbreak.CYDIA_TAR).parent.mkdir(parents=True)
    (root / jailbreak.CYDIA_TAR).write_bytes(b"tar")
    (root / jailbreak.DEBS_DIR).mkdir()
    for name in jailbreak.AUTOINSTALL_DEBS:
        (root / jailbreak.DEBS_DIR / name).write_bytes(b"deb")
    return root


@pytest.fixture
def ipsw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / IPHONE4.firmware.ipsw_name
    path.write_bytes(b"not really an ipsw")
    # the real hash cannot be produced by a test file, so the expected value follows the stand in
    firmware = replace(IPHONE4.firmware, ipsw_sha1=hashlib.sha1(path.read_bytes()).hexdigest())
    monkeypatch.setitem(DEVICES, "iphone4", replace(IPHONE4, firmware=firmware))
    return path


def _inputs(tmp_path: Path, payload: Path | None = None) -> setup.SetupInputs:
    return setup.SetupInputs(tmp_path / "x.ipsw", tmp_path / "keys.json", payload, "00")


def test_data_home_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(paths.HOME_ENV, raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert paths.data_home() == tmp_path / ".local" / "share" / "fourscore"
    monkeypatch.setenv("XDG_DATA_HOME", "relative/ignored")
    assert paths.data_home() == tmp_path / ".local" / "share" / "fourscore"
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert paths.data_home() == tmp_path / "xdg" / "fourscore"
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path / "phone"))
    assert paths.data_home() == tmp_path / "phone"
    assert paths.bundle_path() == tmp_path / "phone" / "boot.fsb"
    assert paths.base_image_path() == tmp_path / "phone" / "nand-base.img"
    assert paths.state_dir() == tmp_path / "phone" / "state"


def test_launch_defaults_live_in_data_home(monkeypatch: pytest.MonkeyPatch) -> None:
    from conftest import ORIGINAL_HOME_ENV

    # the defaults were computed at import, under the environment the session started with
    if ORIGINAL_HOME_ENV is None:
        monkeypatch.delenv(paths.HOME_ENV, raising=False)
    else:
        monkeypatch.setenv(paths.HOME_ENV, ORIGINAL_HOME_ENV)
    home = paths.data_home()
    assert launch.DEFAULT_BUNDLE.parent == home
    assert launch.DEFAULT_BASE.parent == home
    assert launch.DEFAULT_STATE_DIR == home / "state"


def test_check_inputs_accepts_good_inputs(tmp_path: Path, ipsw: Path) -> None:
    keys_path = _keys_file(tmp_path / "keys.json")
    seen: list[int] = []
    got = setup.check_inputs(ipsw, keys_path, None, tmp_path / "home", free_bytes=lambda p: PLENTY,
                             progress=lambda d, t: seen.append(d))
    assert got.payload is None and got.ipsw_sha1 == DEVICES["iphone4"].firmware.ipsw_sha1
    assert seen[-1] == ipsw.stat().st_size
    assert not (tmp_path / "home").exists()


def test_check_inputs_rejects_wrong_ipsw(tmp_path: Path, ipsw: Path) -> None:
    other = tmp_path / "other.ipsw"
    other.write_bytes(b"some other firmware")
    with pytest.raises(setup.SetupError, match="sha1"):
        setup.check_inputs(other, _keys_file(tmp_path / "keys.json"), None, tmp_path / "home",
                           free_bytes=lambda p: PLENTY)


def test_check_inputs_rejects_incomplete_or_broken_keys(tmp_path: Path, ipsw: Path) -> None:
    partial = _keys_file(tmp_path / "partial.json", ("Kernelcache", "DeviceTree"))
    with pytest.raises(setup.SetupError, match="AppleLogo, RootFS"):
        setup.check_inputs(ipsw, partial, None, tmp_path / "home", free_bytes=lambda p: PLENTY)
    broken = tmp_path / "broken.json"
    broken.write_text("<html>not json</html>")
    with pytest.raises(setup.SetupError, match="not a usable key list"):
        setup.check_inputs(ipsw, broken, None, tmp_path / "home", free_bytes=lambda p: PLENTY)
    with pytest.raises(setup.SetupError, match="not found"):
        setup.check_inputs(ipsw, tmp_path / "missing.json", None, tmp_path / "home", free_bytes=lambda p: PLENTY)


def test_check_inputs_rejects_low_disk(tmp_path: Path, ipsw: Path) -> None:
    with pytest.raises(setup.SetupError, match="GiB free"):
        setup.check_inputs(ipsw, _keys_file(tmp_path / "keys.json"), None, tmp_path / "a" / "b",
                           free_bytes=lambda p: 1 << 30)


def test_check_inputs_refuses_existing_phone_without_force(tmp_path: Path, ipsw: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / paths.BASE_IMAGE_NAME).write_bytes(b"old")
    keys_path = _keys_file(tmp_path / "keys.json")
    with pytest.raises(setup.SetupError, match="--force"):
        setup.check_inputs(ipsw, keys_path, None, home, free_bytes=lambda p: PLENTY)
    setup.check_inputs(ipsw, keys_path, None, home, force=True, free_bytes=lambda p: PLENTY)


def test_resolve_payload_accepts_checkout_or_payload_folder(tmp_path: Path) -> None:
    root = tmp_path / "g1lbertJB-main"
    payload = _payload(root / "payload")
    assert setup.resolve_payload(root) == payload
    assert setup.resolve_payload(payload) == payload
    (payload / jailbreak.DEBS_DIR / jailbreak.AUTOINSTALL_DEBS[0]).unlink()
    with pytest.raises(setup.SetupError, match="incomplete"):
        setup.resolve_payload(root)
    with pytest.raises(setup.SetupError, match="not a g1lbertJB checkout"):
        setup.resolve_payload(tmp_path)


def test_recipe_parses_with_the_real_cli(tmp_path: Path) -> None:
    parser = cli.build_parser()
    for payload in (None, tmp_path / "payload"):
        steps = setup.recipe(_inputs(tmp_path, payload), tmp_path / "work", tmp_path / "b", tmp_path / "n",
                             ["--keystore-seed", "1"])
        assert [s.argv[0] for s in steps] == ["extract", "rootfs-extract", "kernel-patch", "kernel-prep", "nand-build"]
        for step in steps:
            parser.parse_args(step.argv)
        nand = parser.parse_args(steps[-1].argv)
        assert nand.patch_file == list(IPHONE4.file_patches)
        assert nand.job_program == list(IPHONE4.job_programs)
        assert nand.disable_daemon == list(IPHONE4.disabled_daemons)
        assert nand.remove_setting == list(IPHONE4.removed_settings)
        assert nand.jailbreak == payload
        assert nand.keystore_seed == 1
        assert not nand.keybagd_console
        # the sandbox patch only goes in when the jailbreak installs tweaks
        patch = parser.parse_args(steps[2].argv)
        assert patch.sandbox_allow_all == (payload is not None)
        assert patch.scheme_match_category and patch.disable_idle_sleep


def test_run_setup_writes_outputs_and_cleans_work(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ran: list[str] = []

    def fake(argv: list[str]) -> int:
        ran.append(argv[0])
        if argv[0] in ("kernel-prep", "nand-build"):
            Path(argv[argv.index("--out") + 1]).write_bytes(argv[0].encode())
        return 0

    bundle, base = setup.run_setup(_inputs(tmp_path), home, fake, log=lambda m: None)
    assert ran == ["extract", "rootfs-extract", "kernel-patch", "kernel-prep", "nand-build"]
    assert bundle.read_bytes() == b"kernel-prep" and base.read_bytes() == b"nand-build"
    record = json.loads((home / paths.SETUP_RECORD_NAME).read_text())
    assert record["jailbreak"] is False
    assert sorted(p.name for p in home.iterdir()) == ["boot.fsb", "nand-base.img", "setup.json"]


@pytest.mark.parametrize("failure", ["status", "exception"])
def test_run_setup_failure_leaves_nothing(tmp_path: Path, failure: str) -> None:
    home = tmp_path / "home"

    def fake(argv: list[str]) -> int:
        if argv[0] == "kernel-prep":
            Path(argv[argv.index("--out") + 1]).write_bytes(b"half")
        if argv[0] == "nand-build":
            Path(argv[argv.index("--out") + 1]).write_bytes(b"half")
            if failure == "exception":
                raise OSError("disk full")
            return 1
        return 0

    with pytest.raises(setup.SetupError, match="flash"):
        setup.run_setup(_inputs(tmp_path), home, fake, log=lambda m: None)
    assert not home.exists()


def test_run_setup_failure_keeps_earlier_phone(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "state").mkdir(parents=True)
    (home / paths.BASE_IMAGE_NAME).write_bytes(b"old base")
    (home / "state" / "nand.img").write_bytes(b"saved phone")

    def fail(argv: list[str]) -> int:
        return 1 if argv[0] == "extract" else 0

    with pytest.raises(setup.SetupError, match="decrypting firmware"):
        setup.run_setup(_inputs(tmp_path), home, fail, log=lambda m: None)
    assert (home / paths.BASE_IMAGE_NAME).read_bytes() == b"old base"
    assert (home / "state" / "nand.img").read_bytes() == b"saved phone"
    assert sorted(p.name for p in home.iterdir()) == ["nand-base.img", "state"]


def test_recipe_installs_the_location_helper(tmp_path: Path) -> None:
    parser = cli.build_parser()
    for payload in (None, tmp_path / "payload"):
        steps = setup.recipe(_inputs(tmp_path, payload), tmp_path / "work", tmp_path / "b", tmp_path / "n")
        nand = parser.parse_args(steps[-1].argv)
        assert nand.data_file == [f"{setup.LOCATION_HELPER}:{setup.LOCATION_HELPER_GUEST}:755"]
        assert nand.boot_job == setup.LOCATION_HELPER_GUEST
        # the spec must survive nand-build's own parsing
        host, guest, mode = cli.parse_data_file(nand.data_file[0])
        assert host == setup.LOCATION_HELPER and guest == "/root/fslocate" and mode == 0o755


def test_check_helper(tmp_path: Path) -> None:
    setup.check_helper()
    with pytest.raises(setup.SetupError, match="missing"):
        setup.check_helper(tmp_path / "fslocate")
    odd = tmp_path / "a:b" / "tools" / "guestlocation" / "fslocate"
    odd.parent.mkdir(parents=True)
    odd.write_bytes(b"x")
    with pytest.raises(setup.SetupError, match="colon"):
        setup.check_helper(odd)


def _fake_build(argv: list[str]) -> int:
    if argv[0] in ("kernel-prep", "nand-build"):
        Path(argv[argv.index("--out") + 1]).write_bytes(argv[0].encode())
    return 0


def test_run_setup_records_the_location_choice(tmp_path: Path) -> None:
    import dataclasses

    from fourscore_tools import location

    home = tmp_path / "home"
    paris = location.Location(48.8584, 2.2945, "geoclue", 30.0)
    chosen = dataclasses.replace(_inputs(tmp_path), location=paris, set_location=True)
    setup.run_setup(chosen, home, _fake_build, log=lambda m: None)
    assert location.load(home) == paris
    # leaving the choice out keeps it, as a rebuild from flags without location options should
    setup.run_setup(_inputs(tmp_path), home, _fake_build, log=lambda m: None)
    assert location.load(home) == paris
    setup.run_setup(dataclasses.replace(_inputs(tmp_path), set_location=True), home, _fake_build, log=lambda m: None)
    assert location.load(home) is None


def test_run_setup_failure_keeps_the_old_location(tmp_path: Path) -> None:
    import dataclasses

    from fourscore_tools import location

    home = tmp_path / "home"
    old = location.Location(1.0, 2.0)
    location.save(home, old)
    new = dataclasses.replace(_inputs(tmp_path), location=location.Location(3.0, 4.0), set_location=True)
    with pytest.raises(setup.SetupError):
        setup.run_setup(new, home, lambda argv: 1, log=lambda m: None)
    assert location.load(home) == old


def test_location_from_setup_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    from fourscore_tools import location

    parser = cli.build_parser()

    def flags(*extra: str) -> tuple[location.Location | None, bool]:
        return setup.location_from_args(parser.parse_args(["setup", *extra]))

    assert flags() == (None, False)
    assert flags("--no-location") == (None, True)
    assert flags("--location", "48.8584, 2.2945") == (location.Location(48.8584, 2.2945), True)
    monkeypatch.setattr(location, "from_geoclue", lambda: location.Location(5.0, 6.0, "geoclue"))
    assert flags("--location-here") == (location.Location(5.0, 6.0, "geoclue"), True)
    with pytest.raises(location.LocationError):
        flags("--location", "north")
    with pytest.raises(SystemExit):
        flags("--location", "1, 2", "--no-location")


# two phones


def test_each_phone_has_its_own_files(isolated_data_home: Path) -> None:
    # the first phone stays where it was before there were two
    assert paths.phone_home() == paths.phone_home("iphone4") == isolated_data_home
    assert paths.state_dir("iphone5") == isolated_data_home / "iphone5" / "state"
    assert paths.bundle_path("iphone5", Path("/x")) == Path("/x/iphone5/boot.fsb")
    with pytest.raises(ValueError):
        paths.phone_home("../elsewhere")


def test_iphone5_recipe_parses_with_the_real_cli(tmp_path: Path) -> None:
    inputs = replace(_inputs(tmp_path), phone="iphone5")
    parser = cli.build_parser()
    steps = {s.argv[0]: parser.parse_args(s.argv)
             for s in setup.recipe(inputs, tmp_path / "work", tmp_path / "b", tmp_path / "n")}
    nand, patch, prep = steps["nand-build"], steps["kernel-patch"], steps["kernel-prep"]
    assert nand.device == prep.device == "iphone5"
    assert nand.patch_file == list(IPHONE5.file_patches) and nand.job_program == list(IPHONE5.job_programs)
    # the image command fills the partition by itself
    assert nand.data_size is None and nand.jailbreak is None
    assert patch.vxd390_decoder_context and not patch.vxd_decoder_context and not patch.sandbox_allow_all
    assert patch.kernel.name == prep.devicetree.name.replace(IPHONE5.firmware.devicetree_name,
                                                             IPHONE5.firmware.kernel_name)


def test_iphone4_recipe_names_its_device(tmp_path: Path) -> None:
    steps = {s.argv[0]: s.argv for s in setup.recipe(_inputs(tmp_path), tmp_path, tmp_path / "b", tmp_path / "n")}
    for name in ("kernel-prep", "nand-build"):
        assert steps[name][1:3] == ["--device", "iphone4"]


def _wiki_keys(path: Path, kernelcache: str) -> Path:
    page = "Page_11B651_(iPhone5,2)#1##"
    images = {"applelogo": "applelogo.img3", "devicetree": "DeviceTree.img3", "kernelcache": kernelcache}
    doc = {page + image: {"filename": [name], "iv": ["22" * 16], "key": ["33" * 32]} for image, name in images.items()}
    doc[page + "rootfs"] = {"filename": ["058-2387-001.dmg"], "key": ["11" * 36]}
    path.write_text(json.dumps(doc))
    return path


def test_keys_must_be_the_phones_own(tmp_path: Path) -> None:
    iphone4 = _keys_file(tmp_path / "4.json")
    # the wiki's lowercase image names count as well
    iphone5 = _wiki_keys(tmp_path / "5.json", IPHONE5.firmware.kernelcache_name)
    setup.check_keys(iphone4, "iphone4")
    setup.check_keys(iphone5, "iphone5")
    for path, phone in ((iphone4, "iphone5"), (iphone5, "iphone4")):
        with pytest.raises(setup.SetupError, match="Selected keys do not match this device."):
            setup.check_keys(path, phone)


def test_iphone5_accepts_the_jailbreak(tmp_path: Path) -> None:
    # iphone 5 is jailbreakable now (Aquila); check_inputs proceeds past check_jailbreak to the ipsw check
    with pytest.raises(setup.SetupError, match="ipsw"):
        setup.check_inputs(tmp_path / "x", tmp_path / "k", tmp_path, tmp_path / "home", phone="iphone5")
    # without --ipsw and --keys the command opens the setup window
    assert cli.main(["setup", "--phone", "iphone5", "--jailbreak", str(tmp_path),
                     "--ipsw", str(tmp_path / "x"), "--keys", str(tmp_path / "k")]) == 1


def test_building_one_phone_leaves_the_other_alone(tmp_path: Path) -> None:
    home = tmp_path / "home"
    setup.run_setup(_inputs(tmp_path), home, _fake_build, log=lambda m: None)
    first = {p.name: p.stat().st_mtime_ns for p in home.iterdir()}
    bundle, base = setup.run_setup(replace(_inputs(tmp_path), phone="iphone5"), home, _fake_build, log=lambda m: None)
    assert bundle.parent == base.parent == home / "iphone5"
    assert sorted(p.name for p in bundle.parent.iterdir()) == ["boot.fsb", "nand-base.img", "setup.json"]
    assert {p.name: p.stat().st_mtime_ns for p in home.iterdir() if p.is_file()} == first


def test_failed_iphone5_setup_leaves_no_folders(tmp_path: Path) -> None:
    home = tmp_path / "home"
    with pytest.raises(setup.SetupError):
        setup.run_setup(replace(_inputs(tmp_path), phone="iphone5"), home, lambda argv: 1, log=lambda m: None)
    assert not home.exists()
