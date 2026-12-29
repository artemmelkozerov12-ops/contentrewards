"""Конвейер. Два входа, один сборщик ролика:
- find()  — кампания: записи → горячие места → Gemini выбирает момент → монтаж → жюри → готовый ролик;
- split() — длинное видео: Gemini смотрит его целиком, выписывает все хорошие моменты, бот монтирует лучшие.
Каждый просмотренный момент запоминается. У каждого ролика есть «рецепт» (rec): по нему его можно переделать."""
from __future__ import annotations

import copy
import html
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import edit, footage, jury, learn, media, pack, rules, source, studio, transcribe
from .util import ROOT, log

WORK, OUT = ROOT / "work", ROOT / "out"
TRICKS = {"podcast_zoom": "сильные наезды", "proof": "экран целиком", "question": "вопрос в конце"}
FREE = {"slug": "free", "name": "Без кампании", "streamer": "the main person", "niche": "any", "rules_en": [], "rules_ru": [],
        "platforms": ["tiktok", "instagram", "youtube"], "required_tags": [], "sources": {}, "status": "live",
        "flags": {"must_feature_streamer": False, "no_negative_portrayal": False, "avoid_gambling": False},
        "style": {"hook_mode": "none"}}  # видео прислали, а кампания не включена
PART = 480  # длинное видео Gemini смотрит частями по 8 минут


class Busy(Exception):
    """Gemini недоступен — момент не помечаем просмотренным, попробуем позже."""


def camp_cfg(cfg: dict, camp: dict, st=None) -> dict:
    """Общие настройки + то, что задано в самой кампании. Вкус хозяина — общий и по этой кампании, без чужих."""
    c = copy.deepcopy(cfg)
    e = c["edit"]
    lo, hi = float(camp.get("min_len") or 0), float(camp.get("max_len") or 60)
    e["min_video"] = max(lo + 1, min(e["min_video"], hi * 0.6))
    e["max_video"] = min(hi - 1, max(e["max_video"], e["min_video"] + 10))
    e.update(camp.get("edit") or {})
    brief = dict(camp.get("look") or {})
    looks = [{"style": brief.pop("style", "")}, brief]  # стиль по нише — догадка, остальное — требование брифа
    if st:
        c["_taste"], c["_edits"] = learn.taste_text(st, camp["slug"]), learn.edits_text(st)
        looks = [looks[0], st.d["look"].get("*"), brief, st.d["look"].get(camp["slug"])]
        for k in ("*", camp["slug"]):  # длина, о которой попросил хозяин, — внутри того, что разрешает кампания
            a, b = st.d["len"].get(k) or (0, 0)
            if a:
                e["min_video"] = max(lo + 1, min(a, hi - 5))
            if b:
                hi = min(hi, max(b, lo + 5))
                e["max_video"], e["min_video"] = hi - 1, min(e["min_video"], hi * 0.6)
    for x in looks:
        c["look"].update({k: v for k, v in (x or {}).items() if v not in (None, "")})
    c["_keywords"], c["_hi"] = camp.get("keywords") or [], hi
    return c


def _start(ai, cfg: dict, camp: dict, st) -> dict:
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    cfg = camp_cfg(cfg, camp, st)
    ai.cfg = {**ai.cfg, "_taste": cfg["_taste"], "_edits": cfg["_edits"], "edit": cfg["edit"]}
    return cfg


