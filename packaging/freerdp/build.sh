#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# See LICENSE in this recipe directory.
# Build a host-native client from pinned upstream sources. Never install system-wide.
set -euo pipefail
recipe=$(cd "$(dirname "$0")" && pwd)
version=3.34.1
source_hash=05a471d343984f5d0d0d6f7b568976100b63eb2b3ae23b9ff377f01a779e75be
# Upstream backports: SDL 3.4.22 event guard (FreeRDP master), then the WinPodX window fixes.
patches=("$recipe/$version-sdl-3.4.22-events.patch" "$recipe/$version-window-style-promotion.patch"
    "$recipe/$version-window-app-id-map.patch" "$recipe/$version-window-owner-refresh.patch"
    "$recipe/$version-window-app-id-retry.patch")
# Use FreeRDP's built-in Unicode support to avoid an ICU development dependency.
cmake_flags=(
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -DCMAKE_SKIP_RPATH=ON
    -DBUILD_SHARED_LIBS=OFF -DBUILD_TESTING=OFF -DBUILD_TESTING_INTERNAL=OFF
    -DWITH_CLIENT_SDL=ON -DWITH_CLIENT_SDL3=ON -DWITH_CLIENT_SDL2=OFF
    -DWITH_CLIENT_SDL_VERSIONED=ON -DWITH_WAYLAND=ON -DWITH_X11=OFF
    -DWITH_SERVER=OFF -DWITH_SAMPLE=OFF -DWITH_MANPAGES=OFF
    -DWITH_FFMPEG=ON -DWITH_PULSE=ON -DWITH_SDL_AUDIO=ON
    -DWITH_CUPS=ON -DWITH_OPENH264=OFF -DWITH_LTO=OFF
    -DWITH_UNICODE_BUILTIN=ON
)

# A client from c6121858 predates the provenance headers but has the same
# executable code. Only migrate it with that exact source, flags and diffs.
legacy_fingerprint=a0b7de5a7682e6c1216bfdaa73f89765fc0214d822ac9752f73a5b59fdaea37c
legacy_compatible() {
    local inputs
    inputs=$({
        printf '%s\n' "$source_hash" "${cmake_flags[@]}"
        awk 'FNR == 1 { body = 0 } index($0, "--- a/") == 1 { body = 1 } body' "${patches[@]}"
    } | sha256sum | cut -d' ' -f1)
    [[ "$inputs" == 3f41deab7751b33e232cf51da09ddd42821a71f8071dc65bac74fd66f34b67af ]]
}

modified_sources() {
    awk 'index($0, "+++ b/") == 1 { print substr($0, 7) }' "${patches[@]}" | LC_ALL=C sort -u
}

write_notice() {
    cat <<EOF
This managed WinPodX client was built locally from FreeRDP $version, modified
with the Apache-2.0 patches in https://github.com/kernalix7/winpodx/tree/main/packaging/freerdp.
Upstream source: https://github.com/FreeRDP/FreeRDP/tree/$version
Upstream archive SHA-256: $source_hash
The SDL event fix backports FreeRDP commit afaa5ee40d601be137da26370f5a8340bb5f0a07
by Armin Novak. The RemoteApp window patches are by WinPodX contributors.

Modified FreeRDP source files:
$1
EOF
}

prerequisites() {
    local tool
    for tool in cmake ninja cc c++ pkg-config git curl sha256sum tar gzip timeout wayland-scanner; do
        command -v "$tool" >/dev/null || return 1
    done
    pkg-config --atleast-version=3.4.0 sdl3 && \
        pkg-config --exists sdl3-ttf wayland-client openssl zlib libavcodec libavutil \
            libswresample libswscale libpulse libusb-1.0 fuse3 krb5 || return 1
    # Arch's libcups ships cups-config and headers without a cups.pc file.
    pkg-config --exists cups || command -v cups-config >/dev/null
}

usable() {
    local output
    output=$(SDL_VIDEODRIVER=dummy timeout 10 "$1/bin/sdl3-freerdp" /buildconfig 2>&1) || return 1
    [[ "$output" == *" $version"* && "$output" == *"WITH_CLIENT_SDL3=ON"* && "$output" == *"WITH_WAYLAND=ON"* ]]
}

if [[ ${1:-} == --check ]]; then
    prerequisites
    exit
fi

dest=${1:?usage: build.sh DEST [PREVIOUS_DEST]}
old=${2:-}
# Include the recipe and all patches so a changed backport rebuilds the client.
fingerprint=$(sha256sum "$recipe/build.sh" "${patches[@]}" | cut -d' ' -f1 | sha256sum | cut -d' ' -f1)
previous_fingerprint=
if [[ -n "$old" && -f "$old/recipe.sha256" ]]; then
    previous_fingerprint=$(<"$old/recipe.sha256")
fi
if { [[ "$previous_fingerprint" == "$fingerprint" ]] ||
     { [[ "$previous_fingerprint" == "$legacy_fingerprint" ]] && legacy_compatible; }; } && usable "$old"; then
    if [[ "$old" != "$dest" ]]; then
        mkdir -p "$dest"
        cp -a "$old/." "$dest/"
    fi
    if [[ "$previous_fingerprint" == "$legacy_fingerprint" ]]; then
        modified_files=$(modified_sources)
        write_notice "$modified_files" > "$dest/NOTICE"
        printf '%s\n' "$fingerprint" > "$dest/recipe.sha256"
    fi
    echo "Reusing patched FreeRDP $version"
    exit 0
fi
[[ ${3:-} != --reuse-only ]] || exit 1
prerequisites || { echo 'Patched FreeRDP requires SDL 3.4+ and native build dependencies.' >&2; exit 1; }

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
curl --fail --silent --show-error --location --retry 2 --max-time 180 \
    "https://codeload.github.com/FreeRDP/FreeRDP/tar.gz/refs/tags/$version" -o "$work/source.tar.gz"
printf '%s  %s\n' "$source_hash" "$work/source.tar.gz" | sha256sum -c -
tar -xf "$work/source.tar.gz" -C "$work"
src="$work/FreeRDP-$version"
for p in "${patches[@]}"; do
    git -C "$src" apply "$p"
done

# Mark every changed C++ source or header without replacing its upstream notice.
modified_files=$(modified_sources)
while IFS= read -r file; do
    {
        printf '%s\n\n' '/* Modified from upstream FreeRDP by the WinPodX managed client recipe. */'
        cat "$src/$file"
    } > "$work/marked-source"
    cat "$work/marked-source" > "$src/$file"
done <<< "$modified_files"

mkdir -p "$work/client/bin"
write_notice "$modified_files" > "$work/client/NOTICE"

cmake -S "$src" -B "$work/build" -G Ninja "${cmake_flags[@]}"
# A successful SDL build without the native Wayland glue is not sufficient.
grep -q -- '-DWITH_SDL_WAYLAND_NATIVE' "$work/build/compile_commands.json"
cmake --build "$work/build" --target sdl3-freerdp --parallel "${WINPODX_BUILD_JOBS:-4}"
install -m 755 "$work/build/client/SDL/SDL3/sdl3-freerdp" "$work/client/bin/sdl3-freerdp"
install -m 644 "$src/LICENSE" "$work/client/LICENSE"
printf '%s\n' "$fingerprint" > "$work/client/recipe.sha256"
usable "$work/client"
mkdir -p "$dest"
cp -a "$work/client/." "$dest/"
echo "Installed patched FreeRDP $version in $dest"
