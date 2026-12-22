#!/usr/bin/env python3
"""grab: качает видео и аудио через yt-dlp и играет их по главам через mpv.

grab                 открыть TUI
grab URL             скачать аудио (mp3) без TUI, как pod-grab
grab -v URL          скачать видео
grab -t URL|ФАЙЛ|ПАПКА…  расшифровать речь в текст (whisper.cpp); уже готовые пропускает
grab -z URL|ФАЙЛ…    добавить в Zotero (запущенный): данные, главы, текст, ссылка на файл
"""

from __future__ import annotations

import argparse
import glob
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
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
MUSIC_DIR = Path(setting("music_dir", "~/Music/Songs")).expanduser()
# Три вида загрузок — три папки; library_groups() показывает их разделами.
KINDS = {"podcast": "подкаст", "music": "музыка", "video": "видео"}


def kind_of(path: Path) -> str:
    """Вид файла по папке, где он лежит (иначе — по расширению)."""
    for kind, folder in (("music", MUSIC_DIR), ("video", VIDEO_DIR), ("podcast", AUDIO_DIR)):
        if path.parent == folder:
            return kind
    return "video" if path.suffix.lower() in VIDEO_EXT else "podcast"


KIND_DIRS = {"podcast": AUDIO_DIR, "music": MUSIC_DIR, "video": VIDEO_DIR}


# Разговорные слова в названии: «Music», но это выпуск, интервью или разбор
TALK_WORDS = re.compile(
    r"подкаст|podcast|интервью|interview|выпуск|episode|\bep\.?\s*\d|разбор|"
    r"обзор|review|reaction|реакция|лекци|lecture|\btalk|беседа|"
    r"история создания|documentary|документальн", re.I)


def guess_kind(categories: str, track: str, duration: str = "", title: str = "") -> str:
    """Режим «авто»: музыка или подкаст по данным сайта.
    Трек известен (YouTube Music, «Provided to YouTube») — музыка. Категория Music —
    тоже музыка любой длины (часовые миксы, радио, lofi), если в названии нет
    разговорных слов (интервью, выпуск, разбор…). Остальное — подкаст.
    Ошиблось — m в библиотеке перекладывает."""
    if track and track != "NA":
        return "music"
    if "Music" in categories and not TALK_WORDS.search(title or ""):
        return "music"
    return "podcast"


def move_to_kind(path: Path, kind: str) -> Path:
    """Переложить файл в папку вида kind вместе с текстом (.md, .srt) рядом.
    Имя занято — добавляется « (2)», « (3)»…"""
    dest_dir = KIND_DIRS[kind]
    dest_dir.mkdir(parents=True, exist_ok=True)
    target, n = dest_dir / path.name, 2
    while target.exists():
        target = dest_dir / f"{path.stem} ({n}){path.suffix}"
        n += 1
    sidecars = [path.with_suffix(ext) for ext in (".md", ".srt") if path.with_suffix(ext).exists()]
    shutil.move(path, target)
    for side in sidecars:
        shutil.move(side, target.with_suffix(side.suffix))
    return target
# Прокси: строкой или файлом, где первая строка — адрес (чтобы не хранить пароль в конфиге).
PROXY = setting("proxy") if "GRAB_PROXY" in os.environ else (
    setting("proxy") or read_first_line(setting("proxy_file")))
# Cookies: "auto" = профиль Firefox, если есть; иначе как в yt-dlp --cookies-from-browser.
_cookies = setting("cookies", "auto")
COOKIES = firefox_profile() if _cookies == "auto" else _cookies
# Видео: mp4 (H.264, открывается везде, в т.ч. в Telegram) или mkv.
VIDEO_FORMAT = setting("video_format", "mp4").lower()
# Решатель JS-задач YouTube (EJS) из пакета быстро устаревает: свежий берём с GitHub yt-dlp.
REMOTE_COMPONENTS = setting("remote_components", "ejs:github")
# Расшифровка речи (whisper.cpp): модель по имени или путь к ggml-*.bin; язык или auto.
WHISPER_MODEL = setting("whisper_model", "large-v3-turbo-q5_0")
WHISPER_LANGUAGE = setting("whisper_language", "auto")
# Видеокарта: auto — дискретная, если есть (на ноутбуках Vulkan первой отдаёт встроенную);
# номер — конкретная; cpu — без видеокарты.
WHISPER_DEVICE = setting("whisper_device", "auto").lower()
MODELS_DIR = Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser() / "grab/models"
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-{}.bin"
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
    "|%(progress.speed)s|%(progress.eta)s|%(progress.tmpfilename)s"
)
TUI_FLAGS = [
    "--quiet", "--progress", "--newline", "--no-simulate", "--color", "never",
    "--progress-template", PROGRESS_TEMPLATE,
    "--print", "before_dl:GRABTITLE|%(title)s",
    "--print", "before_dl:GRABKIND|%(categories)s|%(track)s|%(duration)s|%(title)s",
    "--print", "after_move:GRABFILE|%(filepath)s",
]


# ── yt-dlp ──────────────────────────────────────────────────────────

