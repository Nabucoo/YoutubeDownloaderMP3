import itertools
import os
import queue
import re
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from tkinter import PhotoImage, TclError, filedialog, messagebox

# Em executáveis sem console, stdout/stderr são None e o yt-dlp quebra ao escrever neles.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import customtkinter as ctk
import yt_dlp
from yt_dlp.utils import DownloadCancelled, sanitize_filename

APP_NAME = "Baixador"
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
PLATFORM_DIR = "windows" if sys.platform == "win32" else "linux"
# FFmpeg e Deno: dentro do executável em bin/; ao rodar pelo código, em vendor/<sistema>/.
BIN_DIR = BASE_DIR / "bin" if getattr(sys, "frozen", False) else BASE_DIR / "vendor" / PLATFORM_DIR
ICON_DIR = BASE_DIR / "assets"

MAX_WORKERS = 5
DEFAULT_WORKERS = 3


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
        "ext": "mp3",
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
        "ext": "mp4",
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
            # Se o único formato disponível não for MP4, troca o contêiner sem recodificar.
            "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
        },
    },
}

POSTPROCESSOR_LABELS = {
    "ExtractAudio": "Convertendo para MP3…",
    "Merger": "Juntando vídeo e áudio…",
    "VideoRemuxer": "Finalizando o MP4…",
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
    if "playlist does not exist" in lowered:
        return "Essa playlist não existe ou é privada."
    if "unsupported url" in lowered or "not a valid url" in lowered:
        return "Esse link não parece ser de um vídeo. Confira e tente de novo."
    if "private video" in lowered or "unavailable" in lowered:
        return "Esse vídeo é privado ou não está mais disponível."
    if "not a bot" in lowered:
        return (
            "O YouTube está bloqueando downloads desta conexão por enquanto. "
            "Tente de novo mais tarde."
        )
    if "confirm your age" in lowered or "age-restricted" in lowered:
        return "Esse vídeo tem restrição de idade e exige login, então não dá para baixar."
    if "sign in" in lowered:
        return "O YouTube pediu login para esse vídeo, então não dá para baixar."
    if "getaddrinfo" in lowered or "timed out" in lowered or "connection" in lowered:
        return "Não consegui conectar. Verifique sua internet e tente de novo."
    if isinstance(exc, PermissionError) or "permission denied" in lowered:
        return "Não tenho permissão para salvar nessa pasta. Escolha outra."
    return f"Não deu para baixar: {text[:160]}"


def base_options() -> dict:
    """Opções comuns a toda chamada do yt-dlp: silêncio e os binários embutidos."""
    options = {"quiet": True, "no_warnings": True, "noprogress": True}
    # Sem os binários embutidos, o yt-dlp usa o FFmpeg e o Deno instalados no sistema.
    exe = ".exe" if sys.platform == "win32" else ""
    if (BIN_DIR / f"ffmpeg{exe}").is_file():
        options["ffmpeg_location"] = str(BIN_DIR)
    deno = BIN_DIR / f"deno{exe}"
    if deno.is_file():
        options["js_runtimes"] = {"deno": {"path": str(deno)}}
    return options


# ─── Nomes de arquivo ────────────────────────────────────────────────────────

_names_lock = threading.Lock()
_reserved_names: set[str] = set()


def reserve_name(folder: str, stem: str, ext: str) -> tuple[str, str]:
    """Escolhe "nome.ext", ou "nome(1).ext", "nome(2).ext"… se já existir.

    O nome fica reservado até o download acabar, para que dois downloads paralelos
    do mesmo título não escolham o mesmo arquivo.
    """
    with _names_lock:
        for n in itertools.count():
            name = stem if n == 0 else f"{stem}({n})"
            path = os.path.join(folder, f"{name}.{ext}")
            key = os.path.normcase(path)
            if key not in _reserved_names and not os.path.exists(path):
                _reserved_names.add(key)
                return name, path
    raise AssertionError("unreachable")


def release_name(path: str) -> None:
    with _names_lock:
        _reserved_names.discard(os.path.normcase(path))


def remove_partial_files(paths: set[str]) -> None:
    """Apaga o que sobrou de um download interrompido (.part, .ytdl, streams soltos)."""
    for path in paths:
        for candidate in (path, f"{path}.part", f"{path}.ytdl", f"{path}.part.ytdl"):
            try:
                os.remove(candidate)
            except OSError:
                pass


# ─── Fila de downloads ───────────────────────────────────────────────────────

ACTIVE_STATES = ("resolve", "wait", "run", "post")
FINISHED_STATES = ("done", "error", "cancel")
_ids = itertools.count(1)


class Task:
    """Um arquivo a baixar. A thread que baixa escreve aqui; a interface só lê."""

    def __init__(self, url: str, fmt: str, out_dir: str, title: str,
                 prefix: str = "", group: "Group | None" = None):
        self.id = next(_ids)
        self.url = url
        self.fmt = fmt
        self.out_dir = out_dir
        self.title = title
        self.prefix = prefix  # "01 - " nos vídeos de playlist
        self.group = group
        self.state = "wait"
        self.pct = 0.0
        self.message = "Na fila"
        self.slot = 0
        self.filename = ""
        self.resolved = True  # False enquanto o link ainda não foi lido (pode ser playlist)
        self.cancel = threading.Event()

    def reset(self) -> None:
        self.state, self.pct, self.message, self.filename = "wait", 0.0, "Na fila", ""
        self.cancel = threading.Event()


class Group:
    """Uma playlist: uma pasta própria e um vídeo por Task."""

    def __init__(self, title: str, fmt: str, out_dir: str):
        self.id = next(_ids)
        self.title = title
        self.fmt = fmt
        self.out_dir = out_dir
        self.tasks: list[Task] = []
        self.open = False


def run_task(task: Task, notify) -> None:
    """Baixa um arquivo. Roda numa thread do DownloadPool."""
    spec = FORMATS[task.fmt]
    merging = task.fmt == "mp4"
    touched: set[str] = set()
    path = None

    def update(**fields) -> None:
        for key, value in fields.items():
            setattr(task, key, value)
        notify(task)

    def progress_hook(d: dict) -> None:
        if task.cancel.is_set():
            raise DownloadCancelled()
        for key in ("tmpfilename", "filename"):
            if d.get(key):
                touched.add(d[key])
        if d["status"] != "downloading":
            return
        start, end, label = progress_stage(d.get("info_dict") or {}, merging)
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        pct = start + (end - start) * min(d.get("downloaded_bytes", 0) / total, 1) if total else start
        pct = max(task.pct, pct)
        update(pct=pct, message=f"{label} {pct:.0f}%" if total else label)

    def postprocessor_hook(d: dict) -> None:
        if task.cancel.is_set():
            raise DownloadCancelled()
        label = POSTPROCESSOR_LABELS.get(d.get("postprocessor"))
        if d["status"] == "started" and label:
            update(state="post", pct=100, message=label)

    common = {
        **base_options(),
        "noplaylist": True,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }

    try:
        os.makedirs(task.out_dir, exist_ok=True)
        # O YouTube às vezes recusa (403) as URLs entregues a um cliente. Nesse caso buscamos
        # URLs novas, sem cache, fixando um cliente por vez.
        for attempt, client in enumerate(RETRY_CLIENTS):
            options = dict(common)
            if client:
                options["extractor_args"] = {"youtube": {"player_client": [client]}}
                options["cachedir"] = False
                update(message="O YouTube recusou, tentando de outro jeito…")
            try:
                # 1) Lê as informações do vídeo para saber o título e escolher o nome final.
                with yt_dlp.YoutubeDL({**options, "outtmpl": "%(title).150B"}) as ydl:
                    info = ydl.extract_info(task.url, download=False, process=False)
                    if path is None:
                        stem = task.prefix + os.path.basename(ydl.prepare_filename(info))
                        stem, path = reserve_name(task.out_dir, stem, spec["ext"])
                        update(title=info.get("title") or task.title, filename=os.path.basename(path))
                if task.cancel.is_set():
                    raise DownloadCancelled()
                # 2) Baixa com o nome já decidido. "%" no nome é literal para o yt-dlp.
                outtmpl = os.path.join(task.out_dir, stem).replace("%", "%%") + ".%(ext)s"
                with yt_dlp.YoutubeDL({**options, **spec["ydl"], "outtmpl": outtmpl}) as ydl:
                    ydl.process_ie_result(info, download=True)
                update(state="done", pct=100, message="Pronto")
                return
            except Exception as exc:
                if task.cancel.is_set() or not is_forbidden(exc) or attempt == len(RETRY_CLIENTS) - 1:
                    raise
    except Exception as exc:
        remove_partial_files(touched)
        if task.cancel.is_set():
            update(state="cancel", message="Cancelado")
        else:
            update(state="error", message=friendly_error(exc))
    finally:
        if path:
            release_name(path)


class DownloadPool:
    """Trabalhadores que pegam o próximo item livre da fila, sem afinidade.

    Nenhum item pertence a um trabalhador: quem fica livre pega o primeiro da fila,
    seja um vídeo avulso ou um vídeo de playlist. O limite pode mudar a qualquer hora;
    downloads em andamento terminam e só então a nova quantidade vale.
    """

    def __init__(self, notify, limit: int = DEFAULT_WORKERS):
        self._cond = threading.Condition()
        self._pending: deque[Task] = deque()
        self.running: dict[int, Task] = {}
        self.limit = limit
        self._notify = notify
        for _ in range(MAX_WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()

    def submit(self, tasks: list[Task]) -> None:
        with self._cond:
            for task in tasks:
                task.state, task.message = "wait", "Na fila"
                self._pending.append(task)
            self._cond.notify_all()

    def set_limit(self, limit: int) -> None:
        with self._cond:
            self.limit = limit
            self._cond.notify_all()

    def cancel(self, task: Task) -> None:
        task.cancel.set()
        with self._cond:
            if task in self._pending:
                self._pending.remove(task)
                task.state, task.message = "cancel", "Cancelado"
        self._notify(task)

    def cancel_all(self) -> None:
        with self._cond:
            pending = list(self._pending)
            running = list(self.running.values())
        for task in pending + running:
            self.cancel(task)

    def busy(self) -> bool:
        with self._cond:
            return bool(self.running)

    def _worker(self) -> None:
        while True:
            with self._cond:
                while not self._pending or len(self.running) >= self.limit:
                    self._cond.wait()
                task = self._pending.popleft()
                slot = min(set(range(1, MAX_WORKERS + 1)) - set(self.running))
                self.running[slot] = task
                task.slot, task.state, task.message = slot, "run", "Começando…"
            self._notify(task)
            try:
                run_task(task, self._notify)
            finally:
                with self._cond:
                    del self.running[slot]
                    task.slot = 0
                    self._cond.notify_all()
                self._notify(task)


def resolve_link(url: str, want_playlist: bool) -> tuple:
    """Descobre se o link é um vídeo ou uma playlist, sem baixar nada."""
    options = {**base_options(), "extract_flat": "in_playlist", "noplaylist": not want_playlist}
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") in ("playlist", "multi_video"):
        entries = []
        for entry in info.get("entries") or []:
            if not entry:
                continue
            link = entry.get("url") or ""
            if not link.startswith("http"):
                link = entry.get("webpage_url") or link
            entries.append((link, entry.get("title") or "Vídeo"))
        return "playlist", info.get("title") or "Playlist", entries
    return "video", info.get("title") or url, info.get("webpage_url") or url


def youtube_list_choice(url: str) -> bool:
    """True se o link aponta para um vídeo E para uma playlist (watch?v=…&list=…)."""
    return bool(re.search(r"[?&]list=", url)) and bool(re.search(r"[?&]v=|youtu\.be/", url))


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


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit - 1]}…"


