"""Самообучение. Что бот копит (state.json):
- feedback — оценки хозяина: good (понравился), bad (+ почему), fix (что просил исправить), deleted;
- lessons — урок из каждой оценки со словами: что он имел в виду, в чём ошибка, правило на будущее;
- fails — ролики, которые забраковало жюри, и за что;
- refs — разобранные видео по ссылкам: свои (с просмотрами — что заходит) и чужие, которые хозяину нравятся;
- edits — рецепты монтажа из хороших чужих роликов: Gemini ставит их на подходящие моменты;
- taste — правила вкуса, которые Gemini выводит из всего этого; они идут в отбор моментов и жюри.
По чужим видео бот учится приёмам, но не копирует их."""
from __future__ import annotations

import html
import re
import subprocess
import time
from datetime import date
from pathlib import Path

from . import edit, fix
from .brain import _B, _I, _N, _S, arr, enum, obj
from .media import FF, duration
from .util import ROOT, log

RECIPE = obj(name_ru=_S, when_en=_S, look=fix.LOOK, hook_mode=enum("keep", "loud", "line", "none"),
             pace=enum("keep", "fast", "normal", "slow"), question=fix.K3)
REF = obj(what_ru=_S, why_viral_ru=_S, timeline_ru=arr(obj(at=_N, what_ru=_S)), hook_en=_S, structure_en=_S, captions_en=_S,
          editing_en=_S, sound_en=_S, why_works_en=_S, lessons_en=arr(_S), edit_score=_I, recipe=RECIPE, cannot_ru=_S)
LESSON = obj(understood_ru=_S, cause_ru=_S, rule_en=_S, everywhere=_B, look=fix.LOOK, can_fix=_B)
TASTE = obj(rules_en=arr(_S), by_campaign=arr(obj(campaign=_S, rules_en=arr(_S))), summary_ru=_S)
REF_MAX = 180      # разбираем первые 3 минуты: учимся на коротких роликах
GOOD_EDIT = 7      # монтаж с оценкой ниже в рецепты не берём
PACE = {"fast": 0.28, "slow": 1.2}  # паузы длиннее стольких секунд вырезаются (обычно — edit.cut_pauses)
SHORT = re.compile(r"tiktok\.com/|youtube\.com/shorts/|instagram\.com/(reel|p)/", re.I)  # готовый ролик, а не футаж


# ---------- видео по ссылкам ----------
def _ytdlp(url: str, out: Path | None = None) -> tuple[Path | None, dict]:
    """out — папка, куда скачать; None — только данные (просмотры, длина)."""
    import yt_dlp

    from .source import ytdl_opts
    opt = {**ytdl_opts(), "format": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b", "merge_output_format": "mp4", "noplaylist": True,
           "outtmpl": str((out or ROOT / "work") / "ref_%(id)s.%(ext)s"), "max_filesize": 300 * 1024 * 1024}
    with yt_dlp.YoutubeDL(opt) as y:
        info = y.extract_info(url, download=bool(out))
        return (Path(y.prepare_filename(info)) if out else None), info


def cuts(path: Path) -> list[float]:
    """Секунды склеек: темп монтажа меряем сами, а не верим Gemini на глаз."""
    log_ = subprocess.run([FF, "-hide_banner", "-i", str(path), "-vf", "scale=160:-2,select='gt(scene,0.3)',showinfo", "-an", "-f",
                           "null", "-"], capture_output=True, text=True, errors="replace").stderr
    out: list[float] = []
    for t in map(float, re.findall(r"pts_time:([\d.]+)", log_)):
        if not out or t - out[-1] > 0.25:
            out.append(t)
    return out


