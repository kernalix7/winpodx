# Vendored AppImage Type 2 runtime

`runtime-x86_64` is the unmodified `continuous` release asset of
[AppImage/type2-runtime](https://github.com/AppImage/type2-runtime), built from
commit `fedfad51acc2860b2916a1eef32ba4a500ff31ef` (published 2026-10-19):

- SHA256 `617aa77314d57c8b8e4fae9c3f0b35af7b30d5529cb69e98f64f92510ed98a46`
- Includes the 0700 extraction-directory fix.
- Statically links musl 1.2.5, libfuse 3.15.0 (patched), squashfuse 0.5.2,
  zstd 1.5.6, zlib 1.3.2 and mimalloc 2.1.7 (Alpine 3.21).
- `LICENSE` is the upstream MIT license; the runtime's own binary also carries
  its dependency notices.

The upstream `continuous` release is a moving tag, so the binary is vendored
and verified by SHA256 in `.github/workflows/appimage-publish.yml` instead of
being downloaded. Source pins live in `provenance_pins.py` (`type2-runtime-src`)
and `provenance_runtime.py` (`RUNTIME_SOURCE_PINS`).

Static-dependency license texts are in `notices/`; corresponding-source and
relinking instructions with pinned source URLs + SHA256 are in `SOURCES.md`.