# ---------- кампания ----------
def find(ai, cfg: dict, camp: dict, st, n: int, say, deliver, vod_id: str | None = None,
         force: dict | None = None, demo: bool = False, stop=lambda: False) -> dict:
    """Сделать до n роликов. say(текст) — ход работы, deliver(результат) — готовый ролик.
    force — включить/выключить приёмы принудительно; demo — прислать, даже если жюри не понравилось."""
    stats = {"looked": 0, "skip": 0, "jury": 0, "made": 0}
    cfg = _start(ai, cfg, camp, st)
    footage.ensure(camp, say)
    vods = [v for v in source.vods(camp, cfg) if vod_id in (None, v["key"], str(v.get("id")), v.get("yt"))]
    if not vods:
        say("⚠️ Не нашёл видео для нарезки. Пришли ссылку на футаж (Dropbox, Google Drive, YouTube) или само видео.")
        return stats
    for vod in vods:
        vk = f"{camp['slug']}:{vod['key']}"
        if vk in st.d["vods_done"]:
            continue
        cands = st.d["cands"].get(vod["key"])
        if cands is None:
            where = {"youtube": "YouTube", "kick": "Kick", "folder": "футаж кампании"}[vod["kind"]]
            say(f"🔎 Смотрю {where}: «{html.escape(vod['title'][:60])}» ({vod['duration'] / 60:.0f} мин) — ищу лучшие места…")
            cands = source.candidates(vod, cfg)
            st.d["cands"][vod["key"]] = cands
            st.save()
        for c in cands:
            key = f"{vod['key']}:{int(c['a'])}"
            if key in st.d["seen"]:
                continue
            if stop():
                return stats
            stats["looked"] += 1
            say(f"🎬 Готово {stats['made']} из {n}. Смотрю момент {stats['looked']} — «{html.escape(vod['title'][:50])}»…")
            try:
                status, res = _one(ai, cfg, camp, vod, c, pick_tricks(cfg, st, force), demo, st)
            except Busy:
                return {**stats, "busy": True}
            except Exception as e:
                status, res = "error", f"{type(e).__name__}: {e}"[:200]
                log("   ошибка:", res)
            st.d["seen"][key] = {"camp": camp["slug"], "status": status,
                                 "why": res if isinstance(res, str) else res["gist_ru"]}
            log(f"   момент {key}: {status} — {st.d['seen'][key]['why'][:150]}")
            if status == "ok":
                stats["made"] += 1
                _made(st, camp, vod, c, res)
                deliver(res)
                if stats["made"] >= n:
                    return stats
            else:
                stats["jury" if status == "jury" else "skip"] += 1
            st.save()
        st.d["vods_done"][vk] = 1
        st.save()
    return stats


def _made(st, camp: dict, vod: dict, c: dict, res: dict) -> None:
    p0 = res["rec"]["p0"]["story"]
    st.d["done"].setdefault(vod["key"], []).append([c["a"] + p0[0][0], c["a"] + p0[-1][1]])
    if res.get("onscreen_id"):
        st.d["used"].setdefault(camp["slug"], []).extend([res["onscreen_id"], res["caption_id"]])


# ---------- длинное видео → много нарезок ----------
def split(ai, cfg: dict, camp: dict, st, vod: dict, n: int, wish: str, say, deliver, stop=lambda: False) -> dict:
    """Распотрошить видео на законченные неповторяющиеся ролики. n=0 — сколько найдётся хороших (до 10 за раз).
    Найденные моменты хранятся в state.json: «ещё» продолжает с того же места, видео второй раз не смотрим."""
    cfg = _start(ai, cfg, camp, st)
    pl = st.d["plans"].setdefault(vod["key"], {"vod": {}, "camp": camp["slug"], "wish": "", "parts": {}, "moments": [],
                                               "order": [], "language": ""})
    pl.update(vod={**vod, "given": True}, camp=camp["slug"], wish=wish or pl["wish"])
    vod, wish, stats = pl["vod"], pl["wish"], {"made": 0, "skip": 0, "jury": 0, "left": 0}
    source.restore(vod, camp, say)
    dur = vod["duration"]
    count = max(1, round(dur / PART))
    size = dur / count
    todo = [i for i in range(count) if str(i) not in pl["parts"]]
    url, tmp = "", None
    if todo:
        say(f"👀 Смотрю видео целиком: «{html.escape(vod['title'][:60])}», {dur / 60:.0f} мин…")
        url, tmp = source.low(vod)
    span = lambda i: (max(0.0, i * size - 25), min(dur, (i + 1) * size + 25))  # с нахлёстом: история на границе не потеряется
    ahead = ThreadPoolExecutor(1)  # пока Gemini смотрит часть, готовится следующая
    ready = {i: ahead.submit(media.light, url, span(i)[0], span(i)[1] - span(i)[0], WORK / f"{vod['key']}_part{i}.mp4")
             for i in todo}
    for i in todo:
        if stop():
            _drop(ahead, ready)
            return stats
        say(f"👀 Смотрю видео: часть {i + 1} из {count}. Уже нашёл моментов: {len(pl['moments'])}.")
        a, end = span(i)
        part = ready.pop(i).result()
        try:
            r = ai.long(part, end - a, camp, wish)
        finally:
            part.unlink(missing_ok=True)
        if r is None:
            _drop(ahead, ready)
            return {**stats, "busy": True}
        pl["language"] = pl["language"] or r["language"]
        for m in r["moments"]:
            s, e = a + max(0.0, m["start"]), min(dur, a + m["end"])
            if e - s >= 8 and m["score"] >= cfg["quality"]["min_score_long"]:
                pl["moments"].append({**m, "start": round(s, 1), "end": round(e, 1), "status": ""})
        pl["parts"][str(i)], pl["order"] = 1, []
        st.save()
    if tmp:
        tmp.unlink(missing_ok=True)
    if not pl["order"]:
        pl["order"] = _order(ai, pl, st.d["done"].get(vod["key"], []), wish)
        st.save()
    fresh = [i for i in pl["order"] if not pl["moments"][i]["status"]]
    want = stats["want"] = n or min(10, len(fresh))
    if fresh:
        say(f"✅ Посмотрел всё. Хороших моментов: {len(fresh)}. Монтирую {min(want, len(fresh))}, пришлю по одному.")
    for i in fresh:
        if stats["made"] >= want or stop():
            break
        m = pl["moments"][i]
        say(f"🎬 Монтирую {stats['made'] + 1} из {want}: {html.escape(m['gist_ru'][:150])}")
        c = {"a": max(0.0, m["start"] - 12), "b": min(dur, m["end"] + 12), "language": pl["language"], "wish": wish,
             "hint": m}
        try:
            status, res = _one(ai, cfg, camp, vod, c, pick_tricks(cfg, st), False, st)
        except Busy:
            stats["busy"] = True
            break
        except Exception as e:
            status, res = "error", f"{type(e).__name__}: {e}"[:200]
        m["status"] = status
        log(f"   {vod['key']} {m['start']:.0f}с: {status} — {(res if isinstance(res, str) else res['gist_ru'])[:150]}")
        if status == "ok":
            stats["made"] += 1
            _made(st, camp, vod, c, res)
            deliver(res)
        else:
            stats["jury" if status == "jury" else "skip"] += 1
        st.save()
    stats["left"] = sum(1 for i in pl["order"] if not pl["moments"][i]["status"])
    return stats


