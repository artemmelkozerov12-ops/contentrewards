"""Проверка бота без ключей и интернета: python -m tests.test_bot
С настоящим монтажом (нужен файл видео с английской речью): python -m tests.test_bot --video work/demo_yt_src.mp4"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from bot import (brain, campaign, cloud, edit, fix, footage, jury, learn, main, pipeline, rules, source, state, studio,
                 tg)
from bot.util import load_config, redact

state.PATH = Path(tempfile.mkdtemp()) / "state.json"  # память — отдельная, настоящую не трогаем
SENT, EDITS = [], []


def send(chat, text, kb=None, menu=None, reply_to=0):
    SENT.append((text, kb))
    return len(SENT)


tg.send = send
tg.edit = lambda chat, mid, text, kb=None: EDITS.append(text) or True
tg.photo = lambda chat, path, cap, kb: SENT.append((cap, kb)) or len(SENT)
tg.video = lambda chat, path, cap, kb=None: SENT.append((f"[видео {path.name}] {cap}", kb)) or len(SENT)
tg.set_caption = lambda chat, mid, cap, kb: SENT.append((cap, kb))
tg.answer = tg.delete = tg.set_kb = lambda *a, **k: None


def blank(s: dict, **over):
    """Пустой ответ по схеме Gemini + то, что задано."""
    if s["type"] == "object":
        return {k: over.get(k, blank(v)) for k, v in s["properties"].items()}
    return [] if s["type"] == "array" else s["enum"][0] if "enum" in s else {"string": "", "boolean": False}.get(s["type"], 0)


def jury_says(n, **over):
    """Ответ жюри, где «за» проголосовали n человек."""
    return {"panel": [{"name": p["name"], "approve": i < n, "swipe_at": -1, "watched_full": True, "report": False, "why_ru": "потому что",
                       "score": 8} for i, p in enumerate(load_config()["jury"])],
            "problems": [], "rules_broken": [], "fix_request_en": "", "verdict_ru": "ок", **over}


class AI:
    """Вместо Gemini. talk — какие действия «понял» из сообщения; judge, long — что «увидел» в видео."""
    talk, brief, spans, moments, calls, votes = [], {}, {}, [], 0, []
    lesson, ref, fix = {}, {}, {}

    def __init__(self, cfg):
        self.cfg = cfg

    def ask(self, system, user, schema, video=None, media=(), models=None, light=False, fps=0):
        if schema is main.TALK:
            item = main.TALK["properties"]["actions"]["items"]
            return {"reply_ru": "Понял", "heard_ru": "", "actions": [blank(item, **a) for a in AI.talk]}
        if schema is campaign.BRIEF:
            AI.seen = user
            return blank(schema, **{"name": "Test", "slug": "zz-test", "streamer": "Someone", **AI.brief})
        if schema is learn.LESSON:
            return AI.lesson and blank(schema, **AI.lesson)
        if schema is learn.REF:
            return blank(schema, **AI.ref)
        if schema is fix.FIX:
            return blank(schema, **AI.fix)

    def long(self, video, length, camp, wish):
        AI.calls += 1
        assert video.stat().st_size < 19e6
        return {"language": "English", "topic_en": "talk", "moments": AI.moments}

    def review(self, video, camp):
        n = AI.votes.pop(0) if AI.votes else 7
        return jury_says(n, fix_request_en="" if n > 4 else "2 words at once")

    def rank(self, moments, wish):
        return []

    def judge(self, video, text, dur, camp, hint=""):
        m = AI.now = next(x for x in AI.moments if x["title_en"] in hint)
        a = max(0, m["start"] - 12)
        return blank(brain.JUDGE, ok=True, score=9, features_streamer=True, gist_ru=m["gist_ru"], caption=m["cap"],
                     story=[{"start": m["start"] - a, "end": m["end"] - a}], hook={"start": m["start"] - a, "end": m["start"] - a + 2},
                     punch_at=m["end"] - a - 2, zoom_at=m["zoom"] - a, setup_at=m["start"] - a, layout="room", language="English",
                     description="Would you do it?", youtube_title=m["title_en"])

    def fix_words(self, video, words, language=""):
        return [(w, a, b, len(w) > 7) for w, a, b in words]


main.Brain = AI
B = main.Bot()
B.owner = "1"


def run():
    """Выполнить всё, что стоит в очередях."""
    while not (B.fast.empty() and B.slow.empty()):
        (B.fast if not B.fast.empty() else B.slow).get()()
        B.busy, B.step_id = "", 0


def write(text, **m):
    B._update({"message": {"chat": {"id": 1}, "text": text, **m}})
    for p in B.photos.values():
        p["t"] = 0
    B._photos_ready()
    run()


def press(data):
    B._press({"id": "1", "from": {"id": 1}, "data": data, "message": {"message_id": 1}})
    run()


def quick():
    cfg = load_config()
    for row in main.MENU:  # каждая вкладка отвечает
        for t in row:
            n = len(SENT)
            write(t)
            assert len(SENT) > n, t
    # промпт кампании обычным текстом (длинный: Telegram присылает его частями)
    AI.talk = [{"action": "new_campaign"}]
    AI.brief = {"look": {"style": "clean", "accent": "", "words": 0, "title": False, "subtitles": True}, "max_len": 40,
                "banned_words": ["crypto"]}
    write("Rules of the campaign: always show the product. " * 20 + "UNIQUE-RULE")
    c = B.active()
    assert c["slug"] == "zz-test" and "UNIQUE-RULE" in AI.seen and "UNIQUE-RULE" in brain.fill("", c)
    full = pipeline.camp_cfg(cfg, c, B.st)
    assert full["look"]["title"] == "off" and studio.look(full)["style"] == "clean" and full["edit"]["max_video"] == 39
    # вид роликов словами и кнопками
    keep = blank(main.LOOK)
    AI.talk = [{"action": "set_look", "look": {**keep, "style": "hype", "accent": "#00AAFF", "size_pct": 80, "words": 1}},
               {"action": "remember", "rule_en": "no swearing", "max_len": 25}]
    write("сделай мемный стиль, голубой")
    full = pipeline.camp_cfg(cfg, B.active(), B.st)
    L = studio.look(full)
    assert (L["style"], L["accent"], L["words"], L["title"]) == ("hype", "#00AAFF", 1, "off") and L["size"] < 90
    assert full["edit"]["max_video"] == 24 and "no swearing" in full["_taste"]
    press("st:pill")
    assert studio.look(pipeline.camp_cfg(cfg, B.active(), B.st))["accent"] == "#7C3AED"
    press("lk:zoom")
    assert studio.look(pipeline.camp_cfg(cfg, B.active(), B.st))["zoom"] == 0
    # забыть кампанию
    B.st.d["seen"]["v:1"] = {"camp": "zz-test", "status": "ok", "why": ""}
    B.st.d["seen"]["w:1"] = {"camp": "other", "status": "ok", "why": ""}
    B.st.d["cands"] = {"v": [], "w": []}
    press("fq:zz-test")
    press("fa:zz-test")
    assert not campaign.load("zz-test") and not B.active() and list(B.st.d["seen"]) == ["w:1"] and list(B.st.d["cands"]) == ["w"]
    assert "zz-test" not in B.st.d["rules"]
    # повторы и пересечения моментов отбрасываются
    m = lambda a, b, s: {"start": a, "end": b, "score": s, "status": "", "title_en": "", "gist_ru": "", "funny": False}
    assert pipeline._order(B.ai, {"moments": [m(0, 30, 7), m(5, 35, 9), m(60, 90, 8)]}, [], "") == [1, 2]
    # субтитры: фраза не кончается на «to», «uh» пропадает, мат закрыт звёздочками
    ws = [(w, i * .3, i * .3 + .25, False) for i, w in enumerate("I uh want to go to the shop".split())]
    g = [" ".join(w[0] for w in x) for x in studio.chunks(ws, studio.look(cfg))]
    assert "uh" not in " ".join(g) and not any(x.endswith((" to", " the")) for x in g[:-1]), g
    assert studio.star("fucking", cfg) == "f*****g" and studio.star("class", cfg) == "class"
    # ролик начинается и кончается целым предложением, даже если Gemini ошиблась на пару секунд
    said = [(w, i * .5, i * .5 + .45) for i, w in enumerate(("Nobody saw it. " + "He came in and took the whole cake away from "
            "her table without saying one single word to anybody there at all. " * 3 + "So what I did is").split())]
    a, b = edit.whole(3.0, 37.0, said, 37.2, 20, 57, 2)
    assert abs(a - 1.4) < .02 and [w for w, x, y in said if y <= b + .01][-1] == "all.", (a, b)
    one = [("Hi.", 1, 1.4)] + [("word" + "." * (k == 59), 2 + k * .3, 2.25 + k * .3) for k in range(60)] + [("Next.", 21, 22)]
    assert edit.whole(2, 14, one, 40, 5, 57, 2)[1] > 19.9  # конец внутри длинной фразы — договариваем её
    assert edit.whole(0, 4, [("Wow.", 5, 5.5)], 20, 0, 57, 2) == (2, 5.85)  # сначала картинка, потом слова
    os.environ["FOOTAGE_COCO_JONES"] = "https://www.dropbox.com/x"  # ссылка из .env сама находит свою кампанию
    assert campaign.env_footage("coco-jones-vlog") == ("coco-jones", "FOOTAGE_COCO_JONES")
    assert campaign.env_footage("tjr") is None
    del os.environ["FOOTAGE_COCO_JONES"]
    talk = [(w, i * .5, i * .5 + .4) for i, w in enumerate("Thank you. Okay, last run before this is real and more".split())]
    assert abs(edit.skip_filler(0, 6, talk, 3) - 1.4) < .01 and edit.skip_filler(1.5, 6, talk, 3) == 1.5
    # секретная ссылка не уходит в Gemini
    AI.talk = [{"action": "none"}]
    write("вот https://www.dropbox.com/scl/fo/x?rlkey=SECRET что это")
    text, vids = campaign.open_links("футаж https://www.dropbox.com/scl/fo/x?rlkey=SECRET и всё")
    assert "SECRET" not in text and len(vids) == 1 and "SECRET" not in str(B.st.d)
    B.box = []
    # жюри: 5 из 7 — проходит, 4 — нет; нарушено правило, жалоба или кто-то не проголосовал — тоже нет
    ok = lambda r: jury.verdict(r, cfg)[0]
    assert len(cfg["jury"]) == 7 and ok(jury_says(5)) and not ok(jury_says(4)) and not ok(jury_says(7, rules_broken=["нет товара"]))
    r = jury_says(5)
    r["panel"][0]["report"] = True
    assert not ok(r) and not ok({**r, "panel": jury_says(7)["panel"][:6]}) and not ok({**r, "panel": jury_says(7)["panel"][:1] * 7})
    # описания: разные, без запрещённого, обязательный тег всегда на месте
    d = {"description": "Would you?", "more_descriptions": ["Bet on it at the casino", "This is wild #fyp", "He said what"],
         "hashtags": ["#gaming", "bad tag", "#ad"]}
    camp = {**pipeline.FREE, "required_tags": ["#ad"], "flags": {}}
    ds = rules.descriptions(d, camp, [])
    assert len(ds) == 3 and all(x.count("#ad") == 1 and "#fyp" not in x and "casino" not in x for x in ds), ds
    assert all("#gaming" not in x for x in rules.descriptions(d, {**camp, "hashtags": False, "required_tags": []}, []))
    # кнопки под видео и уроки
    AI.talk = []
    vid = Path("work/zz_clip.mp4")
    vid.parent.mkdir(exist_ok=True)
    vid.write_bytes(b"x")
    rec = {"caption": "hi", "tricks": {}, "hook_mode": "line", "look": {}, "descs": ds, "transcript": "", "question": "", "vod": {"key": "v"}}
    B._deliver({"rec": rec, "desc": ds[0], "camp": "free", "gist_ru": "История", "video": str(vid), "checks": [("ок", True)],
                "jury_line": "жюри: 6 из 7", "jury": "все за"})
    cid = list(B.st.d["clips"])[-1]
    cap, kb = next(x for x in reversed(SENT) if "[видео" in x[0])
    assert ds[0].split("\n")[0] in cap and kb[0][0]["callback_data"] == f"g:{cid}" and len(cap) < 1024
    press(f"t:{cid}")
    assert B.st.d["clips"][cid]["desc"] == ds[1]
    press(f"j:{cid}")
    assert "все за" in SENT[-1][0]
    press(f"b:{cid}")
    AI.lesson = {"rule_en": "start with the punch line", "cause_ru": "Долгое начало", "everywhere": True, "can_fix": True,
                 "look": {**keep, "accent": "#FF0000"}}
    write("скучно начинается", reply_to_message={"message_id": len(SENT)})
    assert "start with the punch line" in learn.taste_text(B.st, "any") and B.st.d["look"]["*"]["accent"] == "#FF0000"
    assert "Долгое начало" in SENT[-1][0] and SENT[-1][1][0][0]["callback_data"] == f"rm:{cid}"
    AI.lesson = None  # лимит Gemini: слова не теряются, разберём позже
    B._rate(cid, "bad", "и субтитры мелкие")
    assert B.st.d["feedback"][-1]["todo"]
    AI.lesson = {"rule_en": "bigger subtitles", "everywhere": True, "look": keep}
    B._homework()
    assert "bigger subtitles" in learn.taste_text(B.st, "any") and "todo" not in B.st.d["feedback"][-1]
    # приёмы монтажа: вид, выбранный хозяином, сильнее; плохой приём выключается
    x = {"id": "77", "name": "Быстрый", "when_en": "funny", "look": {"style": "hype", "accent": "#00FF00"}, "hook_mode": "loud", "pace": "fast",
         "question": "keep", "url": "https://t", "score": 9, "on": True, "good": 0, "bad": 0}
    B.st.d["edits"].append(x)
    r2 = json.loads(json.dumps(rec))
    learn.use_edit(r2, x, pipeline.FREE, B.st)
    assert r2["look"] == {"style": "hype"} and r2["hook_mode"] == "loud" and r2["pause"] < 0.5 and "- 77:" in learn.edits_text(B.st), (r2, B.st.d["look"], learn.edits_text(B.st))
    learn.rate_edit(B.st, "77", False)
    learn.rate_edit(B.st, "77", False)
    assert not x["on"] and not learn.edits_text(B.st)
    for what in ("mine", "edits", "mistakes"):
        press(f"ls:{what}")
    # ссылка на TikTok — это учёба, даже без слов
    got = []
    B._learn = lambda urls, whose, note: got.append((urls, whose))
    write("https://www.tiktok.com/@a/video/1")
    assert got == [(["https://www.tiktok.com/@a/video/1"], "mine")], got
    # лимит Gemini и перезапуск не теряют задание
    split = pipeline.split
    pipeline.split = lambda *a: {"made": 1, "skip": 0, "jury": 0, "left": 3, "want": 4, "busy": True}
    B.st.d["plans"]["v"] = {"camp": "free", "vod": {"key": "v"}, "wish": "", "moments": [], "order": [], "parts": {}}
    B.st.d["active"] = "free"
    B.task("split", key="v", n=4, wish="")
    run()
    t = B.st.d["todo"][-1]
    assert t["n"] == 3 and t["at"] > time.time()
    t["at"] = 1
    pipeline.split = lambda *a: {"made": 3, "skip": 0, "jury": 0, "left": 0, "want": 3}
    B._wake()
    run()
    assert not B.st.d["todo"]
    pipeline.split = split
    # ссылка на видео: запомнилась, из журнала вырезана, после перезапуска видео скачивается заново
    name = footage.remember(B.st, "zz-link", ["https://www.dropbox.com/s/x/v.mp4?rlkey=SECRET"])
    assert name == "FOOTAGE_ZZ_LINK" and "SECRET" not in redact("ошибка https://www.dropbox.com/s/x/v.mp4?rlkey=SECRET")
    os.environ.pop(name)
    footage.load_links(B.st)
    asked, download = [], source.download
    source.download = lambda u, c: asked.append(u)
    footage.ensure({"slug": "zz-link"}, lambda s: None)
    try:
        source.restore({"kind": "folder", "path": "footage/_inbox/none.mp4", "src": f"env:{name}", "title": "t"}, pipeline.FREE, lambda s: None)
    except RuntimeError:
        pass
    assert len(asked) == 2 and all("SECRET" in u for u in asked)
    source.download = download
    os.environ.pop(name)
    # память облака: шифруется и открывается только тем же токеном
    old = os.environ.get("TELEGRAM_BOT_TOKEN")
    os.environ["TELEGRAM_BOT_TOKEN"] = "1:test"
    raw = cloud._box().encrypt(b"secret")
    assert b"secret" not in raw and cloud._box().decrypt(raw) == b"secret"
    os.environ.pop("TELEGRAM_BOT_TOKEN") if old is None else os.environ.update(TELEGRAM_BOT_TOKEN=old)
    vid.unlink(missing_ok=True)
    print("Быстрые проверки пройдены")


def video(path):
    """Настоящий монтаж: длинное видео → несколько роликов, потом правка одного."""
    B.st.d["active"] = "free"
    AI.moments = [
        {"start": 28.6, "end": 55.6, "zoom": 45.2, "score": 9, "title_en": "cut people off", "gist_ru": "Совет", "funny": False,
         "cap": "cut off everyone who *doesn't believe* in you"},
        {"start": 78.4, "end": 96.0, "zoom": 88.2, "score": 9, "title_en": "broke kid", "gist_ru": "Был нищим", "funny": True,
         "cap": "they only knew the *successful* me"},
        {"start": 80, "end": 101, "zoom": 88, "score": 7, "title_en": "dup", "gist_ru": "повтор", "funny": False, "cap": "x"}]
    source.INBOX["slug"] = "_test"
    d = footage.folder(source.INBOX)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "clip.mp4"
    f.write_bytes(Path(path).read_bytes())
    try:
        B._plan(footage.vod(f))
        t = time.time()
        AI.votes = [3, 6, 3, 6]  # оба ролика чинятся и проходят со второго раза
        AI.fix = {"look": {**blank(main.LOOK), "words": 2}, "reply_ru": "по два слова на экране"}
        B._cut("", 0, "")
        run()
        assert len(B.st.d["clips"]) == 2 and AI.calls == 1, SENT[-3:]
        print(f"два ролика за {time.time() - t:.0f} с")
        AI.fix = {"look": {**blank(main.LOOK), "style": "hype"}, "caption": "nobody *believed* him", "end_shift": -3,
                  "words": [{"old": "kid", "new": "guy"}]}
        t = time.time()
        B._remake(list(B.st.d["clips"])[1], "мемный стиль")
        assert len(B.st.d["clips"]) == 3
        print(f"правка за {time.time() - t:.0f} с")
        for c in B.st.d["clips"].values():
            print(c["video"], c["youtube"])
    finally:
        f.unlink()
    for x in SENT[-8:]:
        print("—", x[0][:700], "\n  ", x[1])


if __name__ == "__main__":
    video(sys.argv[2]) if "--video" in sys.argv else quick()
