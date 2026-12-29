"""Речь → английские слова с таймкодами. Есть бесплатный ключ GROQ_API_KEY — распознаёт облако за секунды, нет —
Whisper на этом компьютере. Речь на другом языке сразу переводится на английский (для субтитров)."""
from __future__ import annotations

import io
import os
import re
import wave
from pathlib import Path

import httpx
import numpy as np

from .media import audio16k
from .util import log

_models: dict = {}


def _groq(au: np.ndarray, cfg: dict) -> list | None:
    key = os.getenv("GROQ_API_KEY")
    if not key or len(au) > 16000 * 600:  # больше 10 минут одним файлом не примет
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes((np.clip(au, -1, 1) * 32767).astype("<i2").tobytes())
    try:
        r = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions", headers={"Authorization": f"Bearer {key}"},
                       data={"model": cfg["whisper"]["groq_model"], "response_format": "verbose_json", "language": "en",
                             "timestamp_granularities[]": "word", "temperature": "0"},
                       files={"file": ("a.wav", buf.getvalue(), "audio/wav")}, timeout=120)
        if r.status_code == 200:
            return [(x["word"].strip(), float(x["start"]), float(x["end"])) for x in r.json().get("words") or []
                    if x["word"].strip()]
        log(f"   Groq: код {r.status_code} — распознаю на компьютере")
    except Exception as e:
        log(f"   Groq: {type(e).__name__} — распознаю на компьютере")
    return None


def words(path: Path, cfg: dict, kind: str = "exact", a: float | None = None, b: float | None = None,
          translate: bool = False) -> list[tuple[str, float, float]]:
    """[(слово, начало, конец)]. exact — для роликов, fast — быстро просмотреть многочасовое видео."""
    au = audio16k(path, a, b)
    if not len(au):
        return []
    off = a or 0.0
    got = None if translate else _groq(au, cfg)
    if got is None:
        from faster_whisper import WhisperModel

        w = cfg["whisper"]
        name = w["translate_model" if translate else f"{kind}_model"]
        if name not in _models:
            log(f"Whisper: загружаю модель {name}")
            _models[name] = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
        seg, _ = _models[name].transcribe(au, language=None if translate else "en", task="translate" if translate else
                                          "transcribe", word_timestamps=True, beam_size=int(w["beam"]),
                                          vad_filter=kind == "fast", condition_on_previous_text=False)
        got = [(x.word.strip(), x.start, x.end) for s in seg for x in s.words if x.word.strip()]
    out = []
    for x, s, e in got:
        if out and re.match(r"[-'’%]\w*", x):  # «good» + «-looking» → одно слово
            out[-1] = (out[-1][0] + x, out[-1][1], round(float(e) + off, 2))
        else:
            out.append((x, round(float(s) + off, 2), round(float(e) + off, 2)))
    return out


def as_text(ws: list) -> str:
    return " ".join(f"{w}@{a:.1f}" for w, a, _ in ws)
