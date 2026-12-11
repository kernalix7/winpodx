# Dockur progress fixture

The two `msg-v6.06-59f8bed1-*.html` files reproduce the exact `/msg.html` bytes
written by Dockur v6.06's `qemux/qemu:7.50` base scripts. The shipped
`utils.sh` HTML helper wraps a message ending in `...` with
`<p class="loading">`; `finish.sh` sends a bare non-loading message through
the same helper. Both sample hashes were verified by running that helper
in the exact pinned image without guest storage. `record.json`
binds both samples and their source URLs to the shipped `DOCKUR_IMAGE_PIN`.
Tests never start a container or contact localhost.

When the image pin changes, verify the new Dockur Dockerfile's base image and
refresh these source-derived samples. A manual runtime capture, when available,
must use an isolated disposable container on a random loopback port with no user
storage; it must never run in pytest or CI.
