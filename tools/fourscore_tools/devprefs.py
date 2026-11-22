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


def springboard_prefs(autolock_seconds: int = AUTOLOCK_NEVER) -> bytes:
    """returns a binary plist for com.apple.springboard with the given autolock time."""
    return plistlib.dumps({"SBAutoLockTime": autolock_seconds}, fmt=plistlib.FMT_BINARY)
