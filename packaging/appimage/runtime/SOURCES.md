# Corresponding source and relinking notes for `runtime-x86_64`

`runtime-x86_64` (SHA256 `617aa77314d57c8b8e4fae9c3f0b35af7b30d5529cb69e98f64f92510ed98a46`)
is the unmodified AppImage Type 2 runtime built upstream from
`fedfad51acc2860b2916a1eef32ba4a500ff31ef`. It is statically linked
against musl libc, libfuse (LGPL), squashfuse, zstd, zlib and mimalloc; their
license texts are in `notices/` (also published as `runtime-notices.tar.gz`) and
the runtime's own MIT license is `LICENSE`.

The exact binary, its `.debug` file, every source archive listed below, the
notices and `SHA256SUMS` are assets of the `appimage-runtime-fedfad51` release:
`https://github.com/kernalix7/winpodx/releases/download/appimage-runtime-fedfad51/`.

## Relinking / rebuilding with a modified library

1. Download the sources below and verify the SHA256 values (`SHA256SUMS`).
2. Start an Alpine 3.21 environment with the packages from
   `scripts/docker/Dockerfile` of the type2-runtime archive.
3. Build **your** libfuse tree (for the original: unpack libfuse 3.15.0 and apply
   `patches/libfuse/mount.c.diff` from the type2-runtime archive; for a modified
   tree, make sure your changes include that patch):
   `mkdir build && cd build && meson setup --prefix=/usr .. &&
   meson configure --default-library static && ninja install`
   (use `CFLAGS="-ffile-prefix-map=<tmpdir>=."` as `scripts/common/install-dependencies.sh` does).
   Build and install squashfuse 0.5.2 the same way
   (`./autogen.sh && ./configure LDFLAGS=-static && make && make install`, then install
   its headers to `/usr/local/include/squashfuse`) with
   `CFLAGS="-ffunction-sections -fdata-sections -Os"`.
4. In the type2-runtime archive, run `bash scripts/build-runtime.sh` and use
   `out/runtime-x86_64`, or finalize the runtime manually in `src/runtime`:

   ```bash
   make runtime
   objcopy --only-keep-debug runtime runtime-x86_64.debug
   strip --strip-debug --strip-unneeded runtime
   mv runtime runtime-x86_64
   objcopy --add-gnu-debuglink runtime-x86_64.debug runtime-x86_64
   printf 'AI\002' | dd of=runtime-x86_64 bs=1 count=3 seek=8 conv=notrunc
   ```

5. Pass the finalized `runtime-x86_64` to `appimagetool --runtime-file` to
   produce an AppImage with your library. To use the modified runtime in CI,
   publish it with its corresponding sources and update both the runtime
   download URL and SHA256 in `provenance_pins.py` and the workflow.

Versions of zlib, zstd, libfuse and squashfuse are observed in the binary;
musl 1.2.5 and mimalloc 2.1.7 are reconstructed from Alpine 3.21 package
records (aports commit below). Upstream did not publish an exact apk lock, so
this is a reconstruction, not proof of a byte-identical static dependency
closure.

| Component | Version | Release asset | Upstream source URL | SHA256 |
| --- | --- | --- | --- | --- |
| type2-runtime-src | continuous@fedfad51acc2860b2916a1eef32ba4a500ff31ef | `type2-runtime-fedfad51.tar.gz` | https://github.com/AppImage/type2-runtime/archive/fedfad51acc2860b2916a1eef32ba4a500ff31ef.tar.gz | `e27ea3c837e9c660e1a9a2993b673ae93bbb53077330efba8654031e302d4e8e` |
| libfuse-runtime-src | 3.15.0 | `libfuse-3.15.0.tar.xz` | https://github.com/libfuse/libfuse/releases/download/fuse-3.15.0/fuse-3.15.0.tar.xz | `70589cfd5e1cff7ccd6ac91c86c01be340b227285c5e200baa284e401eea2ca0` |
| squashfuse-runtime-src | 0.5.2 | `squashfuse-0.5.2.tar.gz` | https://github.com/vasi/squashfuse/archive/0.5.2.tar.gz | `db0238c5981dabbd80ee09ae15387f390091668ca060a7bc38047912491443d3` |
| alpine-aports | 8f01bd5af18e4f66b7df105bdd7cab10de2ee1fa | `alpine-aports-8f01bd5a.tar.gz` | https://codeload.github.com/alpinelinux/aports/tar.gz/8f01bd5af18e4f66b7df105bdd7cab10de2ee1fa | `c466ec757fe4779c4912c05a9d6312ce6c2cbd951df513b32dfc4be9bac3c059` |
| musl | 1.2.5 | `musl-1.2.5.tar.gz` | https://musl.libc.org/releases/musl-1.2.5.tar.gz | `a9a118bbe84d8764da0ea0d28b3ab3fae8477fc7e4085d90102b8596fc7c75e4` |
| zstd | 1.5.6 | `zstd-1.5.6.tar.gz` | https://github.com/facebook/zstd/archive/v1.5.6.tar.gz | `30f35f71c1203369dc979ecde0400ffea93c27391bfd2ac5a9715d2173d92ff7` |
| zlib | 1.3.2 | `zlib-1.3.2.tar.gz` | https://zlib.net/fossils/zlib-1.3.2.tar.gz | `bb329a0a2cd0274d05519d61c667c062e06990d72e125ee2dfa8de64f0119d16` |
| mimalloc | 2.1.7 | `mimalloc-2.1.7.tar.gz` | https://github.com/microsoft/mimalloc/archive/v2.1.7/mimalloc-2.1.7.tar.gz | `0eed39319f139afde8515010ff59baf24de9e47ea316a315398e8027d198202d` |
