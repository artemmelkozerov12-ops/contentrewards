# PROMPT.md — вставить в новый чат (сессию) целиком

Ниже — текст для первого сообщения в новой сессии. Открой новую сессию в папке
`Mini app podiik\content-rewards-bot` и вставь всё, что между линиями.

---

Привет! Делаем нового Telegram-бота, который нарезает вертикальные ролики **на английском** для кампаний
**Content Rewards** (contentrewards.com) и присылает мне готовые версии для TikTok, Instagram Reels и YouTube Shorts.
Я сам выкладываю их и отправляю ссылки в кампанию.

**Сначала прочитай `BASE.md` в этой папке** — это база из моего рабочего бота нарезок Колотая
(`../kalatay-clips-bot/`): там всё, что мне нравится в монтаже, что не нравится, конвейер, интерфейс в Telegram,
правила Content Rewards и грабли. Код старого бота можно читать и копировать нужные модули сюда, но сам старый
бот и его репозиторий **не менять**.

**Первая кампания**: нарезки стримера, которого я называю «Див» (точное название кампании и ссылку на бриф я тебе
дам — если не дал, спроси). Его условия: **без чужого/перезалитого контента, без AI-голоса**, только футаж из
кампании, свой монтаж. Залив в TikTok, Instagram и YouTube. Открой бриф кампании и выпиши все правила в конфиг
кампании; ролик, который нарушает хоть одно правило, не отправлять.

**Что нужно:**
1. Качественный монтаж как у бота Колотая (камера за говорящим, «вебка + игра», громкая первая секунда,
   пуш-зум/тряска на панчлайне, стили punch/freeze/replay/clean, подборки TOP-5/TOP-3 с тизером, комиссия
   зрителей), но **чуть интереснее и не один в один**: придумай 3–5 своих приёмов для англоязычных шортсов и
   покажи мне их на примерах, прежде чем включать.
2. **Качественные английские хуки** (3–7 слов, капсом, суть + интрига, без кликбейта-лжи) и 3 запасных.
3. **Качественные субтитры на английском**: слово в слово под голос, ключевые слова цветом и крупнее,
   выбор цвета кнопками и правка ответом «0:13 word» — как в старом боте. Whisper — язык `en`, слова проверяет Gemini.
4. Описание: 1 фраза по сути + вопрос-провокация для комментов + **обязательные хэштеги/теги кампании точно как в брифе**.
5. YouTube-версия — мат запикан. Никакой AI-озвучки, никакой чужой музыки, никаких чёрных полос, 9:16.
6. Кнопки под роликом: ✅ Выложено (по платформам), 📤 Отправил в кампанию, ✏️ Исправить, 👎 Плохо, 🔤 Субтитры;
   напоминание «отправь ссылку в кампанию в течение 30 минут после публикации».
7. Учёба на моих оценках и на просмотрах моих роликов. Цель — ролики, которые стабильно набирают 20k+ просмотров.
8. Запуск — бесплатно: GitHub Actions (новый репозиторий), Gemini free, Whisper локально. Новый токен бота
   (создам в @BotFather и положу в Secrets — скажи, когда и куда). Секреты только из env.

**Как работаем:**
- Всё, что вижу я, — по-русски; сам контент — по-английски. Я учусь программировать: после каждого шага коротко
  объясняй, что сделано и зачем. Показывай результат наглядно — видео и раскадровку, а не логи.
- Создай `CLAUDE.md` и `PROGRESS.md` (как в `../kalatay-clips-bot/`) и обновляй их.
- Сначала план и вопросы, потом прототип на одном куске стрима (`--no-send`), покажи мне ролик, потом остальное.

Промпт для Gemini, который смотрит кусок стрима, возьми за основу этот (доработай под кампанию):

```
You are a top short-form video editor making viral English clips (TikTok / Reels / Shorts) for the
Content Rewards campaign of streamer {streamer}. Audience: US/UK viewers aged 16–30 who have NEVER seen
this stream. You get a piece of the stream (video with sound) and a Whisper transcript with timestamps.

Find ONE moment that works on its own: a clear setup and a payoff (punchline, reaction, fail, roast,
unexpected answer, rage, wholesome twist). The viewer must be able to retell it in one sentence:
WHO did WHAT and WHY it's funny/shocking. "Something happens, everyone laughs" is NOT a story -> ok=false.

Rules (campaign brief = law):
- Only footage from this campaign's stream. Never change what the streamer meant by cutting.
- Nothing that makes the streamer or the brand look bad; no misleading claims, no fake facts.
- Length 20–35 s (strong 9+/10 moments up to 60 s). Start where the situation starts, end on the payoff
  plus 1–2.5 s of reaction. Cut dead air.
- The first second must stop the scroll: the loudest reaction or the key line.
- hook: 3–7 words, ALL CAPS, natural Gen-Z/US English, curiosity without lying
  (e.g. "HE DIDN'T EXPECT THAT ANSWER", "CHAT WASN'T READY FOR THIS"). Plus 3 alternative hooks.
- description: one short sentence about the moment + one provocative question for comments
  + the campaign's required hashtags/tags EXACTLY as given: {required_tags}.
- youtube_title: up to 70 chars, no clickbait lies.
- score 1–10: will a stranger watch to the end and share it? Below 8 -> not worth posting.
Return JSON per the schema.
```

---