def add_ref(ai, cfg: dict, st, url: str, whose: str, note: str = "") -> tuple[str, str]:
    """Скачать видео по ссылке, разобрать, сохранить урок и рецепт монтажа. → (отчёт в HTML, id рецепта или «»)."""
    e = html.escape
    if any(r["url"] == url for r in st.d["refs"]):
        return f"Это видео уже изучено: {e(url)}", ""
    work = ROOT / "work"
    work.mkdir(exist_ok=True)
    try:
        length = float(_ytdlp(url)[1].get("duration") or 0)
        if length > 1200:
            return (f"📏 Это видео на {length / 60:.0f} мин — учусь я на готовых коротких роликах. Если его надо нарезать, нажми "
                    "«✂️ Нарезать видео» и пришли ссылку туда."), ""
        path, info = _ytdlp(url, work)
    except Exception as x:
        why = str(x).splitlines()[0][:200] if str(x) else type(x).__name__
        return (f"⚠️ Не скачал {e(url)}: {e(why)}\nЕсли ролик закрыт или сайт не пускает — пришли его файлом с подписью «учись»."), ""
    return study(ai, cfg, st, path, url, whose, note, info)


def study(ai, cfg: dict, st, path: Path, url: str, whose: str, note: str, info: dict) -> tuple[str, str]:
    """Разобрать файл готового ролика. Файл после разбора удаляется."""
    e, prox = html.escape, path.with_name(path.stem + "_360.mp4")
    try:
        dur = duration(path)
        cut = [t for t in cuts(path) if t < REF_MAX]
        edit.proxy(path, prox, REF_MAX, 854)
        views, likes = int(info.get("view_count") or 0), int(info.get("like_count") or 0)
        seen = min(dur, REF_MAX)
        r = ai.ask(cfg["ref_prompt"],
                   f"Whose: {'the owner’s own clip' if whose == 'mine' else 'another creator (owner likes it)'}\nTitle: {info.get('title', '')}"
                   f"\nChannel followers: {info.get('channel_follower_count') or 'unknown'}\nViews: {views or 'unknown'}, likes: {likes or 'unknown'}, "
                   f"comments: {info.get('comment_count') or 'unknown'}\nLength: {dur:.0f} s. Measured cuts: {len(cut)} (one per "
                   f"{seen / (len(cut) + 1):.1f} s), at seconds: {', '.join(f'{t:.1f}' for t in cut[:60]) or 'none'}\nOwner's note: {note or '-'}",
                   REF, video=prox, models=cfg["gemini"]["judge_models"], fps=4 if seen <= 60 else 2)
    finally:
        for f in (path, prox):
            f.unlink(missing_ok=True)
    if not r:
        return "Gemini сейчас перегружен или кончился дневной лимит — пришли ссылку ещё раз позже.", ""
    keep = {k: r[k] for k in ("what_ru", "why_viral_ru", "hook_en", "structure_en", "captions_en", "editing_en", "sound_en",
                              "why_works_en", "lessons_en", "edit_score")}
    st.d["refs"].append({"url": url, "whose": whose, "title": (info.get("title") or "")[:120], "views": views, "cuts": len(cut),
                         "dur": round(dur), "checked": time.time(), "added": str(date.today()), **keep})
    x, eid = r["recipe"], ""
    patch = fix.look_patch(x["look"])
    useful = patch or x["hook_mode"] != "keep" or x["pace"] != "keep"
    if r["edit_score"] >= GOOD_EDIT and useful:
        st.d["n"] += 1
        eid = str(st.d["n"])
        st.d["edits"].append({"id": eid, "name": x["name_ru"][:60], "when_en": x["when_en"][:300], "look": patch, "hook_mode": x["hook_mode"],
                              "pace": x["pace"], "question": x["question"], "url": url, "score": r["edit_score"], "on": True,
                              "good": 0, "bad": 0})
    st.save()
    line = "\n".join(f"• {t['at']:.0f} с — {e(t['what_ru'])}" for t in r["timeline_ru"][:8])
    return (f"🎓 <b>{e((info.get('title') or 'Ролик')[:90])}</b>\n{'🙋 твой' if whose == 'mine' else '⭐ чужой'}"
            + (f" · 👁 {views:,}" if views else "") + (f" · ❤️ {likes:,}" if likes else "") + f" · {dur:.0f} с\n{e(r['what_ru'])}\n\n"
            f"<b>Почему {'залетел' if views >= 100_000 else 'работает (или нет)'}</b>\n{e(r['why_viral_ru'])}\n\n"
            f"<b>Монтаж: {r['edit_score']}/10</b> · склеек {len(cut)}, в среднем кадр {seen / (len(cut) + 1):.1f} с\n{line}\n\n"
            + (f"✅ <b>Взял приём «{e(x['name_ru'])}»</b> — буду ставить на подходящие моменты: {e(describe(st.d['edits'][-1]))}." if eid else
               "Монтаж сильный, но повторить его моими средствами нельзя — взял только идеи." if r["edit_score"] >= GOOD_EDIT else
               "Монтаж обычный — приём не беру, запомнил только идеи.")
            + (f"\n🚫 Не повторю: {e(r['cannot_ru'])}" if r["cannot_ru"].strip() else "")), eid


