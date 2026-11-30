#!/usr/bin/env python3
"""grab-gui: окно для скачивания. Загрузка та же, что в grab (TUI)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
import grab  # noqa: E402

P = grab.load_palette()
QUALITY_LABELS = ["1080p", "720p", "480p", "лучшее"]

CSS = f"""
window {{ background: {P['base00']}; color: {P['base05']}; font-family: "IBM Plex Sans"; }}
.banner {{ font-family: "BlexMono Nerd Font", monospace; font-size: 15px; }}
.card {{ background: {P['base01']}; border: 1px solid {P['base02']}; border-radius: 6px; padding: 12px; }}
.card-title {{ color: {P['base03']}; font-family: monospace; font-size: 11px; }}
entry {{ background: {P['base00']}; color: {P['base05']}; border: 1px solid {P['base02']};
         border-radius: 6px; min-height: 34px; padding: 0 10px; box-shadow: none; }}
entry:focus-within {{ border-color: {P['base08']}; outline: none; }}
button {{ background: {P['base02']}; color: {P['base05']}; border: none; border-radius: 6px;
          box-shadow: none; padding: 4px 12px; }}
button:hover {{ background: #454545; }}
button:checked {{ background: {P['base08']}; color: #f8f8f8; }}
button.suggested-action {{ background: {P['base08']}; color: #f8f8f8; font-weight: bold; }}
button.suggested-action:hover {{ background: #bd524d; }}
button.flat {{ background: transparent; color: {P['base04']}; }}
button.flat:hover {{ color: {P['base05']}; background: {P['base02']}; }}
checkbutton check {{ border-radius: 3px; }}
checkbutton check:checked {{ background: {P['base08']}; color: #f8f8f8; border-color: {P['base08']}; }}
dropdown button {{ min-height: 30px; }}
list {{ background: transparent; }}
row {{ background: transparent; padding: 0; }}
row:hover {{ background: transparent; }}
.job {{ background: {P['base01']}; border-left: 3px solid {P['base02']}; border-radius: 4px; padding: 8px 12px; }}
.job.done {{ border-left-color: {P['base0B']}; }}
.job.failed {{ border-left-color: {P['base08']}; }}
.job-title {{ font-weight: bold; }}
.dim {{ color: {P['base03']}; }}
.ok {{ color: {P['base0B']}; }}
.err {{ color: {P['base08']}; }}
progressbar trough {{ background: {P['base02']}; min-height: 4px; border-radius: 2px; }}
progressbar progress {{ background: {P['base08']}; min-height: 4px; border-radius: 2px; }}
.job.done progressbar progress {{ background: {P['base0B']}; }}
.empty {{ color: {P['base03']}; }}
"""


def open_path(path: Path) -> None:
    """Открыть папку в файловом менеджере, не засоряя терминал его логами."""
    subprocess.Popen(["xdg-open", str(path)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def play(path: Path) -> None:
    """mpv с окном: главы видны на полосе перемотки, PgUp/PgDn — между главами."""
    subprocess.Popen(
        ["mpv", "--force-window=yes", "--save-position-on-quit",
         f"--watch-later-dir={grab.STATE_DIR / 'positions'}", str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True)


class JobRow(Gtk.Box):
    def __init__(self, url: str, video: bool, quality: str,
                 playlist: bool, sponsor: bool):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("job")
        self.files: list[str] = []
        kind = "▶ видео" if video else "♪ аудио"

        self.title = Gtk.Label(label=url, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("job-title")
        self.bar = Gtk.ProgressBar()
        line = Gtk.Box(spacing=8)
        self.status = Gtk.Label(label=f"{kind} · в очереди", xalign=0, hexpand=True,
                                ellipsize=Pango.EllipsizeMode.END)
        self.status.add_css_class("dim")
        self.kind = kind
        self.play_btn = Gtk.Button(label="▶ играть", visible=False)
        self.play_btn.add_css_class("flat")
        self.play_btn.connect("clicked", lambda *_: play(Path(self.files[-1])))
        self.folder_btn = Gtk.Button(label="папка", visible=False)
        self.folder_btn.add_css_class("flat")
        self.folder_btn.connect("clicked", lambda *_: open_path(Path(self.files[-1]).parent))
        for w in (self.status, self.play_btn, self.folder_btn):
            line.append(w)
        for w in (self.title, self.bar, line):
            self.append(w)

        ui = lambda fn: (lambda *a: GLib.idle_add(fn, *a))  # noqa: E731
        threading.Thread(target=grab.run_download, daemon=True, kwargs=dict(
            url=url, video=video, quality=quality, playlist=playlist, sponsor=sponsor,
            on_status=ui(self.set_status), on_title=ui(self.title.set_label),
            on_progress=ui(self.progress), on_finish=ui(self.finish))).start()

    def set_status(self, text: str) -> bool:
        self.status.set_label(f"{self.kind} · {text}")
        return False

    def progress(self, status, done, total, speed, eta) -> bool:
        if status == "finished":
            self.bar.set_fraction(1)
            return self.set_status("обработка ffmpeg…")
        if done is not None and total:
            self.bar.set_fraction(min(done / total, 1))
        pct = f"{done / total * 100:.0f}% · " if done is not None and total else ""
        return self.set_status(
            f"{pct}{grab.fmt_bytes(speed)}/с · ещё {grab.fmt_time(eta)}")

    def finish(self, code: int, error: str, files: list[str]) -> bool:
        self.files = files
        self.status.remove_css_class("dim")
        if code == 0:
            self.bar.set_fraction(1)
            self.add_css_class("done")
            self.status.add_css_class("ok")
            self.set_status(f"✓ {len(files)} файлов" if len(files) > 1 else "✓ готово")
            if files:
                self.play_btn.set_visible(True)
                self.folder_btn.set_visible(True)
        else:
            self.add_css_class("failed")
            self.status.add_css_class("err")
            self.status.set_tooltip_text(error)
            self.set_status(f"✗ {error or f'yt-dlp: код {code}'}")
        return False


class GrabWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application):
        super().__init__(application=app, title="grab")
        self.set_default_size(680, 560)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for side in ("top", "bottom", "start", "end"):
            getattr(root, f"set_margin_{side}")(18)
        self.set_child(root)

        banner = Gtk.Label(xalign=0)
        banner.add_css_class("banner")
        banner.set_markup(
            f'<span foreground="{P["base08"]}" weight="bold">▌GRAB</span>'
            f'<span foreground="{P["base03"]}">  ── скачать · слушать по главам</span>')
        root.append(banner)

        # ── форма ──
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("card")
        root.append(card)
        label = Gtk.Label(label="НОВАЯ ЗАГРУЗКА", xalign=0)
        label.add_css_class("card-title")
        card.append(label)

        url_row = Gtk.Box(spacing=8)
        self.url = Gtk.Entry(hexpand=True,
                             placeholder_text="ссылка: YouTube или всё, что понимает yt-dlp")
        self.url.connect("activate", self.start)
        paste = Gtk.Button(label="вставить")
        paste.connect("clicked", lambda *_: self.paste(force=True))
        url_row.append(self.url)
        url_row.append(paste)
        card.append(url_row)

        opts = Gtk.Box(spacing=8)
        self.audio = Gtk.ToggleButton(label="♪ аудио · mp3", active=True)
        self.video = Gtk.ToggleButton(label="▶ видео · mkv")
        self.video.set_group(self.audio)
        self.quality = Gtk.DropDown.new_from_strings(QUALITY_LABELS)
        self.quality.set_sensitive(False)
        self.video.connect("toggled", lambda b: self.quality.set_sensitive(b.get_active()))
        self.sponsor = Gtk.CheckButton(label="вырезать рекламу", active=True)
        self.sponsor.set_tooltip_text("SponsorBlock: вырезает рекламные вставки")
        self.playlist = Gtk.CheckButton(label="весь плейлист")
        go = Gtk.Button(label="скачать")
        go.add_css_class("suggested-action")
        go.connect("clicked", self.start)
        spacer = Gtk.Box(hexpand=True)
        for w in (self.audio, self.video, self.quality, self.sponsor,
                  self.playlist, spacer, go):
            opts.append(w)
        card.append(opts)

        # ── очередь ──
        self.jobs = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.jobs.set_placeholder(self._empty())
        scroller = Gtk.ScrolledWindow(vexpand=True, child=self.jobs)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        root.append(scroller)

        # ── низ ──
        bottom = Gtk.Box(spacing=8)
        for text, cb in (("папка аудио", lambda *_: self.open_dir(grab.AUDIO_DIR)),
                         ("папка видео", lambda *_: self.open_dir(grab.VIDEO_DIR)),
                         ("библиотека и главы (TUI)", self.open_tui)):
            b = Gtk.Button(label=text)
            b.add_css_class("flat")
            b.connect("clicked", cb)
            bottom.append(b)
        root.append(bottom)

        self.connect("notify::is-active", lambda *_: self.paste())

    def _empty(self) -> Gtk.Widget:
        lbl = Gtk.Label(label="пока пусто — вставь ссылку и жми Enter")
        lbl.add_css_class("empty")
        lbl.set_margin_top(40)
        return lbl

    def paste(self, force: bool = False) -> None:
        """Подставить ссылку из буфера, если поле пустое (или по кнопке)."""
        if not force and (self.url.get_text() or not self.is_active()):
            return
        clipboard = Gdk.Display.get_default().get_clipboard()

        def done(cb, result):
            try:
                text = (cb.read_text_finish(result) or "").strip()
            except GLib.Error:
                return
            if text.startswith(("http://", "https://")) and (force or not self.url.get_text()):
                self.url.set_text(text)
                self.url.set_position(-1)

        clipboard.read_text_async(None, done)

    def start(self, *_):
        url = self.url.get_text().strip()
        if not url:
            self.url.grab_focus()
            return
        video = self.video.get_active()
        quality = grab.QUALITIES[self.quality.get_selected()]
        row = JobRow(url, video, quality, self.playlist.get_active(),
                     self.sponsor.get_active())
        self.jobs.prepend(row)
        self.url.set_text("")
        self.url.grab_focus()

    def open_dir(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        open_path(path)

    def open_tui(self, *_):
        cmd = [sys.executable, str(Path(__file__).with_name("grab.py"))]
        try:
            subprocess.Popen(["foot", "--title=grab", *cmd], start_new_session=True)
        except OSError:
            subprocess.Popen(["xdg-terminal-exec", *cmd], start_new_session=True)


class GrabApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="io.github.grab",
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_activate(self):
        win = self.props.active_window
        if not win:
            settings = Gtk.Settings.get_default()
            if hasattr(Gtk, "InterfaceColorScheme"):  # GTK ≥ 4.20
                settings.set_property("gtk-interface-color-scheme", Gtk.InterfaceColorScheme.DARK)
            else:
                settings.set_property("gtk-application-prefer-dark-theme", True)
            provider = Gtk.CssProvider()
            provider.load_from_string(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            win = GrabWindow(self)
        win.present()


def main() -> None:
    app = GrabApp()
    # Ctrl+C в терминале: закрыть окно спокойно, без трейсбэка.
    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
        add_signal = GLibUnix.signal_add
    except (ValueError, ImportError):
        add_signal = GLib.unix_signal_add
    add_signal(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda: app.quit() or False)
    sys.exit(app.run(sys.argv[:1]))


if __name__ == "__main__":
    main()
