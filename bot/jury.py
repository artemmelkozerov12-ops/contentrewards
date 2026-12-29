"""Жюри: 5 американских зрителей, монтажёр и проверяющий от кампании смотрят ГОТОВЫЙ ролик до отправки.
Нужно 5 голосов «за» из 7 (config.yaml → quality.jury_need). Не хватило — один раз чиним по их замечаниям, потом отказ."""
from __future__ import annotations

import html

from . import edit, fix


def verdict(r: dict, cfg: dict) -> tuple[bool, str, str]:
    """→ (прошёл ли, итог одной строкой, подробный отчёт в HTML)."""
    q, e = cfg["quality"], html.escape
    names = [p["name"] for p in cfg["jury"]]
    panel = list({p["name"]: p for p in r.get("panel") or [] if p["name"] in names}.values())  # каждый голосует один раз
    yes = [p for p in panel if p["approve"] and p["score"] >= q["jury_min_score"] and not p["report"]]
    broken = [x for x in r.get("rules_broken") or [] if x.strip()]
    ok = len(panel) == len(names) and len(yes) >= q["jury_need"] and not broken
    head = f"{'✅' if ok else '❌'} жюри: {len(yes)} из {len(names)} за"
    if broken:
        head += " · нарушено правило: " + "; ".join(broken)[:200]
    lines = []
    for p in panel:
        seen = "досмотрел(а)" if p["watched_full"] else f"свайп на {p['swipe_at']:.0f} с"
        lines.append(f"{'👍' if p in yes else '👎'} <b>{e(p['name'])}</b> {p['score']}/10, {seen}"
                     f"{' 🚩' if p['report'] else ''} — {e(p['why_ru'])}")
    lines += [f"🔧 {x['at']:.0f} с: {e(x['what_ru'])}" for x in r.get("problems") or []]
    return ok, head, f"<b>{e(head)}</b>\n" + "\n".join(lines) + f"\n<i>{e(r.get('verdict_ru', ''))}</i>"


def problems(r: dict) -> str:
    """Главное, что не понравилось, — коротко (для хозяина и для обучения)."""
    bad = [x["what_ru"] for x in r.get("problems") or []] or [p["why_ru"] for p in r.get("panel") or [] if not p["approve"]]
    return "; ".join((r.get("rules_broken") or []) + bad)[:400]


def repair(ai, cfg: dict, camp: dict, st, rec: dict, r: dict) -> str:
    """Исправить рецепт по замечаниям жюри. → что поменяли (по-русски) или «» — чинить нечего."""
    todo = (r.get("fix_request_en") or "").strip()
    if not todo:
        return ""
    f = fix.ask(ai, cfg, rec, "жюри просит: " + todo)
    if not f:
        return ""
    if rec.get("pack"):  # тексты кампании одобрены заранее — свои не пишем
        f.update(caption="", question_text="", question="keep")
    for k in ("caption", "question_text"):
        if f[k].strip() and not fix.text_ok(f[k], camp):
            f[k] = ""
    lo = float(cfg["edit"]["min_video"]) * 0.75
    s = rec["p0"]["story"]
    total = sum(b - a for a, b in s)
    f["start_shift"], f["end_shift"] = max(-6, min(6, f["start_shift"])), max(-6, min(6, f["end_shift"]))
    if not lo <= total - f["start_shift"] + f["end_shift"] <= cfg["_hi"] - 1:  # длина вышла бы за правила
        f["start_shift"] = f["end_shift"] = 0
    if not fix.apply(rec, f, fix.allowed(fix.look_patch(f["look"]), camp, st)):
        return ""
    if (f["start_shift"] or f["end_shift"]) and len(s) == 1:  # жюри сдвигает на глаз — возвращаем границы к целым фразам
        s[0][:] = edit.whole(s[0][0], s[0][1], [w[:3] for w in rec["ws"]], rec["dur"], lo, cfg["_hi"] - 1, float(cfg["edit"]["reaction"]))
    return f["reply_ru"]