# ─── Interface gráfica ───────────────────────────────────────────────────────

FONT = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"

BG = "#F5EFE6"
SURFACE = "#FFFBF5"
BORDER = "#DFD3C3"
DIVIDER = "#E8DDCE"
INK = "#2A211B"
MUTED = "#6B5F54"
ACCENT = "#C8430C"
ACCENT_HOVER = "#A83708"
ACCENT_TINT = "#FBE6DA"
DISABLED = "#D8CCBC"
SUCCESS = "#23693F"
ERROR = "#A61B12"
TAG_COLORS = {"mp3": "#2F6E73", "mp4": "#7A3E8C"}


def font(size: int, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT, size=size, weight=weight)


def small_button(master, text: str, command, width: int = 32) -> ctk.CTkButton:
    return ctk.CTkButton(
        master, text=text, width=width, height=30, corner_radius=8, font=font(12, "bold"),
        fg_color=SURFACE, hover_color=ACCENT_TINT, text_color=INK,
        border_width=1, border_color=BORDER, command=command,
    )


class FormatCard(ctk.CTkFrame):
    """Cartão clicável para escolher entre música e vídeo."""

    def __init__(self, master, title: str, detail: str, command):
        super().__init__(master, corner_radius=14, border_width=2, height=74, cursor="hand2")
        self.pack_propagate(False)
        self.lbl_title = ctk.CTkLabel(self, text=title, font=font(16, "bold"), text_color=INK)
        self.lbl_title.pack(anchor="w", padx=16, pady=(11, 0))
        self.lbl_detail = ctk.CTkLabel(self, text=detail, font=font(12), text_color=MUTED)
        self.lbl_detail.pack(anchor="w", padx=16)
        for widget in (self, self.lbl_title, self.lbl_detail):
            widget.bind("<Button-1>", lambda _: command())

    def set_selected(self, selected: bool) -> None:
        self.configure(
            fg_color=ACCENT_TINT if selected else SURFACE,
            border_color=ACCENT if selected else BORDER,
        )
        self.lbl_title.configure(text_color=ACCENT_HOVER if selected else INK)


