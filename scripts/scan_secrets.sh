#!/usr/bin/env bash
# Scan for secrets with betterleaks.
#
#   scripts/scan_secrets.sh          staged diff only (pre-commit hook)
#   scripts/scan_secrets.sh --all    whole git history (run by hand / pre-push)
#
# Config and false-positive filters live in betterleaks.toml at the repo root.
set -euo pipefail

cd "$(dirname "$0")/.."

command -v betterleaks >/dev/null 2>&1 || {
    echo "betterleaks not installed: brew install betterleaks" >&2
    exit 1
}

CONFIG="betterleaks.toml"

if [ "${1:-}" = "--all" ]; then
    betterleaks --config "$CONFIG" git . --redact --no-banner --exit-code 1
    exit
fi

if [ "$#" -gt 0 ]; then
    echo "usage: $0 [--all]" >&2
    exit 2
fi

git diff --cached --no-ext-diff --no-textconv --no-color \
    --src-prefix=a/ --dst-prefix=b/ |
    betterleaks --config "$CONFIG" stdin --git-diff --redact --no-banner --exit-code 1
