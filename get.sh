#!/bin/sh
# Install or update Beastfly. On a Mac or Linux, in Terminal:
#
#   curl -fsSL https://raw.githubusercontent.com/faarisaahmed/Beastfly/main/get.sh | sh
#
# Downloads the latest release into ~/.beastfly/app (replacing any older copy
# there) and runs its install.sh, which puts `beastfly` on your PATH. Your
# mods, profiles and settings live elsewhere and are never touched.
#
# Beastfly is written in Python. If this machine has no usable Python 3.8+,
# a private copy is downloaded into ~/.beastfly/python for Beastfly alone -
# nothing is installed system-wide and nothing else uses it.
set -e

# BEASTFLY_TARBALL lets CI install a build that hasn't been released yet.
URL="${BEASTFLY_TARBALL:-https://github.com/faarisaahmed/Beastfly/releases/latest/download/beastfly.tar.gz}"
ROOT="$HOME/.beastfly"
DIR="$ROOT/app"
PRIVATE="$ROOT/python"

# The private Python: python-build-standalone, pinned to one build and checked
# against its published SHA-256 so the download can't be swapped.
PBS_TAG="20261208"
PBS_VERSION="3.12.16"

say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }

works() {
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1
}

system_python() {
  for candidate in python3 python; do
    found="$(command -v "$candidate" 2>/dev/null)" || continue
    # On a Mac, /usr/bin/python3 is a placeholder until Apple's developer
    # tools are installed, and running it pops up an install dialog. Don't.
    if [ "$(uname -s)" = "Darwin" ] && [ "$found" = "/usr/bin/python3" ] \
        && ! xcode-select -p >/dev/null 2>&1; then
      continue
    fi
    if works "$found"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

sha256() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d' ' -f1
  else
    sha256sum "$1" | cut -d' ' -f1
  fi
}

private_python() {
  case "$(uname -s)" in
    Darwin)
      if [ "$(sysctl -n hw.optional.arm64 2>/dev/null)" = "1" ]; then
        target="aarch64-apple-darwin"
        sum="141b69743c3d14686cce46e5264152f8f906ae31d41b2d8e2987542606ce24c9"
      else
        target="x86_64-apple-darwin"
        sum="238b575ca849fbe0e74be01a52a52ea3585b807712063bea10a3190b77d90bc2"
      fi ;;
    Linux)
      case "$(uname -m)" in
        x86_64|amd64)
          target="x86_64-unknown-linux-gnu"
          sum="540c6895268822c90e4e285ce22badfce6846c3b36cf8aef62be97cd081a6b0b" ;;
        aarch64|arm64)
          target="aarch64-unknown-linux-gnu"
          sum="ea457787dd6b1e2eb9eb942b7a81a61a2e55c69b61cc0e7f66a36402235ba720" ;;
        *) return 1 ;;
      esac ;;
    *) return 1 ;;
  esac
  name="cpython-$PBS_VERSION%2B$PBS_TAG-$target-install_only_stripped.tar.gz"
  say "No Python found - downloading a private copy for Beastfly (about 20 MB)..."
  curl -fsSL "https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_TAG/$name" \
    -o "$TMP/python.tar.gz" || return 1
  [ "$(sha256 "$TMP/python.tar.gz")" = "$sum" ] || die "The Python download didn't match its checksum - nothing was changed."
  mkdir "$TMP/py"
  tar xzf "$TMP/python.tar.gz" -C "$TMP/py"
  works "$TMP/py/python/bin/python3" || return 1
  rm -rf "$PRIVATE"
  mv "$TMP/py/python" "$PRIVATE"
}

if [ -d "$DIR/.git" ]; then
  die "$DIR is a git clone - update it with: cd $DIR && git pull"
fi

mkdir -p "$ROOT"
TMP="$(mktemp -d "$ROOT/.get.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

# Which Python runs Beastfly: the private one if an earlier install set it
# up, else the system's, else a fresh private one.
PYTHON=""
if works "$PRIVATE/bin/python3"; then
  PYTHON="$PRIVATE/bin/python3"
elif [ -z "$BEASTFLY_PRIVATE_PYTHON" ] && PYTHON="$(system_python)"; then
  :
elif private_python; then
  PYTHON="$PRIVATE/bin/python3"
else
  die "Beastfly needs Python 3.8 or newer, and this system isn't one a private copy can be downloaded for. Install Python, then run this again."
fi

say "Downloading Beastfly..."
curl -fsSL "$URL" -o "$TMP/beastfly.tar.gz" \
  || die "Download failed - check your internet connection and try again."
mkdir "$TMP/new"
tar xzf "$TMP/beastfly.tar.gz" -C "$TMP/new" --strip-components=1
if [ ! -f "$TMP/new/install.sh" ] || [ ! -d "$TMP/new/beastfly" ]; then
  die "The download doesn't look like Beastfly - nothing was changed."
fi

rm -rf "$DIR"
mv "$TMP/new" "$DIR"
BEASTFLY_PYTHON="$PYTHON" sh "$DIR/install.sh"