class TaskRow(ctk.CTkFrame):
    """Uma linha da fila: um vídeo avulso ou, compacta, um vídeo dentro de uma playlist."""

    def __init__(self, master, app: "App", task: Task, number: str = ""):
        super().__init__(master, fg_color="transparent")
        self.app, self.task, self.compact = app, task, bool(number)
        self._action = None
        self.columnconfigure(1, weight=1)
        if self.compact:
            lead = ctk.CTkLabel(self, text=number, width=26, font=font(11, "bold"), text_color=MUTED)
        else:
            lead = ctk.CTkLabel(
                self, text=task.fmt.upper(), width=44, height=24, corner_radius=6,
                fg_color=TAG_COLORS[task.fmt], text_color="#FFFFFF", font=font(11, "bold"),
            )
        lead.grid(row=0, column=0, rowspan=2, padx=(0, 10), sticky="w")
        self.lbl_title = ctk.CTkLabel(
            self, text="", anchor="w", text_color=INK, height=20,
            font=font(13) if self.compact else font(14, "bold"),
        )
        self.lbl_title.grid(row=0, column=1, sticky="ew")
        self.lbl_sub = ctk.CTkLabel(
            self, text="", anchor="w", justify="left", height=18, font=font(12),
            text_color=MUTED, wraplength=360,
        )
        self.lbl_sub.grid(row=1, column=1, sticky="ew")
        self.btn = small_button(self, "", self._on_action)
        self.bar = ctk.CTkProgressBar(
            self, height=4 if self.compact else 6, corner_radius=3,
            fg_color=DISABLED, progress_color=ACCENT,
        )
        self.refresh()

    def _on_action(self) -> None:
        if self._action:
            self._action()

    def _set_button(self, text: str | None, action=None, width: int = 32) -> None:
        self._action = action
        if text is None:
            self.btn.grid_forget()
            return
        if self.btn.cget("text") != text:
            self.btn.configure(text=text, width=width)
        self.btn.grid(row=0, column=2, rowspan=2, padx=(8, 0))

    def refresh(self) -> None:
        task = self.task
        self.lbl_title.configure(text=shorten(task.title, 46 if self.compact else 44))
        color, sub = MUTED, task.message
        if task.state == "run" and task.slot:
            sub = f"{task.message} · trabalhador {task.slot}"
        elif task.state == "done":
            color, sub = SUCCESS, f"Pronto · {task.filename}" if task.filename else "Pronto"
        elif task.state == "error":
            color = ERROR
            sub = f"Pulado: {task.message}" if task.group else task.message
        self.lbl_sub.configure(text=shorten(sub, 130), text_color=color)

        if task.state in ("resolve", "wait", "run"):
            self._set_button("×", lambda: self.app.cancel_task(task))
        elif task.state == "post":
            self._set_button(None)
        elif task.state == "done":
            self._set_button(None if self.compact else "Abrir pasta",
                             lambda: open_folder(task.out_dir), width=92)
        else:
            self._set_button("Tentar de novo", lambda: self.app.retry_task(task), width=110)

        if task.state in ("run", "post"):
            self.bar.set(task.pct / 100)
            self.bar.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        else:
            self.bar.grid_forget()


