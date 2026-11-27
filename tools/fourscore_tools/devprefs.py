"""preference files injected into the data volume so the emulated phone stays awake.

the emulator has no usb, pmu or wake source, so a system sleep cannot be resumed and the
kernel panics in the sleep path. springboard locks the screen after its autolock time and
that starts the sleep, so the autolock is disabled in the data volume.
"""

from __future__ import annotations

import plistlib

SPRINGBOARD_PREFS_PATH = "/mobile/Library/Preferences/com.apple.springboard.plist"
MOBILE_UID = 501
MOBILE_GID = 501
# springboard treats a negative autolock time as never
AUTOLOCK_NEVER = -1


def springboard_prefs(autolock_seconds: int = AUTOLOCK_NEVER, base: bytes | None = None) -> bytes:
    """returns a binary plist for com.apple.springboard with the given autolock time.

    base is an existing prefs plist whose other keys are kept (the jailbreak bootstrap ships
    one that lets springboard show apps outside the stock set, such as cydia)."""
    prefs: dict[str, object] = {}
    if base is not None:
        try:
            loaded = plistlib.loads(base)
        except plistlib.InvalidFileException as exc:
            raise ValueError("existing springboard preferences are not a property list") from exc
        if not isinstance(loaded, dict):
            raise ValueError("existing springboard preferences are not a dictionary")
        prefs.update(loaded)
    prefs["SBAutoLockTime"] = autolock_seconds
    return plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY, sort_keys=True)
