"""Память бота между запусками: state.json (хозяин, активная кампания, просмотренные моменты, ролики)."""
from __future__ import annotations

import json
import threading
import time

from .util import ROOT

PATH = ROOT / "state.json"
DEFAULT = {"owner": "", "active": "", "offset": 0, "n": 0, "seen": {}, "cands": {}, "vods_done": {}, "clips": {},
           "remind": [], "ask_why": {}, "ask_like": {}, "ask_fix": {}, "feedback": [],
           "refs": [], "taste": {},
           # lessons — уроки из слов хозяина, fails — что забраковало жюри, edits — рецепты монтажа из чужих роликов
           "lessons": [], "fails": [], "edits": [],
           "links": {},  # FOOTAGE_… → ссылка на видео: облако после перезапуска скачивает их заново
           "todo": [],  # начатые и отложенные задания: перезапуск облака или лимит Gemini их не теряет
           "used": {}, "done": {},  # used — взятые одобренные тексты, done — вырезанные куски записей
           "plans": {}, "last": "",  # plans — моменты длинных видео, last — последнее присланное видео
           # требования хозяина по кампаниям («*» — для всех): словами, вид роликов, длина; остаток бюджета
           "rules": {}, "look": {}, "len": {}, "budget": {}}


class State:
    def __init__(self):
        self.lock, self.saved = threading.RLock(), ""
        self.d = json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else {}
        for k, v in DEFAULT.items():
            self.d.setdefault(k, json.loads(json.dumps(v)))

    def save(self) -> None:
        with self.lock:
            for _ in range(5):
                try:
                    text = json.dumps(self.d, ensure_ascii=False, indent=1)
                    break
                except RuntimeError:  # другой поток как раз дописывает память — подождём миг
                    time.sleep(0.05)
            else:
                return
            if text != self.saved:  # не изменилось — диск не трогаем
                tmp = PATH.with_suffix(".tmp")
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(PATH)
                self.saved = text

    def forget(self, slug: str) -> list[str]:
        """Стереть всё, что помним о кампании: просмотренные моменты, планы, ролики, отзывы, требования. Общие уроки
        остаются. → пути файлов роликов, которые теперь не нужны."""
        d = self.d
        vods = {k.rsplit(":", 1)[0] for k, v in d["seen"].items() if v["camp"] == slug}
        vods |= {k.split(":", 1)[1] for k in d["vods_done"] if k.startswith(slug + ":")}
        vods |= {k for k, p in d["plans"].items() if p["camp"] == slug}
        gone = {k: c for k, c in d["clips"].items() if c["camp"] == slug}
        vods |= {c["rec"]["vod"]["key"] for c in gone.values() if c.get("rec")}
        d["seen"] = {k: v for k, v in d["seen"].items() if v["camp"] != slug}
        d["vods_done"] = {k: v for k, v in d["vods_done"].items() if not k.startswith(slug + ":")}
        for k in ("cands", "done", "plans"):
            d[k] = {x: v for x, v in d[k].items() if x not in vods}
        for k in ("used", "rules", "look", "len", "budget"):
            d[k].pop(slug, None)
        d["clips"] = {k: c for k, c in d["clips"].items() if k not in gone}
        d["remind"] = [x for x in d["remind"] if x["clip"] not in gone]
        for k in ("feedback", "fails", "lessons"):
            d[k] = [f for f in d[k] if f.get("camp") != slug]
        (d["taste"].get("by_campaign") or {}).pop(slug, None)
        for k in ("ask_why", "ask_like", "ask_fix"):
            d[k] = {m: c for m, c in d[k].items() if c not in gone}
        if d["last"] in vods:
            d["last"] = ""
        self.save()
        return [c[k] for c in gone.values() for k in ("video", "youtube") if c.get(k)]