def ytdlp_args(video: bool, quality: str = "1080", playlist: bool = False,
               sponsorblock: bool = True, music: bool = False) -> tuple[list[str], Path]:
    """Аргументы yt-dlp без ссылки и папка, куда ляжет файл.

    music: mp3 в папку музыки, имя «исполнитель - трек» (если сайт их знает),
    SponsorBlock вырезает и разговоры в клипах (music_offtopic)."""
    music = music and not video
    dest = VIDEO_DIR if video else MUSIC_DIR if music else AUDIO_DIR
    name = ("%(artist,uploader)s - %(track,title)s.%(ext)s" if music
            else "%(uploader)s - %(title)s.%(ext)s")
    args = [
        *ytdlp_command(),
        "--embed-metadata", "--embed-thumbnail", "--embed-chapters",
        "-o", str(dest / name),
        "--yes-playlist" if playlist else "--no-playlist",
        # Rutube, VK и др. отдают видео кусками (HLS): параллельно в разы быстрее
        "--concurrent-fragments", "8",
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
        # Нет отдельной звуковой дорожки (Rutube, VK) — самый лёгкий вариант с видео:
        # звук в нём тот же, а качать в разы меньше. --audio-quality 0: лучший VBR.
        args += ["-f", "ba/w", "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    if sponsorblock:
        args += ["--sponsorblock-remove", "sponsor,music_offtopic" if music else "sponsor"]
    return args, dest


class Cancel:
    """Флажок отмены загрузки: stop() из интерфейса убивает yt-dlp и его ffmpeg."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.cancelled = False

    def stop(self) -> None:
        self.cancelled = True
        proc = self.proc
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, 15)
            except ProcessLookupError:
                pass


def remove_partials(tmpfiles: set[str], keep: list[str], since: float) -> None:
    """Убрать то, что начатая загрузка успела насоздавать (.part, .ytdl, -Frag,
    несклеенные дорожки .fNNN, обложку для встраивания), — только файлы этой
    загрузки (не старше её начала) и не готовые файлы плейлиста из keep."""
    keep_set = {str(Path(k)) for k in keep}
    for tmp in tmpfiles:
        t = Path(tmp)
        base = re.sub(r"(\.f[0-9]+)?\.[^.]+$", "", t.name.removesuffix(".part"))
        for f in t.parent.glob(glob.escape(base) + ".*"):
            try:
                fresh = f.stat().st_mtime >= since - 2
            except OSError:
                continue
            if fresh and f.is_file() and str(f) not in keep_set:
                f.unlink(missing_ok=True)


# YouTube иногда отдаёт 400/403 на уже выданную ссылку на поток (протухла,
# сервер капризничает); повторный запуск yt-dlp берёт новую и докачивает
# остальное — готовые файлы плейлиста он пропускает.
TRANSIENT = re.compile(r"HTTP Error (400|403)|unable to download video data", re.I)
RETRIES = 2


def run_download(url, video, quality, playlist, sponsor, *,
                 on_status, on_title, on_progress, on_finish,
                 cancel: Cancel | None = None, music: bool = False,
                 auto: bool = False) -> None:
    """run_download_once с повтором при временных ошибках YouTube (TRANSIENT)."""
    done: list[str] = []
    for attempt in range(RETRIES + 1):
        result: list = []
        run_download_once(url, video, quality, playlist, sponsor,
                          on_status=on_status, on_title=on_title, on_progress=on_progress,
                          on_finish=lambda *a: result.extend(a),
                          cancel=cancel, music=music, auto=auto)
        code, error, files = result
        done += [f for f in files if f not in done]
        if code in (0, -1) or not TRANSIENT.search(error or "") or attempt == RETRIES:
            break
        on_status(f"ошибка YouTube, пробую ещё раз ({attempt + 1}/{RETRIES})…")
        time.sleep(3)
    on_finish(code, error, done)


def run_download_once(url, video, quality, playlist, sponsor, *,
                      on_status, on_title, on_progress, on_finish,
                      cancel: Cancel | None = None, music: bool = False,
                      auto: bool = False) -> None:
    """Скачать одну ссылку, сообщая о ходе через колбэки. Блокирует: звать из потока.

    on_progress(status, done, total, speed, eta); on_finish(code, error, files).
    При отмене (cancel.stop()) on_finish получает код -1, недокачанное удаляется.
    auto: качать как подкаст, а готовые файлы, похожие на музыку (guess_kind),
    переложить в папку музыки.
    """
    args, dest = ytdlp_args(video, quality, playlist, sponsor, music)
    dest.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    kinds: list[str] = []  # guess_kind для каждого файла из files
    guess = "podcast"
    error = ""
    try:
        proc = subprocess.Popen(
            args + TUI_FLAGS + ["--", url],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, bufsize=1,
            start_new_session=True)  # своя группа: стоп гасит и ffmpeg
    except OSError as exc:
        on_finish(1, str(exc), files)
        return
    tmpfiles: set[str] = set()
    started = time.time()
    if cancel:
        cancel.proc = proc
        if cancel.cancelled:  # нажали стоп, пока запускались
            cancel.stop()
    on_status("получаю данные…")
    assert proc.stdout
    for line in proc.stdout:
        line = line.rstrip()
        if line.startswith("GRAB|"):
            parts = line.split("|")
            if len(parts) >= 8:
                _, status, done, total, estimate, speed, eta = parts[:7]
                tmp = "|".join(parts[7:])
                if tmp and tmp != "NA":
                    tmpfiles.add(tmp)
                on_progress(status, number(done), number(total) or number(estimate),
                            number(speed), number(eta))
        elif line.startswith("GRABTITLE|"):
            on_title(line.split("|", 1)[1])
        elif line.startswith("GRABKIND|"):
            # GRABKIND|категории|трек|длительность|название (в названии бывает «|»)
            parts = line.split("|", 4)
            if len(parts) == 5:
                guess = guess_kind(parts[1], parts[2], parts[3], parts[4])
        elif line.startswith("GRABFILE|"):
            files.append(line.split("|", 1)[1])
            kinds.append(guess)
        elif line.startswith("ERROR"):
            error = line.removeprefix("ERROR:").strip()
    code = proc.wait()
    if cancel and cancel.cancelled:
        remove_partials(tmpfiles, files, started)
        code = -1
    if auto and not video:
        for i, (f, kind) in enumerate(zip(files, kinds)):
            if kind == "music" and Path(f).exists():
                try:
                    files[i] = str(move_to_kind(Path(f), "music"))
                except OSError:
                    pass
    on_finish(code, error, files)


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
    tags: dict[str, str] = field(default_factory=dict)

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
                 float(fmt.get("duration") or 0), chapters, tags)


def library_groups() -> list[tuple[str, list[Path]]]:
    """Разделы библиотеки: подкасты, видео, музыка (её больше всего — внизу); свежие сверху."""
    groups = []
    for title, folder in (("подкасты", AUDIO_DIR), ("видео", VIDEO_DIR), ("музыка", MUSIC_DIR)):
        files = [p for p in folder.iterdir()
                 if p.is_file() and p.suffix.lower() in AUDIO_EXT | VIDEO_EXT] \
            if folder.is_dir() else []
        groups.append((title, sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)))
    return groups


# ── расшифровка (whisper.cpp) ───────────────────────────────────────

# Видеокарта одна: расшифровки идут по очереди.
TRANSCRIBE_LOCK = threading.Lock()


def whisper_command() -> str | None:
    return shutil.which("whisper-cli") or shutil.which("whisper-cpp")


def transcript_path(media: Path) -> Path:
    """Текст лежит рядом с файлом: «название.md» (и субтитры «название.srt»)."""
    return media.with_suffix(".md")


def model_file() -> Path:
    if WHISPER_MODEL.endswith(".bin") or "/" in WHISPER_MODEL:
        return Path(WHISPER_MODEL).expanduser()
    return MODELS_DIR / f"ggml-{WHISPER_MODEL}.bin"


def ensure_model(on_status) -> Path:
    """Модель whisper; при первом запуске скачивается (~550 МБ для large-v3-turbo-q5_0)."""
    path = model_file()
    if path.exists():
        return path
    if path.suffix != ".bin" or "/" in WHISPER_MODEL:
        raise RuntimeError(f"модель не найдена: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    with urllib.request.urlopen(MODEL_URL.format(WHISPER_MODEL), timeout=30) as resp, \
            part.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while chunk := resp.read(1 << 20):
            out.write(chunk)
            done += len(chunk)
            if total:
                on_status(f"качаю модель {WHISPER_MODEL}: {done * 100 // total}% "
                          f"из {fmt_bytes(total)}", done / total * 100)
    part.rename(path)
    return path


def fmt_stamp(seconds: float, hours: bool = False) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if hours else f"{s // 60:02d}:{s % 60:02d}"


def transcript_markdown(media: Media, segments: list[tuple[float, str]]) -> str:
    """Текст по главам, абзац примерно раз в минуту с отметкой времени."""
    lines = [f"# {media.title}", ""]
    meta = [x for x in (media.artist, fmt_time(media.duration), media.path.name) if x]
    lines += [" · ".join(meta), ""]
    chapters = media.chapters or [Chapter(0, media.duration, "")]
    bounds = [c.start for c in chapters[1:]] + [float("inf")]
    hours = media.duration >= 3600
    chapter = -1
    para: list[str] = []
    para_start = 0.0

    def flush():
        if para:
            lines.extend([f"**[{fmt_stamp(para_start, hours)}]** " + " ".join(para), ""])
            para.clear()

    for start, text in segments:
        while chapter + 1 < len(chapters) and (chapter < 0 or start >= bounds[chapter]):
            flush()
            chapter += 1
            ch = chapters[chapter]
            if ch.title:
                lines += [f"## {chapter + 1}. {ch.title} [{fmt_stamp(ch.start, hours)}]", ""]
        if para and start - para_start >= 60 and para[-1][-1:] in ".?!…":
            flush()
        if not para:
            para_start = start
        para.append(text)
    flush()
    return "\n".join(lines).rstrip() + "\n"


def whisper_device_args(whisper: str, model: Path, wav: Path) -> list[str]:
    """Аргументы выбора устройства. auto: whisper.cpp печатает список видеокарт Vulkan
    при запуске — читаем его и сразу останавливаем процесс."""
    if WHISPER_DEVICE == "cpu":
        return ["-ng"]
    if WHISPER_DEVICE.isdigit():
        return ["-dev", WHISPER_DEVICE]
    devices: list[tuple[int, bool]] = []
    try:
        proc = subprocess.Popen([whisper, "-m", str(model), "-f", str(wav), "-d", "10"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True)
        assert proc.stderr
        for line in proc.stderr:
            if m := re.match(r"ggml_vulkan: (\d+) = .*\buma: (\d)", line):
                devices.append((int(m.group(1)), m.group(2) == "0"))
            elif "whisper_init" in line or "load_backend" in line and devices:
                break
        proc.kill()
        proc.wait()
    except OSError:
        return []
    discrete = [index for index, dedicated in devices if dedicated]
    return ["-dev", str(discrete[0])] if discrete else []


def detect_language(whisper: str, model: Path, wav: Path, duration: float,
                    device: list[str]) -> str:
    """Язык по трём кускам по 10 с из 25/50/75% записи: в начале часто тишина и шум,
    и whisper принимает их за английский."""
    if WHISPER_LANGUAGE != "auto":
        return WHISPER_LANGUAGE
    if duration < 60:
        return "auto"
    probe_wav = wav.with_name("probe.wav")
    inputs: list[str] = []
    for part in (0.25, 0.5, 0.75):
        inputs += ["-ss", f"{duration * part:.0f}", "-t", "10", "-i", str(wav)]
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex",
                        "[0][1][2]concat=n=3:v=0:a=1", "-ar", "16000", "-ac", "1",
                        "-c:a", "pcm_s16le", str(probe_wav)], check=True,
                       stdin=subprocess.DEVNULL)
        out = subprocess.run([whisper, "-m", str(model), "-f", str(probe_wav), "-l", "auto",
                              "-dl", *device], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=120).stderr
    except (OSError, subprocess.SubprocessError):
        return "auto"
    m = re.search(r"auto-detected language: (\w+)", out)
    return m.group(1) if m else "auto"


# Что whisper «слышит» в тишине: выучил на титрах YouTube и фильмов.
HALLUCINATIONS = re.compile(
    r"субтитр|продолжение следует|спасибо за просмотр|подписывайтесь на канал"
    r"|thank you for watching|thanks for watching|amara\.org", re.IGNORECASE)


def transcribe(path: Path, *, on_status, on_progress=lambda pct: None) -> Path:
    """Расшифровать файл в «название.md» и «название.srt». Блокирует: звать из потока."""
    whisper = whisper_command()
    if not whisper:
        raise RuntimeError("нет whisper-cli (whisper.cpp) — см. README")
    with TRANSCRIBE_LOCK:
        model = ensure_model(lambda text, pct: (on_status(text), on_progress(pct)))
        media = probe(path)
        with tempfile.TemporaryDirectory(prefix="grab-whisper-") as tmp:
            wav, out = Path(tmp) / "audio.wav", Path(tmp) / "out"
            on_status("готовлю звук…")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vn",
                            "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
                           check=True, stdin=subprocess.DEVNULL)
            device = whisper_device_args(whisper, model, wav)
            on_status("определяю язык…")
            language = detect_language(whisper, model, wav, media.duration, device)
            on_status("расшифровываю…")
            # -mc 0: каждый кусок без оглядки на прошлый текст — иначе на длинных
            # записях whisper зацикливается на одной фразе или пропускает десятки минут.
            proc = subprocess.Popen(
                [whisper, "-m", str(model), "-f", str(wav), "-l", language, "-mc", "0",
                 *device, "-oj", "-of", str(out), "-pp", "-np"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL, text=True, bufsize=1)
            assert proc.stderr
            tail: list[str] = []
            for line in proc.stderr:
                if m := re.search(r"progress\s*=\s*(\d+)%", line):
                    on_progress(int(m.group(1)))
                    on_status(f"расшифровываю… {m.group(1)}%")
                elif line.strip():
                    tail = (tail + [line.strip()])[-3:]
            if proc.wait() != 0:
                raise RuntimeError("whisper: " + (tail[-1] if tail else f"код {proc.returncode}"))
            data = json.loads(out.with_suffix(".json").read_text(errors="replace"))
            timed = [(seg["offsets"]["from"] / 1000, seg["offsets"]["to"] / 1000,
                      seg["text"].strip())
                     for seg in data.get("transcription", [])
                     if seg["text"].strip() and not HALLUCINATIONS.search(seg["text"])]
    path.with_suffix(".srt").write_text(srt(timed))
    md = transcript_path(path)
    md.write_text(transcript_markdown(media, [(start, text) for start, _, text in timed]))
    return md


def srt(segments: list[tuple[float, float, str]]) -> str:
    def stamp(t: float) -> str:
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "".join(f"{i}\n{stamp(a)} --> {stamp(b)}\n{text}\n\n"
                   for i, (a, b, text) in enumerate(segments, 1))


# ── Zotero ──────────────────────────────────────────────────────────
# Запись создаётся через локальный порт запущенного Zotero — тот же, куда пишет
# Zotero Connector из браузера, ключ API не нужен. Всё берётся из самого файла:
# yt-dlp кладёт туда название, автора, дату, описание, ссылку и главы.

ZOTERO_URL = setting("zotero_url", "http://127.0.0.1:23119").rstrip("/")
# Коллекция по имени (или C12 / L1); "" — та, что сейчас выбрана в Zotero, как у Connector
ZOTERO_COLLECTION = setting("zotero_collection", "")
ZOTERO_TAGS = [t.strip() for t in setting("zotero_tags", "").split(",") if t.strip()]
# Заметка-заготовка к каждой записи: строки через перевод строки или «|»
ZOTERO_NOTE = [t.strip() for t in re.split(r"\n|\|", setting("zotero_note", "")) if t.strip()]
ZOTERO_SENT = STATE_DIR / "zotero-sent.txt"
COLLAPSED_FILE = STATE_DIR / "collapsed.txt"  # свёрнутые разделы библиотеки


def load_collapsed() -> set[str]:
    try:
        return {l for l in COLLAPSED_FILE.read_text().splitlines() if l}
    except OSError:
        return set()


def save_collapsed(titles: set[str]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    COLLAPSED_FILE.write_text("".join(t + "\n" for t in sorted(titles)))
SITES = {"youtube.com": "YouTube", "youtu.be": "YouTube", "rutube.ru": "Rutube",
         "vkvideo.ru": "VK Видео", "vk.com": "VK Видео", "vimeo.com": "Vimeo",
         "twitch.tv": "Twitch"}


class ZoteroError(RuntimeError):
    pass


def zotero_post(endpoint: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{ZOTERO_URL}/connector/{endpoint}", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Zotero-Connector-API-Version": "3"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        raise ZoteroError(f"Zotero ответил {exc.code}: {exc.read()[:200].decode(errors='replace')}")
    except (urllib.error.URLError, OSError) as exc:
        raise ZoteroError("Zotero не запущен (или выключен «Allow other applications»): "
                          f"{getattr(exc, 'reason', exc)}")
    try:
        return json.loads(body or b"{}")
    except ValueError:
        return {}


def zotero_target(name: str) -> str:
    """ID коллекции для updateSession: «L1», «C12» или поиск по имени (эмодзи в начале не важны)."""
    if re.fullmatch(r"[LC]\d+", name):
        return name
    targets = zotero_post("getSelectedCollection", {}).get("targets", [])
    bare = lambda t: re.sub(r"^\W+", "", t).casefold()  # noqa: E731
    for t in targets:
        if t["name"] == name or bare(t["name"]) == bare(name):
            return t["id"]
    raise ZoteroError(f"в Zotero нет коллекции «{name}»")


def note_html(md: str) -> str:
    """Расшифровка grab (markdown) → HTML заметки Zotero."""
    out = []
    for line in md.splitlines():
        if not line.strip():
            continue
        text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(line))
        if line.startswith("## "):
            out.append(f"<h2>{text[3:]}</h2>")
        elif line.startswith("# "):
            out.append(f"<h1>{text[2:]}</h1>")
        else:
            out.append(f"<p>{text}</p>")
    return "\n".join(out)


def creator_name(name: str) -> str:
    """Имя канала без знаков, которые ломают ключи Better BibTeX и имена заметок в Obsidian:
    «Зачем мы такие? | Альбина Галлямова» → «Зачем мы такие - Альбина Галлямова»."""
    name = re.sub(r"\s*[|/\\]+\s*", " - ", name)
    name = re.sub(r'[?:*"<>#^\[\]]', "", name)
    name = re.sub(r"\s+", " ", re.sub(r"(\s*-\s*){2,}", " - ", name))
    return name.strip(" -")


def source_url(media: Media) -> str:
    """Ссылка на оригинал: yt-dlp пишет её в теги purl и comment."""
    for key in ("purl", "comment"):
        value = media.tags.get(key, "").strip()
        if re.match(r"https?://\S+$", value):
            return value
    return ""


def zotero_item(media: Media) -> dict:
    url = source_url(media)
    host = re.sub(r"^(www|m)\.", "", urllib.parse.urlsplit(url).hostname or "")
    site = next((name for domain, name in SITES.items()
                 if host == domain or host.endswith("." + domain)), "")
    video = media.video or bool(site)
    date = media.tags.get("date", "")
    if re.fullmatch(r"\d{8}", date):
        date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    item: dict = {
        "id": "grab",
        "itemType": "videoRecording" if video else "podcast",
        "title": media.title,
        "date": date,
        "url": url,
        "runningTime": fmt_time(media.duration) if media.duration else "",
        "abstractNote": media.tags.get("description", "").strip(),
        "accessDate": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "creators": [{"lastName": creator_name(media.artist), "fieldMode": 1,
                      "creatorType": "director" if video else "podcaster"}]
                    if creator_name(media.artist) else [],
        "tags": [{"tag": t} for t in ZOTERO_TAGS],
        "notes": [],
        "attachments": [],
    }
    if video and site:
        item["studio"] = site
    # Файл прикрепить через этот порт Zotero не даёт, поэтому — ссылкой в заметке:
    # клик открывает его в программе по умолчанию (grab-play), без сайта.
    head = (f'<h2>{html.escape(media.title)}</h2>'
            f'<p>▶ <a href="{media.path.as_uri()}">{html.escape(media.path.name)}</a></p>')
    md = transcript_path(media.path)
    if not md.exists() and media.chapters:
        head += "<p><b>Главы</b></p>" + "".join(
            f"<p>{fmt_time(c.start)} — {html.escape(c.title)}</p>" for c in media.chapters)
    item["notes"].append({"note": head})
    if ZOTERO_NOTE:
        item["notes"].append({"note": "".join(f"<h3>{html.escape(t)}</h3><p></p>"
                                              for t in ZOTERO_NOTE)})
    if md.exists():
        item["notes"].append({"note": note_html(md.read_text(errors="replace"))})
    return item


def zotero_sent() -> set[str]:
    try:
        return set(ZOTERO_SENT.read_text().splitlines())
    except OSError:
        return set()


def send_to_zotero(path: Path, *, again: bool = False) -> str:
    """Создать запись в Zotero по скачанному файлу. Возвращает, что сделано."""
    media = probe(path)
    key = source_url(media) or str(path.resolve())
    if not again and key in zotero_sent():
        return f"уже в Zotero: {media.title}"
    item = zotero_item(media)
    target = zotero_target(ZOTERO_COLLECTION) if ZOTERO_COLLECTION else None
    session = uuid.uuid4().hex
    zotero_post("saveItems", {"sessionID": session, "uri": item["url"] or path.as_uri(),
                              "items": [item]})
    ZOTERO_SENT.parent.mkdir(parents=True, exist_ok=True)
    with ZOTERO_SENT.open("a") as f:
        f.write(key + "\n")
    if target:  # сохраняется в выбранную коллекцию, отсюда — переносится в нужную
        zotero_post("updateSession", {"sessionID": session, "tags": ZOTERO_TAGS,
                                      "target": target})
    return f"в Zotero: {media.title}"


# ── mpv через JSON IPC ──────────────────────────────────────────────

def has_uosc() -> bool:
    """uosc подключён: в пакете Nix (GRAB_UOSC=1) или в ~/.config/mpv/scripts."""
    if os.environ.get("GRAB_UOSC") == "1":
        return True
    mpv_dir = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "mpv/scripts"
    return (mpv_dir / "uosc").is_dir() or (mpv_dir / "uosc.lua").is_file()


PLAYER_DIR = Path(__file__).resolve().parent / "mpv"  # input.conf и grab.lua


def player_args(*, window: bool) -> list[str]:
    """Общие настройки mpv: позиция, клавиши, цвета палитры в uosc."""
    P = load_palette()
    h = lambda k: P[k].lstrip("#")
    args = [
        "mpv", "--no-terminal",
        "--save-position-on-quit",  # продолжится с того же места (и той же скорости)
        f"--watch-later-dir={STATE_DIR / 'positions'}",
        "--title=${media-title} · grab",
        f"--osd-color={P['base05']}", f"--osd-border-color={P['base00']}",
    ]
    if P.get("font"):
        args.append(f"--osd-font={P['font']}")
    if (PLAYER_DIR / "input.conf").is_file():
        args.append(f"--input-conf={PLAYER_DIR / 'input.conf'}")
    if (PLAYER_DIR / "grab.lua").is_file():
        args.append(f"--scripts-append={PLAYER_DIR / 'grab.lua'}")
    if window and has_uosc():
        # uosc рисует свой интерфейс вместо стандартного, в цветах палитры
        opts = {
            "controls": "menu,gap,chapters,gap,<video,audio>subtitles,<has_many_audio>audio,"
                        "space,speed,space,items,gap,fullscreen",
            "color": f"foreground={h('base08')},foreground_text={h('base07')},"
                     f"background={h('base00')},background_text={h('base05')},"
                     f"curtain={h('deep')},success={h('base0B')},error={h('base08')}",
            "border_radius": P.get("radius", "4"),
            "timeline_persistency": "paused,audio",
            "controls_persistency": "paused,audio",
            "speed_step": "0.1",
        }
        args += ["--osc=no", "--osd-bar=no"]
        args += [f"--script-opts-append=uosc-{k}={v}" for k, v in opts.items()]
    elif not window:
        args.append("--no-video")
    args += os.environ.get("GRAB_MPV_ARGS", "").split()
    (STATE_DIR / "positions").mkdir(parents=True, exist_ok=True)
    return args


class Mpv:
    """Один запущенный mpv. Аудио играет без окна, видео в своём окне."""

    def __init__(self, path: Path, video: bool):
        self.path = path
        self._dir = Path(tempfile.mkdtemp(prefix="grab-"))
        sock_path = self._dir / "mpv.sock"
        args = player_args(window=video) + [f"--input-ipc-server={sock_path}", "--", str(path)]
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
    "base07": "#f8f8f8", "deep": "#101010", "mid": "#202020",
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
    if m := re.search(r'^\s*sans\s*=\s*"([^"]+)"', text, re.M):
        colors["font"] = m.group(1)
    if m := re.search(r'^\s*radius\s*=\s*(\d+)', text, re.M):
        colors["radius"] = m.group(1)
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
                     playlist: bool, sponsor: bool, transcribe: bool = False,
                     zotero: bool = False, music: bool = False, auto: bool = False):
            super().__init__(classes="job")
            self.url, self.video, self.quality = url, video, quality
            self.music = music and not video
            self.auto = auto and not video and not self.music
            self.kind = ("видео" if video else "музыка" if self.music
                         else "авто" if self.auto else "подкаст")
            self.playlist, self.sponsor = playlist, sponsor
            self.transcribe, self.zotero = transcribe, zotero
            self.cancel = Cancel()
            self.running = True

        def compose(self) -> ComposeResult:
            yield Label(f"[{P['base03']}]{self.kind} ·[/] {self.url}", classes="job-title")
            with Horizontal(classes="job-line"):
                yield ProgressBar(total=100, show_eta=False, classes="job-bar")
                yield Button("✕ стоп", classes="job-stop", tooltip="остановить загрузку (x)")
                yield Label("в очереди", classes="job-status")

        @on(Button.Pressed, ".job-stop")
        def stop_pressed(self, event: Button.Pressed) -> None:
            event.stop()
            self.stop()

        def stop(self) -> None:
            if not self.running or self.cancel.cancelled:
                return
            self.set_status("останавливаю…")
            self.query_one(".job-stop", Button).disabled = True
            self.cancel.stop()

        def on_mount(self) -> None:
            self.download()

        def set_status(self, text: str, css: str | None = None) -> None:
            label = self.query_one(".job-status", Label)
            label.update(text)
            if css:
                self.add_class(css)

        def show_title(self, title: str) -> None:
            self.query_one(".job-title", Label).update(
                f"[{P['base03']}]{self.kind} ·[/] [b]{title}[/]")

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
            self.running = False
            self.query_one(".job-stop", Button).display = False
            if code == -1:
                self.set_status("■ остановлено" + (f" · готово файлов: {len(files)}" if files else ""),
                                "failed")
                if files:
                    self.app.refresh_library()
                return
            if code == 0:
                self.query_one(ProgressBar).update(progress=100)
                name = Path(files[-1]).name if files else "готово"
                self.set_status(f"✓ {name}" if len(files) < 2
                                else f"✓ {len(files)} файлов", "done")
                if self.auto:
                    kinds = {KINDS[kind_of(Path(f))] for f in files}
                    self.query_one(".job-title", Label).update(
                        f"[{P['base03']}]{' + '.join(sorted(kinds)) or 'авто'} ·[/] "
                        f"[b]{Path(files[-1]).stem if files else self.url}[/]")
                self.app.refresh_library()
                for f in map(Path, files):
                    if self.transcribe:  # в Zotero — когда будет готов текст
                        self.app.add_transcription(f, zotero=self.zotero)
                    elif self.zotero:
                        self.app.add_zotero(f)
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
                on_finish=lambda *a: call(self.finish, *a),
                cancel=self.cancel, music=self.music, auto=self.auto)

    class TranscribeJob(Vertical):
        """Расшифровка одного файла в очереди."""

        def __init__(self, path: Path, zotero: bool = False):
            super().__init__(classes="job")
            self.path, self.zotero = path, zotero

        def compose(self) -> ComposeResult:
            yield Label(f"[{P['base03']}]текст ·[/] [b]{self.path.stem}[/]", classes="job-title")
            with Horizontal(classes="job-line"):
                yield ProgressBar(total=100, show_eta=False, classes="job-bar")
                yield Label("в очереди", classes="job-status")

        def on_mount(self) -> None:
            self.run()

        def set_status(self, text: str, css: str | None = None) -> None:
            self.query_one(".job-status", Label).update(text)
            if css:
                self.add_class(css)

        def set_progress(self, pct: float) -> None:
            self.query_one(ProgressBar).update(progress=pct)

        def done(self, md: Path) -> None:
            self.set_progress(100)
            self.set_status(f"✓ {md.name}", "done")
            self.app.transcript_ready(self.path)
            if self.zotero:
                self.app.add_zotero(self.path)

        def failed(self, error: str) -> None:
            self.set_status(f"✗ {error}", "failed")
            if self.zotero:  # запись нужна и без текста
                self.app.add_zotero(self.path)

        @work(thread=True, exit_on_error=False)
        def run(self) -> None:
            call = self.app.call_from_thread
            if TRANSCRIBE_LOCK.locked():
                call(self.set_status, "ждёт: идёт другая расшифровка")
            try:
                md = transcribe(self.path,
                                on_status=lambda t: call(self.set_status, t),
                                on_progress=lambda p: call(self.set_progress, p))
            except Exception as exc:  # noqa: BLE001 — показать любую ошибку в строке
                call(self.failed, str(exc))
                return
            call(self.done, md)

    class FileItem(ListItem):
        def __init__(self, path: Path):
            icon = {"video": "▶", "music": "♫", "podcast": "♪"}[kind_of(path)]
            super().__init__(Label(f"[{P['base0F']}]{icon}[/] {path.stem}"))
            self.path = path

    class GroupItem(ListItem):
        """Заголовок раздела библиотеки; Enter сворачивает и разворачивает."""
        def __init__(self, title: str, count: int, collapsed: bool):
            arrow = "▸" if collapsed else "▾"
            super().__init__(Label(f"[b {P['base08']}]{arrow} {title}[/] "
                                   f"[{P['base03']}]{count}[/]"), classes="group")
            self.title = title

    NARROW = 100  # колонок: уже — интерфейс складывается в столбик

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
        .job-bar { width: 1fr; max-width: 50; margin-right: 2; }
        .job-status { color: $text-muted; }
        .job-stop { width: auto; min-width: 8; height: 1; border: none; margin-right: 2;
                    padding: 0 1; background: $error 30%; color: $text; }
        .job-stop:hover { background: $error 60%; }
        .job.done .job-status { color: $success; }
        .job.failed .job-status { color: $error; }

        #files { width: 45%; border: solid $surface-lighten-1; }
        #files:focus { border: solid $primary; }
        #detail { width: 1fr; }
        #info { height: auto; padding: 0 1; margin-bottom: 1; }
        #chapters { height: 1fr; border: solid $surface-lighten-1; }
        #chapters:focus { border: solid $primary; }

        /* Узкое окно (меньше NARROW колонок): всё друг под другом */
        Screen.narrow #lib { layout: vertical; }
        Screen.narrow #files { width: 100%; height: 1fr; }
        Screen.narrow #detail { width: 100%; height: 1fr; }
        Screen.narrow #dl-options { layout: vertical; }
        Screen.narrow #mode, Screen.narrow #quality { margin: 0 0 1 0; }
        Screen.narrow #go { width: 100%; }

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
            Binding("x", "stop_download", "стоп загрузки"),
            Binding("alt+x", "stop_download", show=False, priority=True),  # из поля ссылки
            Binding("t", "transcribe", "в текст"),
            Binding("z", "zotero", "в Zotero"),
            Binding("o", "open_text", "открыть текст", show=False),
            Binding("m", "move_kind", "подкаст ↔ музыка"),
            Binding("r", "refresh_library", "обновить", show=False),
            Binding("q", "quit", "выход"),
        ]

        def __init__(self):
            super().__init__()
            self.player: Mpv | None = None
            self.shown: Media | None = None
            self.pending_chapter: int | None = None
            self.marked: str | None = None
            self.collapsed = load_collapsed()

        def on_resize(self, event) -> None:
            self.screen.set_class(event.size.width < NARROW, "narrow")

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
                                yield RadioButton("авто · mp3", value=True, id="mode-auto",
                                                  tooltip="музыка или подкаст — по данным сайта; "
                                                          "ошиблось — m в библиотеке")
                                yield RadioButton("подкаст · mp3", id="mode-audio")
                                yield RadioButton("музыка · mp3", id="mode-music")
                                yield RadioButton(f"видео · {VIDEO_FORMAT}", id="mode-video")
                            yield Select([(f"{q}p" if q != "best" else "лучшее", q)
                                          for q in QUALITIES],
                                         value="1080", allow_blank=False,
                                         id="quality", disabled=True)
                            with Vertical(id="flags"):
                                yield Checkbox("вырезать рекламу (SponsorBlock)", True,
                                               id="sponsor")
                                yield Checkbox("весь плейлист", False, id="playlist")
                                yield Checkbox("расшифровать в текст", False, id="transcribe")
                                yield Checkbox("добавить в Zotero", False, id="zotero")
                            yield Button("скачать", id="go", variant="primary")
                    yield VerticalScroll(id="queue")
                with TabPane("библиотека", id="tab-lib"):
                    with Horizontal(id="lib"):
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
                      sponsor=self.query_one("#sponsor", Checkbox).value,
                      transcribe=self.query_one("#transcribe", Checkbox).value,
                      zotero=self.query_one("#zotero", Checkbox).value,
                      music=self.query_one("#mode-music", RadioButton).value,
                      auto=self.query_one("#mode-auto", RadioButton).value)
            queue = self.query_one("#queue", VerticalScroll)
            queue.mount(job, before=0) if queue.children else queue.mount(job)
            url_input.value = ""
            url_input.focus()

        # ── библиотека ──

        def action_move_kind(self) -> None:
            """m: файл из подкастов — в музыку и обратно (видео остаётся видео)."""
            media = self.shown
            if not media or not media.path.exists():
                self.notify("Выбери файл в библиотеке (2)", severity="warning")
                return
            kind = kind_of(media.path)
            if kind == "video":
                self.notify("Видео остаётся в видео", severity="warning")
                return
            to = "podcast" if kind == "music" else "music"
            try:
                new = move_to_kind(media.path, to)
            except OSError as exc:
                self.notify(f"Не получилось переложить: {exc}", severity="error")
                return
            if self.player and self.player.alive and self.player.path == media.path:
                self.player.path = new
            self.notify(f"{new.stem} → {KINDS[to]}")
            self.refresh_library()

        def action_refresh_library(self) -> None:
            self.refresh_library()

        def refresh_library(self, focus_group: str | None = None) -> None:
            files = self.query_one("#files", ListView)
            files.clear()
            groups = library_groups()
            if any(paths for _, paths in groups):
                target, count = None, 0
                for title, paths in groups:
                    if not paths:
                        continue
                    closed = title in self.collapsed
                    files.append(GroupItem(title, len(paths), closed))
                    if focus_group == title or (target is None and focus_group is None and closed):
                        target = count
                    count += 1
                    if not closed:
                        if target is None and focus_group is None:
                            target = count
                        files.extend(FileItem(p) for p in paths)
                        count += len(paths)
                files.call_after_refresh(setattr, files, "index", target or 0)
            else:
                files.append(ListItem(Label(f"[{P['base03']}]пусто: скачай что-нибудь (1)[/]"),
                                      disabled=True))

        @on(ListView.Highlighted, "#files")
        def file_highlighted(self, event: ListView.Highlighted) -> None:
            if isinstance(event.item, FileItem):
                self.show_media(probe(event.item.path))

        @on(ListView.Selected, "#files")
        def file_selected(self, event: ListView.Selected) -> None:
            if isinstance(event.item, GroupItem):
                self.collapsed ^= {event.item.title}
                save_collapsed(self.collapsed)
                self.refresh_library(focus_group=event.item.title)
                return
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
            kind = KINDS[kind_of(media.path)]
            self.query_one("#info", Static).update(
                f"[b]{media.title}[/]\n"
                f"[{P['base04']}]{media.artist or '—'}[/]\n"
                f"[{P['base03']}]{kind} · {fmt_time(media.duration)} · "
                f"{len(media.chapters)} глав · "
                f"{str(media.path.parent).replace(str(Path.home()), '~')}[/]"
                + (f"\n[{P['base0B']}]✓ текст: {transcript_path(media.path).name}  (o — открыть)[/]"
                   if transcript_path(media.path).exists()
                   else f"\n[{P['base03']}]t — расшифровать в текст[/]")
                + (f"\n[{P['base0B']}]✓ в Zotero[/]" if self.in_zotero(media)
                   else f"\n[{P['base03']}]z — добавить в Zotero[/]"))
            table = self.query_one("#chapters", DataTable)
            table.clear()
            if not media.chapters:
                table.add_row("", "", f"[{P['base03']}]глав нет, Enter на файле — играть[/]",
                              key="none")
            for i, ch in enumerate(media.chapters):
                table.add_row("", fmt_time(ch.start), ch.title, key=str(i))

        # ── расшифровка ──

        def add_transcription(self, path: Path, zotero: bool = False) -> None:
            queue = self.query_one("#queue", VerticalScroll)
            job = TranscribeJob(path, zotero)
            queue.mount(job, before=0) if queue.children else queue.mount(job)

        def action_transcribe(self) -> None:
            if not self.shown:
                self.notify("Выбери файл в библиотеке (2)", severity="warning")
                return
            if not whisper_command():
                self.notify("Нет whisper-cli (whisper.cpp) — см. README", severity="error")
                return
            md = transcript_path(self.shown.path)
            if md.exists():
                self.notify(f"Текст уже есть: {md.name}. o — открыть; "
                            "удали файл, чтобы расшифровать заново.")
                return
            self.add_transcription(self.shown.path)
            self.notify("Расшифровка добавлена — прогресс во вкладке «скачать» (1)")

        def action_open_text(self) -> None:
            md = transcript_path(self.shown.path) if self.shown else None
            if not md or not md.exists():
                self.notify("Текста нет: t — расшифровать", severity="warning")
                return
            subprocess.Popen(["xdg-open", str(md)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)

        # ── Zotero ──

        @staticmethod
        def in_zotero(media: Media) -> bool:
            return (source_url(media) or str(media.path.resolve())) in zotero_sent()

        def add_zotero(self, path: Path) -> None:
            def send() -> None:
                try:
                    text, severity = send_to_zotero(path), "information"
                except ZoteroError as exc:
                    text, severity = f"{path.stem}: {exc}", "error"
                self.call_from_thread(self.zotero_done, path, text, severity)
            self.run_worker(send, thread=True, exit_on_error=False)

        def zotero_done(self, path: Path, text: str, severity: str) -> None:
            self.notify(text, severity=severity, timeout=8 if severity == "error" else 4)
            if self.shown and self.shown.path == path:
                self.show_media(self.shown)

        def action_zotero(self) -> None:
            if not self.shown:
                self.notify("Выбери файл в библиотеке (2)", severity="warning")
                return
            self.add_zotero(self.shown.path)

        def transcript_ready(self, path: Path) -> None:
            self.notify(f"Готово: {transcript_path(path).name}")
            if self.shown and self.shown.path == path:
                self.show_media(self.shown)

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

        def action_stop_download(self) -> None:
            """x — остановить самую свежую идущую загрузку."""
            for job in self.query(Job):
                if job.running and not job.cancel.cancelled:
                    job.stop()
                    return
            self.notify("Нет идущих загрузок", timeout=3)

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
    parser.add_argument("url", nargs="*", help="ссылка; без неё откроется TUI. "
                        "С -t можно дать файлы и папки (лекции целиком)")
    parser.add_argument("-v", "--video", action="store_true", help="видео вместо mp3")
    parser.add_argument("-m", "--music", action="store_true",
                        help="музыка: mp3 в папку музыки (music_dir), имя «исполнитель - трек»")
    parser.add_argument("-q", "--quality", choices=QUALITIES, default="1080",
                        help="высота видео (по умолчанию 1080)")
    parser.add_argument("-p", "--playlist", action="store_true", help="весь плейлист")
    parser.add_argument("--keep-ads", action="store_true",
                        help="не вырезать рекламу SponsorBlock")
    parser.add_argument("-t", "--transcribe", action="store_true",
                        help="расшифровать в текст (.md и .srt рядом с файлом); "
                             "вместо ссылки можно дать путь к файлу")
    parser.add_argument("-z", "--zotero", action="store_true",
                        help="добавить в Zotero (он должен быть запущен): название, автор, "
                             "дата, главы, текст (с -t) и ссылка на файл; "
                             "вместо ссылки можно дать путь к файлу")
    parser.add_argument("-P", "--play", action="store_true",
                        help="открыть файлы в плеере grab (так его зовёт Dolphin); "
                             "без файлов — пустое окно, куда можно бросить файл")
    a = parser.parse_args()
    if a.play:
        cli_play([Path(u).expanduser() for u in a.url])
    if not a.url:
        make_app().run()
        return
    local = [Path(u).expanduser() for u in a.url]
    if (a.transcribe or a.zotero) and all(p.exists() for p in local):
        files = media_in(local)
        code = cli_transcribe(files) if a.transcribe else 0
        sys.exit(code or (cli_zotero(files) if a.zotero else 0))
    if missing := missing_tools():
        sys.exit("grab: не найдено: " + ", ".join(missing) + ". Установи их — см. README.")
    args, dest = ytdlp_args(a.video, a.quality, a.playlist, not a.keep_ads, a.music)
    dest.mkdir(parents=True, exist_ok=True)
    if not (a.transcribe or a.zotero):
        sys.exit(subprocess.call(args + ["--", *a.url]))
    # Несколько ссылок: скачать и сразу обработать каждую, ошибки не останавливают очередь.
    # В Zotero — после расшифровки, чтобы текст попал в запись.
    failed = 0
    for n, url in enumerate(a.url, 1):
        if len(a.url) > 1:
            print(f"\n══ {n}/{len(a.url)}: {url}")
        with tempfile.NamedTemporaryFile("r", prefix="grab-files-", suffix=".txt") as listing:
            code = subprocess.call(args + ["--print-to-file", "after_move:%(filepath)s",
                                           listing.name, "--", url])
            files = [Path(line) for line in listing.read().splitlines() if line]
        if code:
            failed += 1
            continue
        bad = bool(a.transcribe and cli_transcribe(files))
        if a.zotero and cli_zotero(files):  # и без текста, если расшифровка не вышла
            bad = True
        failed += bad
    sys.exit(1 if failed else 0)


def cli_zotero(files: list[Path]) -> int:
    failed = 0
    for f in files:
        try:
            print(f"  ✓ {send_to_zotero(f)}")
        except ZoteroError as exc:
            print(f"  ✗ {f.name}: {exc}", file=sys.stderr)
            failed += 1
    return 1 if failed else 0


def cli_play(paths: list[Path]) -> None:
    """Плеер для файлового менеджера: окно uosc и для видео, и для аудио."""
    if not shutil.which("mpv"):
        sys.exit("grab: не найден mpv. Установи его — см. README.")
    args = player_args(window=True) + [
        "--force-window=immediate",  # у аудио тоже окно с полосой перемотки
        "--keep-open=yes",           # в конце не закрываться, а встать на паузу
        "--idle=once",
        "--", *map(str, paths),
    ]
    os.execvp("mpv", args)


def media_in(paths: list[Path]) -> list[Path]:
    """Файлы как есть, из папок — все аудио и видео (с подпапками), по имени."""
    found: list[Path] = []
    for p in paths:
        if p.is_dir():
            found += sorted(f for f in p.rglob("*")
                            if f.is_file() and f.suffix.lower() in AUDIO_EXT | VIDEO_EXT)
        else:
            found.append(p)
    return found


def cli_transcribe(files: list[Path]) -> int:
    if not whisper_command():
        print("grab: нет whisper-cli (whisper.cpp) — см. README", file=sys.stderr)
        return 1
    todo = [f for f in files if not transcript_path(f).exists()]
    if skipped := len(files) - len(todo):
        print(f"уже расшифровано, пропускаю: {skipped}")
    failed = 0
    started = time.monotonic()
    for n, f in enumerate(todo, 1):
        print(f"[{n}/{len(todo)}] {f.name}")
        last = [""]

        def status(text: str) -> None:
            if text != last[0]:
                print(f"\r  {text}\033[K", end="", flush=True)
                last[0] = text
        try:
            md = transcribe(f, on_status=status)
        except KeyboardInterrupt:
            print("\nостановлено; готовые тексты сохранены, повторный запуск продолжит")
            return 130
        except Exception as exc:  # noqa: BLE001 — одна ошибка не останавливает остальные
            print(f"\n  ✗ {exc}", file=sys.stderr)
            failed += 1
            continue
        print(f"\r  ✓ {md.name}\033[K")
    if len(todo) > 1:
        print(f"готово: {len(todo) - failed} из {len(todo)} за {fmt_time(time.monotonic() - started)}")
    return 1 if failed else 0


if __name__ == "__main__":
    main()
