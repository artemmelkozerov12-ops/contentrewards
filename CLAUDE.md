# content-rewards-bot

Telegram-бот: нарезает вертикальные ролики на английском для кампаний Content Rewards (contentrewards.com)
и присылает версии для TikTok, Instagram Reels и YouTube Shorts. Пользователь выкладывает их сам.

## Что читать
- `PROGRESS.md` — статус (читать перед работой, обновлять после каждого шага).
- `BASE.md` — монтаж, конвейер, интерфейс, правила площадки, грабли.
- `PROMPT.md` — исходное задание и основа промпта для Gemini.
- Образец кода: `../kalatay-clips-bot/` — только читать и копировать, **не менять**.

## Пользователь
Учится программировать. Всё, что он видит, — по-русски; контент — по-английски.
После каждого шага коротко объяснять. Показывать видео и раскадровку, а не логи.

## Стек (план)
Python, ffmpeg, Whisper локально (`en`), Gemini free, OpenCV (<5), Telegram Bot API, GitHub Actions.

## Структура (план)
- `bot/` — код; `config.yaml` — общие настройки; `campaigns/<name>.yaml` — правила кампаний.

## Запуск
- Бот: `python -m bot.main` (ключи в `.env`: TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, необязательно GROQ_API_KEY; хозяин — кто первым нажал /start
  или TELEGRAM_ADMIN_ID). Не запускать две копии с одним токеном: бот работает в облаке → локально не включать.
- Облако: `.github/workflows/bot.yml`; секреты — в GitHub; ссылки на видео хозяин присылает в Telegram; выключить — переменная BOT_OFF = true.
- Без Telegram: `python -m bot.proto --campaign gentle-monster [--vod <id>] [--tricks podcast_zoom,proof,question] [--demo]`; раскадровка: `python -m bot.sheet out/<ролик>.mp4`.
- Python: своё окружение `.venv` (`.venv\Scripts\python.exe`); deno ставится туда же (нужен yt-dlp для YouTube).

## Файлы
- `bot/main.py` — Telegram: меню, кнопки, разговор (Gemini понимает текст и голос), напоминания.
- `bot/pipeline.py` — записи → момент → монтаж → жюри → ролик, рецепт ролика и перемонтаж; `bot/jury.py` — 7 человек, нужно 5 «за», починка по замечаниям.
- `bot/learn.py` — самообучение: уроки из слов хозяина, отказы жюри, разбор видео по ссылкам, приёмы монтажа (`edits`), правила вкуса.
- `bot/fix.py` — правка готового ролика (просит хозяин или жюри).
- `bot/cloud.py` — облако: зашифрованная память в ветке `memory`; `python -m bot.cloud push | pull | log`.
- `bot/campaign.py` — бриф по ссылке/скриншотам → `campaigns/<slug>.yaml` (draft / live / ended).
- `bot/pack.py` — пакет кампании `campaigns/<slug>/` (`texts.json` — одобренные тексты, `prompt.md` — правила бренда).
- `bot/footage.py` — видео из папки `footage/<slug>/` и по ссылке Dropbox (ссылка — секрет: в `state.json → links`, в облаке зашифрована; не логировать и не отдавать Gemini).
- `tests/` — проверки без ключей: `python -m tests.test_pack`, `python -m tests.test_bot` (`--video <файл>` — настоящий монтаж).
- `footage/_inbox/` — видео без кампании; `out/examples/` — примеры монтажа.
- `bot/source.py` — откуда футаж: папка, YouTube и Kick; список, лучшие места, скачивание куска.
- `bot/studio.py` — монтаж: кадр, наезды, субтитры, звук; `styles.yaml` — 5 стилей, `assets/fonts/` — шрифты (OFL/Apache).
- `bot/brain.py` (Gemini), `bot/edit.py` (границы истории, лица, раскладка стрима), `bot/transcribe.py` (речь → слова), `bot/kick.py`, `bot/rules.py`, `bot/tg.py`, `bot/state.py`.
- `config.yaml` — настройки, промпты, характеры жюри. `docs/STYLES.md` — приёмы монтажа.
- `state.json` — память: активная кампания, просмотренные моменты, ролики, отзывы.

## Правила
- Секреты только из env, значения не печатать и не коммитить.
- Всё, что относится к одной кампании, — в её yaml и папке, а не в коде. Присланные `.py` не запускать.
- Есть `texts.json` — тексты только оттуда, слово в слово.
- Правило брифа кампании = закон: нарушающий ролик не отправлять.
- Без AI-голоса, чужого контента, чужой музыки и чёрных полос; 9:16.
- Новые приёмы монтажа включать только после показа примеров.
- `state.json` и `campaigns/` в репозиторий не коммитить (личное) — только через `bot.cloud`.
- Свой репозиторий и свой токен бота; коммиты — только с одобрения.
