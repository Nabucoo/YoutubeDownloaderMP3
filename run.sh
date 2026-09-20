#!/bin/bash
# Executa o DownloaderMP3 usando o venv do projeto
DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$DIR/venv/bin/python" "$DIR/downloader_mp3.py" "$@"
