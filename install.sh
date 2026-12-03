#!/bin/sh
#
# SQLParse installer.
#
#   curl -fsSL https://raw.githubusercontent.com/cmgoffena13/sqlparse/main/install.sh | sh
#
# Upgrade:   `sqlparse update`, or re-run this command
# Uninstall: `sqlparse uninstall`
#
# Environment:
#   SQLPARSE_BIN_DIR   install location (default: ~/.local/bin)
set -eu

REPO="cmgoffena13/sqlparse"
BIN_DIR="${SQLPARSE_BIN_DIR:-$HOME/.local/bin}"
BIN_NAME="sqlparse"

os="$(uname -s)"
arch="$(uname -m)"
case "$os" in
  Darwin) os="macos" ;;
  Linux) os="linux" ;;
  MINGW* | MSYS* | CYGWIN*)
    echo "sqlparse: on Windows, open PowerShell and run:" >&2
    echo "  irm https://raw.githubusercontent.com/$REPO/main/install.ps1 | iex" >&2
    exit 1
    ;;
  *)
    echo "sqlparse: unsupported OS '$os'." >&2
    exit 1
    ;;
esac
case "$arch" in
  arm64 | aarch64) arch="arm64" ;;
  x86_64 | amd64) arch="x86_64" ;;
  *)
    echo "sqlparse: unsupported architecture '$arch'." >&2
    exit 1
    ;;
esac
asset="sqlparse-${os}-${arch}.zip"
url="https://github.com/$REPO/releases/latest/download/$asset"

echo "Installing sqlparse ($os-$arch)..."
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fsSL "$url" -o "$tmp/$asset" || {
  echo "sqlparse: download failed: $url" >&2
  exit 1
}

mkdir -p "$BIN_DIR"
unzip -qo "$tmp/$asset" -d "$tmp"
[ -f "$tmp/$BIN_NAME" ] || {
  echo "sqlparse: zip did not contain $BIN_NAME" >&2
  exit 1
}
install -m 755 "$tmp/$BIN_NAME" "$BIN_DIR/$BIN_NAME"

echo "Installed $BIN_DIR/$BIN_NAME"

on_path=0
oldifs="$IFS"
IFS=:
for dir in $PATH; do
  [ -n "$dir" ] || continue
  if [ "$dir" = "$BIN_DIR" ]; then
    on_path=1
    break
  fi
done
IFS="$oldifs"

if [ "$on_path" -eq 0 ]; then
  echo ""
  echo "$BIN_DIR is not on your PATH. Add it:"
  echo "  export PATH=\"$BIN_DIR:\$PATH\""
fi

echo ""
echo "Done. Run: sqlparse install"
