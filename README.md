# grab

Скачивает видео и аудио через [yt-dlp](https://github.com/yt-dlp/yt-dlp) со вшитыми **главами**, обложкой и метаданными. Слушать или смотреть можно по главам: в TUI-плеере на [mpv](https://mpv.io) или в любом плеере, который понимает главы (на Android, например, [AntennaPod](https://antennapod.org)).

*Downloads video/audio with embedded chapters, cover and metadata via yt-dlp, with a terminal UI and a chapter-aware player (mpv).*

Идея выросла из zsh-функции `pod-grab`: скачать подкаст с YouTube в mp3 с главами и слушать офлайн.

## Что есть

- **`grab`**: TUI на [Textual](https://textual.textualize.io).
  - Вкладка «скачать»: ссылка, режим «авто» (музыка или подкаст — по данным сайта: известный трек или категория Music любой длины, включая часовые миксы, — музыка; интервью, выпуски и разборы — подкаст), подкаст mp3, музыка mp3 или видео mp4 (H.264 — открывается везде, в том числе прямо в Telegram), качество, вырезать рекламу (SponsorBlock), весь плейлист; очередь с прогрессом.
  - Вкладка «библиотека»: файлы разделами (подкасты, музыка, видео) и их главы, Enter на главе прыгает к ней; **m** перекладывает файл из подкастов в музыку и обратно (вместе с расшифровкой).
  - Плеер: аудио играет без окна, видео открывается в окне mpv; продолжает с того места, где остановился.
  - Расшифровка речи в текст: **t** на файле или галочка «расшифровать в текст» при скачивании.
  - В Zotero: **z** на файле или галочка «добавить в Zotero» при скачивании.
- **`grab URL`**: просто скачать mp3 (подкаст), без интерфейса; **`grab -m URL`** — музыку (своя папка, имя «исполнитель - трек», из клипов вырезаются разговоры), **`grab -v URL`** — видео. **`grab -t URL`** — скачать и расшифровать, **`grab -t файл.mp3`** — расшифровать готовый файл, **`grab -t ~/Лекции/`** — всю папку (уже расшифрованные пропускаются, поэтому прерванный запуск можно просто повторить).
- **`grab -z URL`**: скачать и добавить в Zotero, **`grab -tz URL`** — вместе с текстом, **`grab -z файл.mp4`** — уже скачанный файл.

### Расшифровка в текст

Локально и бесплатно, через [whisper.cpp](https://github.com/ggml-org/whisper.cpp) с моделью Whisper large-v3-turbo. Рядом с файлом появляются:
- `название.md` — текст по главам, абзацы с отметками времени `[12:34]`. Удобно отдавать ИИ: «сделай конспект», «где говорили про X»;
- `название.srt` — субтитры, mpv подхватывает их сам.

Модель (~550 МБ) скачивается при первой расшифровке в `~/.local/share/grab/models`. Через Nix whisper.cpp собран с Vulkan и считает на видеокарте: час речи — несколько минут. Без видеокарты работает на процессоре, медленнее.

### Zotero

Ролик становится источником в Zotero, и для этого не нужно открывать сайт. Zotero должен быть запущен; запись создаётся через тот же локальный порт, что у Zotero Connector (Settings → Advanced → «Allow other applications to communicate with Zotero», включено по умолчанию). Ключ API не нужен.

В записи («Video Recording», для аудио не с видеосайтов — «Podcast»): название, канал, дата, длительность, описание, ссылка на оригинал. Заметки:
- ссылка на скачанный файл: клик открывает его в программе по умолчанию (например, `grab-play`), а не на сайте. Прикрепить файл через этот порт Zotero не даёт, поэтому именно ссылка. Если файл перенести, она сломается. Без текста в эту же заметку идут главы;
- расшифровка, если она есть: с галочкой «расшифровать» или `-tz` запись создаётся после неё;
- заготовка из `zotero_note`, если задана, например «Что утверждают | Насколько надёжно | Что это значит для меня».

Из имени канала убираются знаки, которые ломают ключи Better BibTeX и имена заметок: «Канал? | Имя» → «Канал - Имя».

Один и тот же ролик второй раз не добавляется (список отправленных — `~/.local/state/grab/zotero-sent.txt`).

## Установка

Работает на **Linux** и **macOS**. Windows не поддерживается: плеер управляет mpv через unix-сокет.

grab использует внешние программы:
- `ffmpeg` — обязательно, для mp3, обложек и глав;
- `mpv` — для плеера;
- `deno` — желательно: YouTube требует решать JS-задачи, и yt-dlp делает это через deno;
- `whisper-cli` из [whisper.cpp](https://github.com/ggml-org/whisper.cpp) — только для расшифровки в текст.

### Nix / NixOS

Все зависимости приходят сами:

```sh
nix run github:Dachqnirel/grab            # TUI
nix run github:Dachqnirel/grab -- URL     # просто mp3
nix profile install github:Dachqnirel/grab
```

В конфигурации NixOS или Home Manager:

```nix
# flake.nix
inputs.grab.url = "github:Dachqnirel/grab";
# модуль
environment.systemPackages = [ inputs.grab.packages.${pkgs.stdenv.hostPlatform.system}.default ];
```

### Любой дистрибутив Linux и macOS (pipx)

1. Поставь внешние программы пакетным менеджером:

   | Система | Команда |
   |---|---|
   | Arch, Manjaro | `sudo pacman -S ffmpeg mpv deno python-pipx`, whisper.cpp — из AUR (`whisper.cpp-vulkan`) |
   | Debian, Ubuntu, Mint | `sudo apt install ffmpeg mpv pipx`, deno — `curl -fsSL https://deno.land/install.sh \| sh` |
   | Fedora | `sudo dnf install ffmpeg mpv pipx` (ffmpeg из RPM Fusion), deno — как выше |
   | openSUSE | `sudo zypper install ffmpeg mpv python3-pipx`, deno — как выше |
   | macOS | `brew install ffmpeg mpv deno pipx whisper-cpp` |

2. Поставь grab:

   ```sh
   pipx install "git+https://github.com/Dachqnirel/grab"
   ```

   Вместе с grab ставятся Textual и свежий yt-dlp. Если в системе нет своего `yt-dlp`, grab возьмёт этот.

3. Обновление (полезно, когда YouTube снова что-то ломает):

   ```sh
   pipx upgrade grab && pipx runpip grab install -U "yt-dlp[default]"
   ```

Если какой-то программы не хватает, grab напишет, какой именно.

### Интерфейс mpv с главами (необязательно)

Через Nix видео сразу открывается с [uosc](https://github.com/tomasklaen/uosc): меню глав на клавише C. Без Nix поставь uosc в mpv по [инструкции](https://github.com/tomasklaen/uosc#install) — grab подхватит его сам.

## Клавиши TUI

| Клавиша | Что |
|---|---|
| 1 / 2 (или Alt+1 / Alt+2, F1 / F2) | вкладки «скачать» / «библиотека»; в поле ссылки работают только Alt+1 / Alt+2 |
| Enter на файле | играть (продолжит с места остановки) |
| Enter на главе | перейти к главе |
| Space | пауза |
| n / b | следующая / предыдущая глава |
| l / h | +10 / −10 секунд |
| ] / [ | скорость ±0.25 |
| s | остановить плеер |
| x (в поле ссылки — Alt+X) или кнопка «✕ стоп» у загрузки | остановить загрузку; недокачанные файлы удаляются, готовые файлы плейлиста остаются |
| t | расшифровать выбранный файл в текст (прогресс — во вкладке «скачать») |
| z | добавить выбранный файл в Zotero (с расшифровкой, если она уже есть) |
| o | открыть текст расшифровки |
| m | переложить выбранный файл: подкаст ↔ музыка (если «авто» ошиблось) |
| q | выход |

Видео открывается в mpv с интерфейсом [uosc](https://github.com/tomasklaen/uosc): главы отмечены на полосе перемотки (наведи, чтобы увидеть название), **C** открывает список глав, **правая кнопка мыши** — меню, PgUp/PgDn переключают главы.

## Плеер `grab-play`

Тот же mpv с uosc, но отдельно от TUI: `grab-play файл…` (или `grab --play`). Пакет Nix ставит ярлык «grab play» для видео и аудио, поэтому в Dolphin он есть в меню «Открыть с помощью». У аудио тоже окно с полосой перемотки. В конце файла плеер не закрывается, а встаёт на паузу. Место и скорость запоминаются. Цвета и шрифт берутся из `palette_file`.

| Клавиша | Что |
|---|---|
| → коротко / удерживать | +5 с / вдвое быстрее, пока держишь |
| ← | −5 с |
| Shift+← / Shift+→ | −30 / +30 с |
| j / l | −10 / +10 с |
| Ctrl+← / Ctrl+→ | предыдущая / следующая глава |
| колесо мыши | перемотка ±5 с |
| ↑ / ↓ | громкость |
| [ / ] | скорость ±0.1 |
| { / } | скорость ±0.5 |
| Backspace | обычная скорость |
| Space / k | пауза |
| c / p / o | главы / файлы в папке / открыть файл |
| правая кнопка мыши | меню |

Клавиши — в `mpv/input.conf`, удержание → — в `mpv/grab.lua`.

## Настройки

Всё необязательно. Скопируй [`config.example.toml`](config.example.toml) в `~/.config/grab/config.toml`. Любой ключ переопределяется переменной `GRAB_<KEY>`, например `GRAB_PROXY=`.

| Ключ | По умолчанию | Что |
|---|---|---|
| `audio_dir` | `~/Music/Podcasts` | куда класть подкасты (аудио) |
| `music_dir` | `~/Music/Songs` | куда класть музыку (`grab -m`, «музыка» в TUI) |
| `video_dir` | `~/Videos/grab` | куда класть видео |
| `proxy` / `proxy_file` | — | прокси для yt-dlp: адрес строкой или файл с адресом |
| `cookies` | `auto` | `auto` берёт профиль Firefox; иначе значение как у `--cookies-from-browser` (`chrome+gnomekeyring`, `firefox:/путь`); `""` отключает |
| `video_format` | `mp4` | `mp4` (H.264 + AAC, совместим со всем, до 1080p в H.264) или `mkv` |
| `remote_components` | `ejs:github` | свежий решатель JS-задач YouTube с GitHub yt-dlp; `""` — только из пакета |
| `whisper_model` | `large-v3-turbo-q5_0` | модель whisper.cpp по имени ([список](https://huggingface.co/ggerganov/whisper.cpp/tree/main): `large-v3-turbo`, `medium`, `small`…) или путь к `ggml-*.bin` |
| `whisper_language` | `auto` | язык речи: `auto`, `ru`, `en`… |
| `whisper_device` | `auto` | видеокарта: `auto` — дискретная, если есть; номер — конкретная; `cpu` — без видеокарты |
| `zotero_collection` | — | коллекция в Zotero по имени (эмодзи в начале можно не писать) или `L1` — корень библиотеки; по умолчанию та, что выбрана в Zotero |
| `zotero_tags` | — | метки через запятую |
| `zotero_note` | — | заготовка заметки: заголовки через `\|` или с новой строки |
| `zotero_url` | `http://127.0.0.1:23119` | адрес Zotero |
| `palette_file` | — | своя палитра base16 (`base00 = "181818"` …) |

### YouTube: «Sign in to confirm you're not a bot»

YouTube требует cookies браузера, где ты заходил на YouTube:
- **Firefox** подхватывается сам, включая новое место профиля `~/.config/mozilla/firefox`.
- **Chrome/Chromium вне GNOME/KDE** (niri, sway, Hyprland): укажи связку ключей явно, например `cookies = "chrome+gnomekeyring"`. Иначе yt-dlp пишет `cannot decrypt v11 cookies: no key found`.

### YouTube: «n challenge solving failed», «No video formats found»

Когда YouTube меняет плеер, решатель JS-задач из пакета устаревает. Поэтому grab по умолчанию берёт свежий решатель с GitHub yt-dlp (`--remote-components ejs:github`). Если ошибка всё равно есть, обнови сам yt-dlp: `nix flake update` в клоне репозитория или новая версия из пакетов дистрибутива.

## Тема

По умолчанию «машинный минимализм»: Base16 Default Dark (графит), красный акцент `#ab4642`, бронза `#a16946`. Чтобы взять цвета системы, укажи `palette_file`.

## Лицензия

MIT
