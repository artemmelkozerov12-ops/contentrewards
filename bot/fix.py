"""Правка готового ролика: просьба словами → изменения в рецепте. Так правят и хозяин, и жюри."""
from __future__ import annotations

import re

from . import pack, rules, studio
from .brain import _B, _I, _N, _S, arr, enum, obj

K3 = enum("keep", "on", "off")
LOOK = obj(style=enum("keep", *studio.styles()), accent=_S, words=_I, size_pct=_I, position=enum("keep", "top", "middle", "bottom"),
           title=enum("keep", "card", "plain", "off"), zoom=enum("keep", "off", "soft", "normal", "strong"), sfx=K3, caps=K3,
           subtitles=K3)
FIX = obj(reply_ru=_S, caption=_S, start_shift=_N, end_shift=_N, hook_mode=enum("keep", "loud", "line", "none"), look=LOOK,
          frame=enum("keep", "full", "frame", "square"), question=K3, question_text=_S, words=arr(obj(old=_S, new=_S)), always=_B)


def look_patch(r: dict) -> dict:
    """Ответ Gemini про вид ролика → только то, что надо поменять."""
    p = {k: r[k] for k in ("style", "title") if r[k] != "keep"}
    if re.fullmatch(r"#[0-9a-fA-F]{6}", r["accent"].strip()):
        p["accent"] = r["accent"].strip()
    if r["words"] > 0:
        p["words"] = min(8, r["words"])
    if r["size_pct"] > 0:
        p["scale"] = r["size_pct"] / 100
    if r["position"] != "keep":
        p["y"] = {"top": 560, "middle": 960, "bottom": 1340}[r["position"]]
    if r["zoom"] != "keep":
        p["zoom"] = {"off": 0, "soft": 0.05, "normal": 0.1, "strong": 0.18}[r["zoom"]]
    return p | {k: r[k] == "on" for k in ("sfx", "caps", "subtitles") if r[k] != "keep"}


def allowed(patch: dict, camp: dict, st) -> dict:
    """Что из patch можно менять без хозяина: требования брифа и вид, который хозяин задал сам, — неприкосновенны."""
    fixed = {k for k, v in (camp.get("look") or {}).items() if k != "style" and v not in (None, "")}
    for k in ("*", camp["slug"]):
        fixed |= set(st.d["look"].get(k) or {})
    return {k: v for k, v in patch.items() if k not in fixed}


def text_ok(s: str, camp: dict) -> bool:
    """Можно ли поставить такую надпись без хозяина: ни запрещённых слов, ни обещаний."""
    return not pack.banned([s], camp) and not rules.bad_text(s, camp)


def ask(ai, cfg: dict, rec: dict, request: str) -> dict | None:
    return ai.ask(cfg["fix_prompt"], f"Ролик сейчас: надпись «{rec['caption']}», начало {rec['hook_mode']}, "
                  f"вид {rec.get('look') or 'обычный'}, кадр {rec['frame']['mode']}, вопрос «{rec.get('question', '')}»."
                  f"\nРечь: {rec.get('transcript', '')}\n\nПросьба: {request}", FIX)


def apply(rec: dict, r: dict, patch: dict) -> bool:
    """Внести изменения в рецепт. → изменилось ли хоть что-то."""
    before = repr(rec)
    if r["caption"].strip():
        rec["caption"] = r["caption"].strip()
    s = rec["p0"]["story"]
    if r["start_shift"]:
        s[0][0] = min(max(0.0, s[0][0] + r["start_shift"]), s[0][1] - 2)
    if r["end_shift"]:
        s[-1][1] = max(min(rec["dur"], s[-1][1] + r["end_shift"]), s[-1][0] + 2)
    if r["hook_mode"] != "keep":
        rec["hook_mode"] = r["hook_mode"]
    if r["question"] != "keep":
        rec["tricks"]["question"] = r["question"] == "on"
    rec["look"] = {**(rec.get("look") or {}), **patch}
    if r["frame"] != "keep" and rec["frame"]["mode"] != "split":
        rec["frame"]["mode"] = r["frame"]
    new = {re.sub(r"\W", "", x["old"]).lower(): x["new"].strip() for x in r["words"] if x["old"].strip() and x["new"].strip()}
    rec["ws"] = [[new.get(re.sub(r"\W", "", w[0]).lower(), w[0]), *w[1:]] for w in rec["ws"]]
    if r["question_text"].strip():
        rec["question"], rec["tricks"]["question"] = r["question_text"].strip(), True
    return repr(rec) != before