def _drop(ahead: ThreadPoolExecutor, ready: dict) -> None:
    """Остановились раньше: отменить и убрать заготовленные части."""
    ahead.shutdown(cancel_futures=True)
    for f in ready.values():
        if not f.cancelled() and not f.exception():
            f.result().unlink(missing_ok=True)


def _order(ai, pl: dict, done: list, wish: str) -> list[int]:
    """Лучшие сверху; куски, которые пересекаются по времени или повторяются по смыслу, — один раз."""
    ms, keep = pl["moments"], []
    for i in sorted(range(len(ms)), key=lambda i: -ms[i]["score"]):
        m = ms[i]
        taken = [(ms[k]["start"], ms[k]["end"]) for k in keep] + (done if not m["status"] else [])
        if not pack.overlap(m["start"], m["end"], taken):
            keep.append(i)
    best = ai.rank([ms[i] for i in keep], wish) if len(keep) > 2 else []
    return [keep[k] for k in best] or keep


# ---------- один ролик ----------
def pick_tricks(cfg: dict, st, force: dict | None = None) -> dict:
    """Приёмы монтажа для ролика: случайно, с вероятностями, которые подстраиваются под оценки хозяина."""
    t = {k: random.random() < p for k, p in learn.trick_probs(cfg, st).items()}
    t.update(force or {})
    return t


