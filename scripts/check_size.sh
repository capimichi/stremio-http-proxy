#!/usr/bin/env bash
# Size / complexity gate (ratchet, measured 2027-01-01, see baseline.md).
#   scripts/check_size.sh
# Tools: ruff (C901/PLR limits in pyproject.toml), vulture (dead code,
# whitelist = known findings), lizard (length/complexity, via pipx), jscpd
# (duplication, via npx).
set -euo pipefail

cd "$(dirname "$0")/.."

FAIL=0

echo "== ruff (lint + complexity ratchet)"
ruff check . || FAIL=1

echo "== vulture (dead code, min confidence 80)"
vulture stremio_http_proxy vulture_whitelist.py --min-confidence 80 || FAIL=1

echo "== lizard (function length / CCN / params ratchet)"
# Current worst: _init_bindings 218 lines, rank_torrent_files CCN 55,
# TorrentDownloadService.__init__ 16 params. Targets: 60 / 12 / 5.
pipx run lizard stremio_http_proxy tests -l python -C 55 -L 218 -a 16 -i 0 -w || FAIL=1

echo "== jscpd (duplication <= 3%)"
npx --yes jscpd@4.1.1 . --config .jscpd.json --silent || FAIL=1

exit "$FAIL"
