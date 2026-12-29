"""Telegram-бот: меню, кампании, ролики, разговор обычным текстом и голосом.
Запуск: python -m bot.main (ключи — в .env). Долгая работа идёт в отдельном потоке, чтобы бот всегда отвечал."""
from __future__ import annotations

import html
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

from . import campaign, cloud, fix, footage, learn, pack, pipeline, source, studio, tg
from .brain import _B, _I, _N, _S, Brain, arr, enum, obj
from .fix import LOOK, look_patch
from .state import State
from .util import ROOT, load_config, load_dotenv, log

E = html.escape
MENU = [["✂️ Нарезать видео", "🎬 Ролик из футажа"], ["📋 Кампании", "➕ Новая кампания"], ["🎨 Стиль", "🧠 Обучение"],
        ["📊 Статус", "🧹 Забыть кампанию"], ["❓ Помощь"]]
HELP = ("<b>Что я умею</b>\n\n"
        "✂️ <b>Нарезать видео</b> — пришли ссылку на длинное видео (YouTube, Twitch, Google Drive, Dropbox) или сам файл до "
        "20 МБ. Посмотрю целиком и сделаю много законченных роликов с английскими субтитрами. Можно добавить пожелание: "
        "«10 штук, самые смешные, до 30 секунд».\n\n"
        "➕ <b>Новая кампания</b> — пришли правила: промпт текстом, файлы, скриншоты или ссылку. Документы Google и папки "
        "Dropbox / Drive внутри открою сам. На Content Rewards правила видны только тем, кто вступил, — скопируй их мне.\n\n"
        "🎬 <b>Ролик из футажа</b> — сам найду момент в футаже активной кампании и покажу его жюри.\n\n"
        "🎨 <b>Стиль</b> — вид субтитров. Или словами: «сделай субтитры зелёными и поменьше».\n\n"
        "🧹 <b>Забыть кампанию</b> — бюджет кончился: сотру её правила, футаж и прошлые нарезки, чтобы не путаться.\n\n"
        "Говори обычными словами или голосом: «всегда без мата», «ролики до 25 секунд», «надписи только вопросом» — запомню "
        "и буду так делать.\n\n"
        "👥 <b>Жюри</b> — каждый ролик до отправки смотрят 7 человек: 5 зрителей, монтажёр и проверяющий от кампании. Нужно 5 "
        "голосов «за», иначе исправляю или не присылаю.\n\n"
        "🧠 <b>Обучение</b> — пришли ссылку на TikTok, Shorts или Reels: разберу, почему ролик залетел и как смонтирован, хороший "
        "приём возьму себе. Чужое не копирую.\n\n"
        "Под роликом: 👍 / 👎 — учусь на твоих оценках (после 👎 напиши или скажи голосом, что не так), 🔄 — другое описание, "
        "✏️ — исправить. Отметь, где выложил, — через 20 минут напомню отправить ссылку.")
TALK = obj(reply_ru=_S, heard_ru=_S, actions=arr(obj(
           action=enum("none", "new_campaign", "cut_video", "make_clips", "set_look", "set_style", "remember", "forget_rules",
                       "switch_campaign", "forget_campaign", "learn_refs", "learning", "list_campaigns", "status", "stop"),
           url=_S, campaign=_S, count=_I, wish=_S, hook_mode=enum("keep", "loud", "line", "none"), urls=arr(_S),
           whose=enum("mine", "other", "unknown"), look=LOOK, everywhere=_B, rule_en=_S, min_len=_N, max_len=_N)))
