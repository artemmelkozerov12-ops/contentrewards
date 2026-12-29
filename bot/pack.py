"""Пакет кампании: папка campaigns/<slug>/ с файлами, которые прислал хозяин.
- texts.json — одобренные тексты {"onscreen": {группа: [..]}, "caption": {группа: [..]}}; Gemini выбирает их только
  ПО НОМЕРУ (id), сам ничего не пишет, а код проверяет, что текст подходит к тому, что реально есть в ролике;
- prompt.md — правила отбора словами бренда.
Нет texts.json — кампания обычная (надписи пишет Gemini, как у TJR)."""
from __future__ import annotations

import json
import random
import re
from pathlib import Path

from .brain import _B, _I, _N, _S, SPAN, arr, enum, obj
from .util import ROOT

DIR = ROOT / "campaigns"
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿]")
LINE = obj(start=_N, end=_N, speaker=_S, language=_S, text=_S, english=_S)
PICK = obj(ok=_B, score=_I, gist_ru=_S, why_ru=_S, features_streamer=_B, negative=_B, gambling=_B,
           story=arr(SPAN), hook=SPAN, setup_at=_N, punch_at=_N, zoom_at=_N, layout=enum("room", "screen"),
           curses=arr(obj(start=_N, end=_N, word=_S)), evidence=_S, evidence_at=_N, creators_in_clip=arr(_S), name=_S,
           languages_spoken=arr(_S), has_translation=_B, has_gemini_question=_B, topics=arr(_S), lines=arr(LINE),
           onscreen_id=_S, caption_id=_S)
FACTS = ("creators_in_clip", "name", "languages_spoken", "has_translation", "has_gemini_question", "topics")
# условия, которые бот умеет проверять; встретил незнакомое — текст не берём (лучше пропустить, чем нарушить)
KNOWN = {"fixed_creator", "group", "lang", "needs_translation_in_clip", "needs_gemini_question_in_clip"}


def texts(camp: dict) -> dict | None:
    p = DIR / camp["slug"] / "texts.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def valid(t) -> bool:
    """Похож ли присланный JSON на список одобренных текстов."""
    try:
        return all(x["id"] and x["text"] for k in ("onscreen", "caption") for g in t[k].values() for x in g) and \
            all(any(t[k].values()) for k in ("onscreen", "caption"))
    except (KeyError, TypeError, AttributeError):
        return False


def items(t: dict, kind: str) -> dict[str, dict]:
    """id → текст. Надписи с эмодзи пропускаем: шрифт ролика их не рисует, а менять одобренный текст нельзя."""
    return {x["id"]: x for g in t[kind].values() for x in g if kind != "onscreen" or not EMOJI.search(x["text"])}


def problems(x: dict, f: dict, camp: dict) -> list[str]:
    """Почему текст x не подходит к ролику с фактами f (пусто — подходит)."""
    r, e = x.get("req") or {}, []
    who = f["creators_in_clip"]
    if (x.get("needs_name") or "[NAME]" in x["text"]) and (f["name"] not in (camp.get("creators") or {})
                                                            or f["name"] not in who):
        e.append("нужно точное имя того, кто в ролике")
    if r.get("fixed_creator") and who != [r["fixed_creator"]]:
        e.append(f"только когда {r['fixed_creator']} один")
    if r.get("group") and len(who) < 2:
        e.append("только когда в ролике несколько человек")
    if r.get("lang") and not {s.lower() for s in r["lang"]} & {s.lower() for s in f["languages_spoken"]}:
        e.append(f"в ролике не говорят на {', '.join(r['lang'])}")
    if r.get("needs_translation_in_clip") and not f["has_translation"]:
        e.append("в ролике нет живого перевода")
    if r.get("needs_gemini_question_in_clip") and not f["has_gemini_question"]:
        e.append("в ролике не спрашивают Gemini")
    for k, on in r.items():
        if on and k.startswith("topic_"):  # topic_la_store → store, topic_art → art
            if k.split("_")[-1] not in f["topics"]:
                e.append(f"ролик не на тему «{k.split('_')[-1]}»")
        elif on and k not in KNOWN:
            e.append(f"незнакомое условие {k}")
    return e


def facts(d: dict, camp: dict) -> dict:
    """Факты о ролике от Gemini; прозвища приводим к именам из кампании."""
    alias = {a.lower(): n for n, al in (camp.get("creators") or {}).items() for a in [n, *(al or [])]}
    f = {k: d.get(k) for k in FACTS}
    f["creators_in_clip"] = list(dict.fromkeys(alias[x.strip().lower()] for x in d["creators_in_clip"]
                                               if x.strip().lower() in alias))
    f["name"] = alias.get((d.get("name") or "").strip().lower(), "")
    f["topics"] = [x.strip().lower() for x in d["topics"]]
    return f


def pick(t: dict, kind: str, want: str, f: dict, camp: dict, used: list) -> dict | None:
    """Текст, который выбрал Gemini, если он подходит; иначе — другой подходящий. Повторы — только когда всё кончилось."""
    ok = {i: x for i, x in items(t, kind).items() if not problems(x, f, camp)}
    fresh = {i: x for i, x in ok.items() if i not in used} or ok
    if want in fresh:
        return fresh[want]
    safe = [x for x in fresh.values() if not x.get("req") and not x.get("needs_name")]
    return random.choice(safe or list(fresh.values())) if fresh else None


