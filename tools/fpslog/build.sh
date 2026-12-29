#!/usr/bin/env bash
# builds the fpslog substrate tweak, an on-screen fps counter plus a log, for armv7 ios 5 with host clang and the
# cctools-port ld64, ad-hoc signs it, and packages it as a .deb for any jailbroken ios 5 phone with mobilesubstrate.
# toolchain and stubs live in ~/.cache/fourscore/toolchain (see docs/sgx535.md, guest probe).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
tc="${FOURSCORE_TOOLCHAIN:-$HOME/.cache/fourscore/toolchain}"
out="${1:-$here/fpslog.deb}"
ld="$tc/bin/arm-apple-darwin11-ld"
alloc="$tc/bin/arm-apple-darwin11-codesign_allocate"
for tool in "$ld" "$alloc"; do
    [ -x "$tool" ] || { echo "build.sh: $tool missing, build cctools-port first" >&2; exit 1; }
done
command -v dpkg-deb >/dev/null || { echo "build.sh: dpkg-deb missing" >&2; exit 1; }
tbds=()
for stub in libSystem.B.dylib libobjc.A.dylib; do
    [ -f "$tc/tbd/$stub.tbd" ] || { echo "build.sh: $tc/tbd/$stub.tbd missing (fourscore-tools dyld tbd)" >&2; exit 1; }
    tbds+=("$tc/tbd/$stub.tbd")
done
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
dest=/Library/MobileSubstrate/DynamicLibraries
cflags=(-target armv7-apple-ios5.0 -mthumb -Os -ffreestanding -nostdlibinc -fno-stack-protector
        -fno-builtin -Wall -Wextra -Werror)
clang "${cflags[@]}" -c "$here/fpslog.c" -o "$tmp/fpslog.o"
"$ld" -arch armv7 -platform_version ios 5.0 5.0 -dylib -install_name "$dest/FPSLog.dylib" -dead_strip \
    -o "$tmp/linked" "$tmp/fpslog.o" "${tbds[@]}"
"$alloc" -i "$tmp/linked" -a armv7 16384 -o "$tmp/allocated"
PYTHONPATH="$root/tools" "$root/.venv/bin/python" -m fourscore_tools.cli codesign "$tmp/allocated" \
    --identifier net.fourscore.fpslog >&2
pkg="$tmp/pkg"
install -d "$pkg/DEBIAN" "$pkg$dest"
install -m 644 "$here/control" "$pkg/DEBIAN/control"
install -m 755 "$tmp/allocated" "$pkg$dest/FPSLog.dylib"
install -m 644 "$here/FPSLog.plist" "$pkg$dest/FPSLog.plist"
# gzip and the old format flag, since cydia's dpkg on ios 5 reads neither xz nor zstd
dpkg-deb -Zgzip --root-owner-group -b "$pkg" "$out" >&2
echo "$out"
