# AppImage Type 2 runtime: notices and corresponding source

The AppImage embeds `runtime-x86_64`, the unmodified `continuous` release asset
of [AppImage/type2-runtime](https://github.com/AppImage/type2-runtime), built
from commit `fedfad51acc2860b2916a1eef32ba4a500ff31ef` (published 2026-10-19):

- SHA256 `617aa77314d57c8b8e4fae9c3f0b35af7b30d5529cb69e98f64f92510ed98a46`
- Includes the 0700 extraction-directory fix.
- Statically links musl 1.2.5, libfuse 3.15.0 (patched), squashfuse 0.5.2,
  zstd 1.5.6, zlib 1.3.2 and mimalloc 2.1.7 (Alpine 3.21).

The upstream `continuous` release is a moving tag, so the exact bytes are
published, together with their corresponding source archives, notices and
`SHA256SUMS`, as assets of the `appimage-runtime-fedfad51` release of this
repository. The workflow downloads that asset and verifies its SHA256. The
binary itself is not stored in the source tree or sdist.

This directory documents it: `LICENSE` (upstream MIT), `notices/` (static
dependency license texts) and `SOURCES.md` (relinking steps, source URLs and
SHA256). Pins live in `provenance_pins.py` and `provenance_runtime.py`.