def captions(t: dict, d: dict, camp: dict, used: list) -> list[str]:
    """Одобренные описания, которые подходят этому ролику: сначала выбранное, потом запасные."""
    ok = [x for i, x in items(t, "caption").items() if i != d["caption_id"] and i not in used and not problems(x, d["facts"], camp)]
    return [d["description"], *(x["text"].replace("[NAME]", d["facts"]["name"]) for x in random.sample(ok, min(5, len(ok))))]


def apply(d: dict, camp: dict, t: dict, used: list) -> list[str]:
    """Вписать в ответ Gemini одобренные тексты. → что не так (пусто — всё хорошо)."""
    f = d["facts"] = facts(d, camp)
    bad = []
    if camp.get("must_show") and len(d.get("evidence", "").strip()) < 15:
        bad.append(f"в моменте нет главного: {camp['must_show']}")
    o, c = pick(t, "onscreen", d["onscreen_id"], f, camp, used), pick(t, "caption", d["caption_id"], f, camp, used)
    if not o or not c:
        return bad + ["не нашлось подходящего одобренного текста"]
    put = lambda s: s.replace("[NAME]", f["name"])
    d.update(onscreen_id=o["id"], caption_id=c["id"], caption=put(o["text"]), description=put(c["text"]),
             youtube_title=put(c.get("title") or o["text"])[:100], hooks_alt=[], screen_moments=[], end_question="")
    d["edited"] = False
    for x in d["lines"]:
        for k in ("text", "english"):
            new = clean(x[k], camp)
            d["edited"] |= new != x[k]
            x[k] = new
    return bad + banned([d["caption"], d["description"], d["youtube_title"],
                         *(x[k] for x in d["lines"] for k in ("text", "english"))], camp)


def clean(s: str, camp: dict) -> str:
    """Убрать запрещённые слова из субтитров так, как велит кампания."""
    for a, b in camp.get("replace") or []:
        s = re.sub(a, b, s, flags=re.I)
    return s.strip()


def clean_words(ws: list, camp: dict) -> tuple[list, bool]:
    """То же для субтитров по словам: «smart» + «glasses» — два соседних слова, поэтому смотрим и парами."""
    out, i, edited = [], 0, False
    while i < len(ws):
        w = list(ws[i])
        if i + 1 < len(ws):
            nxt = ws[i + 1][0]
            two = f"{w[0]} {nxt}"
            if any(re.search(a, two, re.I) and not re.search(a, w[0], re.I) and not re.search(a, nxt, re.I)
                   for a, _ in camp.get("replace") or []):
                out.append([clean(two, camp), w[1], ws[i + 1][2], *w[3:]])
                i, edited = i + 2, True
                continue
        new = clean(w[0], camp)
        edited |= new != w[0]
        if re.search(r"\w", new):
            out.append([new, *w[1:]])
        i += 1
    return out, edited


def banned(parts: list[str], camp: dict) -> list[str]:
    s = "\n".join(parts)
    bad = [f"запрещённое слово «{m.group(0)}»" for b in camp.get("banned") or [] if (m := re.search(b, s, re.I))]
    return bad + (["хэштег в тексте"] if camp.get("hashtags") is False and "#" in s else [])


def overlap(a: float, b: float, done: list, limit: float = 0.2) -> bool:
    """Пересекается ли кусок a..b с уже сделанными роликами этой записи больше чем на limit."""
    return any((min(b, y) - max(a, x)) / max(0.1, min(b - a, y - x)) > limit for x, y in done)


def system(cfg: dict, camp: dict, t: dict, used: list) -> str:
    """Подсказка: общая часть бота + правила кампании + списки текстов (уже использованные не показываем)."""
    p = DIR / camp["slug"] / "prompt.md"
    rows = []
    for kind in ("onscreen", "caption"):
        its = items(t, kind)
        its = {i: x for i, x in its.items() if i not in used} or its
        rows.append(f"## {kind}")
        for x in its.values():
            req = {**({"needs_name": True} if x.get("needs_name") else {}), **(x.get("req") or {})}
            rows.append(f"{x['id']} | {json.dumps(req)} | {x['text'][:160]}")
    return (cfg["pack_prompt"].replace("{must_show}", camp.get("must_show") or "the campaign's subject")
            .replace("{creators}", ", ".join(camp.get("creators") or [camp["streamer"]]))
            .replace("{rules}", "\n".join(f"- {r}" for r in camp.get("rules_en", [])))
            .replace("{campaign_prompt}", p.read_text(encoding="utf-8") if p.exists() else "-")
            .replace("{lists}", "\n".join(rows)))


def judge(ai, cfg: dict, camp: dict, t: dict, used: list, video: Path, transcript: str, dur: float) -> dict | None:
    return ai.strong(system(cfg, camp, t, used) + cfg.get("_taste", ""),
                     f"Piece length: {dur:.0f} s.\nTranscript (English model, other languages may be garbled):\n"
                     f"{transcript or '(no speech)'}", PICK, video)