class GroupRow(ctk.CTkFrame):
    """Uma playlist na fila: cabeçalho com o progresso geral e os vídeos ao abrir."""

    def __init__(self, master, app: "App", group: Group):
        super().__init__(master, fg_color="transparent")
        self.app, self.group = app, group
        self.kid_rows: list[TaskRow] = []
        self.columnconfigure(1, weight=1)
        head_widgets = [self]
        tag = ctk.CTkLabel(
            self, text=group.fmt.upper(), width=44, height=24, corner_radius=6,
            fg_color=TAG_COLORS[group.fmt], text_color="#FFFFFF", font=font(11, "bold"),
        )
        tag.grid(row=0, column=0, rowspan=2, padx=(0, 10), sticky="w")
        self.lbl_title = ctk.CTkLabel(self, text="", anchor="w", text_color=INK, height=20,
                                      font=font(14, "bold"), cursor="hand2")
        self.lbl_title.grid(row=0, column=1, sticky="ew")
        self.lbl_sub = ctk.CTkLabel(self, text="", anchor="w", height=18, font=font(12),
                                    text_color=MUTED, cursor="hand2")
        self.lbl_sub.grid(row=1, column=1, sticky="ew")
        head_widgets += [tag, self.lbl_title, self.lbl_sub]
        self.btn = small_button(self, "", self._on_action, width=92)
        self.btn.grid(row=0, column=2, rowspan=2, padx=(8, 0))
        self.bar = ctk.CTkProgressBar(self, height=6, corner_radius=3,
                                      fg_color=DISABLED, progress_color=ACCENT)
        self.bar.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        self.kids = ctk.CTkFrame(self, fg_color="transparent")
        for widget in head_widgets:
            widget.bind("<Button-1>", lambda _: self.toggle())
        self.refresh()

    def finished(self) -> bool:
        return all(t.state in FINISHED_STATES for t in self.group.tasks)

    def _on_action(self) -> None:
        if self.finished():
            open_folder(self.group.out_dir)
        else:
            for task in self.group.tasks:
                if task.state in ("wait", "run"):
                    self.app.cancel_task(task)

    def toggle(self) -> None:
        self.group.open = not self.group.open
        if self.group.open:
            if not self.kid_rows:  # criadas só na primeira vez: playlists podem ser enormes
                width = max(2, len(str(len(self.group.tasks))))
                for index, task in enumerate(self.group.tasks, 1):
                    row = TaskRow(self.kids, self.app, task, number=f"{index:0{width}d}")
                    row.pack(fill="x", pady=3)
                    self.kid_rows.append(row)
                    self.app.task_rows[task.id] = row
            self.kids.grid(row=3, column=0, columnspan=3, sticky="ew", padx=(22, 0), pady=(6, 0))
        else:
            self.kids.grid_forget()
        self.refresh()

    def refresh(self) -> None:
        tasks = self.group.tasks
        count = {state: sum(t.state == state for t in tasks) for state in
                 ("done", "error", "cancel", "run", "post")}
        caret = "▾" if self.group.open else "▸"
        self.lbl_title.configure(text=f"{caret} Playlist: {shorten(self.group.title, 36)}")
        parts = [f"{count['done']} de {len(tasks)} prontos"]
        if count["run"] + count["post"]:
            parts.append(f"{count['run'] + count['post']} baixando")
        if count["error"]:
            parts.append(f"{count['error']} pulado{'s' if count['error'] > 1 else ''}")
        if count["cancel"]:
            parts.append(f"{count['cancel']} cancelado{'s' if count['cancel'] > 1 else ''}")
        parts.append(f"pasta {shorten(os.path.basename(self.group.out_dir), 28)}/")
        done = self.finished()
        self.lbl_sub.configure(text=" · ".join(parts), text_color=SUCCESS if done else MUTED)
        progress = sum(100 if t.state in FINISHED_STATES else t.pct for t in tasks) / max(len(tasks), 1)
        self.bar.set(progress / 100)
        self.bar.configure(progress_color=SUCCESS if done else ACCENT)
        self.btn.configure(text="Abrir pasta" if done else "Cancelar")


