#!/bin/sh
# Scan the given files for secrets with gitleaks: the entry of the `gitleaks` pre-commit hook, which puts gitleaks on PATH.
# `gitleaks dir` takes one path and reads ignored files too, so the files are copied to a scratch tree.
set -eu
[ $# -gt 0 ] || exit 0
config="$PWD/.gitleaks.toml"
tree="$(mktemp -d)"
trap 'rm -rf "$tree"' EXIT
printf '%s\0' "$@" | tar --null -T - -cf - | tar -xf - -C "$tree"
cd "$tree"
if [ -f "$config" ]; then set -- --config "$config"; else set --; fi
gitleaks dir . --redact --verbose --no-banner "$@"