# ---------- рецепты монтажа ----------
def describe(x: dict) -> str:
    """Рецепт человеческими словами."""
    look = x["look"]
    s = [f"стиль {look['style']}"] if look.get("style") else []
    s += [f"цвет {look['accent']}"] if look.get("accent") else []
    s += [f"слов на экране: {look['words']}"] if look.get("words") else []
    if "zoom" in look:
        s.append("наезды сильнее" if look["zoom"] > 0.1 else "мягкие наезды" if look["zoom"] else "без наездов")
    if "sfx" in look:
        s.append("со звуками" if look["sfx"] else "без звуков")
    s += {"loud": ["начало с самого громкого момента"], "line": ["начало с ключевой фразы"], "none": ["сразу в историю"]}.get(x["hook_mode"], [])
    s += {"fast": ["без пауз"], "slow": ["паузы остаются"]}.get(x["pace"], [])
    s += ["вопрос в конце"] if x["question"] == "on" else []
    return ", ".join(s) or "только подсказка"


def edits_text(st) -> str:
    """Список рецептов для Gemini: какой подходит моменту (JUDGE.edit_id)."""
    on = [x for x in st.d["edits"] if x["on"]][-12:]
    return ("\n\nLEARNED EDITS (choose edit_id only if the moment really matches):\n"
            + "\n".join(f"- {x['id']}: {x['when_en']}" for x in on)) if on else ""


def use_edit(rec: dict, x: dict, camp: dict, st) -> None:
    """Поставить рецепт на ролик. Бриф кампании и вид, выбранный хозяином, сильнее рецепта."""
    rec["edit"] = x["id"]
    rec["look"] = {**(rec.get("look") or {}), **fix.allowed(x["look"], camp, st)}
    if x["hook_mode"] != "keep" and (camp["slug"] == "free" or (camp.get("style") or {}).get("hook_mode") != "none"):
        rec["hook_mode"] = x["hook_mode"]
    if x["pace"] in PACE:
        rec["pause"] = PACE[x["pace"]]
    if x["question"] != "keep":
        rec["tricks"]["question"] = x["question"] == "on" and bool(rec.get("question")) and "question" not in (camp.get("tricks_off") or [])


def rate_edit(st, eid: str | None, good: bool) -> None:
    """Оценка ролика — это и оценка приёма, который на нём стоял. Две лишние двойки — приём выключается."""
    x = next((x for x in st.d["edits"] if x["id"] == eid), None)
    if x:
        x["good" if good else "bad"] += 1
        if x["bad"] - x["good"] >= 2:
            x["on"] = False


