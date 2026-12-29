"""Проверка ролика по правилам кампании. Нарушено хоть одно правило — ролик не отправляем."""
from __future__ import annotations

import random
import re
import subprocess
from pathlib import Path

from . import pack
from .media import FF, duration

PROMISES = re.compile(r"get rich|guaranteed|free money|easy money|make you (rich|money)|financial advice", re.I)
GAMBLING = re.compile(r"stake|casino|gambl|slots?\b|\bbet\b", re.I)


def bad_text(text: str, camp: dict) -> list[str]:
    bad = ["азартные игры"] if (camp.get("flags") or {}).get("avoid_gambling", True) and GAMBLING.search(text) else []
    return bad + (["обещания денег в тексте"] if PROMISES.search(text) else [])


def descriptions(d: dict, camp: dict, approved: list[str]) -> list[str]:
    """Разные готовые описания к одному ролику. Одобренные кампанией тексты — слово в слово; иначе — фразы Gemini, прошедшие
    правила, со случайными хэштегами (если их не запретили) и обязательными тегами."""
    tags, out = camp.get("required_tags") or [], []
    if approved:
        out = [x + ("\n\n" + " ".join(tags) if tags else "") for x in approved]
    else:
        free = [t for t in d.get("hashtags") or [] if re.fullmatch(r"#\w{2,30}", t) and t.lower() not in {x.lower() for x in tags}]
        for x in [d["description"], *(d.get("more_descriptions") or [])]:
            x = re.sub(r"\s*#\w+", "", x).strip()
            own = random.sample(free, min(3, len(free))) if camp.get("hashtags") is not False else []
            if x and not bad_text(x, camp):
                out.append((x + "\n\n" + " ".join([*tags, *own])).strip())
    out = [x for x in dict.fromkeys(out) if not pack.banned([x], camp)]
    if not approved:  # одобренные тексты идут по очереди, чтобы не повторяться от ролика к ролику
        random.shuffle(out)
    return out or [" ".join(tags)]


def check_moment(d: dict, camp: dict) -> list[str]:
    f, bad = camp.get("flags", {}), []
    if f.get("must_feature_streamer", True) and not d.get("features_streamer"):
        bad.append(f"в моменте нет {camp['streamer']}")
    if f.get("no_negative_portrayal", True) and d.get("negative"):
        bad.append("насмешка или негатив")
    text = " ".join([d.get("caption", ""), d.get("description", ""), d.get("youtube_title", "")])
    if f.get("avoid_gambling", True) and d.get("gambling"):
        bad.append("азартные игры")
    return bad + [x for x in bad_text(text, camp) if x not in bad]


def check_video(path: Path, desc: str, camp: dict) -> list[tuple[str, bool]]:
    """Чек-лист готового файла: [(что проверили, прошло ли)]."""
    info = subprocess.run([FF, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                          errors="replace").stderr
    frz = subprocess.run([FF, "-hide_banner", "-i", str(path), "-vf", "scale=270:-2,freezedetect=n=0.0005:d=1.5", "-an", "-f",
                          "null", "-"], capture_output=True, text=True, errors="replace").stderr
    d = duration(path)
    lo, hi = camp.get("min_len") or 15, camp.get("max_len") or 60
    return [("вертикаль 9:16 без полос", "1080x1920" in info),
            (f"длина {d:.0f} с (можно {lo:.0f}–{hi:.0f})", lo <= d <= hi + 1),
            ("картинка не зависает", "freeze_start" not in frz),
            ("обязательные теги в описании", all(t in desc for t in camp.get("required_tags", [])))]
