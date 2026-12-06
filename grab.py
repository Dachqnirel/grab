#!/usr/bin/env python3
"""grab: качает видео и аудио через yt-dlp и играет их по главам через mpv.

grab                 открыть TUI
grab URL             скачать аудио (mp3) без TUI, как pod-grab
grab -v URL          скачать видео
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_FILE = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "grab/config.toml"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "grab"


def load_config() -> dict:
    """~/.config/grab/config.toml — необязательный. Пример: config.example.toml."""
    try:
        import tomllib
        with CONFIG_FILE.open("rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError):
        return {}


CONFIG = load_config()


def setting(name: str, default: str = "") -> str:
    """Переменная GRAB_<NAME>, иначе config.toml, иначе default. Пустая строка = выключено."""
    env = os.environ.get(f"GRAB_{name.upper()}")
    if env is not None:
        return env
    return str(CONFIG.get(name, default))


def read_first_line(path: str) -> str:
    try:
        return Path(path).expanduser().read_text().splitlines()[0].strip()
    except (OSError, IndexError):
        return ""


def firefox_profile() -> str:
    """Профиль Firefox по умолчанию (новое место ~/.config/mozilla и старое ~/.mozilla)."""
    import configparser
    for root in (Path("~/.config/mozilla/firefox"), Path("~/.mozilla/firefox")):
        ini = root.expanduser() / "profiles.ini"
        cfg = configparser.ConfigParser()
        if not cfg.read(ini):
            continue
        sections = [cfg[s] for s in cfg.sections() if "Path" in cfg[s]]
        sections.sort(key=lambda sec: sec.get("Default") != "1")
        for sec in sections:
            path = Path(sec["Path"]) if sec.get("IsRelative") == "0" else ini.parent / sec["Path"]
            if (path / "cookies.sqlite").exists():
                return f"firefox:{path}"
    return ""


AUDIO_DIR = Path(setting("audio_dir", "~/Music/Podcasts")).expanduser()
VIDEO_DIR = Path(setting("video_dir", "~/Videos/grab")).expanduser()
# Прокси: строкой или файлом, где первая строка — адрес (чтобы не хранить пароль в конфиге).
PROXY = setting("proxy") or read_first_line(setting("proxy_file"))
# Cookies: "auto" = профиль Firefox, если есть; иначе как в yt-dlp --cookies-from-browser.
_cookies = setting("cookies", "auto")
COOKIES = firefox_profile() if _cookies == "auto" else _cookies
# Видео: mp4 (H.264, открывается везде, в т.ч. в Telegram) или mkv.
VIDEO_FORMAT = setting("video_format", "mp4").lower()
# Решатель JS-задач YouTube (EJS) из пакета быстро устаревает: свежий берём с GitHub yt-dlp.
REMOTE_COMPONENTS = setting("remote_components", "ejs:github")
# Палитра: base16-файл palette.nix (как у DachqNixOS); без него — встроенная.
PALETTE_FILE = Path(setting("palette_file", "")).expanduser() if setting("palette_file") else None

def ytdlp_command() -> list[str]:
    """yt-dlp из системы, иначе тот, что поставился вместе с grab (pip/pipx)."""
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return ["yt-dlp"]


def missing_tools(*, play: bool = False) -> list[str]:
    """Каких внешних программ не хватает для загрузки (и проигрывания)."""
    need = ["ffmpeg", "ffprobe"] + (["mpv"] if play else [])
    missing = [t for t in need if not shutil.which(t)]
    if ytdlp_command() == ["yt-dlp"]:
        missing.insert(0, "yt-dlp")
    return missing


AUDIO_EXT = {".mp3", ".m4a", ".opus", ".ogg", ".flac"}
VIDEO_EXT = {".mkv", ".mp4", ".webm"}
QUALITIES = ["1080", "720", "480", "best"]

# Строки, которые yt-dlp печатает для TUI: прогресс, название, итоговый файл.
PROGRESS_TEMPLATE = (
    "download:GRAB|%(progress.status)s|%(progress.downloaded_bytes)s"
    "|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s"
    "|%(progress.speed)s|%(progress.eta)s"
)
TUI_FLAGS = [
    "--quiet", "--progress", "--newline", "--no-simulate", "--color", "never",
    "--progress-template", PROGRESS_TEMPLATE,
    "--print", "before_dl:GRABTITLE|%(title)s",
    "--print", "after_move:GRABFILE|%(filepath)s",
]


# ── yt-dlp ──────────────────────────────────────────────────────────

def ytdlp_args(video: bool, quality: str = "1080", playlist: bool = False,
               sponsorblock: bool = True) -> tuple[list[str], Path]:
    """Аргументы yt-dlp без ссылки и папка, куда ляжет файл."""
    dest = VIDEO_DIR if video else AUDIO_DIR
    args = [
        *ytdlp_command(),
        "--embed-metadata", "--embed-thumbnail", "--embed-chapters",
        "-o", str(dest / "%(uploader)s - %(title)s.%(ext)s"),
        "--yes-playlist" if playlist else "--no-playlist",
    ]
    if PROXY:
        args += ["--proxy", PROXY]
    if COOKIES:
        args += ["--cookies-from-browser", COOKIES]
    if REMOTE_COMPONENTS:
        args += ["--remote-components", REMOTE_COMPONENTS]
    if video and VIDEO_FORMAT == "mkv":
        fmt = "bv*+ba/b" if quality == "best" else (
            f"bv*[height<={quality}]+ba/b[height<={quality}]/b")
        args += ["-f", fmt, "--merge-output-format", "mkv"]
    elif video:
        # mp4 с H.264 + AAC играется везде, в том числе прямо в чате Telegram.
        # -S: сначала нужная высота, среди равных — H.264 и AAC.
        res = "" if quality == "best" else f"res:{quality},"
        args += ["-f", "bv*+ba/b", "-S", f"{res}vcodec:h264,acodec:aac",
                 "--merge-output-format", "mp4"]
    else:
        # --audio-quality 0: лучший VBR
        args += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    if sponsorblock:
        args += ["--sponsorblock-remove", "sponsor"]
    return args, dest


def run_download(url, video, quality, playlist, sponsor, *,
                 on_status, on_title, on_progress, on_finish) -> None:
    """Скачать одну ссылку, сообщая о ходе через колбэки. Блокирует: звать из потока.

    on_progress(status, done, total, speed, eta); on_finish(code, error, files).
    """
    args, dest = ytdlp_args(video, quality, playlist, sponsor)
    dest.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    error = ""
    try:
        proc = subprocess.Popen(
            args + TUI_FLAGS + ["--", url],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, bufsize=1)
    except OSError as exc:
        on_finish(1, str(exc), files)
        return
    on_status("получаю данные…")
    assert proc.stdout
    for line in proc.stdout:
        line = line.rstrip()
        if line.startswith("GRAB|"):
            parts = line.split("|")
            if len(parts) == 7:
                _, status, done, total, estimate, speed, eta = parts
                on_progress(status, number(done), number(total) or number(estimate),
                            number(speed), number(eta))
        elif line.startswith("GRABTITLE|"):
            on_title(line.split("|", 1)[1])
        elif line.startswith("GRABFILE|"):
            files.append(line.split("|", 1)[1])
        elif line.startswith("ERROR"):
            error = line.removeprefix("ERROR:").strip()
    on_finish(proc.wait(), error, files)


def number(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def fmt_time(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    s = int(seconds)
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_bytes(size: float | None) -> str:
    if not size:
        return "—"
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit in ("Б", "КБ") else f"{size:.1f} {unit}"
        size /= 1024
    return "—"


# ── медиафайлы ──────────────────────────────────────────────────────

@dataclass
class Chapter:
    start: float
    end: float
    title: str


@dataclass
class Media:
    path: Path
    title: str
    artist: str
    duration: float
    chapters: list[Chapter] = field(default_factory=list)

    @property
    def video(self) -> bool:
        return self.path.suffix.lower() in VIDEO_EXT


def probe(path: Path) -> Media:
    """Название, длительность и главы файла через ffprobe."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_chapters", "-show_format", str(path)],
            capture_output=True, text=True, timeout=15).stdout
        data = json.loads(out or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        data = {}
    fmt = data.get("format", {})
    tags = {k.lower(): v for k, v in fmt.get("tags", {}).items()}
    chapters = [
        Chapter(float(c["start_time"]), float(c["end_time"]),
                c.get("tags", {}).get("title") or f"Глава {i + 1}")
        for i, c in enumerate(data.get("chapters", []))
    ]
    return Media(path, tags.get("title") or path.stem, tags.get("artist", ""),
                 float(fmt.get("duration") or 0), chapters)


def library_files() -> list[Path]:
    files = []
    for folder in (AUDIO_DIR, VIDEO_DIR):
        if folder.is_dir():
            files += [p for p in folder.iterdir()
                      if p.is_file() and p.suffix.lower() in AUDIO_EXT | VIDEO_EXT]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


# ── mpv через JSON IPC ──────────────────────────────────────────────

def has_uosc() -> bool:
    """uosc подключён: в пакете Nix (GRAB_UOSC=1) или в ~/.config/mpv/scripts."""
    if os.environ.get("GRAB_UOSC") == "1":
        return True
    mpv_dir = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "mpv/scripts"
    return (mpv_dir / "uosc").is_dir() or (mpv_dir / "uosc.lua").is_file()


class Mpv:
    """Один запущенный mpv. Аудио играет без окна, видео в своём окне."""

    def __init__(self, path: Path, video: bool):
        self.path = path
        self._dir = Path(tempfile.mkdtemp(prefix="grab-"))
        sock_path = self._dir / "mpv.sock"
        args = [
            "mpv", f"--input-ipc-server={sock_path}", "--no-terminal",
            "--save-position-on-quit",  # подкаст продолжится с того же места
            f"--watch-later-dir={STATE_DIR / 'positions'}",
            "--title=${media-title} · grab",
            *os.environ.get("GRAB_MPV_ARGS", "").split(),
        ]
        uosc = video and has_uosc()
        if uosc:
            # uosc рисует свой интерфейс вместо стандартного
            args += ["--osc=no", "--osd-bar=no", "--script-opts-append="
                     "uosc-controls=menu,gap,chapters,gap,subtitles,audio,space,speed,space,fullscreen"]
        elif not video:
            args.append("--no-video")
        args.append(str(path))
        (STATE_DIR / "positions").mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        self._buf = b""
        self._id = 0
        self.sock: socket.socket | None = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                s = socket.socket(socket.AF_UNIX)
                s.settimeout(1)
                s.connect(str(sock_path))
                self.sock = s
                if uosc:
                    # C — список глав, правая кнопка мыши — меню uosc
                    self.command("keybind", "c", "script-binding uosc/chapters")
                    self.command("keybind", "MBTN_RIGHT", "script-binding uosc/menu")
                return
            except OSError:
                time.sleep(0.05)
        self.quit()
        raise RuntimeError("mpv не запустился")

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def command(self, *cmd):
        if not self.sock or not self.alive:
            return None
        self._id += 1
        rid = self._id
        try:
            self.sock.sendall(json.dumps({"command": list(cmd), "request_id": rid})
                              .encode() + b"\n")
            while True:
                while b"\n" not in self._buf:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        return None
                    self._buf += chunk
                line, self._buf = self._buf.split(b"\n", 1)
                msg = json.loads(line)
                if msg.get("request_id") == rid:
                    return msg.get("data") if msg.get("error") == "success" else None
        except (OSError, ValueError):
            return None

    def get(self, name: str):
        return self.command("get_property", name)

    def quit(self) -> None:
        self.command("quit")
        try:
            self.proc.wait(2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        if self.sock:
            self.sock.close()
        shutil.rmtree(self._dir, ignore_errors=True)


# ── TUI ─────────────────────────────────────────────────────────────

DEFAULT_PALETTE = {
    "base00": "#181818", "base01": "#282828", "base02": "#383838",
    "base03": "#585858", "base04": "#b8b8b8", "base05": "#d8d8d8",
    "base08": "#ab4642", "base09": "#dc9656", "base0A": "#f7ca88",
    "base0B": "#a1b56c", "base0D": "#7cafc2", "base0F": "#a16946",
    "deep": "#101010", "mid": "#202020",
}


def load_palette() -> dict[str, str]:
    """Цвета из palette_file (base16 в стиле palette.nix), иначе встроенные."""
    colors = dict(DEFAULT_PALETTE)
    if PALETTE_FILE is None:
        return colors
    try:
        text = PALETTE_FILE.read_text()
    except OSError:
        return colors
    pattern = r'^\s*(base0[0-9A-F]|deep|mid)\s*=\s*"([0-9a-fA-F]{6})"'
    for name, value in re.findall(pattern, text, re.M):
        colors[name] = "#" + value
    return colors


def make_app():
    """Собрать TUI (textual импортируется только здесь)."""
    from textual import on, work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.theme import Theme
    from textual.widgets import (Button, Checkbox, DataTable, Footer, Input,
                                 Label, ListItem, ListView, ProgressBar,
                                 RadioButton, RadioSet, Select, Static,
                                 TabbedContent, TabPane)

    P = load_palette()

    class Job(Vertical):
        """Одна загрузка в очереди."""

        def __init__(self, url: str, video: bool, quality: str,
                     playlist: bool, sponsor: bool):
            super().__init__(classes="job")
            self.url, self.video, self.quality = url, video, quality
            self.playlist, self.sponsor = playlist, sponsor

        def compose(self) -> ComposeResult:
            kind = "видео" if self.video else "аудио"
            yield Label(f"[{P['base03']}]{kind} ·[/] {self.url}", classes="job-title")
            with Horizontal(classes="job-line"):
                yield ProgressBar(total=100, show_eta=False, classes="job-bar")
                yield Label("в очереди", classes="job-status")

        def on_mount(self) -> None:
            self.download()

        def set_status(self, text: str, css: str | None = None) -> None:
            label = self.query_one(".job-status", Label)
            label.update(text)
            if css:
                self.add_class(css)

        def show_title(self, title: str) -> None:
            kind = "видео" if self.video else "аудио"
            self.query_one(".job-title", Label).update(
                f"[{P['base03']}]{kind} ·[/] [b]{title}[/]")

        def show_progress(self, status, done, total, speed, eta) -> None:
            bar = self.query_one(ProgressBar)
            if status == "finished":
                bar.update(progress=100)
                self.set_status("обработка ffmpeg…")
                return
            if done is not None and total:
                bar.update(progress=done / total * 100)
            self.set_status(f"{fmt_bytes(speed)}/с · ещё {fmt_time(eta)}")

        def finish(self, code: int, error: str, files: list[str]) -> None:
            if code == 0:
                self.query_one(ProgressBar).update(progress=100)
                name = Path(files[-1]).name if files else "готово"
                self.set_status(f"✓ {name}" if len(files) < 2
                                else f"✓ {len(files)} файлов", "done")
                self.app.refresh_library()
            else:
                self.set_status(f"✗ {error or f'yt-dlp: код {code}'}", "failed")

        @work(thread=True, exit_on_error=False)
        def download(self) -> None:
            call = self.app.call_from_thread
            run_download(
                self.url, self.video, self.quality, self.playlist, self.sponsor,
                on_status=lambda text: call(self.set_status, text),
                on_title=lambda title: call(self.show_title, title),
                on_progress=lambda *a: call(self.show_progress, *a),
                on_finish=lambda *a: call(self.finish, *a))

    class FileItem(ListItem):
        def __init__(self, path: Path):
            icon = "▶" if path.suffix.lower() in VIDEO_EXT else "♪"
            super().__init__(Label(f"[{P['base0F']}]{icon}[/] {path.stem}"))
            self.path = path

    class GrabApp(App):
        TITLE = "grab"
        ENABLE_COMMAND_PALETTE = False
        CSS = """
        Screen { background: $background; }
        #banner { height: 1; padding: 0 1; background: $panel; }
        TabbedContent { height: 1fr; }
        TabPane { padding: 1 1 0 1; }

        #dl-form { height: auto; border: solid $surface-lighten-1; padding: 0 1; }
        #dl-form:focus-within { border: solid $primary; }
        #url { margin-bottom: 1; }
        #dl-options { height: auto; }
        #mode { width: auto; margin-right: 2; }
        #quality { width: 16; margin-right: 2; }
        #flags { width: 1fr; height: auto; }
        #go { min-width: 12; }

        #queue { margin-top: 1; border: solid $surface-lighten-1; }
        .job { height: auto; padding: 0 1; margin-bottom: 1; }
        .job-line { height: 1; }
        .job-bar { width: 50; margin-right: 2; }
        .job-status { color: $text-muted; }
        .job.done .job-status { color: $success; }
        .job.failed .job-status { color: $error; }

        #files { width: 45%; border: solid $surface-lighten-1; }
        #files:focus { border: solid $primary; }
        #detail { width: 1fr; }
        #info { height: auto; padding: 0 1; margin-bottom: 1; }
        #chapters { height: 1fr; border: solid $surface-lighten-1; }
        #chapters:focus { border: solid $primary; }

        #player { height: 3; padding: 0 1; border-top: solid $primary; background: $panel; }
        #now { height: 1; }
        #position { height: 1; }
        #position Bar { width: 1fr; }
        """
        BINDINGS = [
            # На ноутбуках F-ряд часто занят медиаклавишами, поэтому ещё 1/2 и Alt+1/Alt+2.
            Binding("1,f1", "tab('tab-dl')", "скачать", key_display="1"),
            Binding("2,f2", "tab('tab-lib')", "библиотека", key_display="2"),
            Binding("alt+1", "tab('tab-dl')", show=False, priority=True),
            Binding("alt+2", "tab('tab-lib')", show=False, priority=True),
            Binding("space", "mpv('cycle pause')", "пауза"),
            Binding("n", "mpv('add chapter 1')", "след. глава"),
            Binding("b", "mpv('add chapter -1')", "пред. глава"),
            Binding("h", "mpv('seek -10')", "−10 с"),
            Binding("l", "mpv('seek 10')", "+10 с"),
            Binding("[", "mpv('add speed -0.25')", "медленнее", show=False),
            Binding("]", "mpv('add speed 0.25')", "быстрее", show=False),
            Binding("s", "stop", "стоп"),
            Binding("r", "refresh_library", "обновить", show=False),
            Binding("q", "quit", "выход"),
        ]

        def __init__(self):
            super().__init__()
            self.player: Mpv | None = None
            self.shown: Media | None = None
            self.pending_chapter: int | None = None
            self.marked: str | None = None

        def compose(self) -> ComposeResult:
            yield Static(
                f"[b {P['base08']}]▌GRAB[/] [{P['base03']}]── скачать · слушать "
                f"по главам ── machine spirit[/]", id="banner")
            with TabbedContent(initial="tab-dl"):
                with TabPane("скачать", id="tab-dl"):
                    with Vertical(id="dl-form"):
                        yield Input(placeholder="ссылка: YouTube или всё, что понимает yt-dlp",
                                    id="url")
                        with Horizontal(id="dl-options"):
                            with RadioSet(id="mode"):
                                yield RadioButton("аудио · mp3", value=True, id="mode-audio")
                                yield RadioButton(f"видео · {VIDEO_FORMAT}", id="mode-video")
                            yield Select([(f"{q}p" if q != "best" else "лучшее", q)
                                          for q in QUALITIES],
                                         value="1080", allow_blank=False,
                                         id="quality", disabled=True)
                            with Vertical(id="flags"):
                                yield Checkbox("вырезать рекламу (SponsorBlock)", True,
                                               id="sponsor")
                                yield Checkbox("весь плейлист", False, id="playlist")
                            yield Button("скачать", id="go", variant="primary")
                    yield VerticalScroll(id="queue")
                with TabPane("библиотека", id="tab-lib"):
                    with Horizontal():
                        yield ListView(id="files")
                        with Vertical(id="detail"):
                            yield Static("", id="info")
                            yield DataTable(id="chapters", cursor_type="row",
                                            zebra_stripes=False)
            with Vertical(id="player"):
                yield Label("■ ничего не играет", id="now")
                yield ProgressBar(total=1, show_eta=False, show_percentage=False,
                                  id="position")
            yield Footer()

        def on_mount(self) -> None:
            self.register_theme(Theme(
                name="machine", dark=True,
                primary=P["base08"], secondary=P["base0F"], accent=P["base0D"],
                foreground=P["base05"], background=P["base00"],
                surface=P["base01"], panel=P["mid"],
                success=P["base0B"], warning=P["base09"], error=P["base08"],
                variables={"footer-key-foreground": P["base08"],
                           "input-selection-background": P["base02"]},
            ))
            self.theme = "machine"
            self.query_one("#files").border_title = "файлы"
            self.query_one("#chapters").border_title = "главы"
            self.query_one("#queue").border_title = "загрузки"
            self.query_one("#dl-form").border_title = "новая загрузка"
            table = self.query_one("#chapters", DataTable)
            table.add_column("", key="mark", width=1)
            table.add_column("время", key="time", width=8)
            table.add_column("глава", key="title")
            self.refresh_library()
            self.set_interval(0.5, self.tick)
            if missing := missing_tools(play=True):
                self.notify("Не найдено: " + ", ".join(missing)
                            + ". Установи их — см. README.", severity="error", timeout=15)
            self.query_one("#url").focus()

        # ── загрузка ──

        @on(RadioSet.Changed, "#mode")
        def mode_changed(self, event: RadioSet.Changed) -> None:
            self.query_one("#quality").disabled = event.pressed.id != "mode-video"

        @on(Input.Submitted, "#url")
        @on(Button.Pressed, "#go")
        def start_download(self) -> None:
            url_input = self.query_one("#url", Input)
            url = url_input.value.strip()
            if not url:
                self.notify("Вставь ссылку", severity="warning")
                return
            job = Job(url,
                      video=self.query_one("#mode-video", RadioButton).value,
                      quality=str(self.query_one("#quality", Select).value),
                      playlist=self.query_one("#playlist", Checkbox).value,
                      sponsor=self.query_one("#sponsor", Checkbox).value)
            queue = self.query_one("#queue", VerticalScroll)
            queue.mount(job, before=0) if queue.children else queue.mount(job)
            url_input.value = ""
            url_input.focus()

        # ── библиотека ──

        def action_refresh_library(self) -> None:
            self.refresh_library()

        def refresh_library(self) -> None:
            files = self.query_one("#files", ListView)
            files.clear()
            paths = library_files()
            if paths:
                files.extend(FileItem(p) for p in paths)
                files.call_after_refresh(setattr, files, "index", 0)
            else:
                files.append(ListItem(Label(f"[{P['base03']}]пусто: скачай что-нибудь (1)[/]"),
                                      disabled=True))

        @on(ListView.Highlighted, "#files")
        def file_highlighted(self, event: ListView.Highlighted) -> None:
            if isinstance(event.item, FileItem):
                self.show_media(probe(event.item.path))

        @on(ListView.Selected, "#files")
        def file_selected(self, event: ListView.Selected) -> None:
            if isinstance(event.item, FileItem):
                self.play(event.item.path)

        @on(DataTable.RowSelected, "#chapters")
        def chapter_selected(self, event: DataTable.RowSelected) -> None:
            if not self.shown or not self.shown.chapters:
                return
            index = int(event.row_key.value)
            if self.player and self.player.alive and self.player.path == self.shown.path:
                self.player.command("set_property", "chapter", index)
            else:
                self.play(self.shown.path, chapter=index)

        def show_media(self, media: Media) -> None:
            self.shown = media
            self.marked = None
            kind = "видео" if media.video else "аудио"
            self.query_one("#info", Static).update(
                f"[b]{media.title}[/]\n"
                f"[{P['base04']}]{media.artist or '—'}[/]\n"
                f"[{P['base03']}]{kind} · {fmt_time(media.duration)} · "
                f"{len(media.chapters)} глав · "
                f"{str(media.path.parent).replace(str(Path.home()), '~')}[/]")
            table = self.query_one("#chapters", DataTable)
            table.clear()
            if not media.chapters:
                table.add_row("", "", f"[{P['base03']}]глав нет, Enter на файле — играть[/]",
                              key="none")
            for i, ch in enumerate(media.chapters):
                table.add_row("", fmt_time(ch.start), ch.title, key=str(i))

        # ── плеер ──

        def play(self, path: Path, chapter: int | None = None) -> None:
            self.action_stop()
            try:
                self.player = Mpv(path, video=path.suffix.lower() in VIDEO_EXT)
            except (OSError, RuntimeError) as exc:
                self.notify(f"mpv: {exc}", severity="error")
                return
            self.pending_chapter = chapter

        def action_mpv(self, cmd: str) -> None:
            """Команда mpv строкой, например 'add chapter 1'."""
            if self.player and self.player.alive:
                self.player.command(*cmd.split())
                self.tick()

        def action_stop(self) -> None:
            if self.player:
                self.player.quit()
                self.player = None
            self.tick()

        def action_tab(self, tab: str) -> None:
            self.query_one(TabbedContent).active = tab
            self.query_one("#url" if tab == "tab-dl" else "#files").focus()

        def tick(self) -> None:
            now = self.query_one("#now", Label)
            bar = self.query_one("#position", ProgressBar)
            player = self.player
            if not player or not player.alive:
                if player:
                    player.quit()
                    self.player = None
                now.update("■ ничего не играет")
                bar.update(total=1, progress=0)
                self.mark_chapter(None)
                return
            duration = player.get("duration")
            if duration and self.pending_chapter is not None:
                player.command("set_property", "chapter", self.pending_chapter)
                self.pending_chapter = None
            pos = player.get("time-pos") or 0
            chapter = player.get("chapter")
            chapters = player.get("chapter-list") or []
            speed = player.get("speed") or 1
            paused = player.get("pause")
            title = player.get("media-title") or player.path.stem
            line = (f"[b {P['base08']}]{'‖' if paused else '▶'}[/] [b]{title}[/]  "
                    f"[{P['base04']}]{fmt_time(pos)} / {fmt_time(duration)}[/]")
            if isinstance(chapter, int) and 0 <= chapter < len(chapters):
                line += (f"  [{P['base0F']}]глава {chapter + 1}/{len(chapters)}:[/] "
                         f"{chapters[chapter].get('title', '')}")
            if speed != 1:
                line += f"  [{P['base0D']}]{speed:g}×[/]"
            now.update(line)
            bar.update(total=duration or 1, progress=pos)
            same = self.shown and self.shown.path == player.path
            self.mark_chapter(chapter if same and isinstance(chapter, int) else None)

        def mark_chapter(self, index: int | None) -> None:
            key = None if index is None or index < 0 else str(index)
            if key == self.marked:
                return
            table = self.query_one("#chapters", DataTable)
            for old, mark in ((self.marked, ""), (key, f"[{P['base08']}]▶[/]")):
                if old is not None and old in table.rows:
                    table.update_cell(old, "mark", mark)
            self.marked = key

        def on_unmount(self) -> None:
            if self.player:
                self.player.quit()

    return GrabApp()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="grab", description="Скачать видео или аудио с главами. Без ссылки — TUI.")
    parser.add_argument("url", nargs="?", help="ссылка; без неё откроется TUI")
    parser.add_argument("-v", "--video", action="store_true", help="видео вместо mp3")
    parser.add_argument("-q", "--quality", choices=QUALITIES, default="1080",
                        help="высота видео (по умолчанию 1080)")
    parser.add_argument("-p", "--playlist", action="store_true", help="весь плейлист")
    parser.add_argument("--keep-ads", action="store_true",
                        help="не вырезать рекламу SponsorBlock")
    a = parser.parse_args()
    if not a.url:
        make_app().run()
        return
    if missing := missing_tools():
        sys.exit("grab: не найдено: " + ", ".join(missing) + ". Установи их — см. README.")
    args, dest = ytdlp_args(a.video, a.quality, a.playlist, not a.keep_ads)
    dest.mkdir(parents=True, exist_ok=True)
    sys.exit(subprocess.call(args + ["--", a.url]))


if __name__ == "__main__":
    main()
