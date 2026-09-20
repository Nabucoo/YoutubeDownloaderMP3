import os
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path

try:
    import yt_dlp
except ImportError:
    raise SystemExit(
        "yt-dlp não encontrado. Instale com:  pip install yt-dlp"
    )

#caminho de instalação padrão
DEFAULT_OUTPUT_DIR = str(Path.home() / "Música")


def download_audio(url: str, output_dir: str, progress_callback, done_callback):

    def _progress_hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            if total > 0:
                pct = downloaded / total * 100
                progress_callback(pct, f"Baixando… {pct:.1f}%")
            else:
                progress_callback(-1, "Baixando…")
        elif d["status"] == "finished":
            progress_callback(100, "Convertendo para MP3…")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(output_dir, "%(title)s.%(ext)s"),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }
        ],
        "progress_hooks": [_progress_hook],
        "quiet": True,
        "no_warnings": True,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get("title", "áudio")
        done_callback(True, f"✔ Download concluído!\n\n\"{title}\"")
    except Exception as exc:
        done_callback(False, f"Erro: {exc}")


# ─── Interface gráfica ───────────────────────────────────────────────────────

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("🎵 DownloaderMP3")
        self.resizable(False, False)
        self.configure(bg="#1e1e2e")
        self.output_dir = DEFAULT_OUTPUT_DIR
        self._build_ui()
        self._center_window()

    # ── Construção da UI ──────────────────────────────────────────────────

    def _build_ui(self):
        pad = {"padx": 18, "pady": 6}
        fg = "#cdd6f4"
        bg = "#1e1e2e"
        entry_bg = "#313244"
        accent = "#89b4fa"
        btn_bg = "#a6e3a1"
        btn_fg = "#1e1e2e"

        # Título
        tk.Label(
            self, text="🎵 YouTube → MP3", font=("Segoe UI", 18, "bold"),
            fg=accent, bg=bg,
        ).pack(pady=(20, 4))

        tk.Label(
            self, text="Baixe músicas em alta qualidade (320 kbps)",
            font=("Segoe UI", 10), fg="#a6adc8", bg=bg,
        ).pack(pady=(0, 14))

        # Frame do link
        frame_link = tk.Frame(self, bg=bg)
        frame_link.pack(**pad, fill="x")

        tk.Label(
            frame_link, text="Link do YouTube:", font=("Segoe UI", 10, "bold"),
            fg=fg, bg=bg, anchor="w",
        ).pack(fill="x")

        self.entry_url = tk.Entry(
            frame_link, font=("Segoe UI", 11), bg=entry_bg, fg=fg,
            insertbackground=fg, relief="flat", bd=0,
            highlightthickness=2, highlightcolor=accent,
            highlightbackground="#45475a",
        )
        self.entry_url.pack(fill="x", ipady=8, pady=(4, 0))
        self.entry_url.bind("<Return>", lambda _: self._on_download())

        # Frame do destino
        frame_dest = tk.Frame(self, bg=bg)
        frame_dest.pack(**pad, fill="x")

        tk.Label(
            frame_dest, text="Salvar em:", font=("Segoe UI", 10, "bold"),
            fg=fg, bg=bg, anchor="w",
        ).pack(fill="x")

        row = tk.Frame(frame_dest, bg=bg)
        row.pack(fill="x", pady=(4, 0))

        self.lbl_dest = tk.Label(
            row, text=self.output_dir, font=("Segoe UI", 9),
            fg="#a6adc8", bg=entry_bg, anchor="w", relief="flat",
            padx=8, pady=6,
        )
        self.lbl_dest.pack(side="left", fill="x", expand=True)

        tk.Button(
            row, text="📂", font=("Segoe UI", 11), bg="#45475a", fg=fg,
            activebackground="#585b70", activeforeground=fg,
            relief="flat", bd=0, cursor="hand2",
            command=self._choose_dir,
        ).pack(side="right", padx=(6, 0))

        # Barra de progresso
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(
            "Green.Horizontal.TProgressbar",
            troughcolor=entry_bg, background=btn_bg, thickness=8,
        )

        self.progress = ttk.Progressbar(
            self, orient="horizontal", mode="determinate", length=360,
            style="Green.Horizontal.TProgressbar",
        )
        self.progress.pack(**pad, fill="x")

        # Label de status
        self.lbl_status = tk.Label(
            self, text="Pronto.", font=("Segoe UI", 9),
            fg="#a6adc8", bg=bg,
        )
        self.lbl_status.pack()

        # Botão de download
        self.btn_download = tk.Button(
            self, text="⬇  Baixar MP3", font=("Segoe UI", 12, "bold"),
            bg=btn_bg, fg=btn_fg, activebackground="#94e2d5",
            activeforeground=btn_fg, relief="flat", bd=0,
            cursor="hand2", padx=20, pady=10,
            command=self._on_download,
        )
        self.btn_download.pack(pady=(10, 20))

    # ── Helpers ───────────────────────────────────────────────────────────

    def _center_window(self):
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        x = (self.winfo_screenwidth() - w) // 2
        y = (self.winfo_screenheight() - h) // 2
        self.geometry(f"+{x}+{y}")

    def _choose_dir(self):
        d = filedialog.askdirectory(initialdir=self.output_dir)
        if d:
            self.output_dir = d
            self.lbl_dest.config(text=d)

    # ── Download ──────────────────────────────────────────────────────────

    def _on_download(self):
        url = self.entry_url.get().strip()
        if not url:
            messagebox.showwarning("Atenção", "Cole o link do YouTube primeiro!")
            return

        # Garante que a pasta de destino existe
        os.makedirs(self.output_dir, exist_ok=True)

        self.btn_download.config(state="disabled")
        self.progress["value"] = 0
        self.lbl_status.config(text="Iniciando download…")

        thread = threading.Thread(
            target=download_audio,
            args=(url, self.output_dir, self._on_progress, self._on_done),
            daemon=True,
        )
        thread.start()

    def _on_progress(self, pct, msg):
        """Chamado da thread de download — agenda update na thread principal."""
        self.after(0, self._update_progress, pct, msg)

    def _update_progress(self, pct, msg):
        if pct < 0:
            self.progress.config(mode="indeterminate")
            self.progress.start(15)
        else:
            self.progress.stop()
            self.progress.config(mode="determinate")
            self.progress["value"] = pct
        self.lbl_status.config(text=msg)

    def _on_done(self, success, msg):
        self.after(0, self._finish, success, msg)

    def _finish(self, success, msg):
        self.progress.stop()
        self.progress.config(mode="determinate")
        self.progress["value"] = 100 if success else 0
        self.btn_download.config(state="normal")
        self.lbl_status.config(text="Pronto." if success else "Falhou.")

        if success:
            messagebox.showinfo("Sucesso", msg)
        else:
            messagebox.showerror("Erro", msg)


# ─── Ponto de entrada ────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = App()
    app.mainloop()
