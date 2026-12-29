"""Проверка пакета кампании без интернета и ключей: python -m tests.test_pack"""
import json

from bot import campaign, footage, pack
from bot.main import Bot

C = campaign.load("gentle-monster")
T = pack.texts(C)
ALL = {**pack.items(T, "onscreen"), **pack.items(T, "caption")}


def d(**k):
    return {"creators_in_clip": ["Jason"], "name": "Jason", "languages_spoken": ["English"], "has_translation": False,
            "has_gemini_question": False, "topics": [], "evidence": "Jason puts the frames on", "lines": [],
            "onscreen_id": "os_any_01", "caption_id": "cap_all_01", **k}


def ok(i, **k):
    return not pack.problems(ALL[i], pack.facts(d(**k), C), C)


# сами одобренные тексты не нарушают запретов
assert pack.valid(T) and not [i for i, x in ALL.items() if pack.banned([x["text"], x.get("title", "")], C)]
# условия текстов
assert ok("os_any_03") and not ok("os_any_03", name="") and not ok("os_any_03", name="Lacy")
assert ok("os_any_03", creators_in_clip=["StableRonaldo"], name="StableRonaldo")
assert ok("os_reaction_01") and not ok("os_reaction_01", creators_in_clip=["Jason", "Lacy"])
assert not ok("os_reaction_04") and ok("os_reaction_04", creators_in_clip=["Jason", "Lacy"])
assert not ok("os_translation_16", has_translation=True)
assert ok("os_translation_16", has_translation=True, languages_spoken=["English", "Korean"])
assert not ok("os_gemini_15", has_gemini_question=True) and ok("os_gemini_15", has_gemini_question=True, topics=["art"])
assert pack.problems({"text": "x", "req": {"new_rule": True}}, pack.facts(d(), C), C)
# Gemini придумал id, выбрал неподходящий или использованный — код ставит безопасный
for bad in ("made_up", "os_translation_16", "os_any_01"):
    x = d(onscreen_id=bad)
    assert not pack.apply(x, C, T, ["os_any_01"]) and x["caption"] in {v["text"] for v in ALL.values()}
    assert x["onscreen_id"] not in ("os_any_01", bad)
# нет очков в кадре — ролика нет
assert pack.apply(d(evidence=""), C, T, [])
# запрещённые слова в субтитрах
w = lambda s: [[x, i, i + 1, False] for i, x in enumerate(s.split())]
text = lambda s: " ".join(x[0] for x in pack.clean_words(w(s), C)[0])
assert text("these smart glasses are said to rain") == "these intelligent eyewear are said to rain"
assert text("new AI glasses and Gemini AI here") == "new intelligent eyewear and Gemini here"
assert text("Gemini AI, wow") in ("Gemini wow", "Gemini , wow") and text("A.I. glasses") == "intelligent eyewear"
assert not pack.clean_words(w("he said this again"), C)[1]
assert pack.banned(["cool #ad"], C) and not pack.banned(["said"], C)
assert pack.overlap(0, 20, [[10, 30]]) and not pack.overlap(0, 20, [[18, 40]])
# ссылка Dropbox не уходит дальше
box, rest = Bot._dropbox("вот футаж https://www.dropbox.com/scl/fo/x?rlkey=K&dl=0 режь")
assert len(box) == 1 and "rlkey" not in rest
assert not footage.is_dropbox("https://dropbox.com.evil.io/x") and not footage.is_dropbox("http://dropbox.com/x")


class FakeAI:
    """Вместо Gemini: отдаёт бриф по схеме."""
    def ask(self, system, user, schema, media=(), **k):
        self.user = user
        fill = lambda s: ({p: fill(v) for p, v in s["properties"].items()} if s["type"] == "object" else
                          [] if s["type"] == "array" else s["enum"][0] if "enum" in s else
                          {"string": "", "boolean": False}.get(s["type"], 0))
        return {**fill(schema), "slug": "zz-test", "name": "Test", "streamer": "X", "banned_words": ["AI"],
                "creators": [{"name": "X", "aliases": []}]}


try:
    ai = FakeAI()
    f = {"approved_lists.json": json.dumps(T).encode(), "rules.md": b"# Rules\n" + b"be good " * 80, "check.py": b"1/0"}
    c, err = campaign.from_brief(ai, "", "новая", [], {"brief_prompt": ""}, f)
    assert c and not err and "be good" in ai.user and "1/0" in ai.user and "os_any_01" not in ai.user
    c = campaign.load("zz-test")
    assert pack.texts(c) == T and c["hashtags"] is False and c["status"] == "draft" and campaign.card(c)
    assert pack.banned(["new AI"], c) and not pack.banned(["said"], c)
    assert campaign.from_brief(ai, "", "", [], {"brief_prompt": ""}, {"a.json": b"{"})[0] is None
finally:
    campaign.delete("zz-test")
assert not campaign.load("zz-test")
print("Все проверки пройдены")