# ---------- уроки из слов хозяина ----------
def lesson(ai, cfg: dict, st, f: dict) -> dict | None:
    """Понять, что хозяин имел в виду, и запомнить урок. f — запись из feedback. None — Gemini занят (вернёмся позже)."""
    r = ai.ask(cfg["lesson_prompt"], f"Rating: {f['kind']}\nCampaign: {f.get('camp') or '-'}\nClip: {f.get('gist', '')}\nOn-screen title: "
               f"{f.get('hook', '')}\nStart: {f.get('hook_mode', '')}, look: {f.get('style') or 'default'}, tricks: {f.get('tricks', {})}\n"
               f"Speech: {f.get('speech', '')}\n\nThe owner says: {f['why']}", LESSON)
    if not r:
        f["todo"] = True
        return None
    f.pop("todo", None)
    if r["rule_en"].strip():
        st.d["lessons"].append({"rule": r["rule_en"].strip(), "cause": r["cause_ru"], "said": f["why"][:200], "kind": f["kind"],
                                "camp": "*" if r["everywhere"] else f.get("camp", ""), "at": str(date.today())})
        del st.d["lessons"][:-120]
    st.save()
    return r


def failed(st, camp: str, gist: str, why: str) -> None:
    """Жюри забраковало ролик — запомнить за что."""
    st.d["fails"].append({"camp": camp, "gist": gist[:200], "why": why[:400], "at": str(date.today())})
    del st.d["fails"][:-60]


def refresh_views(st) -> None:
    """Раз в 12 часов обновить просмотры своих роликов (что набирает больше — то и правильно)."""
    for r in st.d["refs"]:
        if r["whose"] == "mine" and r["url"].startswith("http") and time.time() - r.get("checked", 0) > 12 * 3600:
            try:
                r["views"] = int(_ytdlp(r["url"])[1].get("view_count") or r["views"])
            except Exception as e:
                log(f"   просмотры {r['url']}: {type(e).__name__}")
            r["checked"] = time.time()


def rebuild(ai, cfg: dict, st) -> str:
    """Переписать правила вкуса по всем оценкам и видео. → что понял (по-русски)."""
    fb = st.d["feedback"][-80:]
    refs = st.d["refs"][-40:]
    bad = st.d["fails"][-30:]
    if not fb and not refs and not bad:
        return ""
    lines = [f"- [campaign {f.get('camp') or '-'}] {f['kind']}: «{f.get('gist', '')}» hook «{f.get('hook', '')}» style {f.get('style', '')} tricks {f.get('tricks', {})}"
             + (f" — owner says: {f['why']}" if f.get("why") else "") for f in fb]
    rl = [f"- [{'OWN, ' + str(r['views']) + ' views' if r['whose'] == 'mine' else 'LIKED, by another creator'}] "
          f"{r['title']}: hook {r['hook_en']}; structure {r['structure_en']}; captions {r['captions_en']}; "
          f"editing {r['editing_en']}; works because {r['why_works_en']}" for r in refs]
    r = ai.ask(cfg["taste_prompt"], "Owner's ratings of bot clips:\n" + ("\n".join(lines) or "-")
               + "\n\nRejected by the jury:\n" + ("\n".join(f"- [campaign {x['camp']}] «{x['gist']}»: {x['why']}" for x in bad) or "-")
               + "\n\nReference videos:\n" + ("\n".join(rl) or "-"), TASTE)
    if not r:
        return ""
    st.d["taste"] = {"rules_en": r["rules_en"][:12], "summary_ru": r["summary_ru"],
                     "by_campaign": {x["campaign"]: x["rules_en"][:8] for x in r["by_campaign"]}, "updated": str(date.today()), "fails": len(st.d["fails"])}
    st.save()
    return r["summary_ru"]


def taste_text(st, slug: str) -> str:
    """Приказы хозяина + уроки: общие и только этой кампании (вкус одной кампании не попадает в другую)."""
    t, r = st.d.get("taste") or {}, st.d["rules"]
    orders = list(r.get("*") or []) + list(r.get(slug) or [])
    lessons = list(t.get("rules_en") or []) + list((t.get("by_campaign") or {}).get(slug) or [])
    said = list(dict.fromkeys(x["rule"] for x in st.d["lessons"] if x["camp"] in ("*", slug) and x["kind"] != "good"))[-25:]
    return (("\n\nOWNER'S DIRECT ORDERS (must follow; only campaign rules are stronger):\n" + "\n".join(f"- {x}" for x in orders)
             if orders else "")
            + ("\n\nPAST MISTAKES (the owner complained about these; never repeat them):\n" + "\n".join(f"- {x}" for x in said)
               if said else "")
            + ("\n\nOWNER'S TASTE (learned from his ratings and videos he likes; follow it, take inspiration from reference "
               "videos but never copy them; campaign rules above always win):\n" + "\n".join(f"- {x}" for x in lessons)
               if lessons else ""))


