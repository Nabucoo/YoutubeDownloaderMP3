# Receita do PyInstaller: gera um único executável, sem console, com tudo embutido.
import sys

from PyInstaller.utils.hooks import collect_all, collect_data_files

is_windows = sys.platform == "win32"
vendor = "vendor/windows" if is_windows else "vendor/linux"
exe_suffix = ".exe" if is_windows else ""

ejs_datas, ejs_binaries, ejs_hidden = collect_all("yt_dlp_ejs")

a = Analysis(
    ["downloader_mp3.py"],
    binaries=[
        (f"{vendor}/ffmpeg{exe_suffix}", "bin"),
        (f"{vendor}/deno{exe_suffix}", "bin"),
    ] + ejs_binaries,
    datas=[("assets/icon.png", "assets"), ("assets/icon.ico", "assets")]
    + collect_data_files("customtkinter")
    + ejs_datas,
    hiddenimports=ejs_hidden,
)
pyz = PYZ(a.pure)
# A extração do executável único leva alguns segundos; a splash mostra que ele abriu.
splash = Splash("assets/icon.png", binaries=a.binaries, datas=a.datas)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    splash,
    splash.binaries,
    name="Baixador",
    console=False,
    icon="assets/icon.ico",
    upx=False,
)
