#!/bin/sh
# Export the skill at a commit (default HEAD) into a self-contained folder for .claude/skills/pid/:
#   dev/build-skill.sh [REV] [OUT]
set -eu
REV=${1:-HEAD}
OUT=${2:-build/pid}
REPO=$(git -C "$(dirname -- "$0")" rev-parse --show-toplevel)
SHA=$(git -C "$REPO" rev-parse --short "$REV")
TMP=$(mktemp -d "${OUT%/*}.tmp.XXXXXX" 2>/dev/null || { mkdir -p "${OUT%/*}"; mktemp -d "${OUT%/*}.tmp.XXXXXX"; })
git -C "$REPO" archive "$REV" LICENSE SKILL.md pid pyproject.toml uv.lock src docs | tar -x -C "$TMP"
printf '{"repo": "openskill", "rev": "%s"}\n' "$SHA" > "$TMP/BUILD.json"
uv sync --quiet --frozen --project "$TMP" >/dev/null
rm -rf "$TMP/.venv"
rm -rf "$OUT"
mkdir -p "${OUT%/*}"
mv "$TMP" "$OUT"
echo "$OUT ($SHA)"
