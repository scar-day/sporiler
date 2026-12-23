<div align="center">

# 🎧 Sporiler

**Telegram бот со скачкой треков с площадок (Spotify, YouTube Music, YouTube)**

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.x-2CA5E0?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![uv](https://img.shields.io/badge/uv-ready-DE5FE9?logo=uv&logoColor=white)](https://docs.astral.sh/uv/)
[![CI](https://github.com/scar-day/sporiler/actions/workflows/ci.yml/badge.svg)](https://github.com/scar-day/sporiler/actions/workflows/ci.yml)
[![Docker](https://github.com/scar-day/sporiler/actions/workflows/docker.yml/badge.svg)](https://github.com/scar-day/sporiler/pkgs/container/sporiler)
[![Telegram](https://img.shields.io/badge/Telegram-@sporiler__app-2CA5E0?logo=telegram&logoColor=white)](https://t.me/sporiler_app)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Публичный инстанс: **https://t.me/sporiler_app**

Свой асинхронный пайплайн вместо `spotdl`:<br/>
**поиск ~0.8s** · **скачивание без перекодировки** · **кэш `file_id` (< 0.2s)** · **синхронизированные тексты (LRC)**

</div>

---

## ✨ Возможности

- **Быстрый inline-режим** в любом чате, группе или ЛС (`@your_bot название трека`).
- **Поиск напрямую по YouTube** через флаг `--youtube` (`--yt` / `-yt`) с автоматической фильтрацией 24/7 трансляций.
- **Тексты песен с таймлайном (LRC)** через `--lyrics` (`--txt` / `--lrc`) из **LRCLIB** с fallback на YouTube Music.
- **Поддержка ссылок** Spotify (`track`, `album`, `playlist`) и YouTube (`watch`, `youtu.be`, `music.youtube.com`, `shorts`).
- **Работает без ключей Spotify:** без `SPOTIFY_CLIENT_ID`/`SECRET` автоматически использует YouTube Music + iTunes, а ссылки Spotify разбирает напрямую через публичный embed/oEmbed.
- **Богатые метаданные и теги:**
  - метка **`🅴`** (Explicit) в начале названия, год, альбом, жанр и просмотры в inline-выдаче;
  - очистка дублей в названиях (`Artist - Artist - Song` -> `Artist - Song`, удаление `- Topic`, `VEVO`, `Official`);
  - вшивание MP4/ID3 тегов через `mutagen` (название, артист, альбом, год, жанр, `rtng=1` / `ITUNESADVISORY=1`, обложка `600x600`, текст песни `©lyr` / `USLT`).
- **Кэш в SQLite (WAL):** кросс-поиск по `track_key`, `isrc` и `yt_video_id` + single-flight дедупликация одновременных запросов.
- **Автоочистка канала-хранилища:** опция `DELETE_STORAGE_MESSAGE=true` удаляет временное сообщение с треком из storage-чата сразу после отправки пользователю.
- **Режимы работы (`BOT_MODE`):** `ALL`, `ONLY_INLINE`, `ONLY_MESSAGE`.
- **Чистый вывод:** никаких лишних подписей (`caption`) под отправленным аудио.

---

## ⚡️ Почему быстрее `spotdl`

| Этап | Обычный `spotdl` | Sporiler |
| --- | --- | --- |
| Запуск загрузчика | Новый процесс CLI на каждый трек | In-process `yt-dlp` в `ThreadPoolExecutor` |
| Формат и кодирование | Перекодировка в MP3 через `ffmpeg` | Нативный AAC (`.m4a`) без перекодировки (`direct`) |
| Поиск аудио | Отдельный медленный `ytsearch` | `yt_video_id` сразу из выдачи YT Music (`resolve=0ms`) |
| Обложка и текст | Последовательно | Параллельно с загрузкой аудио (`asyncio.gather`) |
| Повторная отправка | Повторная обработка | Мгновенный `file_id` из SQLite (< 0.2s) |

```mermaid
flowchart LR
    U["Пользователь (@your_bot query)"] --> S["Поиск (Spotify / YTMusic / iTunes / YT)"]
    S --> C{"Есть в SQLite кэше?"}
    C -- "Да" --> F["Мгновенная отправка file_id (< 0.2s)"]
    C -- "Нет" --> P["Параллельно: yt-dlp m4a + обложка + LRCLIB LRC"]
    P --> T["Теги mutagen (~5ms)"]
    T --> ST["Загрузка в STORAGE_CHANNEL_ID -> file_id"]
    ST --> E["editMessageMedia -> готовое аудио"]
    E --> D["Автоудаление из storage-чата"]
```

---

## 🚀 Быстрый старт

### Требования

- Python **3.11+**
- [uv](https://docs.astral.sh/uv/) (рекомендуется)
- `ffmpeg` (как fallback, если YouTube отдаёт несовместимый контейнер `webm`/`opus` или включён `AUDIO_FORMAT=mp3`)
- JavaScript runtime (`deno` или `node`) для решения JS-челленджей `yt-dlp` (вместе с `yt-dlp[default]`)

### 1. Установка

```bash
git clone https://github.com/scar-day/sporiler.git
cd sporiler
uv sync
cp .env.example .env
```

### 2. Настройка в @BotFather (важно!)

Для работы inline-режима нужно включить **обе** настройки:

1. `/setinline` -> выбери бота -> задай подсказку, например `Найди трек или вставь ссылку`.
2. **`/setinlinefeedback` -> выбери бота -> `100%`** (без этого Telegram не присылает `chosen_inline_result`, и бот не узнает, какой трек ты выбрал).

### 3. Канал-хранилище (`STORAGE_CHANNEL_ID`)

Telegram Bot API разрешает заменять inline-сообщение на аудио только по `file_id` или URL.

1. Создай приватный канал или супергруппу.
2. Добавь туда своего бота администратором (с правами публикации и удаления сообщений).
3. Узнай ID чата (например `-1001234567890`) и укажи его в `.env`.

> Без `STORAGE_CHANNEL_ID` бот всё равно работает в личных сообщениях (в режимах `ALL` и `ONLY_MESSAGE`).

### 4. Spotify API (опционально)

Чтобы получать каталог напрямую из Spotify и точный поиск по `ISRC`, создай приложение на [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) и заполни `SPOTIFY_CLIENT_ID` и `SPOTIFY_CLIENT_SECRET` в `.env`.

### 5. Запуск

```bash
uv run python -m bot.main
```

### 6. Запуск через Docker (`ghcr.io`)

Готовый multi-arch образ (`linux/amd64`, `linux/arm64`) с `ffmpeg` и `deno` публикуется в GitHub Container Registry:

```bash
docker run -d \
  --name sporiler \
  --restart unless-stopped \
  --env-file .env \
  -v sporiler_data:/app/data \
  ghcr.io/scar-day/sporiler:latest
```

Или через [docker-compose.yml](docker-compose.yml):

```bash
docker compose up -d
```

> При использовании `cookies.txt` раскомментируй volume `- ./cookies.txt:/app/cookies.txt:ro` в `docker-compose.yml` и укажи `YTDLP_COOKIES_FILE=/app/cookies.txt` в `.env`.

---

## 🎮 Использование

### Inline-флаги

| Запрос | Что делает |
| --- | --- |
| `@your_bot Blinding Lights` | Поиск трека (Spotify API / YouTube Music / iTunes) |
| `@your_bot` *(пустой запрос)* | Мгновенная история недавних и популярных треков из кэша |
| `@your_bot --youtube lofi mix` *(или `--yt`, `-yt`)* | Прямой поиск по видео YouTube (пропускает 24/7 трансляции) |
| `@your_bot --lyrics HUMBLE` *(или `--txt`, `--lrc`)* | Поиск текста песни с таймлайном LRC (или обычный текст) |
| `@your_bot https://open.spotify.com/track/...` | Загрузка трека/альбома/плейлиста по ссылке Spotify |
| `@your_bot https://youtu.be/...` | Загрузка аудио по прямой ссылке YouTube |

Флаги можно писать как в начале, так и в конце запроса.

### Режимы работы (`BOT_MODE`)

| Значение | Поведение |
| --- | --- |
| `ALL` *(по умолчанию)* | Работает везде: и в inline, и в ЛС |
| `ONLY_INLINE` | В ЛС отвечает шаблоном `включен INLINE режим` с кнопкой **Попробовать Inline** |
| `ONLY_MESSAGE` | В inline возвращает заглушку `Включен режим INLINE, я работаю только в ЛС.` |

---

## ⚙️ Переменные окружения (`.env`)

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `BOT_TOKEN` | *(обязательно)* | Токен бота от `@BotFather` |
| `BOT_MODE` | `ALL` | Режим: `ALL`, `ONLY_MESSAGE`, `ONLY_INLINE` |
| `STORAGE_CHANNEL_ID` | - | ID приватного канала/супергруппы для получения `file_id` |
| `DELETE_STORAGE_MESSAGE` | `true` | Удалять ли сообщение из storage-чата сразу после отправки |
| `SPOTIFY_CLIENT_ID` | - | Опционально: Client ID Spotify API |
| `SPOTIFY_CLIENT_SECRET` | - | Опционально: Client Secret Spotify API |
| `SPOTIFY_MARKET` | `US` | Рынок каталога Spotify |
| `AUDIO_FORMAT` | `m4a_fast` | `m4a_fast` (без перекодировки) или `mp3` (192 kbps) |
| `DOWNLOAD_WORKERS` | `4` | Количество параллельных воркеров `yt-dlp` |
| `DOWNLOAD_TIMEOUT_SEC` | `25` | Таймаут скачивания одного трека (сек) |
| `DOWNLOAD_COOLDOWN_SEC` | `60` | Кулдаун на новую скачку на пользователя (сек, `0` = выкл) |
| `MAX_FILE_SIZE_MB` | `49` | Лимит размера файла для Telegram Bot API |
| `INLINE_RESULTS_LIMIT` | `10` | Максимум результатов в inline-выдаче (`1..20`) |
| `SEARCH_CACHE_TTL_SEC` | `600` | TTL кэша поисковых запросов в памяти (сек) |
| `DB_PATH` | `./data/sporiler.db` | Путь к SQLite базе кэша |
| `TEMP_DIR` | `./tmp` | Папка для временных файлов (чистится после загрузки) |
| `YTDLP_COOKIES_FILE` | - | Путь к `cookies.txt` для YouTube (копируется на время задачи, оригинал не перезаписывается) |
| `PROXY_URL` | - | Опциональный прокси (`http://...` или `socks5://...`) |
| `PUBLIC_BASE_URL` | - | Опциональный HTTPS URL для `audio_url` (авторабота в любых каналах без кнопок и админки) |
| `CLOUDFLARED_METRICS_URL` | - | Автоподхват `*.trycloudflare.com` из `cloudflared` (без домена и аккаунта, например `http://cloudflared:20241`) |
| `HTTP_HOST` | `0.0.0.0` | Адрес встроенного HTTP-сервера для `audio_url` |
| `HTTP_PORT` | `8080` | Порт встроенного HTTP-сервера |
| `AUDIO_URL_SECRET` | *(из токена)* | Секрет HMAC-подписи ссылок `/audio/...` |
| `LOG_LEVEL` | `INFO` | Уровень логирования |

---

## 🛠 Частые проблемы

### «YouTube требует подтверждения»

На части IP (особенно на VPS) YouTube просит авторизацию у `yt-dlp`.

- Экспортируй свои куки YouTube по [официальной инструкции yt-dlp](https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp) и укажи `YTDLP_COOKIES_FILE=./cookies.txt` (файл защищён от перезаписи: бот на каждую загрузку делает временную копию).
- Либо укажи свой `PROXY_URL`.

> `cookies.txt` и `.env` уже добавлены в `.gitignore` - никогда не коммить их в репозиторий.

### Автозагрузка в любых каналах без кликов (`PUBLIC_BASE_URL`)

В каналах Telegram не отправляет `chosen_inline_result` для анонимных постов. Чтобы новые треки отправлялись автоматически вообще в любых каналах без кнопок и без добавления бота в админы:

1. **Без своего домена (Cloudflare Quick Tunnel):** добавь sidecar `cloudflared` с `--metrics 0.0.0.0:20241 --url http://sporiler:8080` и укажи в `.env`:
   ```env
   CLOUDFLARED_METRICS_URL=http://cloudflared:20241
   ```
   Бот сам подхватит `https://*.trycloudflare.com` через `/quicktunnel` (и обновит его при рестарте `cloudflared`).
2. **Со своим доменом:** пробрось порт `8080` наружу по HTTPS (Cloudflare Named Tunnel или Nginx/Caddy) и укажи в `.env`:
   ```env
   PUBLIC_BASE_URL=https://sporiler.example.com
   ```
3. Бот автоматически поднимет встроенный `aiohttp` сервер с HMAC-подписанными ссылками `/audio/{token}.m4a?sig=...` (плюс `/health`) и для треков до 10 мин будет возвращать `InlineQueryResultAudio` (лимит Telegram `audio_url` - 20 МБ и ~15 сек). Более длинные треки автоматически идут через `STORAGE_CHANNEL_ID`.

---

## 🗂 Структура проекта

```text
sporiler/
├── bot/
│   ├── main.py              # Точка входа, DI и graceful shutdown
│   ├── config.py            # Настройки pydantic-settings (.env)
│   ├── models.py            # TrackInfo, CachedTrack, DownloadTiming
│   ├── cache/
│   │   └── db.py            # Async SQLite кэш (WAL, авто-миграции, история)
│   ├── services/
│   │   ├── search.py        # Spotify API + embed/oEmbed + YT Music + YT + iTunes
│   │   ├── matcher.py       # Скоринг кандидатов (отсев live/karaoke/cover)
│   │   ├── lyrics.py        # LRCLIB (LRC + plain) + fallback YT Music
│   │   ├── downloader.py    # Быстрый in-process yt-dlp + параллельные обложка и текст
│   │   └── pipeline.py      # Single-flight оркестратор и автоочистка storage-чата
│   ├── handlers/
│   │   ├── inline.py        # Inline-поиск, --youtube, --lyrics, история
│   │   └── chat.py          # ЛС, команды /start /help /history /stats, ONLY_INLINE
│   └── utils/
│       ├── formatting.py    # Флаги, URL-парсеры, дедупликация артиста, HTML LRC
│       ├── tagging.py       # MP4/ID3 теги, Explicit, обложка, ©lyr/USLT (mutagen)
│       └── ttl_cache.py     # LRU + TTL кэш в памяти
├── tests/                   # Юнит-тесты (pytest + pytest-asyncio)
├── .github/workflows/ci.yml # CI на Python 3.11 и 3.13
├── .env.example
├── LICENSE
└── pyproject.toml
```

---

## 🧪 Тесты

```bash
uv sync --extra dev
uv run pytest -v
```

---

## 📄 Лицензия

Проект распространяется под лицензией [MIT](LICENSE).
