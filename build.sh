#!/bin/bash
# Gera o executável em dist/.  Uso: ./build.sh windows   ou   ./build.sh linux
# O build para Windows roda Python para Windows no Wine, dentro do Docker.
set -euo pipefail

TARGET="${1:-}"
DIR="$(cd "$(dirname "$0")" && pwd)"
FFMPEG_URL="https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest"
DENO_URL="https://github.com/denoland/deno/releases/latest/download"
WINE_IMAGE="tobix/pywine:3.12"

fetch() {  # fetch <url base> <arquivo> <arquivo de checksums>: baixa e confere o SHA-256
    curl -fsSLO "$1/$2"
    curl -fsSL "$1/$3" -o sums
    expected="$(grep -F "$2" sums | grep -oiE '[0-9a-f]{64}' | head -1 || true)"
    [ -n "$expected" ] || expected="$(grep -oiE '[0-9a-f]{64}' sums | head -1)"
    echo "$expected  $2" | sha256sum -c --quiet -
}

vendor_binaries() {
    local out="$DIR/vendor/$TARGET" tmp
    [ -f "$out/ffmpeg$1" ] && [ -f "$out/deno$1" ] && return
    tmp="$(mktemp -d)"
    mkdir -p "$out"
    (
        cd "$tmp"
        if [ "$TARGET" = windows ]; then
            fetch "$FFMPEG_URL" ffmpeg-master-latest-win64-gpl.zip checksums.sha256
            unzip -joq ffmpeg-master-latest-win64-gpl.zip '*/bin/ffmpeg.exe' -d "$out"
            fetch "$DENO_URL" deno-x86_64-pc-windows-msvc.zip deno-x86_64-pc-windows-msvc.zip.sha256sum
            unzip -joq deno-x86_64-pc-windows-msvc.zip -d "$out"
        else
            fetch "$FFMPEG_URL" ffmpeg-master-latest-linux64-gpl.tar.xz checksums.sha256
            tar -xJf ffmpeg-master-latest-linux64-gpl.tar.xz -C "$out" --strip-components=2 --wildcards '*/bin/ffmpeg'
            fetch "$DENO_URL" deno-x86_64-unknown-linux-gnu.zip deno-x86_64-unknown-linux-gnu.zip.sha256sum
            unzip -joq deno-x86_64-unknown-linux-gnu.zip -d "$out"
        fi
    )
    rm -rf "$tmp"
}

cd "$DIR"
case "$TARGET" in
    linux)
        vendor_binaries ""
        [ -x venv/bin/pip ] || python3 -m venv venv
        venv/bin/pip install -q -r requirements.txt pyinstaller
        venv/bin/pyinstaller --noconfirm --clean --workpath build/linux Baixador.spec
        ;;
    windows)
        vendor_binaries ".exe"
        docker run --rm -v "$DIR":/src -w /src "$WINE_IMAGE" sh -c "
            wine python -m pip install -q -r requirements.txt pyinstaller &&
            wine python -m PyInstaller --noconfirm --clean --workpath build/windows Baixador.spec;
            status=\$?; chown -R $(id -u):$(id -g) build dist 2>/dev/null; exit \$status"
        ;;
    *)
        echo "Uso: $0 windows|linux" >&2
        exit 1
        ;;
esac
ls -lh dist/
