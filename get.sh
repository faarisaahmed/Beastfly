#!/bin/sh
# Install or update Beastfly. On a Mac or Linux, in Terminal:
#
#   curl -fsSL https://raw.githubusercontent.com/faarisaahmed/Beastfly/main/get.sh | sh
#
# Downloads the latest release into ~/.beastfly/app (replacing any older copy
# there) and runs its install.sh, which puts `beastfly` on your PATH. Your
# mods, profiles and settings live elsewhere and are never touched.
set -e

URL="https://github.com/faarisaahmed/Beastfly/releases/latest/download/beastfly.tar.gz"
DIR="$HOME/.beastfly/app"

if [ -d "$DIR/.git" ]; then
  echo "$DIR is a git clone - update it with: cd $DIR && git pull" >&2
  exit 1
fi

mkdir -p "$HOME/.beastfly"
TMP="$(mktemp -d "$HOME/.beastfly/.get.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

echo "Downloading Beastfly..."
if ! curl -fsSL "$URL" -o "$TMP/beastfly.tar.gz"; then
  echo "Download failed - check your internet connection and try again." >&2
  exit 1
fi
mkdir "$TMP/new"
tar xzf "$TMP/beastfly.tar.gz" -C "$TMP/new" --strip-components=1
if [ ! -f "$TMP/new/install.sh" ] || [ ! -d "$TMP/new/beastfly" ]; then
  echo "The download doesn't look like Beastfly - nothing was changed." >&2
  exit 1
fi

rm -rf "$DIR"
mv "$TMP/new" "$DIR"
sh "$DIR/install.sh"
