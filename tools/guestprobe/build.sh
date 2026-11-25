#!/usr/bin/env bash
# builds glprobe for the guest (armv7, ios 5) with host clang and the cctools-port ld64.
# toolchain and stubs live in ~/.cache/fourscore/toolchain (see docs/sgx535.md, guest probe).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
tc="${FOURSCORE_TOOLCHAIN:-$HOME/.cache/fourscore/toolchain}"
out="${1:-$here/glprobe}"
ld="$tc/bin/arm-apple-darwin11-ld"
[ -x "$ld" ] || { echo "build.sh: $ld missing, build cctools-port first" >&2; exit 1; }
for stub in libSystem.B.dylib libobjc.A.dylib OpenGLES; do
    [ -f "$tc/tbd/$stub.tbd" ] || { echo "build.sh: $tc/tbd/$stub.tbd missing (fourscore-tools dyld tbd)" >&2; exit 1; }
done
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cflags=(-target armv7-apple-ios5.0 -mthumb -Os -ffreestanding -nostdlibinc -fno-stack-protector
        -fno-builtin -Wall -Wextra -Werror)
clang "${cflags[@]}" -c "$here/glprobe.c" -o "$tmp/glprobe.o"
clang -target armv7-apple-ios5.0 -c "$here/start.S" -o "$tmp/start.o"
"$ld" -arch armv7 -platform_version ios 5.0 5.0 -Z -e start -dead_strip \
    -o "$out" "$tmp/start.o" "$tmp/glprobe.o" \
    "$tc/tbd/libSystem.B.dylib.tbd" "$tc/tbd/libobjc.A.dylib.tbd" "$tc/tbd/OpenGLES.tbd"
echo "$out"