PLAT = {"t": "TikTok", "i": "Instagram", "y": "YouTube"}
URL = re.compile(r"https?://\S+")
DOCS = {".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".py", ".pdf"}  # .py только читаем, не запускаем
CUT = re.compile(r"youtube\.com/(watch|live)|youtu\.be/|drive\.google\.com/|twitch\.tv/videos|kick\.com/.+/videos|\.(mp4|mov|mkv|webm)(\?|$)")
STOP = [[{"text": "⏹ Остановить", "callback_data": "stop:"}]]


class Bot:
    def __init__(self):
        self.cfg = load_config()
        self.st = State()
        footage.load_links(self.st)
        self.ai = Brain(self.cfg)
        self.owner = os.getenv("TELEGRAM_ADMIN_ID", "").strip() or self.st.d["owner"]
        self.fast, self.slow = queue.Queue(), queue.Queue()  # быстрые дела (разговор, бриф) и ролики
        self.photos: dict[str, dict] = {}  # скриншоты брифа копятся 3 с (альбом приходит частями)
        self.busy, self.stop, self.step_id = "", False, 0  # чем занят, просят ли остановиться, сообщение с ходом работы
        self.box: list[str] = []  # присланные ссылки Dropbox: в них ключ, поэтому только в памяти, пока не скачаем
        self.relearn_queued = False
        self.quick = False    # идёт ли быстрое дело (разговор, разбор ролика)
        self.closing = False  # облако скоро закроется: новое не начинаем
        self.school = ""  # чьи ролики пришлют после кнопки в «Обучении»: mine или other
        self.views_at = 0.0

    # ---------- общение ----------
    def say(self, text: str, kb: list | None = None, reply_to: int = 0) -> int:
        return tg.send(self.owner, text, kb=kb, menu=None if kb else MENU, reply_to=reply_to)

    def step(self, text: str) -> None:
        """Ход работы: одно сообщение, которое обновляется, с кнопкой «Остановить»."""
        if not self.step_id or not tg.edit(self.owner, self.step_id, text, STOP):
            self.step_id = self.say(text, kb=STOP)

    def active(self) -> dict | None:
        """Активная кампания; None — работаем без кампании."""
        return campaign.load(self.st.d["active"]) if self.st.d["active"] else None

    def job(self, name: str, fn) -> None:
        """Поставить долгую работу в очередь."""
        if self.busy:
            self.say(f"Сейчас занят: {E(self.busy)}. Поставил в очередь.")

        def run():
            self.busy, self.stop, self.step_id = name, self.closing, 0
            fn()
        self.slow.put(run)

    def task(self, do: str, **spec) -> None:
        """Долгая работа, которую нельзя потерять: записана в память, после перезапуска или лимита Gemini продолжится."""
        t = {"do": do, "tries": 0, "waits": 0, **spec}
        self.st.d["todo"].append(t)
        self.st.save()
        self._start(t)

    def _start(self, t: dict) -> None:
        name = {"clips": "делаю ролики", "split": "нарезаю видео", "url": "нарезаю видео", "remake": "исправляю ролик"}[t["do"]]
        self.job(name, lambda: self._do(t))

    def _do(self, t: dict) -> None:
        todo = self.st.d["todo"]
        if t not in todo:
            return
        if self.closing:  # облако закрывается — начнём в следующем запуске
            return
        t["tries"] += 1
        self.st.save()
        try:
            busy = {"clips": self._do_clips, "split": self._do_split, "url": self._do_url, "remake": self._do_remake}[t["do"]](t)
        except Exception:
            todo.remove(t)
            raise
        t["tries"] = 0
        if self.closing and not t.get("done"):
            return
        if busy and not self.stop and t["waits"] < 24:
            t["at"], t["waits"] = time.time() + 3600, t["waits"] + 1
            if t["waits"] == 1:
                self.say("⏸ Кончился бесплатный лимит Gemini. Всё, что сделано, сохранил — сам продолжу, когда он обновится: пробую раз "
                         "в час. Передумал — напиши «останови».")
        elif t in todo:
            todo.remove(t)

    def _wake(self) -> None:
        """Отложенные задания, которым пора."""
        for t in self.st.d["todo"]:
            if t.get("at") and t["at"] <= time.time():
                del t["at"]
                self._start(t)

    def run(self) -> None:
        for q in (self.fast, self.slow):
            threading.Thread(target=self._worker, args=(q,), daemon=True).start()
        if not self.st.d["active"]:  # первый запуск: берём последнюю добавленную кампанию, которая идёт
            live = [c for c in campaign.all_() if c.get("status") == "live"]
            self.st.d["active"] = max(live, key=lambda c: str(c.get("added")))["slug"] if live else ""
        self.st.d["todo"] = [t for t in self.st.d["todo"] if t["tries"] < 3]  # трижды уронило бота — больше не пробуем
        for t in self.st.d["todo"]:
            if not t.get("at"):
                self._start(t)
        saved = time.time()
        log("Бот запущен. Остановить — Ctrl+C.")
        offset = self.st.d["offset"]
        while True:
            for u in tg.updates(offset):
                offset = u["update_id"] + 1
                try:
                    self._update(u)
                except Exception:
                    log(traceback.format_exc()[-1500:])
            self.st.d["offset"] = offset
            self._photos_ready()
            self._reminders()
            self._wake()
            if time.time() - self.views_at > 3600:  # раз в час: не пора ли обновить просмотры своих роликов
                self.views_at = time.time()
                self.fast.put(lambda: learn.refresh_views(self.st))
                self.fast.put(self._budgets)
                self.fast.put(self._homework)
            self.st.save()
            if not cloud.ON:
                continue
            if time.time() - saved > 300:
                saved = time.time()
                cloud.safe_save()
            if time.time() > cloud.CLOSE and not self.closing:
                self.closing = self.stop = True
            if self.closing and (not (self.busy or self.quick) or time.time() > cloud.HARD):
                log("Запуск закончен, следующий продолжит.")
                return

    def _worker(self, q: queue.Queue) -> None:
        while True:
            job = q.get()
            try:
                self.quick = q is self.fast or self.quick
                job()
            except Exception as e:
                log(traceback.format_exc()[-1500:])
                self.say(f"⚠️ Ошибка: {E(type(e).__name__)}: {E(str(e))[:300]}")
            finally:
                if q is self.fast:
                    self.quick = False
                else:
                    if self.step_id:
                        tg.delete(self.owner, [self.step_id])
                    self.busy, self.step_id = "", 0

    # ---------- входящие ----------
    def _update(self, u: dict) -> None:
        if "callback_query" in u:
            return self._press(u["callback_query"])
        m = u.get("message") or {}
        chat = str((m.get("chat") or {}).get("id", ""))
        text = (m.get("text") or m.get("caption") or "").strip()
        if not self.owner and text.startswith("/start"):  # первый, кто нажал Start, — хозяин
            self.owner = self.st.d["owner"] = chat
        if chat != self.owner:
            if chat:
                tg.send(chat, "Это личный бот.")
            return
        doc = m.get("document") or {}
        vid = m.get("video") or (doc if str(doc.get("mime_type", "")).startswith("video/")
                                 or Path(doc.get("file_name", "")).suffix.lower() in footage.VIDEO else None)
        if vid:
            if re.search(r"учи|разбер", text, re.I):  # готовый ролик файлом — учимся, а не режем
                return self.fast.put(lambda: self._learn_file(vid, text))
            return self.fast.put(lambda: self._video(vid, text))
        if len(text) > 700 and not m.get("reply_to_message") and not (m.get("photo") or doc):
            p = self.photos.setdefault(chat, {"ids": [], "docs": {}, "text": ""})  # Telegram режет длинный промпт на части
            p["text"], p["t"] = (p["text"] + "\n" + text).strip(), time.time()
            return
        if m.get("photo") or doc:
            p = self.photos.setdefault(chat, {"ids": [], "docs": {}, "text": ""})
            if m.get("photo") or str(doc.get("mime_type", "")).startswith("image/"):
                p["ids"].append(m["photo"][-1]["file_id"] if m.get("photo") else doc["file_id"])
            elif Path(doc.get("file_name", "")).suffix.lower() in DOCS:
                p["docs"][doc["file_name"]] = doc["file_id"]
            else:
                self.say(f"Файл {E(doc.get('file_name', ''))} не умею читать. Понимаю: {', '.join(sorted(DOCS))}.")
            p["text"] = (p["text"] + "\n" + text).strip()
            p["t"] = time.time()
            return
        rt = str((m.get("reply_to_message") or {}).get("message_id", ""))
        voice = m.get("voice") or m.get("audio")
        kind = next((k for k in ("ask_why", "ask_like", "ask_fix") if rt in self.st.d[k]), "")
        if kind and (text or voice):  # ответ на вопрос бота о ролике — текстом или голосом
            cid = self.st.d[kind][rt]

            def answer():
                said = text or self._heard(voice)
                if not said:
                    return self.say("Не разобрал голосовое — ответь на тот же вопрос текстом.")
                self.st.d[kind].pop(rt, None)
                if kind == "ask_fix":
                    self._feedback(cid, "fix", said)
                    self.say("✏️ Понял, переделываю — пришлю через несколько минут.")
                    self.task("remake", cid=cid, request=said)
                else:
                    self._rate(cid, "bad" if kind == "ask_why" else "good", said)
            return self.fast.put(answer)
        if m.get("voice") or m.get("audio"):
            v = m.get("voice") or m["audio"]
            self.fast.put(lambda: self._talk("", (tg.download(v["file_id"]), v.get("mime_type", "audio/ogg"))))
            return
        if text.startswith("/start") or text == "❓ Помощь":
            return self.say(HELP)
        screens = {"🧠 Обучение": self._school, "📊 Статус": lambda: self.say(self._status()),
                   "📋 Кампании": self._list, "🎨 Стиль": self._style, "✂️ Нарезать видео": self._videos,
                   "🧹 Забыть кампанию": lambda: self._forget_ask(self.st.d["active"] or "free"),
                   "🎬 Ролик из футажа": lambda: self._clips(1),
                   "➕ Новая кампания": lambda: self.say(
                       "Пришли всё, что есть по кампании, в любом виде:\n• правила или готовый промпт — текстом;\n• файлы, "
                       "скриншоты;\n• ссылку на бриф, документ Google, папку Dropbox или Drive с футажом.\n\n🔒 Content Rewards "
                       "показывает правила и файлы только тем, кто вступил: вступи и скопируй их сюда.")}
        if text in screens:
            return screens[text]()
        if text:
            self._text(text)

    def _text(self, text: str) -> None:
        """Обычное сообщение. Голая ссылка понятна и без Gemini — так быстрее."""
        box, rest = self._dropbox(text)
        urls = URL.findall(rest)
        if box:  # ссылка с ключом: не отдаём её Gemini и не храним
            self.box = box
            if not rest:
                return self._box_ask()
        if urls and all(learn.SHORT.search(u) for u in urls):  # готовые ролики — это учёба, Gemini спрашивать незачем
            mine = self.school == "mine" or re.search(r"\b(мо[йёеи]|моих|наш)", rest, re.I)
            return self.fast.put(lambda: self._learn(urls, "mine" if mine else "other", URL.sub("", rest).strip()))
        if urls and rest == urls[0]:
            if campaign.is_rewards(rest) or campaign.GDOC.match(rest):
                return self.fast.put(lambda: self._brief(rest, "", []))
            if CUT.search(rest):
                return self._cut(rest, 0, "")
        self.fast.put(lambda: self._talk(rest + (" [ссылка Dropbox]" if box else "")))

    def _talk(self, text: str, voice: tuple[bytes, str] | None = None) -> None:
        camps = campaign.all_()
        ctx = ("Кампании (slug — название — статус):\n" + "\n".join(f"{c['slug']} — {c['name']} — {c.get('status')}"
                                                                     for c in camps)
               + f"\nАктивная: {self.st.d['active'] or 'нет'}. Бот сейчас занят: {self.busy or 'ничем'}."
               + f"\nПоследнее присланное видео: {(self.st.d['plans'].get(self.st.d['last']) or {}).get('vod', {}).get('title') or 'нет'}."
               + ("\nВ сообщении есть ссылка Dropbox — бот откроет её сам (url оставь пустым)." if self.box else ""))
        r = self.ai.ask(self.cfg["chat_prompt"], f"{ctx}\n\nСообщение хозяина: {text or '(голосовое)'}", TALK,
                        media=[voice] if voice else [])
        if not r:
            return self.say("Gemini сейчас перегружен — повтори через минуту.")
        heard = f"🎙 <i>{E(r['heard_ru'])}</i>\n\n" if voice and r["heard_ru"] else ""
        self.say(heard + E(r["reply_ru"]))
        for a in r["actions"]:  # всё, о чём попросили, — по порядку
            self._act(a, text or r["heard_ru"])
        if self.box:  # ссылку Dropbox никто не забрал — спросим, что с ней делать
            self._box_ask()

    def _act(self, r: dict, text: str) -> None:
        act, slug = r["action"], r["campaign"].strip().lower()
        if act == "new_campaign":
            url = r["url"] or next(iter(URL.findall(text)), "")
            self._brief(url, text, [])
        elif act == "cut_video":
            url = r["url"] or next((u for u in URL.findall(text) if CUT.search(u)), "")
            self._cut(url, min(20, max(0, r["count"])), r["wish"])
        elif act == "switch_campaign" and campaign.load(slug):
            self._set(slug)
        elif act == "forget_campaign":
            self._forget_ask(slug if campaign.load(slug) else self.st.d["active"] or "free")
        elif act == "make_clips":
            self._clips(min(10, max(1, r["count"] or 1)))
        elif act == "set_look":
            self._look(look_patch(r["look"]), "*" if r["everywhere"] else self._slug())
        elif act == "remember":
            k = "*" if r["everywhere"] else self._slug()
            if r["rule_en"].strip():
                rules = self.st.d["rules"].setdefault(k, [])
                rules[:] = [x for x in rules if x != r["rule_en"].strip()][-29:] + [r["rule_en"].strip()]
            if r["min_len"] or r["max_len"]:
                self.st.d["len"][k] = [max(0, r["min_len"]), min(180, max(0, r["max_len"]))]
        elif act == "forget_rules":
            for k in ("*", self._slug()):
                self.st.d["rules"].pop(k, None)
                self.st.d["len"].pop(k, None)
        elif act == "stop":
            self.stop = True
            self.st.d["todo"] = [t for t in self.st.d["todo"] if not t.get("at")]  # и отложенное тоже
        elif act == "set_style" and r["hook_mode"] != "keep" and self.active():
            c = self.active()
            c.setdefault("style", {})["hook_mode"] = r["hook_mode"]
            campaign.save(c)
        elif act == "learn_refs" and r["whose"] in ("mine", "other"):
            urls = r["urls"] or URL.findall(text)
            self.fast.put(lambda: self._learn(urls, r["whose"], text))
        elif act == "learning":
            self._school()
        elif act == "list_campaigns":
            self._list()
        elif act == "status":
            self.say(self._status())

    # ---------- кампании ----------
    def _photos_ready(self) -> None:
        for chat, p in list(self.photos.items()):
            if time.time() - p["t"] > 3:
                del self.photos[chat]
                box, note = self._dropbox(p["text"])
                url = next(iter(URL.findall(note)), "")
                if not p["ids"] and not p["docs"]:
                    self._text(p["text"])
                else:
                    self.fast.put(lambda p=p, url=url, note=note, box=box: self._brief(
                        url, note, [tg.download(i) for i in p["ids"]],
                        {n: tg.download(i) for n, i in p["docs"].items()}, box))

    @staticmethod
    def _dropbox(text: str) -> tuple[list[str], str]:
        """→ (ссылки Dropbox, остальной текст)."""
        box = [u for u in URL.findall(text) if footage.is_dropbox(u)]
        for u in box:
            text = text.replace(u, "")
        return box, text.strip()

    def _slug(self) -> str:
        return (self.active() or pipeline.FREE)["slug"]

    def _box_ask(self) -> None:
        c = self.active()
        if not c:
            return self._cut("", 0, "")
        self.say("📦 Вижу ссылку Dropbox. Что с ней сделать?", kb=[
            [{"text": f"📁 Футаж для «{c['name'][:30]}»", "callback_data": "box:f"}],
            [{"text": "✂️ Нарезать на ролики", "callback_data": "box:c"}]])

    def _footage(self, urls: list[str], c: dict) -> None:
        self.step(f"⬇️ Скачиваю футаж для «{E(c['name'])}». Большая папка — это надолго, напишу, когда закончу.")
        for u in urls:
            if footage.is_dropbox(u):
                footage.fetch(u, c)
            else:
                source.download(u, c)
            footage.remember(self.st, c["slug"], [u])  # только после удачи: битую ссылку не храним
        self.say(f"✅ Видео в папке кампании: {len(footage.files(c))}. Нажми «🎬 Ролик из футажа» или «✂️ Нарезать видео».\n"
                 "Ссылку запомнил: если видео сотрётся, скачаю сам.")

    def _brief(self, url: str, note: str, images: list[bytes], files: dict | None = None,
               box: list | None = None) -> None:
        self.say("📖 Читаю правила и открываю ссылки из них…")
        note, videos = campaign.open_links(note)
        videos = (box or self.box) + videos
        self.box = []
        c, err = campaign.from_brief(self.ai, "" if CUT.search(url) else url, note, [i for i in images if i], self.cfg,
                                     {n: b for n, b in (files or {}).items() if b})
        if not c:
            return self.say(err)
        c["status"] = "live"  # прислал новую — значит, работаем с ней
        campaign.save(c)
        self.st.d["active"] = c["slug"]
        for pl in self.st.d["plans"].values():  # правила новые — видео этой кампании смотрим заново
            if pl["camp"] == c["slug"]:
                pl.update(parts={}, moments=[], order=[])
        self.say("🆕 Включил новую кампанию. Проверь, всё ли понял:\n\n" + campaign.card(c),
                 kb=[[{"text": "🎬 Сделать 3 ролика", "callback_data": "mk:3"},
                      {"text": "🗑 Удалить", "callback_data": f"fq:{c['slug']}"}]])
        if videos:
            self.job("скачиваю футаж", lambda: self._footage(videos, c))

    def _set(self, slug: str) -> None:
        c = campaign.load(slug)
        c["status"] = "live"
        campaign.save(c)
        self.st.d["active"] = slug
        self.say(f"▶️ Теперь режу по правилам <b>{E(c['name'])}</b>.")

    def _forget_ask(self, slug: str) -> None:
        c = campaign.load(slug) or pipeline.FREE
        slug = c["slug"]
        clips = sum(1 for x in self.st.d["clips"].values() if x["camp"] == slug)
        size = sum(p.stat().st_size for p in footage.files(c)) / 1e9
        kb = [[{"text": "🧹 Забыть только прошлые нарезки", "callback_data": f"fc:{slug}"}]]
        if slug != "free":
            kb.append([{"text": "🗑 Бюджет кончился — стереть всю кампанию", "callback_data": f"fa:{slug}"}])
        self.say(f"🧹 <b>{E(c['name'])}</b>: роликов {clips}, футажа на диске {size:.1f} ГБ.\n\n<b>Прошлые нарезки</b> — забуду ролики, "
                 "просмотренные моменты и твои требования к ней; правила и футаж останутся.\n<b>Вся кампания</b> — ещё и правила с "
                 "футажом. Вернуть нельзя.\n\nОбщий опыт (чему научился по оценкам) останется в любом случае.",
                 kb=kb + [[{"text": "Отмена", "callback_data": "no:"}]])

    def _forget(self, slug: str, whole: bool) -> None:
        for f in self.st.forget(slug):
            Path(f).unlink(missing_ok=True)
        if whole:
            c = campaign.load(slug)
            if c:
                shutil.rmtree(footage.folder(c), ignore_errors=True)
                campaign.delete(slug)
                name = footage.env_name(slug)
                self.st.d["links"].pop(name, None)
                os.environ.pop(name, None)
            if self.st.d["active"] == slug:
                self.st.d["active"] = "free"
            self.say("🗑 Кампания стёрта. Пришли правила новой — или просто видео, нарежу без кампании.")
        else:
            self.say("🧹 Прошлые нарезки забыл — начинаю с чистого листа.")
        self.st.save()

    def _budgets(self) -> None:
        """Раз в час: сколько денег осталось у кампаний Content Rewards (это видно без входа)."""
        for c in campaign.all_():
            b = c.get("status") == "live" and campaign.budget(c.get("brief_url", ""))
            if not b:
                continue
            old = self.st.d["budget"].get(c["slug"]) or {}
            low = b[0] < b[1] * 0.1
            self.st.d["budget"][c["slug"]] = {"left": b[0], "total": b[1], "warned": low}
            if low and not old.get("warned"):
                self.say(f"💸 У «{E(c['name'])}» почти кончился бюджет: ${b[0]:,.0f} из ${b[1]:,.0f}. Новые ролики могут уже не "
                         "оплатить.", kb=[[{"text": "🧹 Забыть кампанию", "callback_data": f"fq:{c['slug']}"}]])

    # ---------- вид роликов ----------
    def _look(self, patch: dict, slug: str) -> None:
        old = self.st.d["look"].get(slug) or {}
        if patch.get("style") and patch["style"] != old.get("style"):  # новый стиль — старые цвета и размеры не тянем
            old = {k: v for k, v in old.items() if k in ("title", "sfx", "subtitles")}
        self.st.d["look"][slug] = {**old, **patch}
        self.st.save()

    def _style_kb(self) -> list:
        L = studio.look(pipeline.camp_cfg(self.cfg, self.active() or pipeline.FREE, self.st))
        on = lambda name, yes, k: {"text": f"{name}: {'вкл' if yes else 'выкл'}", "callback_data": f"lk:{k}"}
        return [[{"text": ("✅ " if n == L["style"] else "") + x["title_ru"], "callback_data": f"st:{n}"}]
                for n, x in studio.styles().items()] + \
               [[on("Надпись", L["title"] != "off", "title"), on("Наезды", bool(L["zoom"]), "zoom"), on("Звуки", L["sfx"], "sfx")]]

    def _style(self) -> None:
        c = self.active()
        pic = ROOT / "assets" / "styles.jpg"
        text = (f"🎨 <b>Стиль роликов</b> · {E(c['name'][:60]) if c else 'без кампании'}\nВыбери кнопкой или напиши словами: «субтитры "
                "голубые», «меньше», «по одному слову», «выше», «без надписи», «везде стиль clean».")
        tg.photo(self.owner, pic, text, self._style_kb())

    # ---------- длинное видео ----------
    def _video(self, v: dict, text: str) -> None:
        """Видео файлом. Telegram отдаёт ботам файлы только до 20 МБ."""
        if v.get("file_size", 0) > 20 * 1024 * 1024:
            d = footage.folder(source.INBOX)
            d.mkdir(parents=True, exist_ok=True)
            return self.say(f"Видео {v['file_size'] / 1e6:.0f} МБ, а Telegram отдаёт ботам только до 20 МБ. Как прислать большое:\n"
                            "• ссылкой: YouTube, Google Drive (доступ «всем по ссылке») или Dropbox;\n"
                            "• или положи файл в Google Drive с телефона и пришли ссылку сюда.")
        data = tg.download(v["file_id"])
        if not data:
            return self.say("Не смог скачать видео из Telegram — пришли ещё раз.")
        name = re.sub(r"[^\w.-]+", "_", Path(v.get("file_name") or f"video_{int(time.time())}.mp4").name)
        p = footage.folder(source.INBOX) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        self._plan({**footage.vod(p), "src": f"tg:{v['file_id']}"})
        if text:
            return self._talk(text + " [к сообщению приложено видео — оно уже у бота]")
        self._cut("", 0, "")

    def _plan(self, vod: dict) -> dict:
        """Запомнить видео: к нему можно вернуться словами «ещё» или кнопкой."""
        self.st.d["last"] = vod["key"]
        pl = self.st.d["plans"].setdefault(vod["key"], {"vod": vod, "camp": self._slug(), "wish": "", "parts": {}, "moments": [],
                                                        "order": [], "language": ""})
        self.st.save()
        return pl

    def _videos(self) -> None:
        """Вкладка «✂️ Нарезать видео»: что уже есть и как прислать новое."""
        vods = {k: p["vod"] for k, p in self.st.d["plans"].items()}
        for c in (source.INBOX, self.active()):
            if c:
                vods.update({v["key"]: v for v in footage.vods(c)})
        kb = []
        for k, v in list(vods.items())[-8:]:
            pl = self.st.d["plans"].get(k) or self._plan(v)
            left = sum(1 for i in pl["order"] if not pl["moments"][i]["status"])
            kb.append([{"text": f"✂️ {v['title'][:32]} · {v['duration'] / 60:.0f} мин" + (f" · ещё {left}" if left else ""),
                        "callback_data": f"cut:{k}"}])
        self.say("✂️ Пришли ссылку на длинное видео (YouTube, Twitch, Google Drive, Dropbox) или файл до 20 МБ. Можно с "
                 "пожеланием: «сделай 10 штук, самые смешные, до 30 секунд»."
                 + ("\n\nИли нарежь то, что уже есть:" if kb else ""), kb=kb or None)

    def _cut(self, url: str, n: int, wish: str) -> None:
        """Распотрошить видео по ссылке; без ссылки — присланное Dropbox или последнее видео."""
        box, self.box = self.box, []
        urls = [url] if url else box
        if not urls and not self.st.d["last"]:
            return self.say("Какое видео нарезать? Пришли ссылку или файл.")
        camp = self.active()
        self.say(f"✂️ Взял. Режу по правилам «{E(camp['name'])}»." if camp else "✂️ Взял. Режу без кампании.",
                 kb=[[{"text": "Это не для неё — без кампании", "callback_data": "free:"}]] if camp else None)
        if box:  # ссылка с ключом: в память не пишем, поэтому это обычная работа, а не задание
            self.job("скачиваю видео", lambda: [self.task("split", key=k, n=n, wish=wish) for k in self._open(box)])
        elif url:
            self.task("url", url=url, n=n, wish=wish)
        else:
            self.task("split", key=self.st.d["last"], n=n, wish=wish)

    def _open(self, urls: list[str]) -> list[str]:
        """Открыть (скачать) видео по ссылкам. → их ключи в памяти."""
        self.step("⬇️ Открываю видео по ссылке…")
        keys = []
        for u in urls:
            try:
                for v in source.from_url(u):
                    if v.get("src") and footage.is_dropbox(u):  # ссылка с ключом лежит отдельно, а не в рецептах роликов
                        v["src"] = "env:" + footage.remember(self.st, v["key"], [u])
                    keys.append(self._plan(v)["vod"]["key"])
            except Exception as e:
                log(f"   ссылка: {type(e).__name__}: {e}")
                self.say("⚠️ Не открыл видео по ссылке. " + (
                    "YouTube часто не пускает серверы GitHub. Залей видео на Google Drive (доступ «всем по ссылке») или Dropbox и пришли ссылку."
                    if cloud.ON and re.search(r"youtu\.?be", u) else "Проверь, что оно доступно всем без входа, — или пришли файлом. "
                    + (E(str(e))[:200] if isinstance(e, RuntimeError) else "")))
        return keys

    def _do_url(self, t: dict) -> None:
        for k in self._open([t["url"]]):
            self.task("split", key=k, n=t["n"], wish=t["wish"])
        t["done"] = True

    def _do_split(self, t: dict) -> bool:
        s = self._split(t["key"], t["n"], t["wish"])
        if s and (t["n"] or s["made"]):
            t["n"] = max(1, (t["n"] or s.get("want", 1)) - s["made"])
        t["done"] = not s or not s.get("busy") and s["made"] >= s.get("want", 10 ** 6)
        return bool(s and s.get("busy"))

    def _do_clips(self, t: dict) -> bool:
        camp = campaign.load(t["camp"])
        if not camp:
            return False
        s = pipeline.find(self.ai, self.cfg, camp, self.st, t["n"], self.step, self._deliver, stop=lambda: self.stop)
        n, t["n"] = t["n"], max(1, t["n"] - s["made"])
        t["done"] = s["made"] >= n
        if s["made"] < n and not s.get("busy") and not self.closing:
            self.say(f"Сделал {s['made']} из {n}. Просмотрел моментов: {s['looked']}, слабых: {s['skip']}, забраковало жюри: "
                     f"{s['jury']}." + ("\nВ этом футаже сильных моментов больше нет — пришли новый." if s["looked"] and not s["made"]
                                        and not self.stop else ""))
        return bool(s.get("busy"))

    def _do_remake(self, t: dict) -> bool:
        if t["cid"] not in self.st.d["clips"]:
            return False
        return self._remake(t["cid"], t["request"]) is False

    def _split(self, key: str, n: int, wish: str) -> dict | None:
        pl = self.st.d["plans"].get(key)
        if not pl:
            return self.say("Это видео я уже забыл — пришли ещё раз.")
        camp = self.active() or pipeline.FREE
        if pl["camp"] != camp["slug"] or (wish and wish != pl["wish"]):  # другие правила или пожелание — смотрим заново
            pl.update(camp=camp["slug"], parts={}, moments=[], order=[])
        s = pipeline.split(self.ai, self.cfg, camp, self.st, pl["vod"], n, wish, self.step, self._deliver, lambda: self.stop)
        if s.get("busy") or self.closing:
            return s
        kb = [[{"text": f"➕ Ещё ролики ({s['left']})", "callback_data": f"cut:{key}"}]] if s["left"] else None
        self.say((f"✅ Готово роликов: {s['made']}." if s["made"] else "Готовых роликов нет.")
                 + (f" Отсеял слабых: {s['skip']}." if s["skip"] else "")
                 + (f" Не прошли жюри: {s['jury']} (за что — в «🧠 Обучение»)." if s["jury"] else "")
                 + (f" Осталось хороших моментов: {s['left']}." if s["left"] else " Хороших моментов больше не осталось."
                    if len(pl["parts"]) else ""), kb=kb)
        return s

    def _list(self) -> None:
        camps, on = campaign.all_(), self._slug()
        for c in camps:
            made = sum(1 for x in self.st.d["clips"].values() if x["camp"] == c["slug"])
            b = self.st.d["budget"].get(c["slug"])
            kb = [([] if c["slug"] == on else [{"text": "▶️ Включить", "callback_data": f"on:{c['slug']}"}])
                  + [{"text": "🧹 Забыть", "callback_data": f"fq:{c['slug']}"}]]
            self.say(f"{'▶️ активная' if c['slug'] == on else '⏸ ждёт'} · роликов: {made}"
                     + (f" · бюджет: ${b['left']:,.0f} из ${b['total']:,.0f}" if b else "") + "\n" + campaign.card(c), kb=kb)
        self.say("Кампаний пока нет — пришли правила или просто видео." if not camps else "Можно и без кампании — тогда режу любое "
                 "видео без её правил." + (" Сейчас так и работаю." if on == "free" else ""),
                 kb=[[{"text": "⏸ Работать без кампании", "callback_data": "off:"}]] if camps and on != "free" else None)

    def _status(self) -> str:
        c, d = self.active(), self.st.d
        clips = d["clips"].values()
        L = studio.look(pipeline.camp_cfg(self.cfg, c or pipeline.FREE, self.st))
        b = c and d["budget"].get(c["slug"])
        return (f"<b>Кампания:</b> {E(c['name']) if c else 'без кампании'}" + (f" · бюджет ${b['left']:,.0f} из ${b['total']:,.0f}" if b else "")
                + f"\n<b>Стиль:</b> {L['style']}\n<b>Сейчас:</b> {E(self.busy) or 'свободен'}, в очереди: {self.slow.qsize()}\n"
                f"Роликов прислано: {len(clips)}, выложено: {sum(1 for x in clips if x['posted'])}, "
                f"ссылка в кампании: {sum(1 for x in clips if x['sent'])}")

    # ---------- ролики ----------
    def _clips(self, n: int) -> None:
        c = self.active()
        if not c:
            return self.say("Для этого нужна кампания с футажом. Пришли её правила — или нажми «✂️ Нарезать видео» и дай ссылку.")

        self.say(f"🎬 Ищу {n} ролик(а) для «{E(c['name'])}».")
        self.task("clips", camp=c["slug"], n=n)

    def _deliver(self, r: dict) -> None:
        """Прислать ролик: описание прямо под видео, там же кнопки."""
        rec, desc = r["rec"], r["desc"]
        self.st.d["n"] += 1
        cid = f"c{self.st.d['n']}"
        c = self.st.d["clips"][cid] = {
            "camp": r["camp"], "gist": r["gist_ru"], "posted": [], "sent": False, "video": r["video"], "youtube": r.get("youtube", ""),
            "ids": [], "rec": rec, "youtube_title": r.get("youtube_title", ""), "score": r.get("score", 0), "mark": "", "desc": desc,
            "head": "✏️ Исправлено" if r.get("fixed") else r.get("jury_line", ""), "jury": r.get("jury", ""),
            "notes": r.get("notes", []), "checks": [list(x) for x in r["checks"]], "hooks": r.get("hooks_alt", [])}
        if c["youtube"]:
            c["ids"].append(tg.video(self.owner, Path(c["youtube"]), "▶️ Версия для YouTube Shorts: мат запикан. Описание — под "
                                     f"следующим видео.\n\n<b>Название</b>\n<code>{E(c['youtube_title'])}</code>"))
        c["msg"] = tg.video(self.owner, Path(c["video"]), self._caption(c), self._kb(cid))
        if not c["msg"]:
            self.say(f"⚠️ Ролик «{E(c['gist'][:100])}» готов, но Telegram его не принял. Попробуй ещё раз через «✂️ Нарезать видео».")
        if self.step_id:  # строка хода работы должна быть под последним роликом
            tg.delete(self.owner, [self.step_id])
            self.step_id = 0
        self.st.save()

    def _caption(self, c: dict) -> str:
        """Подпись под видео (до 1024 знаков): описание, которое копируется касанием, и главное о ролике."""
        cut = lambda s, n: E(s if len(s) <= n else s[:n - 1] + "…")
        camp = campaign.load(c["camp"]) or pipeline.FREE
        warn = [x for x in c["notes"]] + ([] if (camp.get("flags") or {}).get("needs_disclosure") is not True else
                                          ["при публикации включи метку «Платное партнёрство» (это не хэштег)"])
        return (f"<code>{cut(c['desc'], 420)}</code>\n👆 описание: тапни — скопируется\n\n"
                + (f"<b>YouTube:</b> <code>{cut(c['youtube_title'], 100)}</code>\n" if not c["youtube"] and c["youtube_title"] else "")
                + f"{cut(c['head'], 60)} · {cut(c['gist'], 130)}" + "".join(f"\n⚠️ {cut(x, 90)}" for x in warn[:2]))

    def _kb(self, cid: str) -> list:
        c = self.st.d["clips"][cid]
        on = lambda yes, a, b: ("✅ " + a) if yes else b
        kb = [[{"text": on(c.get("mark") == "good", "Понравился", "👍 Понравился"), "callback_data": f"g:{cid}"},
               {"text": on(c.get("mark") == "bad", "Не понравился", "👎 Не понравился"), "callback_data": f"b:{cid}"}],
              [{"text": ("✅ " if k in c["posted"] else "⬜ ") + v, "callback_data": f"p:{k}:{cid}"} for k, v in PLAT.items()]]
        if c["camp"] != "free":
            kb.append([{"text": "✅ Отправил в кампанию" if c["sent"] else "📤 Отправил в кампанию", "callback_data": f"s:{cid}"}])
        more = [{"text": "🔄 Другое описание", "callback_data": f"t:{cid}"}] if len(c["rec"].get("descs") or []) > 1 else []
        return kb + [more + [{"text": "👥 Жюри и проверка", "callback_data": f"j:{cid}"}],
                     [{"text": "✏️ Исправить", "callback_data": f"f:{cid}"}, {"text": "🗑 Удалить", "callback_data": f"d:{cid}"}]]

    def _about(self, c: dict) -> str:
        """Кнопка «Жюри и проверка»: кто как голосовал, чек-лист, приёмы."""
        camp, rec = campaign.load(c["camp"]) or pipeline.FREE, c["rec"]
        look = studio.look(pipeline.camp_cfg(self.cfg, camp, self.st), rec.get("look"))
        tricks = [pipeline.TRICKS[k] for k, on in rec["tricks"].items() if on]
        mins = camp.get("submit_within_minutes") or 30
        return ((c.get("jury") or "Жюри этот ролик не смотрело: ты сам попросил правку.") + "\n\n"
                + "\n".join(("✅ " if ok else "❌ ") + E(t) for t, ok in c.get("checks", []))
                + "".join(f"\n⚠️ {E(x)}" for x in c.get("notes", [])) + f"\n\n🎨 {look['style']}" + "".join(f" · {x}" for x in tricks)
                + ("\n\n<b>Запасные надписи:</b>\n" + "\n".join(f"• {E(h)}" for h in c["hooks"]) if c.get("hooks") else "")
                + (f"\n\n⏱ После публикации отправь ссылку в кампанию за {mins} минут." if c["camp"] != "free" else ""))

    def _press(self, q: dict) -> None:
        data, mid = q.get("data", ""), q["message"]["message_id"]
        if str(q["from"]["id"]) != self.owner:
            return tg.answer(q["id"])
        kind, _, rest = data.partition(":")
        if kind == "stop":
            self.stop = True
            return tg.answer(q["id"], "Остановлю, как только закончу текущий шаг")
        if kind in ("st", "lk"):
            if kind == "st":
                self._look({"style": rest}, self._slug())
            else:
                L = studio.look(pipeline.camp_cfg(self.cfg, self.active() or pipeline.FREE, self.st))
                std = studio.styles()[L["style"]]
                self._look({"title": {"title": "off" if L["title"] != "off" else std["title"]}, "sfx": {"sfx": not L["sfx"]},
                            "zoom": {"zoom": 0 if L["zoom"] else std["zoom"]}}[rest], self._slug())
            tg.answer(q["id"], "Готово — следующие ролики будут такими")
            return tg.set_kb(self.owner, mid, self._style_kb())
        if kind in ("on", "off", "no", "mk", "cut", "box", "free", "fq", "fc", "fa", "ls", "et", "eo", "rm"):
            tg.answer(q["id"])
            if kind in ("no", "fc", "fa", "box", "free"):  # вопрос решён — кнопки убираем, чтобы не нажать второй раз
                tg.set_kb(self.owner, mid, [])
            if kind == "on" and campaign.load(rest):
                self._set(rest)
            elif kind == "off":
                self.st.d["active"] = "free"
                self.say("⏸ Работаю без кампании. Пришли видео — нарежу.")
            elif kind == "mk":
                self._clips(int(rest))
            elif kind == "cut":
                self.task("split", key=rest, n=0, wish="")
            elif kind == "free":
                self.st.d["active"], self.stop = "free", True
                self.task("split", key=self.st.d["last"], n=0, wish="")
            elif kind == "box" and rest == "c":
                self._cut("", 0, "")
            elif kind == "box" and self.active() and self.box:
                box, self.box, c = self.box, [], self.active()
                self.job("скачиваю футаж", lambda: self._footage(box, c))
            elif kind == "fq":
                self._forget_ask(rest)
            elif kind == "ls":
                self._school_press(rest)
            elif kind in ("eo", "et"):
                self._edit_press(kind, rest, mid)
            elif kind == "rm" and rest in self.st.d["clips"]:  # «переделай с учётом того, что я сказал»
                why = next((f["why"] for f in reversed(self.st.d["feedback"]) if f["clip"] == rest and f["why"]), "")
                tg.set_kb(self.owner, mid, [])
                self.task("remake", cid=rest, request=why)
            elif kind in ("fc", "fa"):
                if self.busy:
                    self.stop = True
                self.slow.put(lambda: self._forget(rest, kind == "fa"))  # после текущей работы, чтобы не стереть из-под рук
            return
        cid = rest.split(":")[-1]
        c = self.st.d["clips"].get(cid)
        if not c:
            return tg.answer(q["id"], "Ролик не найден")
        if kind == "p":
            k = rest.split(":")[0]
            if not c["posted"] and not c.get("mark"):  # выложил = понравилось (для обучения)
                self._rate(cid, "good")
            c["posted"] = [x for x in c["posted"] if x != k] if k in c["posted"] else c["posted"] + [k]
            if c["camp"] != "free" and c["posted"] and not c["sent"] and not any(x["clip"] == cid for x in self.st.d["remind"]):
                self.st.d["remind"].append({"clip": cid, "at": time.time() + 20 * 60})
                tg.answer(q["id"], "Отмечено. Через 20 минут напомню отправить ссылку в кампанию.")
            else:
                tg.answer(q["id"], "Отмечено")
        elif kind == "s":
            c["sent"] = not c["sent"]
            self.st.d["remind"] = [x for x in self.st.d["remind"] if x["clip"] != cid]
            tg.answer(q["id"], "👍 Засчитано" if c["sent"] else "Снял отметку")
        elif kind in ("g", "b"):
            tg.answer(q["id"], "👍 Запомнил: такие нравятся" if kind == "g" else "")
            self._rate(cid, "good" if kind == "g" else "bad")
            ask = self.say("👍 Что именно понравилось? Можешь ответить на это сообщение — буду чаще делать так же. Не обязательно."
                           if kind == "g" else "👎 Что не так? Ответь на это сообщение текстом или голосом: момент скучный, субтитры, "
                           "начало, обрезка кадра… Пойму, запомню и больше так не сделаю.", reply_to=mid)
            self.st.d["ask_like" if kind == "g" else "ask_why"][str(ask)] = cid
        elif kind == "t":
            tg.answer(q["id"], "Поменял описание")
            ds = c["rec"].get("descs") or [c["desc"]]
            c["desc"] = ds[(ds.index(c["desc"]) + 1) % len(ds)] if c["desc"] in ds else ds[0]
            self.st.save()
            return tg.set_caption(self.owner, mid, self._caption(c), self._kb(cid))
        elif kind == "j":
            tg.answer(q["id"])
            self.say(self._about(c), reply_to=mid)
            return
        elif kind == "f":
            tg.answer(q["id"])
            ask = self.say("✏️ Что исправить? Ответь на это сообщение: «хук другой», «начни на 3 секунды раньше», "
                           "«без зумов», «вопрос в конце не нужен»…", reply_to=mid)
            self.st.d["ask_fix"][str(ask)] = cid
            return
        elif kind == "d":
            tg.answer(q["id"], "Удалил")
            self._feedback(cid, "deleted")
            return self._drop(cid)
        tg.set_kb(self.owner, mid, self._kb(cid))
        self.st.save()

    # ---------- обучение и правки ----------
    def _heard(self, voice: dict) -> str:
        """Голосовое → текст."""
        r = self.ai.ask("Запиши дословно, что говорит человек (русский). Больше ничего.", "Голосовое сообщение", obj(text=_S),
                        media=[(tg.download(voice["file_id"]), voice.get("mime_type", "audio/ogg"))])
        return (r or {}).get("text", "").strip()

    def _feedback(self, cid: str, kind: str, why: str = "") -> dict:
        c = self.st.d["clips"].get(cid, {})
        rec = c.get("rec") or {}
        f = {"clip": cid, "kind": kind, "why": why, "gist": c.get("gist", ""), "hook": rec.get("caption", ""),
             "tricks": rec.get("tricks", {}), "hook_mode": rec.get("hook_mode", ""), "camp": c.get("camp", ""),
             "style": (rec.get("look") or {}).get("style", ""), "speech": rec.get("transcript", "")[:400]}
        fb = self.st.d["feedback"]
        if kind in ("good", "bad"):  # оценка у ролика одна: новая заменяет старую
            fb[:] = [x for x in fb if x["clip"] != cid or x["kind"] not in ("good", "bad")]
        fb.append(f)
        del fb[:-300]
        self.st.save()
        self._relearn()
        return f

    def _rate(self, cid: str, kind: str, why: str = "") -> None:
        """👍 или 👎. Со словами — ещё и урок: понять, запомнить, показать, что понял."""
        c = self.st.d["clips"].get(cid)
        if not c:
            return self.say("Этот ролик я уже забыл.")
        if c.get("mark") != kind:
            learn.rate_edit(self.st, c["rec"].get("edit"), kind == "good")
            c["mark"] = kind
        f = self._feedback(cid, kind, why)
        if not why:
            return
        r = learn.lesson(self.ai, self.cfg, self.st, f)
        if not r:
            return self.say("Записал твои слова. Gemini сейчас занят — разберу их, как только он освободится, и учту.")
        patch = look_patch(r["look"]) if kind == "bad" else {}
        if patch:
            self._look(patch, "*" if r["everywhere"] else c["camp"])
        kb = ([[{"text": "🔁 Переделай этот ролик", "callback_data": f"rm:{cid}"}]] if r["can_fix"] else []) + \
            [[{"text": "🗑 Удалить ролик", "callback_data": f"d:{cid}"}]]
        self.say(f"🧠 <b>{'Понял ошибку' if kind == 'bad' else 'Понял, что нравится'}:</b> {E(r['cause_ru'])}\n{E(r['understood_ru'])}"
                 + ("\n🎨 Вид следующих роликов уже поменял." if patch else ""), kb=kb if kind == "bad" else None)

    def _homework(self) -> None:
        """Раз в час: оценки, которые не удалось разобрать из-за лимита Gemini, и новые отказы жюри."""
        for f in [f for f in self.st.d["feedback"] if f.get("todo")][:5]:
            if not learn.lesson(self.ai, self.cfg, self.st, f):
                return
        if len(self.st.d["fails"]) - self.st.d["taste"].get("fails", 0) >= 5:
            self._relearn()

    # ---------- вкладка «Обучение» ----------
    def _school(self) -> None:
        self.say(learn.report(self.cfg, self.st), kb=[
            [{"text": "⭐ Изучить чужой ролик", "callback_data": "ls:other"}, {"text": "🙋 Изучить мой", "callback_data": "ls:mine"}],
            [{"text": f"🎬 Приёмы монтажа ({len(self.st.d['edits'])})", "callback_data": "ls:edits"},
             {"text": "📕 Ошибки и правила", "callback_data": "ls:mistakes"}]])

    def _school_press(self, what: str) -> None:
        if what in ("mine", "other"):
            self.school = what
            return self.say("📎 Пришли ссылки на " + ("твои ролики" if what == "mine" else "ролики, которые нравятся") + ": TikTok, YouTube "
                            "Shorts, Reels. Можно несколько сразу и с пометкой, что именно зацепило. Файлом — с подписью «учись».")
        if what == "mistakes":
            return self.say(learn.mistakes(self.cfg, self.st))
        if not self.st.d["edits"]:
            return self.say("🎬 Приёмов пока нет. Пришли ссылку на ролик с классным монтажом — разберу и возьму приём.")
        self.say("🎬 <b>Приёмы, которым научился</b>\nСам ставлю их на подходящие моменты.")
        for x in self.st.d["edits"][-10:]:
            self.say(self._edit_text(x), kb=self._edit_kb(x))

    @staticmethod
    def _edit_text(x: dict) -> str:
        return (f"<b>{E(x['name'])}</b> · монтаж {x['score']}/10 · 👍 {x['good']} 👎 {x['bad']}\n{E(learn.describe(x))}"
                + (f"\n{E(x['url'])}" if x["url"].startswith("http") else ""))

    @staticmethod
    def _edit_kb(x: dict) -> list:
        return [[{"text": "✅ Использую" if x["on"] else "🚫 Выключен", "callback_data": f"eo:{x['id']}"},
                 {"text": "👀 Покажи на моём ролике", "callback_data": f"et:{x['id']}"}]]

    def _edit_press(self, kind: str, eid: str, mid: int) -> None:
        x = next((x for x in self.st.d["edits"] if x["id"] == eid), None)
        if not x:
            return
        if kind == "eo":
            x["on"] = not x["on"]
            self.st.save()
            return tg.set_kb(self.owner, mid, self._edit_kb(x))
        clip = next((c for c in reversed(self.st.d["clips"].values()) if c.get("rec")), None)
        if not clip:
            return self.say("Пока нет ни одного ролика, на котором показать. Сделай ролик — и нажми ещё раз.")

        def work():
            self.step(f"🎬 Перемонтирую последний ролик приёмом «{E(x['name'])}»…")
            rec = json.loads(json.dumps(clip["rec"]))
            camp = campaign.load(clip["camp"]) or pipeline.FREE
            learn.use_edit(rec, x, camp, self.st)
            self._redo(clip, rec, camp, [f"пример приёма «{x['name']}»"])
        self.job("показываю приём", work)

    def _relearn(self, say: bool = False) -> None:
        """Переписать правила вкуса (одна задача в очереди, сколько бы оценок ни пришло)."""
        if self.relearn_queued:
            return
        self.relearn_queued = True

        def job():
            self.relearn_queued = False
            s = learn.rebuild(self.ai, self.cfg, self.st)
            if say and s:
                self.say(f"🧠 <b>Что понял:</b> {E(s)}")
        self.fast.put(job)

    def _learn(self, urls: list[str], whose: str, note: str) -> None:
        urls = list(dict.fromkeys(u.rstrip(").,") for u in urls))
        if not urls:
            return self.say("Не нашёл ссылок в сообщении.")
        self.school = ""
        self.say(f"📚 Изучаю {len(urls)} видео ({'твои' if whose == 'mine' else 'чужие, которые нравятся'}): смотрю, считаю склейки, "
                 "разбираю монтаж. Около минуты на каждое.")
        for u in urls:
            self._learned(*learn.add_ref(self.ai, self.cfg, self.st, u, whose, note))
        self._relearn(say=True)

    def _learn_file(self, v: dict, note: str) -> None:
        """Готовый ролик файлом с подписью «учись» — когда сайт не даёт скачать по ссылке."""
        data = tg.download(v["file_id"]) if v.get("file_size", 0) <= 20 * 1024 * 1024 else b""
        if not data:
            return self.say("Не смог взять файл: Telegram отдаёт ботам только до 20 МБ. Пришли ролик поменьше или ссылкой.")
        p = ROOT / "work" / f"ref_{int(time.time())}.mp4"
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(data)
        self.say("📚 Изучаю ролик — около минуты.")
        mine, self.school = self.school == "mine", ""
        self._learned(*learn.study(self.ai, self.cfg, self.st, p, f"файл {p.stem}", "mine" if mine else "other", note, {}))
        self._relearn(say=True)

    def _learned(self, text: str, eid: str) -> None:
        x = next((x for x in self.st.d["edits"] if x["id"] == eid), None)
        self.say(text, kb=self._edit_kb(x) if x else None)

    def _drop(self, cid: str) -> None:
        """Убрать ролик из чата и с диска."""
        c = self.st.d["clips"].get(cid) or {}
        tg.delete(self.owner, list(c.get("ids") or []) + ([c["msg"]] if c.get("msg") else []))
        if c.get("video"):
            Path(c["video"]).unlink(missing_ok=True)
        if c.get("youtube"):
            Path(c["youtube"]).unlink(missing_ok=True)

    def _remake(self, cid: str, request: str) -> bool | None:
        c = self.st.d["clips"][cid]
        rec = json.loads(json.dumps(c["rec"]))
        camp = campaign.load(c["camp"]) or pipeline.FREE
        self.step("✏️ Исправляю ролик…")
        r = fix.ask(self.ai, self.cfg, rec, request)
        if not r:
            return False
        self.say(f"✏️ {E(r['reply_ru'])}")
        texts = pack.texts(camp) if rec.get("pack") else None
        if texts:  # свои слова нельзя: берём другую подходящую надпись из одобренного списка
            r["question_text"], r["question"] = "", "keep"
            if r["caption"].strip():
                used = self.st.d["used"].setdefault(camp["slug"], [])
                x = pack.pick(texts, "onscreen", "", rec["pack"]["facts"], camp, used + [rec["pack"]["onscreen_id"]])
                rec["pack"]["onscreen_id"] = x["id"]
                r["caption"] = x["text"].replace("[NAME]", rec["pack"]["facts"]["name"])
                used.append(x["id"])
                self.say("Надпись можно брать только из одобренного списка — поставил другую подходящую.")
        patch = look_patch(r["look"])
        if patch and r["always"]:
            self._look(patch, camp["slug"])
        fix.apply(rec, r, patch)
        self._redo(c, rec, camp)

    def _redo(self, c: dict, rec: dict, camp: dict, notes: list | None = None) -> None:
        """Смонтировать ролик заново по изменённому рецепту и прислать."""
        self.st.d["n"] += 1
        res = pipeline.remake(self.cfg, camp, rec, f"{c['camp']}_fix{self.st.d['n']}", self.st)
        self._deliver({**res, "fixed": True, "gist_ru": c["gist"], "notes": notes or [], "youtube_title": c.get("youtube_title", "")})

    def _reminders(self) -> None:
        now = time.time()
        for x in [x for x in self.st.d["remind"] if x["at"] <= now]:
            self.st.d["remind"].remove(x)
            c = self.st.d["clips"].get(x["clip"])
            if c and not c["sent"]:
                self.say(f"⏰ Прошло 20 минут после публикации «{E(c['gist'][:80])}». Отправь ссылку в кампанию — "
                         "чем раньше, тем надёжнее.", kb=[[{"text": "📤 Отправил", "callback_data": f"s:{x['clip']}"}]],
                         reply_to=c.get("msg", 0))


def main() -> None:
    load_dotenv()
    if cloud.ON and os.getenv("TELEGRAM_BOT_TOKEN"):
        cloud.load()
    if not os.getenv("TELEGRAM_BOT_TOKEN") or not os.getenv("GEMINI_API_KEY"):
        print("Нет ключей. Создай файл .env в папке бота (образец — .env.example) и впиши TELEGRAM_BOT_TOKEN и "
              "GEMINI_API_KEY.")
        sys.exit(1)
    b = Bot()
    try:
        b.run()
    except KeyboardInterrupt:
        log("Остановлен.")
    finally:
        b.st.save()
        if cloud.ON:
            cloud.save(True)


if __name__ == "__main__":
    main()
