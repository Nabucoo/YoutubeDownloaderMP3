import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path
from tkinter import PhotoImage, TclError, filedialog

# Em executáveis sem console, stdout/stderr são None e o yt-dlp quebra ao escrever neles.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import customtkinter as ctk
import yt_dlp

APP_NAME = "Baixador"
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
PLATFORM_DIR = "windows" if sys.platform == "win32" else "linux"
# FFmpeg e Deno: dentro do executável em bin/; ao rodar pelo código, em vendor/<sistema>/.
BIN_DIR = BASE_DIR / "bin" if getattr(sys, "frozen", False) else BASE_DIR / "vendor" / PLATFORM_DIR
ICON_DIR = BASE_DIR / "assets"


def default_dir(*names: str) -> str:
    """Devolve a primeira pasta existente na home (os nomes mudam com o idioma do sistema)."""
    for name in names:
        path = Path.home() / name
        if path.is_dir():
            return str(path)
    return str(Path.home() / names[0])


FORMATS = {
    "mp3": {
        "title": "Música",
        "detail": "MP3 · 320 kbps",
        "action": "Baixar música",
        "dir": default_dir("Música", "Music"),
        "ydl": {
            "format": "bestaudio/best",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }
            ],
        },
    },
    "mp4": {
        "title": "Vídeo",
        "detail": "MP4 · até 1080p",
        "action": "Baixar vídeo",
        "dir": default_dir("Vídeos", "Videos"),
        "ydl": {
            # Prefere H.264 + AAC, que abrem em qualquer player, mesmo sem codecs extras.
            "format": (
                "bv*[vcodec^=avc1][height<=1080]+ba[ext=m4a]"
                "/b[ext=mp4][height<=1080]"
                "/bv*[height<=1080]+ba"
                "/b"
            ),
            "merge_output_format": "mp4",
        },
    },
}

POSTPROCESSOR_LABELS = {
    "ExtractAudio": "Convertendo para MP3…",
    "Merger": "Juntando vídeo e áudio…",
}


def progress_stage(info: dict, merging: bool) -> tuple[float, float, str]:
    """Mapeia o stream atual para um trecho da barra, já que vídeo e áudio baixam separados."""
    has_video = info.get("vcodec") not in (None, "none")
    has_audio = info.get("acodec") not in (None, "none")
    if has_video and not has_audio:
        return 0, 90, "Baixando o vídeo…"
    if has_audio and not has_video and merging:
        return 90, 100, "Baixando o áudio…"
    return 0, 100, "Baixando…"


# None = clientes padrão do yt-dlp; os seguintes só entram depois de um erro 403.
RETRY_CLIENTS = (None, "visionos", "tv_samsung")


def is_forbidden(exc: Exception) -> bool:
    text = str(exc)
    return "HTTP Error 403" in text or "403: Forbidden" in text


def friendly_error(exc: Exception) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR:", "").strip()
    lowered = text.lower()
    if is_forbidden(exc):
        return (
            "O YouTube recusou o download (erro 403). Tente de novo daqui a alguns "
            "minutos; se continuar, o app precisa ser atualizado."
        )
    if "unsupported url" in lowered or "not a valid url" in lowered:
        return "Esse link não parece ser de um vídeo. Confira e tente de novo."
    if "private video" in lowered or "video unavailable" in lowered:
        return "Esse vídeo é privado ou não está mais disponível."
    if "sign in" in lowered:
        return "O YouTube pediu login para esse vídeo, então não dá para baixar."
    if "getaddrinfo" in lowered or "timed out" in lowered or "connection" in lowered:
        return "Não consegui conectar. Verifique sua internet e tente de novo."
    if isinstance(exc, PermissionError) or "permission denied" in lowered:
        return "Não tenho permissão para salvar nessa pasta. Escolha outra."
    return f"Não deu para baixar: {text[:160]}"


