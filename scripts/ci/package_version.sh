#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Validate the source tag before using its version in package metadata.
set -euo pipefail

rpm=false
if [[ ${1:-} == --rpm ]]; then
    rpm=true
    shift
fi

if [[ $# -ne 1 || ! $1 =~ ^v[0-9]+(\.[0-9]+){2,}(-?(rc|alpha|beta)[0-9]+|-RTM[0-9]+)?$ ]]; then
    printf 'Expected a version tag (e.g. v0.13.0 or v0.13.0rc1)\n' >&2
    exit 2
fi

version=${1#v}
# Drop the historical gate marker, not the prerelease suffix.
version=${version%-RTM*}
version=${version/-/}
if [[ $rpm == true && $version =~ ^([0-9.]+)((rc|alpha|beta)[0-9]+)$ ]]; then
    version="${BASH_REMATCH[1]}~${BASH_REMATCH[2]}"
fi
printf '%s\n' "$version"
