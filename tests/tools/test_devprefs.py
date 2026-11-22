"""tests for the data volume preference files."""

from __future__ import annotations

import plistlib

from fourscore_tools import devprefs, hfsplus_writer


def test_springboard_prefs_disable_autolock() -> None:
    data = plistlib.loads(devprefs.springboard_prefs())
    assert data == {"SBAutoLockTime": devprefs.AUTOLOCK_NEVER}
    assert devprefs.AUTOLOCK_NEVER < 0


def test_springboard_prefs_custom_time() -> None:
    assert plistlib.loads(devprefs.springboard_prefs(300)) == {"SBAutoLockTime": 300}


def test_prefs_can_be_added_to_a_data_volume() -> None:
    builder = hfsplus_writer.VolumeBuilder(64 << 20)
    # the real build gets these folders from the rootfs var template
    for folder in ("/mobile", "/mobile/Library", "/mobile/Library/Preferences"):
        builder.add_dir(folder, 0o755, devprefs.MOBILE_UID, devprefs.MOBILE_GID)
    builder.add_file(devprefs.SPRINGBOARD_PREFS_PATH, devprefs.springboard_prefs(), 0o600,
                     devprefs.MOBILE_UID, devprefs.MOBILE_GID)