def download_media(url: str, fmt: str, output_dir: str, events: queue.Queue) -> None:
    """Roda em uma thread separada e conversa com a interface somente pela fila de eventos."""
    best = {"pct": 0.0}
    merging = fmt == "mp4"

    def report(pct: float, message: str) -> None:
        best["pct"] = max(best["pct"], pct)
        events.put(("progress", best["pct"], message))

    def progress_hook(d: dict) -> None:
        if d["status"] != "downloading":
            return
        start, end, label = progress_stage(d.get("info_dict") or {}, merging)
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        if total:
            pct = start + (end - start) * min(d.get("downloaded_bytes", 0) / total, 1)
            report(pct, f"{label} {pct:.0f}%")
        else:
            report(start, label)

    def postprocessor_hook(d: dict) -> None:
        label = POSTPROCESSOR_LABELS.get(d.get("postprocessor"))
        if d["status"] == "started" and label:
            report(100, label)

    options = {
        **FORMATS[fmt]["ydl"],
        "outtmpl": os.path.join(output_dir, "%(title).150B.%(ext)s"),
        "noplaylist": True,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    if BIN_DIR.is_dir():
        options["ffmpeg_location"] = str(BIN_DIR)
        deno = BIN_DIR / ("deno.exe" if sys.platform == "win32" else "deno")
        options["js_runtimes"] = {"deno": {"path": str(deno)}}

    try:
        os.makedirs(output_dir, exist_ok=True)
    except OSError as exc:
        events.put(("error", friendly_error(exc)))
        return

    # O YouTube às vezes recusa (403) as URLs entregues a um cliente. Nesse caso buscamos
    # URLs novas, sem cache, fixando um cliente por vez: hoje são os que trazem todos os formatos.
    for attempt, client in enumerate(RETRY_CLIENTS):
        attempt_options = dict(options)
        if client:
            attempt_options["extractor_args"] = {"youtube": {"player_client": [client]}}
            attempt_options["cachedir"] = False
            report(best["pct"], "O YouTube recusou, tentando de outro jeito…")
        try:
            with yt_dlp.YoutubeDL(attempt_options) as ydl:
                info = ydl.extract_info(url, download=True)
            events.put(("done", info.get("title", "arquivo"), output_dir))
            return
        except Exception as exc:
            if not is_forbidden(exc) or attempt == len(RETRY_CLIENTS) - 1:
                events.put(("error", friendly_error(exc)))
                return


def open_folder(path: str) -> None:
    if sys.platform == "win32":
        os.startfile(path)
        return
    # O PyInstaller altera LD_LIBRARY_PATH, o que quebra programas externos do sistema.
    env = dict(os.environ)
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    env.pop("LD_LIBRARY_PATH", None)
    if original:
        env["LD_LIBRARY_PATH"] = original
    subprocess.Popen(["xdg-open", path], env=env)


# ─── Interface gráfica ───────────────────────────────────────────────────────

FONT = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"

BG = "#F5EFE6"
SURFACE = "#FFFBF5"
BORDER = "#DFD3C3"
INK = "#2A211B"
MUTED = "#6B5F54"
ACCENT = "#C8430C"
ACCENT_HOVER = "#A83708"
ACCENT_TINT = "#FBE6DA"
DISABLED = "#D8CCBC"
SUCCESS = "#23693F"
ERROR = "#A61B12"


def font(size: int, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT, size=size, weight=weight)


class FormatCard(ctk.CTkFrame):
    """Cartão clicável para escolher entre música e vídeo."""

    def __init__(self, master, title: str, detail: str, command):
        super().__init__(master, corner_radius=14, border_width=2, height=78, cursor="hand2")
        self.pack_propagate(False)
        self.lbl_title = ctk.CTkLabel(self, text=title, font=font(17, "bold"), text_color=INK)
        self.lbl_title.pack(anchor="w", padx=18, pady=(12, 0))
        self.lbl_detail = ctk.CTkLabel(self, text=detail, font=font(12), text_color=MUTED)
        self.lbl_detail.pack(anchor="w", padx=18)
        for widget in (self, self.lbl_title, self.lbl_detail):
            widget.bind("<Button-1>", lambda _: command())

    def set_selected(self, selected: bool) -> None:
        self.configure(
            fg_color=ACCENT_TINT if selected else SURFACE,
            border_color=ACCENT if selected else BORDER,
        )
        self.lbl_title.configure(text_color=ACCENT_HOVER if selected else INK)


class App(ctk.CTk):
    WIDTH = 500
    HEIGHT = 590

    def __init__(self):
        ctk.set_appearance_mode("light")
        super().__init__(fg_color=BG)
        self.title(APP_NAME)
        self.resizable(False, False)
        self._set_icon()

        self.fmt = "mp3"
        self.output_dirs = {key: value["dir"] for key, value in FORMATS.items()}
        self.events: queue.Queue = queue.Queue()
        self.last_dir = None

        self._build_ui()
        self._select_format("mp3")
        self._center_window()
        self.after(100, self._drain_events)

    def _set_icon(self) -> None:
        try:
            if sys.platform == "win32":
                self.iconbitmap(str(ICON_DIR / "icon.ico"))
            else:
                self._icon = PhotoImage(file=str(ICON_DIR / "icon.png"))
                self.iconphoto(True, self._icon)
        except TclError:
            pass

    def _center_window(self) -> None:
        x = (self.winfo_screenwidth() - self.WIDTH) // 2
        y = max((self.winfo_screenheight() - self.HEIGHT) // 2, 0)
        self.geometry(f"{self.WIDTH}x{self.HEIGHT}+{x}+{y}")

    # ── Construção da UI ──────────────────────────────────────────────────

    def _build_ui(self) -> None:
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=28, pady=24)

        ctk.CTkLabel(body, text=APP_NAME, font=font(30, "bold"), text_color=INK).pack(anchor="w")
        ctk.CTkLabel(
            body, text="Cole o link, escolha o formato e pronto.",
            font=font(13), text_color=MUTED,
        ).pack(anchor="w", pady=(0, 18))

        self._section_label(body, "Link do vídeo")
        link_row = ctk.CTkFrame(body, fg_color="transparent")
        link_row.pack(fill="x", pady=(6, 16))
        self.entry_url = ctk.CTkEntry(
            link_row, height=44, corner_radius=10, border_width=2, font=font(13),
            fg_color=SURFACE, border_color=BORDER, text_color=INK,
            placeholder_text="https://www.youtube.com/watch?v=…",
            placeholder_text_color=MUTED,
        )
        self.entry_url.pack(side="left", fill="x", expand=True)
        self.entry_url.bind("<Return>", lambda _: self._on_download())
        self._secondary_button(link_row, "Colar", self._paste).pack(side="left", padx=(8, 0))

        self._section_label(body, "Formato")
        cards = ctk.CTkFrame(body, fg_color="transparent")
        cards.pack(fill="x", pady=(6, 16))
        cards.columnconfigure((0, 1), weight=1, uniform="cards")
        self.cards = {}
        for column, (key, value) in enumerate(FORMATS.items()):
            card = FormatCard(
                cards, value["title"], value["detail"],
                lambda selected=key: self._select_format(selected),
            )
            card.grid(row=0, column=column, sticky="ew", padx=(0, 6) if column == 0 else (6, 0))
            self.cards[key] = card

        self._section_label(body, "Salvar em")
        dir_row = ctk.CTkFrame(body, fg_color="transparent")
        dir_row.pack(fill="x", pady=(6, 20))
        self.lbl_dir = ctk.CTkLabel(
            dir_row, text="", height=44, corner_radius=10, font=font(12),
            fg_color=SURFACE, text_color=MUTED, anchor="w", padx=12,
        )
        self.lbl_dir.pack(side="left", fill="x", expand=True)
        self._secondary_button(dir_row, "Alterar", self._choose_dir).pack(side="left", padx=(8, 0))

        self.btn_download = ctk.CTkButton(
            body, text="", height=52, corner_radius=12, font=font(16, "bold"),
            fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color="#FFFFFF",
            text_color_disabled="#FFFFFF", command=self._on_download,
        )
        self.btn_download.pack(fill="x")

        # Altura fixa para a janela não pular quando a barra ou o resultado aparecem.
        status = ctk.CTkFrame(body, fg_color="transparent", height=62)
        status.pack(fill="x", pady=(14, 0))
        status.pack_propagate(False)
        self.progress = ctk.CTkProgressBar(
            status, height=8, corner_radius=4, fg_color=DISABLED, progress_color=ACCENT,
        )
        self.result_row = ctk.CTkFrame(status, fg_color="transparent")
        self.lbl_status = ctk.CTkLabel(
            self.result_row, text="", font=font(12), text_color=MUTED,
            anchor="w", justify="left", wraplength=320,
        )
        self.lbl_status.pack(side="left", fill="x", expand=True)
        self.btn_open = self._secondary_button(self.result_row, "Abrir pasta", self._open_last_dir)
        self.result_row.pack(side="bottom", fill="x")

    def _section_label(self, master, text: str) -> None:
        ctk.CTkLabel(master, text=text, font=font(12, "bold"), text_color=INK).pack(anchor="w")

    def _secondary_button(self, master, text: str, command) -> ctk.CTkButton:
        return ctk.CTkButton(
            master, text=text, width=84, height=44, corner_radius=10, font=font(12, "bold"),
            fg_color=SURFACE, hover_color=ACCENT_TINT, text_color=INK,
            border_width=2, border_color=BORDER, command=command,
        )

    # ── Ações ─────────────────────────────────────────────────────────────

    def _select_format(self, fmt: str) -> None:
        self.fmt = fmt
        for key, card in self.cards.items():
            card.set_selected(key == fmt)
        self.btn_download.configure(text=FORMATS[fmt]["action"])
        self._show_dir()

    def _show_dir(self) -> None:
        path = self.output_dirs[self.fmt]
        self.lbl_dir.configure(text=path if len(path) <= 44 else f"…{path[-43:]}")

    def _paste(self) -> None:
        try:
            text = self.clipboard_get().strip()
        except TclError:
            return
        self.entry_url.delete(0, "end")
        self.entry_url.insert(0, text)

    def _choose_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.output_dirs[self.fmt])
        if chosen:
            self.output_dirs[self.fmt] = chosen
            self._show_dir()

    def _open_last_dir(self) -> None:
        if self.last_dir:
            open_folder(self.last_dir)

    def _set_status(self, text: str, color: str = MUTED) -> None:
        self.lbl_status.configure(text=text, text_color=color)

    # ── Download ──────────────────────────────────────────────────────────

    def _on_download(self) -> None:
        if self.btn_download.cget("state") == "disabled":
            return
        url = self.entry_url.get().strip()
        if not url:
            self._set_status("Cole o link do vídeo primeiro.", ERROR)
            self.btn_open.pack_forget()
            return

        self.btn_download.configure(state="disabled", text="Baixando…", fg_color=ACCENT_HOVER)
        self.btn_open.pack_forget()
        self.progress.set(0)
        self.progress.pack(fill="x", side="top", pady=(0, 6))
        self._set_status("Buscando o vídeo…")
        threading.Thread(
            target=download_media,
            args=(url, self.fmt, self.output_dirs[self.fmt], self.events),
            daemon=True,
        ).start()

    def _drain_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    self.progress.set(event[1] / 100)
                    self._set_status(event[2])
                elif event[0] == "done":
                    self._finish_success(event[1], event[2])
                else:
                    self._finish_error(event[1])
        except queue.Empty:
            pass
        self.after(100, self._drain_events)

    def _reset_controls(self) -> None:
        self.progress.pack_forget()
        self.btn_download.configure(
            state="normal", text=FORMATS[self.fmt]["action"], fg_color=ACCENT,
        )

    def _finish_success(self, title: str, output_dir: str) -> None:
        self._reset_controls()
        self.last_dir = output_dir
        short = title if len(title) <= 70 else f"{title[:69]}…"
        self._set_status(f"Pronto! “{short}”", SUCCESS)
        self.btn_open.pack(side="right", padx=(10, 0))
        self.entry_url.delete(0, "end")

    def _finish_error(self, message: str) -> None:
        self._reset_controls()
        self._set_status(message, ERROR)


# ─── Ponto de entrada ────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = App()
    try:
        import pyi_splash  # só existe dentro do executável

        pyi_splash.close()
    except ImportError:
        pass
    app.mainloop()