def trick_probs(cfg: dict, st) -> dict:
    """Вероятность каждого приёма: базовая из config.yaml, ±10% за каждый выложенный / забракованный ролик с ним."""
    out = {}
    for k, base in cfg["tricks"].items():
        good = sum(1 for f in st.d["feedback"] if f.get("tricks", {}).get(k) and f["kind"] == "good")
        bad = sum(1 for f in st.d["feedback"] if f.get("tricks", {}).get(k) and f["kind"] in ("bad", "deleted"))
        out[k] = min(0.9, max(0.1, float(base) + 0.1 * (good - bad)))
    return out


def report(cfg: dict, st) -> str:
    """Экран «🧠 Обучение»."""
    e, t, fb = html.escape, st.d.get("taste") or {}, st.d["feedback"]
    mine = [r for r in st.d["refs"] if r["whose"] == "mine"]
    num = lambda k: sum(1 for f in fb if f["kind"] == k)
    s = (f"<b>🧠 Чему я научился</b>\n{e(t.get('summary_ru') or 'Пока мало данных: оценивай ролики и присылай ссылки.')}\n\n"
         f"Твои оценки: 👍 {num('good')} · 👎 {num('bad')} · ✏️ {num('fix')} · 🗑 {num('deleted')}\n"
         f"Уроков из твоих слов: {len(st.d['lessons'])} · забраковано жюри: {len(st.d['fails'])}\n"
         f"Изучено видео: твоих {len(mine)}, чужих {len(st.d['refs']) - len(mine)} · приёмов монтажа: "
         f"{sum(1 for x in st.d['edits'] if x['on'])}")
    if mine:
        top = sorted(mine, key=lambda r: -r["views"])[:3]
        s += "\n\n<b>Твои лучшие:</b>\n" + "\n".join(f"• 👁 {r['views']:,} — {e(r['title'][:60])}" for r in top)
    return s + ("\n\n<b>Как меня учить</b>\nПришли ссылку на TikTok, Shorts или Reels — разберу, почему ролик залетел и как он "
                "смонтирован, и возьму приём, если он хороший. Чужие видео не копирую.")


def mistakes(cfg: dict, st) -> str:
    """Экран «Ошибки и правила»: всё, что бот учитывает, — чтобы хозяин мог проверить и поправить."""
    e = html.escape
    from .pipeline import TRICKS
    row = lambda title, xs: f"\n\n<b>{title}</b>\n" + "\n".join(f"• {e(x)}" for x in xs) if xs else ""
    orders = [x for v in st.d["rules"].values() for x in v]
    bad = [x for x in st.d["lessons"] if x["kind"] != "good"][-8:]
    return ("<b>📕 Ошибки и правила</b>" + row("Что ты мне говорил", [f"{x['cause']} (ты: «{x['said'][:80]}»)" for x in bad])
            + row("За что бракует жюри", [f"{x['gist'][:60]} — {x['why'][:110]}" for x in st.d["fails"][-5:]])
            + row("Твои постоянные требования", orders)
            + row("Правила вкуса (по-английски — так их читает Gemini)", (st.d["taste"] or {}).get("rules_en") or [])
            + row("Как часто пробую", [f"{TRICKS[k]} — {p:.0%}" for k, p in trick_probs(cfg, st).items()])
            + "\n\nЧто-то понял не так? Напиши словами: «забудь требования» или новое правило.")[:4000]
