# Corresponding source and relinking notes for `runtime-x86_64`

`runtime-x86_64` is a statically linked binary (musl libc, libfuse, squashfuse,
zstd, zlib, mimalloc) under the licenses in `notices/` (and `LICENSE` for the
runtime itself). It is vendored unmodified from upstream commit
`fedfad51acc2860b2916a1eef32ba4a500ff31ef`. To relink or rebuild
(libfuse is LGPL; see `notices/libfuse/`):

1. Fetch the sources below and verify the SHA256 values.
2. Apply `patches/libfuse/mount.c.diff` from the type2-runtime archive to libfuse.
3. Build static libfuse and squashfuse with `scripts/common/install-dependencies.sh`
   in an Alpine 3.21 environment (`scripts/docker/Dockerfile`).
4. Rebuild `src/runtime` with its Makefile and replace `runtime-x86_64`
   (update the SHA256 in `provenance_pins.py` and the workflow).

Versions of zlib, zstd, libfuse and squashfuse are observed in the binary;
musl 1.2.5 and mimalloc 2.1.7 are reconstructed from Alpine 3.21 package
records. Upstream did not publish an exact apk lock, so this is a
reconstruction, not proof of a byte-identical static dependency closure.
The pinned source archives are also mirrored into the release source bundle
(`winpodx-appimage-sources.tar.gz`).

| Component | Version | Source URL | SHA256 |
| --- | --- | --- | --- |
| type2-runtime-src | continuous@fedfad51acc2860b2916a1eef32ba4a500ff31ef | https://github.com/AppImage/type2-runtime/archive/fedfad51acc2860b2916a1eef32ba4a500ff31ef.tar.gz | `e27ea3c837e9c660e1a9a2993b673ae93bbb53077330efba8654031e302d4e8e` |
| libfuse-runtime-src | 3.15.0 | https://github.com/libfuse/libfuse/releases/download/fuse-3.15.0/fuse-3.15.0.tar.xz | `70589cfd5e1cff7ccd6ac91c86c01be340b227285c5e200baa284e401eea2ca0` |
| squashfuse-runtime-src | 0.5.2 | https://github.com/vasi/squashfuse/archive/0.5.2.tar.gz | `db0238c5981dabbd80ee09ae15387f390091668ca060a7bc38047912491443d3` |
| alpine-aports | 8f01bd5af18e4f66b7df105bdd7cab10de2ee1fa | https://codeload.github.com/alpinelinux/aports/tar.gz/8f01bd5af18e4f66b7df105bdd7cab10de2ee1fa | `c466ec757fe4779c4912c05a9d6312ce6c2cbd951df513b32dfc4be9bac3c059` |
| musl | 1.2.5 | https://musl.libc.org/releases/musl-1.2.5.tar.gz | `a9a118bbe84d8764da0ea0d28b3ab3fae8477fc7e4085d90102b8596fc7c75e4` |
| zstd | 1.5.6 | https://github.com/facebook/zstd/archive/v1.5.6.tar.gz | `30f35f71c1203369dc979ecde0400ffea93c27391bfd2ac5a9715d2173d92ff7` |
| zlib | 1.3.2 | https://zlib.net/fossils/zlib-1.3.2.tar.gz | `bb329a0a2cd0274d05519d61c667c062e06990d72e125ee2dfa8de64f0119d16` |
| mimalloc | 2.1.7 | https://github.com/microsoft/mimalloc/archive/v2.1.7/mimalloc-2.1.7.tar.gz | `0eed39319f139afde8515010ff59baf24de9e47ea316a315398e8027d198202d` |