def _one(ai, cfg: dict, camp: dict, vod: dict, c: dict, tricks: dict, demo: bool, st) -> tuple[str, dict | str]:
    """Момент c → («ok», ролик) или (причина отказа, пояснение). given — видео дал сам хозяин: порог оценки ниже, а мягкая
    картинка — предупреждение, а не отказ. Жюри смотрит все ролики без исключений."""
    given, q, t0 = bool(vod.get("given")), cfg["quality"], time.time()
    name = f"{camp['slug']}_{vod['key']}_{int(c['a'])}"
    src, prox, main, small = (WORK / f"{name}{x}.mp4" for x in ("", "_360", "_main", "_main_360"))
    try:
        source.cut(vod, c["a"], c["b"], src)
        dur, texts = media.duration(src), pack.texts(camp)
        edit.proxy(src, prox)
        lang = (c.get("language") or "").strip()
        foreign = lang if lang and lang.lower() not in ("english", "en") else ""
        words = transcribe.words(src, cfg, translate=bool(foreign) and not texts)
        heard, hint = transcribe.as_text(words), ""
        if c.get("hint"):
            m = c["hint"]
            hint = (f"This moment is already chosen: about {m['start'] - c['a']:.0f}-{m['end'] - c['a']:.0f} s, «{m['title_en']}». "
                    f"Set its exact borders so the story is complete. Owner's request: {c.get('wish') or '-'}")
        with ThreadPoolExecutor(2) as pool:  # своё видео почти всегда идёт в дело — субтитры проверяем сразу, параллельно
            ready = pool.submit(ai.fix_words, prox, words, foreign) if given else None
            d = pack.judge(ai, cfg, camp, texts, st.d["used"].get(camp["slug"], []), prox, heard, dur) if texts else \
                ai.judge(prox, heard, dur, camp, hint)
        if d is None:
            raise Busy
        if not d["ok"]:
            return "skip", f"{d['score']}/10 {d['gist_ru']}"
        bad = (pack.apply(d, camp, texts, st.d["used"].get(camp["slug"], [])) if texts else []) + rules.check_moment(d, camp)
        if bad or d["score"] < q["min_score_long" if given else "min_score"]:
            return "skip", f"{d['score']}/10 {d['gist_ru']}" + (f" ✖ {', '.join(bad)}" if bad else "")
        said = d.get("language", "").strip()
        if not foreign and not texts and said and said.lower() not in ("english", "en"):
            foreign, ready = said, None
            words = transcribe.words(src, cfg, translate=True)
        p0 = edit.plan({**d, "_max": cfg["_hi"] - 3}, words, cfg, dur)
        if not p0:
            return "skip", "не сложился монтаж: " + d["gist_ru"]
        if pack.overlap(c["a"] + p0["story"][0][0], c["a"] + p0["story"][-1][1], st.d["done"].get(vod["key"], [])):
            return "skip", "этот кусок уже есть в другом ролике: " + d["gist_ru"]
        for k in camp.get("tricks_off") or []:
            tricks[k] = False
        scan = studio.Scan(src, p0["story"][0][0], p0["story"][-1][1])
        frame = studio.choose_frame(scan, cfg, d["layout"] == "screen", vod.get("height") or 0)
        notes = []
        if frame["up"] > q["max_upscale"] + 0.01:
            if not given:
                return "skip", f"картинка была бы мыльной: растянута в {frame['up']:.1f} раза ({vod.get('height')}p)"
            notes.append(f"исходник низкого качества ({vod.get('height')}p) — ролик будет мягким, лучше найди видео в 1080p")
        tricks["proof"] &= frame["mode"] == "split" and bool(d.get("screen_moments"))
        tricks["question"] &= bool(d.get("end_question"))
        rec = {"vod": vod, "up": round(frame["up"], 2), "a": c["a"], "b": c["b"], "dur": dur, "p0": json.loads(json.dumps(p0)),
               "hook_mode": (camp.get("style") or {}).get("hook_mode", "line"), "caption": d["caption"],
               "descs": rules.descriptions(d, camp, pack.captions(texts, d, camp, st.d["used"].get(camp["slug"], [])) if texts else []),
               "frame": frame, "tricks": tricks, "look": {},
               "ws": [list(w) for w in (ready.result() if ready else ai.fix_words(prox, words, foreign))],
               "bleep_words": [list(w) for w in words + edit.curse_words(d)], "proof": d.get("screen_moments") or [],
               "question": d.get("end_question", ""), "transcript": " ".join(w[0] for w in words)[:1500]}
        learned = next((x for x in st.d["edits"] if x["on"] and x["id"] == str(d.get("edit_id"))), None)
        if learned:
            learn.use_edit(rec, learned, camp, st)
            notes.append(f"монтаж по изученному приёму «{learned['name']}»")
        if texts:
            rec["pack"] = {"facts": d["facts"], "onscreen_id": d["onscreen_id"]}
            if d["has_translation"] or any(x["language"].strip().lower() not in ("english", "en") for x in d["lines"]):
                rec["lines"] = d["lines"]
                notes.append("субтитры перевода составил Gemini — сверь их со звуком")
        elif foreign:
            notes.append(f"речь — {foreign}, субтитры переведены на английский: сверь смысл")
        rec["ws"], changed = pack.clean_words(rec["ws"], camp)
        if changed or d.get("edited"):
            notes.append("в речи было запрещённое слово, субтитр заменён — проверь это место")
        p = render(src, rec, cfg, main, scan)
        for attempt in range(2):  # не понравился — один раз чиним по замечаниям и показываем снова
            j = ai.review(edit.proxy(main, small, h=854), camp)
            if j is None and not demo:
                raise Busy  # без жюри ролик не отправляем
            passed, head, report = jury.verdict(j, cfg) if j else (False, "жюри недоступно (лимит Gemini)", "")
            log(f"   {head}")
            if passed or not j:
                break
            learn.failed(st, camp["slug"], d["gist_ru"], jury.problems(j))
            fixed = "" if attempt else jury.repair(ai, cfg, camp, st, rec, j)
            if not fixed:
                break
            rec["ws"], _ = pack.clean_words(rec["ws"], camp)
            notes.append(f"исправлено по замечаниям жюри: {fixed}")
            p = render(src, rec, cfg, main)
        if not passed and not demo:
            return "jury", f"{d['gist_ru']} | {head}: {jury.problems(j)}"
        report = ("" if passed else "❌ <b>НЕ ПРОШЁЛ</b> (показываю как пример)\n") + (report or head)
        video, youtube, desc, checks = finish(main, p, rec, cfg, camp, name)
        if not all(ok for _, ok in checks):
            for f in (video, youtube):
                if f:
                    f.unlink(missing_ok=True)
            return "skip", "не прошёл чек-лист: " + ", ".join(t for t, ok in checks if not ok)
        log(f"   ролик готов за {time.time() - t0:.0f} с")
        return "ok", {**d, "video": str(video), "youtube": str(youtube or ""), "desc": desc, "checks": checks, "notes": notes,
                      "jury": report, "jury_line": head, "camp": camp["slug"], "rec": rec}
    finally:
        for f in (src, prox, main, small):
            f.unlink(missing_ok=True)


