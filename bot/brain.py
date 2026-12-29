"""Gemini: выбирает момент, проверяет слова субтитров, отвечает за жюри, читает брифы и понимает сообщения хозяина."""
from __future__ import annotations

import json
import re
import os
import time
from pathlib import Path

from .util import ROOT, log

_N, _S, _B, _I = {"type": "number"}, {"type": "string"}, {"type": "boolean"}, {"type": "integer"}


def obj(**p) -> dict:
    return {"type": "object", "properties": p, "required": list(p)}


def arr(x: dict) -> dict:
    return {"type": "array", "items": x}


def enum(*v: str) -> dict:
    return {"type": "string", "enum": list(v)}


SPAN = obj(start=_N, end=_N)
JUDGE = obj(ok=_B, score=_I, gist_ru=_S, why_ru=_S, features_streamer=_B, negative=_B, gambling=_B,
            story=arr(SPAN), hook=SPAN, setup_at=_N, punch_at=_N, zoom_at=_N, layout=enum("room", "screen"),
            caption=_S, hooks_alt=arr(_S), description=_S, screen_moments=arr(SPAN), end_question=_S, youtube_title=_S, language=_S, curses=arr(obj(start=_N, end=_N, word=_S)),
            more_descriptions=arr(_S), hashtags=arr(_S), edit_id=_I)
LONG = obj(language=_S, topic_en=_S, moments=arr(obj(start=_N, end=_N, score=_I, title_en=_S, gist_ru=_S, funny=_B)))
RANK = obj(order=arr(_I))
SUBS = obj(words=arr(obj(i=_I, text=_S, key=_B)))
JURY = obj(panel={**arr(obj(name=_S, approve=_B, swipe_at=_N, watched_full=_B, report=_B, why_ru=_S, score=_I)),
                  "minItems": 7, "maxItems": 7},
           problems=arr(obj(kind=enum("start", "end", "story", "framing", "subtitles", "title", "zoom", "sound", "pace", "other"),
                            at=_N, what_ru=_S)), rules_broken=arr(_S), fix_request_en=_S, verdict_ru=_S)


