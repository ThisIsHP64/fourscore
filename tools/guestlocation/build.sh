#!/usr/bin/env bash
# builds fslocate for the guest (armv7, ios 5) with host clang and the cctools-port ld64, then ad-hoc signs it
# with the entitlement locationd asks of simulation clients. toolchain and stubs live in
# ~/.cache/fourscore/toolchain (see docs/sgx535.md, guest probe). the result is committed, so setup needs no toolchain.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
tc="${FOURSCORE_TOOLCHAIN:-$HOME/.cache/fourscore/toolchain}"
out="${1:-$here/fslocate}"
ld="$tc/bin/arm-apple-darwin11-ld"
alloc="$tc/bin/arm-apple-darwin11-codesign_allocate"
for tool in "$ld" "$alloc"; do
    [ -x "$tool" ] || { echo "build.sh: $tool missing, build cctools-port first" >&2; exit 1; }
done
stubs=(libSystem.B.dylib libobjc.A.dylib CoreFoundation CoreLocation)
tbds=()
for stub in "${stubs[@]}"; do
    [ -f "$tc/tbd/$stub.tbd" ] || { echo "build.sh: $tc/tbd/$stub.tbd missing (fourscore-tools dyld tbd)" >&2; exit 1; }
    tbds+=("$tc/tbd/$stub.tbd")
done
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cflags=(-target armv7-apple-ios5.0 -mthumb -Os -ffreestanding -nostdlibinc -fno-stack-protector
        -fno-builtin -Wall -Wextra -Werror)
clang "${cflags[@]}" -c "$here/fslocate.c" -o "$tmp/fslocate.o"
clang -target armv7-apple-ios5.0 -c "$root/tools/guestprobe/start.S" -o "$tmp/start.o"
# corelocation is linked by name only: its classes are found at run time, so the load command must survive dead stripping
"$ld" -arch armv7 -platform_version ios 5.0 5.0 -Z -e start -dead_strip -headerpad 0x100 \
    -o "$tmp/linked" "$tmp/start.o" "$tmp/fslocate.o" \
    "${tbds[@]}"
"$alloc" -i "$tmp/linked" -a armv7 16384 -o "$tmp/allocated"
PYTHONPATH="$root/tools" "$root/.venv/bin/python" -m fourscore_tools.cli codesign "$tmp/allocated" \
    --identifier net.fourscore.fslocate --entitlement com.apple.locationd.simulation >&2
install -m 755 "$tmp/allocated" "$out"
echo "$out"