def render(src: Path, rec: dict, cfg: dict, out: Path, scan: studio.Scan | None = None) -> dict:
    """Смонтировать ролик по рецепту. → что получилось (отрезки нужны, чтобы запикать мат)."""
    L = studio.look(cfg, rec.get("look"))
    if not rec["tricks"].get("podcast_zoom"):
        L["zoom"] = float(L["zoom"]) * 0.5
    a, b = rec["p0"]["story"][0][0], rec["p0"]["story"][-1][1]
    hook, mode = None, rec["hook_mode"]
    if mode == "loud":  # первая секунда — самый громкий момент
        at = edit.loud_peak(src, a, b)[0]
        hook = (max(a, at - 0.6), min(b, at + 1.4))
    elif mode == "line":
        hook = tuple(rec["p0"]["hook"])
    if hook and (hook[0] - a < 4 or hook[1] - hook[0] < 0.8):  # это и есть начало истории — повтор не нужен
        hook = None
    p = {**rec, "hook": hook, "story": studio.tighten(src, rec["p0"]["story"], rec["bleep_words"], float(rec.get("pause") or cfg["edit"]["cut_pauses"])),
         "punch": rec["p0"].get("zoom_src"), "title_secs": cfg["edit"]["title_secs"], "title_size": cfg["edit"]["title_size"],
         "question": rec.get("question") if rec["tricks"].get("question") else "",
         "proof": rec.get("proof") if rec["tricks"].get("proof") else []}
    studio.render(src, p, cfg, L, out, scan)
    return p


def finish(main: Path, p: dict, rec: dict, cfg: dict, camp: dict, name: str) -> tuple:
    """Готовый файл + версия для YouTube (если был мат) + описание + чек-лист."""
    video = OUT / f"{name}.mp4"
    main.replace(video)
    youtube = studio.bleeped(video, p, cfg, OUT / f"{name}_youtube.mp4")
    desc = (rec.get("descs") or [rec.get("description", "")])[0]
    checks = rules.check_video(video, desc, camp)
    if not rec["vod"].get("given"):
        lim = cfg["quality"]["max_upscale"]
        checks.insert(1, (f"картинка чёткая (растянута в {rec['up']:.1f} раза, можно до {lim})", rec["up"] <= lim + 0.01))
    if rec.get("pack") or camp.get("banned"):
        said = [x[0] for x in rec["ws"]] + [x[k] for x in rec.get("lines") or [] for k in ("text", "english")]
        checks.insert(1, ("без запрещённых слов и хэштегов" + (", тексты из одобренного списка" if rec.get("pack") else ""),
                          not pack.banned([rec["caption"], desc, " ".join(said)], camp)))
    return video, youtube, desc, checks


def remake(cfg: dict, camp: dict, rec: dict, name: str, st=None) -> dict:
    """Смонтировать заново по исправленному рецепту (без жюри — правку просил хозяин)."""
    cfg = camp_cfg(cfg, camp, st)
    src, main = WORK / f"{name}.mp4", WORK / f"{name}_main.mp4"
    WORK.mkdir(exist_ok=True)
    try:
        source.restore(rec["vod"], camp)
        source.cut(source.again(rec["vod"], cfg), rec["a"], rec["b"], src)
        p = render(src, rec, cfg, main)
        video, youtube, desc, checks = finish(main, p, rec, cfg, camp, name)
    finally:
        for f in (src, main):
            f.unlink(missing_ok=True)
    return {"video": str(video), "youtube": str(youtube or ""), "desc": desc, "checks": checks, "camp": camp["slug"], "rec": rec}