class App(ctk.CTk):
    WIDTH = 960
    HEIGHT = 660

    def __init__(self):
        ctk.set_appearance_mode("light")
        super().__init__(fg_color=BG)
        self.title(APP_NAME)
        self.minsize(900, 600)
        self._set_icon()

        self.fmt = "mp3"
        self.output_dirs = {key: value["dir"] for key, value in FORMATS.items()}
        self.events: queue.Queue = queue.Queue()
        self.entries: list[tuple[ctk.CTkFrame, object]] = []  # (container, Task | Group)
        self.task_rows: dict[int, TaskRow] = {}
        self.group_rows: dict[int, GroupRow] = {}
        self.pool = DownloadPool(lambda task: self.events.put(("task", task)))
        self._closing = False
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._select_format("mp3")
        self._refresh_queue_header()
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
        width = min(self.WIDTH, self.winfo_screenwidth())
        height = min(self.HEIGHT, self.winfo_screenheight() - 60)
        x = (self.winfo_screenwidth() - width) // 2
        y = max((self.winfo_screenheight() - height) // 2 - 20, 0)
        self.geometry(f"{width}x{height}+{x}+{y}")

    # ── Construção da UI ──────────────────────────────────────────────────

    def _build_ui(self) -> None:
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        self._build_form(ctk.CTkFrame(self, fg_color="transparent", width=400))
        ctk.CTkFrame(self, fg_color=BORDER, width=1, corner_radius=0).grid(row=0, column=1, sticky="nsw")
        self._build_queue(ctk.CTkFrame(self, fg_color="transparent"))

    def _build_form(self, panel: ctk.CTkFrame) -> None:
        panel.grid(row=0, column=0, sticky="ns")
        panel.pack_propagate(False)
        body = ctk.CTkFrame(panel, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=26, pady=22)

        ctk.CTkLabel(body, text=APP_NAME, font=font(28, "bold"), text_color=INK).pack(anchor="w")
        ctk.CTkLabel(
            body, text="Cole o link, escolha o formato e adicione à fila.",
            font=font(13), text_color=MUTED,
        ).pack(anchor="w", pady=(0, 16))

        self._section_label(body, "Link do vídeo ou da playlist")
        link_row = ctk.CTkFrame(body, fg_color="transparent")
        link_row.pack(fill="x", pady=(6, 0))
        self.entry_url = ctk.CTkEntry(
            link_row, height=44, corner_radius=10, border_width=2, font=font(13),
            fg_color=SURFACE, border_color=BORDER, text_color=INK,
            placeholder_text="https://www.youtube.com/watch?v=…",
            placeholder_text_color=MUTED,
        )
        self.entry_url.pack(side="left", fill="x", expand=True)
        self.entry_url.bind("<Return>", lambda _: self._on_add())
        self.entry_url.bind("<KeyRelease>", lambda _: self._update_link_hint())
        self.entry_url.bind("<<Paste>>", lambda _: self.after(10, self._update_link_hint))
        self._secondary_button(link_row, "Colar", self._paste).pack(side="left", padx=(8, 0))

        # Altura fixa para o formulário não pular quando a escolha de playlist aparece.
        hint = ctk.CTkFrame(body, fg_color="transparent", height=70)
        hint.pack(fill="x", pady=(6, 4))
        hint.pack_propagate(False)
        self.lbl_hint = ctk.CTkLabel(hint, text="", font=font(12), text_color=MUTED,
                                     anchor="w", justify="left", wraplength=340)
        self.lbl_hint.pack(anchor="w")
        self.seg_choice = ctk.CTkSegmentedButton(
            hint, values=["Só este vídeo", "Playlist inteira"], height=32, font=font(12, "bold"),
            fg_color=SURFACE, selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
            unselected_color=SURFACE, unselected_hover_color=ACCENT_TINT, text_color=INK,
            text_color_disabled=MUTED,
        )
        self.seg_choice.set("Só este vídeo")

        self._section_label(body, "Formato")
        cards = ctk.CTkFrame(body, fg_color="transparent")
        cards.pack(fill="x", pady=(6, 14))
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
        dir_row.pack(fill="x", pady=(6, 18))
        self.lbl_dir = ctk.CTkLabel(
            dir_row, text="", height=44, corner_radius=10, font=font(12),
            fg_color=SURFACE, text_color=MUTED, anchor="w", padx=12,
        )
        self.lbl_dir.pack(side="left", fill="x", expand=True)
        self._secondary_button(dir_row, "Alterar", self._choose_dir).pack(side="left", padx=(8, 0))

        ctk.CTkButton(
            body, text="Adicionar à fila", height=52, corner_radius=12, font=font(16, "bold"),
            fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color="#FFFFFF",
            command=self._on_add,
        ).pack(fill="x")
        self.lbl_status = ctk.CTkLabel(body, text="", font=font(12), text_color=MUTED,
                                       anchor="w", justify="left", wraplength=340)
        self.lbl_status.pack(fill="x", pady=(10, 0))

    def _build_queue(self, panel: ctk.CTkFrame) -> None:
        panel.grid(row=0, column=1, sticky="nsew", padx=(1, 0))
        panel.rowconfigure(1, weight=1)
        panel.columnconfigure(0, weight=1)

        head = ctk.CTkFrame(panel, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 10))
        title_row = ctk.CTkFrame(head, fg_color="transparent")
        title_row.pack(fill="x")
        ctk.CTkLabel(title_row, text="Fila", font=font(18, "bold"), text_color=INK).pack(side="left")
        self.lbl_summary = ctk.CTkLabel(title_row, text="", font=font(12), text_color=MUTED)
        self.lbl_summary.pack(side="right")
        self.slots_frame = ctk.CTkFrame(head, fg_color="transparent")
        self.slots_frame.pack(fill="x", pady=(10, 0))
        self.slot_widgets: list[tuple[ctk.CTkFrame, ctk.CTkLabel, ctk.CTkLabel]] = []

        self.queue_frame = ctk.CTkScrollableFrame(
            panel, fg_color=BG, scrollbar_button_color=DISABLED,
            scrollbar_button_hover_color=BORDER,
        )
        self.queue_frame.grid(row=1, column=0, sticky="nsew", padx=(10, 6))
        self.lbl_empty = ctk.CTkLabel(
            self.queue_frame, text="A fila está vazia.\nCole um link e clique em “Adicionar à fila”.",
            font=font(13), text_color=MUTED, justify="center",
        )
        self.lbl_empty.pack(pady=60)

        ctk.CTkFrame(panel, fg_color=BORDER, height=1, corner_radius=0).grid(row=2, column=0, sticky="ew")
        foot = ctk.CTkFrame(panel, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=20, pady=12)
        ctk.CTkLabel(foot, text="Ao mesmo tempo:", font=font(12), text_color=MUTED).pack(side="left")
        self.seg_workers = ctk.CTkSegmentedButton(
            foot, values=[str(n) for n in range(1, MAX_WORKERS + 1)], width=180, height=32,
            font=font(12, "bold"), fg_color=SURFACE, selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER, unselected_color=SURFACE,
            unselected_hover_color=ACCENT_TINT, text_color=INK,
            command=self._set_workers,
        )
        self.seg_workers.set(str(DEFAULT_WORKERS))
        self.seg_workers.pack(side="left", padx=(8, 0))
        small_button(foot, "Limpar concluídos", self._clear_finished, width=140).pack(side="right")

    def _section_label(self, master, text: str) -> None:
        ctk.CTkLabel(master, text=text, font=font(12, "bold"), text_color=INK).pack(anchor="w")

    def _secondary_button(self, master, text: str, command) -> ctk.CTkButton:
        return ctk.CTkButton(
            master, text=text, width=80, height=44, corner_radius=10, font=font(12, "bold"),
            fg_color=SURFACE, hover_color=ACCENT_TINT, text_color=INK,
            border_width=2, border_color=BORDER, command=command,
        )

    # ── Formulário ────────────────────────────────────────────────────────

    def _select_format(self, fmt: str) -> None:
        self.fmt = fmt
        for key, card in self.cards.items():
            card.set_selected(key == fmt)
        path = self.output_dirs[fmt]
        self.lbl_dir.configure(text=path if len(path) <= 40 else f"…{path[-39:]}")
        self._update_link_hint()

    def _update_link_hint(self) -> None:
        url = self.entry_url.get().strip()
        self.seg_choice.pack_forget()
        if not url:
            self.lbl_hint.configure(text="")
        elif youtube_list_choice(url):
            self.lbl_hint.configure(text="Esse vídeo faz parte de uma playlist. O que baixar?")
            self.seg_choice.pack(anchor="w", pady=(4, 0))
        elif re.search(r"[?&]list=", url):
            self.lbl_hint.configure(text=(
                "Playlist: os vídeos vão para uma pasta com o nome dela, dentro de "
                f"{os.path.basename(self.output_dirs[self.fmt]) or self.output_dirs[self.fmt]}."
            ))
        else:
            self.lbl_hint.configure(text="Entra na fila e começa assim que houver vaga.")

    def _paste(self) -> None:
        try:
            text = self.clipboard_get().strip()
        except TclError:
            return
        self.entry_url.delete(0, "end")
        self.entry_url.insert(0, text)
        self._update_link_hint()

    def _choose_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.output_dirs[self.fmt])
        if chosen:
            self.output_dirs[self.fmt] = chosen
            self._select_format(self.fmt)

    def _set_status(self, text: str, color: str = MUTED) -> None:
        self.lbl_status.configure(text=text, text_color=color)

    # ── Fila ──────────────────────────────────────────────────────────────

    def _on_add(self) -> None:
        url = self.entry_url.get().strip()
        if not url:
            self._set_status("Cole o link do vídeo primeiro.", ERROR)
            return
        want_playlist = (not youtube_list_choice(url)) or self.seg_choice.get() == "Playlist inteira"
        placeholder = Task(url, self.fmt, self.output_dirs[self.fmt], shorten(url, 60))
        placeholder.state, placeholder.message = "resolve", "Buscando informações…"
        placeholder.resolved = False
        placeholder.want_playlist = want_playlist
        self._add_entry(placeholder)
        threading.Thread(target=self._resolve, args=(placeholder, want_playlist), daemon=True).start()
        self.entry_url.delete(0, "end")
        self.seg_choice.set("Só este vídeo")
        self._update_link_hint()
        self._set_status("Link adicionado à fila.", SUCCESS)

    def _resolve(self, placeholder: Task, want_playlist: bool) -> None:
        """Roda fora da interface: a leitura de uma playlist grande leva alguns segundos."""
        try:
            result = resolve_link(placeholder.url, want_playlist)
        except Exception as exc:
            result = ("error", friendly_error(exc))
        self.events.put(("resolved", placeholder, result))

    def _apply_resolved(self, placeholder: Task, result: tuple) -> None:
        if placeholder.cancel.is_set():
            return
        if result[0] == "error":
            placeholder.state, placeholder.message = "error", result[1]
            self.events.put(("task", placeholder))
        elif result[0] == "video":
            placeholder.title, placeholder.url = result[1], result[2]
            placeholder.resolved = True
            self.pool.submit([placeholder])
            self.events.put(("task", placeholder))
        else:
            _, title, entries = result
            if not entries:
                placeholder.state = "error"
                placeholder.message = "Essa playlist está vazia ou é privada."
                self.events.put(("task", placeholder))
                return
            folder = sanitize_filename(title).strip() or "Playlist"
            group = Group(title, placeholder.fmt, os.path.join(placeholder.out_dir, folder))
            width = max(2, len(str(len(entries))))
            for index, (url, video_title) in enumerate(entries, 1):
                group.tasks.append(Task(url, group.fmt, group.out_dir, video_title,
                                        prefix=f"{index:0{width}d} - ", group=group))
            self._replace_entry(placeholder, group)
            self.pool.submit(group.tasks)

    def _add_entry(self, item) -> None:
        self.lbl_empty.pack_forget()
        container = ctk.CTkFrame(self.queue_frame, fg_color="transparent")
        container.pack(fill="x", padx=6)
        if self.entries:
            ctk.CTkFrame(container, fg_color=DIVIDER, height=1, corner_radius=0).pack(fill="x")
        self.entries.append((container, item))
        self._build_row(container, item)
        self._refresh_queue_header()
        self.after(50, lambda: self.queue_frame._parent_canvas.yview_moveto(1.0))

    def _build_row(self, container: ctk.CTkFrame, item) -> None:
        if isinstance(item, Group):
            row = GroupRow(container, self, item)
            self.group_rows[item.id] = row
        else:
            row = TaskRow(container, self, item)
            self.task_rows[item.id] = row
        row.pack(fill="x", pady=10)

    def _replace_entry(self, old: Task, new: Group) -> None:
        for index, (container, item) in enumerate(self.entries):
            if item is old:
                self.task_rows.pop(old.id).destroy()
                self.entries[index] = (container, new)
                self._build_row(container, new)
                break
        self._refresh_queue_header()

    def cancel_task(self, task: Task) -> None:
        if task.state == "resolve":
            task.cancel.set()
            task.state, task.message = "cancel", "Cancelado"
            self.events.put(("task", task))
        else:
            self.pool.cancel(task)

    def retry_task(self, task: Task) -> None:
        task.reset()
        if task.resolved:
            self.pool.submit([task])
        else:  # o link nunca chegou a ser lido: lê de novo antes de entrar na fila
            task.state, task.message = "resolve", "Buscando informações…"
            threading.Thread(target=self._resolve, args=(task, task.want_playlist), daemon=True).start()
        self.events.put(("task", task))

    def _clear_finished(self) -> None:
        keep = []
        for container, item in self.entries:
            tasks = item.tasks if isinstance(item, Group) else [item]
            if all(t.state in FINISHED_STATES for t in tasks) and not (
                isinstance(item, Task) and item.state == "error"
            ):
                for task in tasks:
                    self.task_rows.pop(task.id, None)
                self.group_rows.pop(item.id, None)
                container.destroy()
            else:
                keep.append((container, item))
        self.entries = keep
        if not keep:
            self.lbl_empty.pack(pady=60)
        self._refresh_queue_header()

    def _set_workers(self, value: str) -> None:
        self.pool.set_limit(int(value))
        self._refresh_queue_header()

    def _all_tasks(self) -> list[Task]:
        tasks = []
        for _, item in self.entries:
            tasks.extend(item.tasks if isinstance(item, Group) else [item])
        return tasks

    def _refresh_queue_header(self) -> None:
        tasks = self._all_tasks()
        running = sum(t.state in ("run", "post") for t in tasks)
        waiting = sum(t.state in ("wait", "resolve") for t in tasks)
        done = sum(t.state == "done" for t in tasks)
        self.lbl_summary.configure(text=f"{running} baixando · {waiting} esperando · {done} prontos")

        busy = dict(self.pool.running)
        count = max([self.pool.limit, *busy.keys()])
        while len(self.slot_widgets) < count:
            frame = ctk.CTkFrame(self.slots_frame, fg_color=SURFACE, corner_radius=8,
                                 border_width=1, border_color=BORDER, height=34)
            frame.pack_propagate(False)
            number = ctk.CTkLabel(frame, text=str(len(self.slot_widgets) + 1), width=20, height=20,
                                  corner_radius=10, fg_color=DISABLED, text_color="#FFFFFF",
                                  font=font(11, "bold"))
            number.pack(side="left", padx=(7, 6))
            text = ctk.CTkLabel(frame, text="", font=font(11), text_color=MUTED, anchor="w")
            text.pack(side="left", fill="x", expand=True)
            self.slot_widgets.append((frame, number, text))
        for index, (frame, number, text) in enumerate(self.slot_widgets):
            slot = index + 1
            if slot > count:
                frame.grid_forget()
                continue
            self.slots_frame.columnconfigure(index, weight=1, uniform="slots")
            frame.grid(row=0, column=index, sticky="ew", padx=(0 if index == 0 else 6, 0))
            task = busy.get(slot)
            if task:
                text.configure(text=f"{shorten(task.title, 14)} {task.pct:.0f}%", text_color=INK)
                number.configure(fg_color=ACCENT)
            else:
                text.configure(text="livre", text_color=MUTED)
                number.configure(fg_color=DISABLED)
        for index in range(len(self.slot_widgets)):
            if index >= count:
                self.slots_frame.columnconfigure(index, weight=0, uniform="")

    def _drain_events(self) -> None:
        # Agrupa as atualizações: o yt-dlp avisa o progresso várias vezes por segundo.
        dirty_tasks: dict[int, Task] = {}
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "task":
                    dirty_tasks[event[1].id] = event[1]
                elif event[0] == "resolved":
                    self._apply_resolved(event[1], event[2])
        except queue.Empty:
            pass
        finally:
            try:
                groups = {}
                for task in dirty_tasks.values():
                    row = self.task_rows.get(task.id)
                    if row and row.winfo_exists():
                        row.refresh()
                    if task.group and task.group.id in self.group_rows:
                        groups[task.group.id] = self.group_rows[task.group.id]
                for row in groups.values():
                    row.refresh()
                if dirty_tasks:
                    self._refresh_queue_header()
            finally:
                self.after(100, self._drain_events)

    # ── Fechar ────────────────────────────────────────────────────────────

    def _on_close(self) -> None:
        if self._closing:
            return
        pending = sum(t.state in ACTIVE_STATES for t in self._all_tasks())
        if pending:
            plural = "s" if pending > 1 else ""
            if not messagebox.askyesno(
                APP_NAME,
                f"{pending} download{plural} ainda não terminou. Se fechar agora, a fila é "
                "descartada e os arquivos pela metade são apagados.\n\nFechar mesmo assim?",
                parent=self,
            ):
                return
        self._closing = True
        for _, item in self.entries:
            for task in item.tasks if isinstance(item, Group) else [item]:
                task.cancel.set()
        self.pool.cancel_all()
        self._wait_and_destroy(50)

    def _wait_and_destroy(self, tries_left: int) -> None:
        # Espera os trabalhadores apagarem os arquivos pela metade (até ~5 s).
        if self.pool.busy() and tries_left > 0:
            self.after(100, lambda: self._wait_and_destroy(tries_left - 1))
        else:
            self.destroy()


# ─── Ponto de entrada ────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = App()
    try:
        import pyi_splash  # só existe dentro do executável

        pyi_splash.close()
    except ImportError:
        pass
    app.mainloop()
