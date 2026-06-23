#!/usr/bin/env bash
set -euo pipefail
REPO_URL="${FREEODWIKI_REPO:-https://github.com/SalviaSWC/FreeODwiki}"
SRC_DIR="${FREEODWIKI_SRC:-FreeODwiki}"
OUT_DIR="${FREEODWIKI_OUT:-output}"
EPUB_NAME="${FREEODWIKI_EPUB:-FreeODwiki.epub}"
command -v git >/dev/null || { echo "ERROR: git not found" >&2; exit 1; }
command -v python3 >/dev/null || { echo "ERROR: python3 not found" >&2; exit 1; }
if ! command -v pandoc >/dev/null 2>&1 && [ -z "${PANDOC:-}" ]; then
  echo "ERROR: pandoc not found. Install pandoc or set PANDOC=/path/to/pandoc" >&2
  exit 1
fi
mkdir -p "$OUT_DIR"
if [ ! -d "$SRC_DIR/.git" ]; then
  echo "==> Cloning $REPO_URL into $SRC_DIR"
  git clone --depth=1 "$REPO_URL" "$SRC_DIR"
else
  echo "==> Updating existing $SRC_DIR"
  git -C "$SRC_DIR" pull --ff-only
fi
export FREEODWIKI_SRC="$SRC_DIR"
export FREEODWIKI_OUT="$OUT_DIR"
export FREEODWIKI_EPUB="$EPUB_NAME"
export FREEODWIKI_BUILD_DIR="freeodwiki_build"
export FREEODWIKI_REPORT="FreeODwiki_build_report.md"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 "$SCRIPT_DIR/build_freeodwiki_epub.py"
echo "==> Done: $OUT_DIR/$EPUB_NAME"
echo "==> Report: $OUT_DIR/FreeODwiki_build_report.md"