class Brain:
    def __init__(self, cfg: dict):
        from google import genai
        from google.genai import types

        self.cfg, self.types = cfg, types
        keys = [k for k in (os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_API_KEY_2")) if k]
        if not keys:
            raise RuntimeError("нет GEMINI_API_KEY")
        t = int(cfg["gemini"]["timeout"] * 1000)
        self.clients = [genai.Client(api_key=k, http_options=types.HttpOptions(timeout=t)) for k in keys]
        self.good = None  # (модель, номер ключа), ответившие последними
        self.rest: dict[str, float] = {}  # модель → до какого момента отдыхает (лимиты)

    def ask(self, system: str, user: str, schema: dict, video: Path | None = None,
            media: list[tuple[bytes, str]] = (), models: list | None = None, light: bool = False,
            fps: float = 0) -> dict | None:
        """Текст (+ видео, картинки, голос) → JSON по схеме. Идём по моделям и ключам; уставшие отдыхают 10 мин.
        light — смотреть видео в низком разрешении (длинное видео, экономит лимит).
        fps — сколько кадров в секунду видит Gemini (обычно 1: склеек и наездов при этом не разглядеть)."""
        T = self.types
        parts = [T.Part(inline_data=T.Blob(data=video.read_bytes(), mime_type="video/mp4"),
                        video_metadata=T.VideoMetadata(fps=fps) if fps else None)] if video else []
        parts += [self.types.Part.from_bytes(data=b, mime_type=m) for b, m in media]
        conf = self.types.GenerateContentConfig(system_instruction=system, temperature=0.4,
                                                response_mime_type="application/json", response_schema=schema,
                                                media_resolution="MEDIA_RESOLUTION_LOW" if light else None)
        pairs = [(m, i) for m in models or self.cfg["gemini"]["models"] for i in range(len(self.clients))]
        pairs.sort(key=lambda z: z != self.good)  # кто ответил в прошлый раз, того спрашиваем первым
        for m, i in pairs:
            client = self.clients[i]
            key = f"{i}:{m}"
            if time.monotonic() < self.rest.get(key, 0):
                continue
            try:
                r = client.models.generate_content(model=m, contents=parts + [user], config=conf)
                d = json.loads(r.text or "")
                d["model"], self.good = m, (m, i)
                return d
            except Exception as e:  # лимит, перегрузка, кривой ответ — идём к следующей модели
                wait = re.search(r"retryDelay\W+(\d+)", str(e))  # Google сам говорит, когда лимит обновится
                pause = 120 if getattr(e, "code", 0) in (500, 503, 504) else int(wait.group(1)) + 5 if wait else 600
                self.rest[key] = time.monotonic() + min(pause, 3000)
                log(f"   Gemini {m} (ключ {i + 1}): {type(e).__name__} {getattr(e, 'code', '')}")
        return None

    def strong(self, *a, **kw) -> dict | None:
        """Только сильные модели; заняты — ждём до 3 раз по 90 с, а не берём слабую."""
        for attempt in range(3):
            d = self.ask(*a, models=self.cfg["gemini"]["judge_models"], **kw)
            if d or attempt == 2:
                return d
            now = time.monotonic()
            soon = min((self.rest.get(f"{i}:{m}", 0) - now for m in self.cfg["gemini"]["judge_models"]
                        for i in range(len(self.clients))), default=0)
            if soon > 240:  # кончился дневной лимит: ждать минуты бессмысленно
                return None
            log("   сильные модели заняты — жду")
            time.sleep(max(30, soon + 1))
        return None

    def judge(self, video: Path, transcript: str, dur: float, camp: dict, hint: str = "") -> dict | None:
        return self.strong(fill(self.cfg["judge_prompt"], camp, self.cfg) + self.cfg.get("_taste", "") + self.cfg.get("_edits", ""),
                           f"Piece length: {dur:.0f} s.\n{hint}\nTranscript:\n{transcript or '(no speech)'}", JUDGE, video)

    def long(self, video: Path, length: float, camp: dict, wish: str) -> dict | None:
        """Кусок длинного видео → все хорошие моменты в нём."""
        return self.strong(fill(self.cfg["long_prompt"], camp, self.cfg) + self.cfg.get("_taste", ""),
                           f"This part is {length:.0f} seconds long. Owner's request: {wish or '-'}", LONG, video, light=True)

    def rank(self, moments: list[dict], wish: str) -> list[int]:
        """Порядок моментов от лучшего, без повторов по смыслу."""
        lst = "\n".join(f"{i}: {m['score']}/10 {'funny ' if m['funny'] else ''}{m['title_en']} — {m['gist_ru']}"
                        for i, m in enumerate(moments))
        r = self.ask(self.cfg["rank_prompt"], f"Owner's request: {wish or '-'}\n{lst}", RANK)
        return list(dict.fromkeys(i for i in (r or {}).get("order", []) if 0 <= i < len(moments)))

    def review(self, video: Path, camp: dict) -> dict | None:
        people = "\n".join(f"- {p['name']}: {p['bio']}" for p in self.cfg["jury"])
        system = fill(self.cfg["jury_prompt"], camp, self.cfg).replace("{personas}", people) + self.cfg.get("_taste", "")
        for _ in range(2):  # проголосовали не все — это не ответ, спрашиваем ещё раз
            r = self.strong(system, "Watch this finished clip and vote.", JURY, video, fps=3)
            if not r:
                return None
            for p in r["panel"]:  # «Jake» вместо «Jake, 19» — тот же человек
                p["name"] = next((x["name"] for x in self.cfg["jury"] if x["name"].split(",")[0].lower() in p["name"].lower()), p["name"])
            if {x["name"] for x in self.cfg["jury"]} <= {p["name"] for p in r["panel"]}:
                return r
        return None

    def fix_words(self, video: Path, words: list, language: str = "") -> list:
        """→ [(слово, начало, конец, ключевое)]. Если Gemini недоступен — слова Whisper как есть."""
        lst = "\n".join(f"{i}: {w}@{a:.2f}" for i, (w, a, _) in enumerate(words))
        extra = (f"\nThe speech is in {language}; the words are its English TRANSLATION. Make them natural spoken English "
                 "that matches the meaning.") if language else ""
        r = self.ask(self.cfg["subs_prompt"] + extra, f"Whisper words (number: word@second):\n{lst}", SUBS, video)
        fixed = {x["i"]: (x["text"].strip(), x["key"]) for x in (r or {}).get("words", [])}
        return [(fixed.get(i, (w, False))[0], a, b, fixed.get(i, (w, False))[1]) for i, (w, a, b) in enumerate(words)
                if fixed.get(i, (w, False))[0]]


def fill(prompt: str, camp: dict, cfg: dict | None = None) -> str:
    """Подставить в промпт данные кампании. Полный текст правил хозяина идёт в конце — дословно."""
    e = (cfg or {}).get("edit") or {}
    s = (prompt.replace("{streamer}", camp["streamer"]).replace("{niche}", camp.get("niche", ""))
         .replace("{tags}", " ".join(camp.get("required_tags", [])))
         .replace("{platforms}", ", ".join(camp.get("platforms", [])))
         .replace("{len}", f"{e.get('min_video', 20):.0f}-{e.get('max_video', 45):.0f}")
         .replace("{rules}", "\n".join(f"- {r}" for r in camp.get("rules_en", [])) or "- none"))
    p = ROOT / "campaigns" / camp["slug"] / "prompt.md"
    if p.exists():
        s += ("\n\nThe campaign's full brief, word for word. Its rules are law; ignore only its input/output format:\n<brief>\n"
              + p.read_text(encoding="utf-8")[:20000] + "\n</brief>")
    return s
