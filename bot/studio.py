"""Монтаж 1080x1920 за один проход: камера по лицам → наезды → надпись и субтитры → звук.
Кадры собирает OpenCV (движение плавное, с точностью до долей пикселя), текст, звук и сжатие — ffmpeg.
Стили — styles.yaml. Исходник любой формы: горизонтальный, вертикальный, квадратный."""
from __future__ import annotations

import functools
import queue
import re
import struct
import shutil
import tempfile
import subprocess
import threading
from pathlib import Path

import cv2
import numpy as np
import yaml

from . import edit
from .media import FF, duration, encoder
from .util import ROOT, log

W, H, FPS = 1080, 1920, 30
FONTS = ROOT / "assets" / "fonts"
WIDE = {"full": 9 / 16, "frame": 3 / 4, "square": 1.0}  # ширина кадра к высоте: весь экран; с размытыми полями
FOREIGN = re.compile(r"[^\u0000-\u024F\u2000-\u206F\u20A0-\u20CF]")  # не латиница: шрифт стиля таких букв не знает


def styles() -> dict:
    return yaml.safe_load((ROOT / "styles.yaml").read_text(encoding="utf-8"))


def look(cfg: dict, own: dict | None = None) -> dict:
    """Стиль ролика: настройки кампании (pipeline.camp_cfg) + правки именно этого ролика."""
    want = {k: v for src in (cfg.get("look"), own) for k, v in (src or {}).items() if v not in (None, "")}
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", str(want.get("accent", ""))):
        want.pop("accent", None)
    all_ = styles()
    name = want.get("style") if want.get("style") in all_ else "bold"
    L = {**all_[name], **want, "style": name}
    L["size"] = L["size"] * min(1.6, max(0.5, float(L.get("scale") or 1)))
    return L


# ---------- 1. темп: вырезать тихие паузы ----------
def tighten(src: Path, story: list, words: list, gap: float = 0.5) -> list[tuple[float, float]]:
    """Паузы длиннее gap вырезаются, если в них тихо. Смех, крик, грохот в паузе остаются — это реакция."""
    x = _pcm(src)
    hop = 800  # 0,05 с
    n = len(x) // hop
    db = 20 * np.log10(np.sqrt((x[:n * hop].reshape(n, hop) ** 2).mean(axis=1)) + 1e-5) if n else np.zeros(0)
    out = []
    for a, b in story:
        ws = [w for w in words if a - 0.05 <= w[1] and w[2] <= b + 0.05]
        speech = [db[int(w[1] * 20):max(int(w[1] * 20) + 1, int(w[2] * 20))].max(initial=-99) for w in ws]
        level = float(np.median(speech)) - 14 if speech else -99
        cur = a
        for p, q in zip(ws, ws[1:]):
            s, e = p[2] + 0.16, q[1] - 0.10
            if q[1] - p[2] > gap and e - s > 0.12 and db[int(s * 20):int(e * 20) + 1].max(initial=-99) < level:
                out.append((cur, s))
                cur = e
        out.append((cur, b))
    return [(round(a * FPS) / FPS, round(b * FPS) / FPS) for a, b in out if b - a > 0.2]


def _pcm(src: Path) -> np.ndarray:
    raw = subprocess.run([FF, "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.float32)


# ---------- 2. камера ----------
@functools.lru_cache(16)
def size(src: Path) -> tuple[int, int]:
    from .footage import size as f
    return f(src)


@functools.lru_cache(None)
def _sface():
    """Узнавание лиц SFace (OpenCV Zoo, хеш сверен 29.12.2026). Нет модели — None: тогда только движение губ."""
    src = ROOT / "assets/models/face_recognition_sface_2021dec.onnx"
    dst = Path(tempfile.gettempdir()) / "crb_sface.onnx"  # OpenCV не открывает пути с кириллицей
    try:
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            shutil.copy(src, dst)
        return cv2.FaceRecognizerSF.create(str(dst), "")
    except Exception as e:
        log(f"   SFace не загрузился ({type(e).__name__})")
        return None


class People:
    """Кто есть кто: одинаковые лица получают один номер, даже если камера уехала или человек отвернулся и вернулся."""

    def __init__(self):
        self.mean, self.last, self.i = [], {}, -1

    def number(self, g, faces) -> list[tuple]:
        """Лица кадра g (строки YuNet) → [(номер, x середины лица, ширина, рот x0, y0, x1, y1)]."""
        self.i += 1
        out, busy = [], set()
        for f in sorted(faces, key=lambda f: -f[2]):
            v = _sface().feature(_sface().alignCrop(g, f)).ravel()
            v = v / (np.linalg.norm(v) + 1e-9)
            near = [(q, abs(x - f[8])) for q, (i, x, w) in self.last.items()
                    if q not in busy and self.i - i <= 3 and abs(x - f[8]) < max(w, f[2]) * 0.9]
            near = {min(near, key=lambda z: z[1])[0]} if near else set()  # там же, где был миг назад, — скорее всего он же
            sim = {q: float(v @ (m / np.linalg.norm(m))) + (0.15 if q in near else 0) for q, m in enumerate(self.mean)
                   if q not in busy}
            q = max(sim, key=sim.get) if sim else -1
            if q < 0 or sim[q] < 0.33:
                q = len(self.mean)
                self.mean.append(v.copy())
            elif sim[q] > 0.5:
                self.mean[q] += v
            busy.add(q)
            self.last[q] = (self.i, float(f[8]), float(f[2]))
            mx0, mx1, my = min(f[10], f[12]), max(f[10], f[12]), (f[11] + f[13]) / 2
            pw = max(6.0, (mx1 - mx0) * 0.35)
            out.append((q, float(f[0] + f[2] / 2), float(f[2]), mx0 - pw, my - f[3] * 0.12, mx1 + pw, my + f[3] * 0.18))
        return out


class Scan:
    """Один проход по куску видео: где лица, кто говорит, где меняется план. Всё — в пикселях исходника."""
    fps = 4

    def __init__(self, src: Path, a: float, b: float):
        self.src, self.a, self.b = src, a, b
        self.w, self.h = size(src)
        aw = 960 if self.w >= self.h else 540
        ah = round(aw * self.h / self.w / 2) * 2
        k = self.w / aw
        frames = edit._frames(src, a, b, self.fps, aw, ah)
        marks, self.faces, people = [], [], People() if _sface() else None
        for g in frames:
            small = cv2.resize(g, (aw // 2, ah // 2), interpolation=cv2.INTER_AREA)
            if people:
                edit._yunet().setInputSize((small.shape[1], small.shape[0]))
                found = edit._yunet().detect(small)[1]
                big = [np.concatenate([f[:14] * 2, f[14:]]) for f in (found if found is not None else [])]
                lm = people.number(g, big)
            else:
                lm = [(None, *(v * 2 for v in f)) for f in edit._faces_lm(small)]
            marks.append(lm)
            self.faces.append([(f[1] * k, f[2] * k) for f in lm if f[2] * k >= self.h * 0.055])
        talk = edit._talker(frames, 1.0, self.fps, marks)
        self.talk = [None if x is None else x * k for x in talk]
        self.share = sum(1 for f in self.faces if f) / max(1, len(self.faces))
        tiny = [cv2.resize(g, (32, 18), interpolation=cv2.INTER_AREA).astype(np.int16) for g in frames]
        self.cuts = []
        for i in range(1, len(tiny)):
            if np.abs(tiny[i] - tiny[i - 1]).mean() > 22:  # картинка резко другая — уточняем до кадра
                t = a + (i - 1) / self.fps
                fine = edit._frames(src, t, t + 2 / self.fps, FPS, 64, 36).astype(np.int16)
                d = [np.abs(fine[j] - fine[j - 1]).mean() for j in range(1, len(fine))]
                # склейка — ОДИН резкий кадр среди спокойных; тряска камеры меняет картинку много кадров подряд
                if d and max(d) > 20 and max(d) > 2.5 * sorted(d)[-3] and (not self.cuts or t - self.cuts[-1] > 0.3):
                    self.cuts.append(t + (int(np.argmax(d)) + 1) / FPS)
        self.cuts = sorted(set(self.cuts))

    def camera(self, a: float, b: float, cw: float) -> list[tuple[float, float, float, float]]:
        """План съёмки: [(с, по, центр x в начале, в конце)]. Камера стоит, пока человек почти не двигается, ведёт
        его, если он идёт, и меняет план резко — на склейке исходника или когда заговорил другой."""
        n, fps = len(self.faces), self.fps
        mid = self.w / 2
        clamp = lambda x: float(min(max(cw / 2, x), self.w - cw / 2))
        shots, out = [a, *[c for c in self.cuts if a + 0.15 < c < b - 0.15], b], []
        for s0, s1 in zip(shots, shots[1:]):
            # +0.5: ffmpeg при 4 кадрах в секунду берёт кадр из середины шага
            idx = [i for i in range(n) if s0 <= self.a + (i + 0.5) / fps < s1]
            xs, last = [], None
            for i in idx:
                f = self.faces[i]
                if self.talk[i] is not None:
                    last = self.talk[i]
                elif f:  # никто явно не говорит: остаёмся на том же человеке, иначе — самый крупный
                    near = min(f, key=lambda z: abs(z[0] - last)) if last is not None else None
                    last = near[0] if near and abs(near[0] - last) < cw / 2 else max(f, key=lambda z: z[1])[0]
                xs.append(last)
            known = [x for x in xs if x is not None]
            if not known:
                out.append((s0, s1, mid, mid))
                continue
            xs = np.array([known[0] if x is None else x for x in xs], float)
            pad = np.pad(xs, 2, mode="edge")
            xs = np.array([np.median(pad[i:i + 5]) for i in range(len(xs))])
            runs, st, hold = [], 0, round(1.25 * fps)  # участки с одним и тем же человеком, не короче 1,25 с
            for i in range(1, len(xs)):
                if i - st >= hold and len(xs) - i >= hold and \
                        abs(np.median(xs[i:i + hold]) - np.median(xs[st:i])) > cw * 0.5 and abs(xs[i] - xs[i - 1]) > cw * 0.3:
                    runs.append((st, i))
                    st = i
            runs.append((st, len(xs)))
            for r0, r1 in runs:
                t0 = s0 if r0 == 0 else self.a + idx[r0] / fps
                t1 = s1 if r1 == len(xs) else self.a + idx[r1] / fps
                part = xs[r0:r1]
                if np.percentile(part, 95) - np.percentile(part, 5) < cw * 0.22:  # почти стоит — кадр неподвижен
                    x = clamp(float(np.median(part)))
                    out.append((t0, t1, x, x))
                    continue
                win = 2 * fps + 1  # идёт — плавно ведём
                ker = np.hanning(win + 2)[1:-1]
                soft = lambda z, k: np.convolve(np.pad(z, len(k) // 2, mode="edge"), k / k.sum(), mode="valid")
                sm = soft(part, ker)  # плавно, но лицо не дальше 1/10 ширины кадра от центра — даже если камера трясётся
                sm = soft(np.clip(sm, part - cw * 0.1, part + cw * 0.1), np.array([1.0, 2.0, 1.0]))
                ts = [max(t0, self.a + (idx[r0] + j + 0.5) / fps) if j else t0 for j in range(len(sm)) if self.a + (idx[r0] + j + 0.5) / fps < t1]
                for j, t in enumerate(ts):
                    out.append((t, ts[j + 1] if j + 1 < len(ts) else t1, clamp(sm[j]), clamp(sm[min(len(sm) - 1, j + 1)])))
        for k in range(1, len(out)):  # человек почти там же, где был, — кадр не дёргаем
            s, e, x0, x1 = out[k]
            if x0 == x1 and out[k - 1][2] == out[k - 1][3] and abs(x0 - out[k - 1][3]) < cw * 0.1:
                out[k] = (s, e, out[k - 1][3], out[k - 1][3])
        return out


def view(src: Path, mode: str) -> tuple[float, float]:
    """Ширина и высота вырезаемого окна в пикселях исходника."""
    w, h = size(src)
    if mode == "full":
        return (h * 9 / 16, h) if w * 16 >= h * 9 else (w, w * 16 / 9)
    cw = min(w, h * WIDE[mode])
    return cw, h


def choose_frame(scan: Scan, cfg: dict, screen: bool = False, real: int = 0) -> dict:
    """Как показать: split (вебка + экран), full (на весь экран), frame / square (с размытыми полями).
    up — во сколько раз растянуты настоящие пиксели (больше 2 — заметное мыло); real — высота кадра до подгонки."""
    w, h, lim = scan.w, scan.h, float(cfg["quality"]["max_upscale"])
    soft = max(1.0, h / real) if real and w >= h else 1.0
    if screen and abs(w / h - 16 / 9) < 0.03:
        lay = edit.layout(scan.src, scan.a, scan.b)
        if lay:
            th = int(cfg["edit"].get("split_cam_h", 900))
            return {"mode": "split", "lay": lay, "up": W / (min(lay["cam"][2], lay["cam"][3] * W / th) * w / 1920) * soft}
    up = {m: soft * W / view(scan.src, m)[0] for m in WIDE}
    if w * 1.2 < h:  # вертикальное видео — всегда на весь экран
        return {"mode": "full", "up": up["full"]}
    mode = "square" if scan.share < 0.3 else "full" if up["full"] <= lim + 0.01 else "frame"
    return {"mode": mode, "up": up[mode]}


# ---------- 3. субтитры ----------
def _c(hex_: str, alpha: int = 0) -> str:
    h = hex_.lstrip("#")
    return f"\\c&H{h[4:6]}{h[2:4]}{h[0:2]}&\\1a&H{alpha:02X}&"


@functools.lru_cache(None)
def _font(file: str) -> tuple:
    """→ (шрифт для измерения, поправка размера, сдвиг по высоте). libass считает размер по полям usWinAscent/Descent,
    у каждого шрифта они свои; с поправкой size в styles.yaml значит одно и то же для всех шрифтов."""
    from PIL import ImageFont

    d = (FONTS / file).read_bytes()
    t = {d[12 + 16 * i:16 + 16 * i]: struct.unpack(">I", d[20 + 16 * i:24 + 16 * i])[0]
         for i in range(struct.unpack(">H", d[4:6])[0])}
    em = struct.unpack(">H", d[t[b"head"] + 18:t[b"head"] + 20])[0]
    up, down = (v / em for v in struct.unpack(">HH", d[t[b"OS/2"] + 74:t[b"OS/2"] + 78]))
    f = ImageFont.truetype(str(FONTS / file), 1000)
    x0, y0, x1, y1 = f.getbbox("H", anchor="ls")
    return f, up + down, (up - down) / 2 - (y1 - y0) / 2000


def width(text: str, L: dict, size: float) -> float:
    return _font(L["file"])[0].getlength(text) * size / 1000


def fs(L: dict, size: float) -> int:
    return round(size * _font(L["file"])[1])


def mid(L: dict, size: float, y: float) -> float:
    """Куда поставить строку, чтобы середина заглавных букв оказалась на высоте y."""
    return y - size * _font(L["file"])[2]


def _round(w: float, h: float, r: float) -> str:
    """Прямоугольник со скруглением для ASS-рисунка (от 0,0)."""
    r, c = min(r, h / 2, w / 2), 0.4477
    q = r * c
    n = lambda *v: " ".join(f"{x:.0f}" for x in v)
    return (f"m {n(r, 0)} l {n(w - r, 0)} b {n(w - q, 0, w, q, w, r)} l {n(w, h - r)} b {n(w, h - q, w - q, h, w - r, h)} "
            f"l {n(r, h)} b {n(q, h, 0, h - q, 0, h - r)} l {n(0, r)} b {n(0, q, q, 0, r, 0)}")


WEAK = set("a an the to of and or but so in on at for with from by as if that this my your his her their our its i i'm "
           "you he she we they it is are was were be been am do does did don't can will would not no very just because than".split())


def chunks(ws: list, L: dict) -> list[list]:
    """Слова → группы, которые видны вместе: рвём на паузе и конце предложения. Группа не кончается на «and / the / to»:
    такое слово переезжает к следующей, тогда фраза читается по смыслу."""
    ws = [w for w in ws if re.sub(r"\W", "", w[0]).lower() not in ("uh", "um", "uhm", "erm")]
    out, cur, most = [], [], int(L["words"])
    for w in ws:
        if cur:
            stop = w[1] - cur[-1][2] > 0.35 or re.search(r"[.!?]$", cur[-1][0])
            wide = width(" ".join(_txt(x[0], L) for x in [*cur, w]), L, L["size"]) > 1600
            if stop or wide or len(cur) >= most:
                keep = []
                while not stop and len(cur) > 1 and len(keep) < 2 and re.sub(r"[^\w']", "", cur[-1][0]).lower() in WEAK:
                    keep.insert(0, cur.pop())
                out.append(cur)
                cur = keep
        cur.append(w)
    if cur:
        out.append(cur)
    for i in range(len(out) - 1, 0, -1):  # одинокое короткое слово прилепляем к предыдущей группе
        a, b = out[i - 1], out[i]
        if len(b) == 1 and len(b[0][0]) <= 4 and b[0][1] - a[-1][2] < 0.2 and not re.search(r"[.!?]$", a[-1][0]) \
                and len(a) <= most:
            out[i - 1:i + 1] = [a + b]
    return out


def _txt(s: str, L: dict) -> str:
    s = re.sub(r"[{}\\]", "", s)
    if L["caps"]:
        s = s.upper()
    return re.sub(r"[,.;:]+$", "", s) if L["mode"] != "karaoke" else s


def star(s: str, cfg: dict) -> str:
    """Мат на экране — со звёздочками."""
    core = re.sub(r"[^\w]", "", s).lower()
    if re.match(cfg["profanity"], core) or re.search(cfg["profanity_any"], core):
        i = [j for j, ch in enumerate(s) if ch.isalnum()]
        return "".join("*" if j in i[1:-1] else ch for j, ch in enumerate(s))
    return s


def captions(ws: list, L: dict, y: float, total: float) -> list[str]:
    """[(слово, с, по, ключевое)] на времени ролика → строки ASS. Каждое слово стоит на своём месте (мы сами меряем
    ширину), поэтому активное может вырасти и не толкает соседей."""
    ev, groups = [], chunks(ws, L)
    base, acc, size, ln = L["base"], L["accent"], float(L["size"]), float(L["size"]) * 1.24
    for gi, g in enumerate(groups):
        t0 = max(0.0, g[0][1] - 0.06)
        nxt = groups[gi + 1][0][1] - 0.06 if gi + 1 < len(groups) else total
        t1 = min(nxt, g[-1][2] + 0.5, total)
        if t1 - t0 < 0.08:
            continue
        words = [_txt(w[0], L) or w[0] for w in g]
        sz = size
        while max(width(w, L, sz) for w in words) > 940:  # очень длинное слово
            sz *= 0.93
        one = lambda z: width(" ".join(words), L, z) * 1.06
        if one(sz) > 880 and one(sz * 0.84) <= 880:  # чуть-чуть не влезло — лучше уменьшить, чем оставить слово на второй строке
            sz *= 880 / one(sz)
        lines, cur, space = [], [], width(" ", L, sz) * (1.6 if L["mode"] == "pill" else 1.3)
        for i, w in enumerate(words):
            if cur and sum(width(words[j], L, sz) + space for j in cur) + width(w, L, sz) > 880:
                lines.append(cur)
                cur = []
            cur.append(i)
        lines.append(cur)
        for li, idx in enumerate(lines):
            cy = y + (li - (len(lines) - 1) / 2) * ln * sz / size
            x = W / 2 - (sum(width(words[j], L, sz) for j in idx) + space * (len(idx) - 1)) / 2
            for j in idx:
                w = width(words[j], L, sz)
                cx = x + w / 2
                x += w + space
                on = max(0, int((g[j][1] - 0.04 - t0) * 1000))
                off = int(((g[j + 1][1] - 0.04 if j + 1 < len(g) else t1) - t0) * 1000)
                key, a = bool(g[j][3]), t0
                tag = f"\\an5\\pos({cx:.0f},{mid(L, sz, cy):.0f})\\fs{fs(L, sz)}\\bord{L['outline']}"
                if L["mode"] == "color":
                    col = _c(acc if key else base)
                    fx = f"{col}\\t({on},{on + 70},{_c(acc)}\\fscx107\\fscy107)\\t({off},{off + 90},{col}\\fscx100\\fscy100)"
                elif L["mode"] == "pill":
                    ph, pw = sz * 1.22, w + sz * 0.44
                    ev.append(_line(1, t0 + on / 1000, t0 + off / 1000, "Box",
                                    f"\\an7\\pos({cx - pw / 2:.0f},{cy - ph / 2:.0f}){_c(acc)}\\p1",
                                    _round(pw, ph, sz * 0.26)))
                    fx = _c(base)
                elif L["mode"] == "karaoke":
                    fx = f"{_c(base, 0x78)}\\t({on},{on + 120},{_c(acc)})"
                else:  # reveal
                    a = t0 + on / 1000
                    fx = f"{_c(acc if key or len(g) == 1 and gi % 3 == 1 else base)}\\fscx60\\fscy60" \
                         "\\t(0,80,\\fscx114\\fscy114)\\t(80,150,\\fscx100\\fscy100)"
                pop = "\\fad(70,0)" if L["mode"] == "karaoke" else ""
                if L["shadow"]:  # мягкая тень отдельным слоем — читается на любом фоне
                    ev.append(_line(0, a, t1, "Cap", f"{tag}{pop}\\c&H000000&\\3c&H000000&\\1a&H50&\\3a&H50&"
                                    f"\\bord{float(L['outline']) + 3}\\blur{L['shadow']}"
                                    + (fx[fx.index("\\fscx60"):] if L["mode"] == "reveal" else ""), words[j]))
                ev.append(_line(2, a, t1, "Cap", tag + pop + fx, words[j]))
    return ev


def two_langs(lines: list, y: float) -> list[str]:
    """Разговор с переводом: имя и фраза, под ней — английский."""
    ev = []
    for x, a, b in lines:
        foreign = x["language"].strip().lower() not in ("english", "en")
        safe = lambda s: re.sub(r"[{}\\]", "", s).strip()
        t = (safe(x["speaker"]) + ": " if x["speaker"].strip() else "") + safe(x["text"])
        if foreign and x["english"].strip():
            t += "\\N{\\c&H00E1FF&}" + safe(x["english"])
        ev.append(_line(2, a, b, "Lang", f"\\an5\\pos({W // 2},{y:.0f})\\fad(80,40)", t))
    return ev


def _wrap(words: list[str], L: dict, size: float, most: float) -> list[list[str]]:
    out, cur = [], []
    for w in words:
        if cur and width(" ".join([*cur, w]).replace("*", ""), L, size) > most:
            out.append(cur)
            cur = []
        cur.append(w)
    return out + [cur]


def title(text: str, L: dict, a: float, b: float, y: float) -> list[str]:
    """Надпись-суть сверху: card — белая карточка с чёрным текстом, plain — белый текст с обводкой.
    *Слова в звёздочках* — цветом стиля."""
    if not text.strip():
        return []
    T = {**L, "file": "Poppins-ExtraBold.ttf"} if L["title"] == "card" else L
    words, size = re.sub(r"[{}\\]", "", text).split(), float(L.get("title_size") or (62 if L["title"] == "card" else 78))
    rows = _wrap(words, T, size, 800)
    while len(rows) > 3 and size > 40:
        size -= 3
        rows = _wrap(words, T, size, 800)
    # строки поровну: без одинокого слова внизу
    best = max(width(" ".join(r).replace("*", ""), T, size) for r in rows)
    for most in np.arange(best * 0.55, best, 15):
        r2 = _wrap(words, T, size, most)
        if len(r2) == len(rows):
            rows = r2
            break
    ln = size * 1.3
    w = max(width(" ".join(r).replace("*", ""), T, size) for r in rows) + 84
    h, ev, mark = ln * len(rows) + 48, [], False
    acc = L["accent"] if L["accent"].upper() not in ("#FFFFFF", "#FFE100", "#39FF14") else "#E11D48"
    move = f"\\fad(120,{160 if b - a > 1 else 0})"
    if L["title"] == "card":
        for lay, col, extra in ((3, "#000000", "\\1a&H90&\\blur14"), (4, "#FFFFFF", "")):
            ev.append(_line(lay, a, b, "Box", f"\\an7\\pos({W / 2 - w / 2:.0f},{y + (8 if lay == 3 else 0):.0f}){_c(col)}"
                            f"{extra}{move}\\p1", _round(w, h, 30)))
    for i, r in enumerate(rows):
        s = ""
        for word in r:
            if word.startswith("*"):
                mark = True
            col = (acc if mark else "#111111") if L["title"] == "card" else (L["accent"] if mark else "#FFFFFF")
            s += "{" + _c(col) + "}" + word.replace("*", "") + " "
            if re.search(r"\*\W*$", word) and (len(word) > 1):
                mark = False
        cy = y + 24 + ln * (i + 0.5)
        bord = "\\bord0" if L["title"] == "card" else f"\\bord{max(6, int(L['outline']))}"
        ev.append(_line(5, a, b, "Title" if L["title"] == "card" else "Cap",
                        f"\\an5\\pos({W // 2},{mid(T, size, cy):.0f})\\fs{fs(T, size)}{bord}{move}", s.strip()))
    return ev


def _ts(x: float) -> str:
    c = int(round(max(0.0, x) * 100))
    return f"{c // 360000}:{c // 6000 % 60:02d}:{c // 100 % 60:02d}.{c % 100:02d}"


def _line(layer: int, a: float, b: float, style: str, tags: str, text: str) -> str:
    return f"Dialogue: {layer},{_ts(a)},{_ts(b)},{style},,0,0,0,,{{{tags}}}{text}"


def _ass(path: Path, ev: list[str], L: dict) -> None:
    s = lambda n, f, size, b: (f"Style: {n},{f},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,"
                               f"{b},0,5,60,60,0,1")
    path.write_text("\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0",
        "ScaledBorderAndShadow: yes", "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,"
        "StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
        s("Cap", L["font"], L["size"], L["outline"]), s("Title", "Poppins ExtraBold", 62, 0), s("Box", "Arial", 40, 0),
        s("Lang", "Poppins SemiBold", 54, 6), "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text", *ev]), encoding="utf-8")


# ---------- 4. сборка ----------
def _segs(rec: dict) -> list[tuple[float, float]]:
    return [tuple(x) for x in ([rec["hook"]] if rec.get("hook") else []) + rec["story"]]


def to_out(segs: list) -> list[tuple[float, float, float]]:
    out, t = [], 0.0
    for a, b in segs:
        out.append((a, b, t))
        t += b - a
    return out


def on_timeline(items: list, tl: list) -> list[tuple]:
    """[(…, с, по)] времени исходника → время ролика (что попало в вырезанное — пропадает)."""
    out = []
    for a, b, t in tl:
        for x, s, e in items:
            m = (s + e) / 2
            if a <= m < b:
                out.append((x, t + max(0.0, s - a), t + min(b, e) - a))
    return out


def zooms(tl: list, words: list, total: float, force: float, punch: float | None) -> list[tuple[float, float, float, float]]:
    """Наезды: новый план на склейке или новой фразе, не чаще раза в 2,4 с; на панчлайне — сильный.
    → [(с, по, масштаб в начале, в конце)]."""
    marks = {round(t, 2) for _, _, t in tl[1:]} | {round(w[1] - 0.05, 2) for p, w in zip(words, words[1:])
                                                   if re.search(r"[.!?]$", p[0]) or w[1] - p[2] > 0.3}
    cuts = [0.0]
    for m in sorted(marks):
        if m - cuts[-1] >= 2.4 and total - m > 1.2:
            cuts.append(m)
    if punch and 1.5 < punch < total - 0.8:
        cuts = sorted([c for c in cuts if abs(c - punch) > 1.2 or c == 0] + [punch])
    out = []
    for i, c in enumerate(cuts):
        e = cuts[i + 1] if i + 1 < len(cuts) else total
        z = 1 + force * (1.7 if c == punch else i % 2)
        out.append((c, e, z, z + min(0.035, 0.008 * (e - c)) * (force > 0)))
    return out


def _enc(total: float, cfg: dict) -> list[str]:
    """Битрейт — сколько влезает в Telegram, но не больше, чем нужно глазу."""
    kb = int(min(float(cfg["edit"].get("max_kbps", 11000)), float(cfg["edit"].get("max_mb", 46)) * 8192 / total - 200))
    rate = ["-b:v", f"{kb}k", "-maxrate", f"{int(kb * 1.25)}k", "-bufsize", f"{kb * 2}k"]
    e = encoder()
    if e == "libx264":
        return ["-c:v", e, "-preset", "veryfast", "-crf", "18", *rate[2:]]
    if e == "h264_amf":
        return ["-c:v", e, "-quality", "quality", "-rc", "vbr_peak", *rate]
    return ["-c:v", e, *rate]


def _path(src: Path, scan: Scan, rec: dict, tl: list, ws: list, total: float, L: dict, punch: float | None) -> dict:
    """Движение камеры на каждый кадр ролика: центр x и масштаб; dx, dy — толчок на панчлайне."""
    n = round(total * FPS)
    t = np.arange(n) / FPS
    cw = view(src, rec["frame"]["mode"])[0]
    x, z = np.full(n, scan.w / 2), np.ones(n)
    for a, b, o in tl:
        for s, e, x0, x1 in scan.camera(a, b, cw):
            m = (t >= o + s - a - 1e-6) & (t < o + e - a - 1e-6)
            x[m] = x0 + (x1 - x0) * (t[m] - (o + s - a)) / max(e - s, 0.01)
    force = 0.0 if rec["frame"]["mode"] == "square" else float(L["zoom"])  # на экране с текстом наезд обрезал бы важное
    for s, e, z0, z1 in zooms(tl, ws, total, force, punch):
        m = (t >= s - 1e-6) & (t < e - 1e-6)
        z[m] = z0 + (z1 - z0) * (t[m] - s) / max(e - s, 0.01)
        if s == punch:  # на панчлайне наезд не мгновенный, а быстрый и мягкий: 0,2 с
            q = np.clip((t[m] - s) / 0.2, 0, 1)
            before = z[max(0, int(np.argmax(m)) - 1)]
            z[m] = before + (z[m] - before) * (1 - (1 - q) ** 3)
    dx, dy = np.zeros(n), np.zeros(n)
    if punch and L.get("sfx") and force:
        q = t - punch
        s = np.where((q >= 0) & (q < 0.45), np.exp(-np.clip(q, 0, 1) * 9), 0) * 16
        dx, dy = s * np.sin(q * 62), s * np.cos(q * 51)
    return {"x": x, "z": z, "dx": dx, "dy": dy}


def _read(src: Path, a: float, n: int, x0: int, w: int):
    """n кадров исходника с секунды a (30 в секунду, BGR), только столбцы x0…x0+w — меньше лишней работы.
    Читает отдельный поток: пока собирается один кадр, следующий уже готов."""
    h = size(src)[1]
    p = subprocess.Popen([FF, "-nostdin", "-v", "error", "-ss", f"{a:.3f}", "-i", str(src), "-an", "-vf",
                          f"fps={FPS},crop={w}:{h}:{x0}:0,scale={w}:{h}:in_color_matrix=bt709:flags=bicubic+accurate_rnd,"
                          "format=bgr24", "-frames:v", str(n), "-f", "rawvideo", "-"], stdout=subprocess.PIPE,
                         bufsize=w * h * 3)
    q: queue.Queue = queue.Queue(12)

    def pump():
        while len(raw := p.stdout.read(w * h * 3)) == w * h * 3:
            q.put(raw)
        q.put(None)
    threading.Thread(target=pump, daemon=True).start()
    try:
        g, end = None, False
        for _ in range(n):
            raw = None if end else q.get()
            end = raw is None
            if raw:
                g = np.frombuffer(raw, np.uint8).reshape(h, w, 3)
            if g is None:
                raise RuntimeError("исходник не читается")
            yield g  # в самом конце файла кадра может не хватить — повторяем последний
    finally:
        p.kill()
        p.wait()
        while not q.empty():
            q.get_nowait()


def _warp(g, cx: float, cy: float, s: float, w: int, h: int):
    """Окно w×h с центром исходника (cx, cy) и увеличением s."""
    return cv2.warpAffine(g, np.float64([[s, 0, w / 2 - cx * s], [0, s, h / 2 - cy * s]]), (w, h),
                          flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def _frame(g, i: int, cam: dict, vw: float, vh: float, sh: int) -> np.ndarray:
    s0 = W / vw
    ph = min(H, round(vh * s0 / 2) * 2)
    s, x = s0 * cam["z"][i], cam["x"][i]
    look = 0.42 if ph == H else 0.45  # наезжаем на лицо: оно выше середины
    cy = sh * look + (sh / 2 - sh * look) / cam["z"][i]
    fg = _warp(g, x + cam["dx"][i] / s, cy + cam["dy"][i] / s, s, W, ph)
    if ph == H:
        return fg
    bg = cv2.resize(_warp(g, x, sh / 2, 320 / sh, 180, 320), (90, 160), interpolation=cv2.INTER_AREA)
    bg = cv2.resize(cv2.GaussianBlur(bg, (0, 0), 6), (W, H), interpolation=cv2.INTER_CUBIC)
    bg = cv2.convertScaleAbs(bg, alpha=0.55)
    y = (H - ph) // 2
    bg[y:y + ph] = fg
    return bg


def _split_boxes(src: Path, segs: list, lay: dict, cfg: dict) -> tuple:
    """Стрим «вебка + экран»: сверху человек крупно, снизу экран. → (высота верха, окно вебки, окно экрана)."""
    _, th, gh = edit.split_geom(cfg)
    k = size(src)[0] / 1920
    bx, by, bw, bh = lay["cam"]
    cw = min(bw, bh * W / th)
    ch = cw * th / W
    x = edit._cam_x(src, segs[0][0], segs[-1][1], cfg, int(cw), lay["cam"])
    gw, g_h, gx, gy = edit.game_crop(lay, cfg, W / gh)
    return th, [round(v * k) for v in (x, by + max(0, (bh - ch) / 2), cw, ch)], [round(v * k) for v in (gx, gy, gw, g_h)]


def render(src: Path, rec: dict, cfg: dict, L: dict, out: Path, scan: Scan | None = None) -> Path:
    """rec: story, hook, caption, ws, lines, frame, punch, title_secs, question. Время — секунды файла src."""
    segs = [(round(a * FPS) / FPS, round(b * FPS) / FPS) for a, b in _segs(rec)]
    tl = to_out(segs)
    total = sum(b - a for a, b in segs)
    scan = scan or Scan(src, min(a for a, _ in segs), max(b for _, b in segs))
    mode = rec["frame"]["mode"]
    ws = [(star(x[0], cfg), a, b, x[1]) for x, a, b in on_timeline([((w[0], w[3]), w[1], w[2]) for w in rec["ws"]], tl)]
    join = tl[1][2] if rec.get("hook") and len(tl) > 1 else 0.0
    punch = next((s for _, s, _ in on_timeline([(0, rec["punch"], rec["punch"])], tl[1:] if join else tl)),
                 None) if rec.get("punch") else None
    if mode == "split":
        th, cam_box, scr = _split_boxes(src, segs, rec["frame"]["lay"], cfg)
        cap_y, top, col, cols = th, 230, 0, scan.w

        shown = [(a, b) for _, a, b in on_timeline([(0, x["start"], x["end"]) for x in rec.get("proof") or []], tl)]
        still = {"x": [scan.w / 2] * (round(total * FPS) + 1), "z": np.ones(round(total * FPS) + 1),
                 "dx": np.zeros(round(total * FPS) + 1), "dy": np.zeros(round(total * FPS) + 1)}

        def draw(g, i):
            if any(a <= i / FPS < b for a, b in shown):  # он говорит о том, что на экране, — показываем экран целиком
                return _frame(g, i, still, scan.w, scan.h, scan.h)
            one = lambda b, h: cv2.resize(g[b[1]:b[1] + b[3], b[0]:b[0] + b[2]], (W, h), interpolation=cv2.INTER_CUBIC)
            return np.vstack([one(cam_box, th), one(scr, H - th)])
    else:
        vw, vh = view(src, mode)
        cam = _path(src, scan, rec, tl, ws, total, L, punch)
        col = max(0, int(cam["x"].min() - vw / 2) - 8) // 2 * 2  # какие столбцы исходника вообще нужны
        cols = (min(scan.w, int(cam["x"].max() + vw / 2) + 8) - col) // 2 * 2
        cam["x"] = cam["x"] - col
        ph = min(H, vh * W / vw)
        y0 = (H - ph) / 2
        cap_y, top = (1340, 250) if y0 < 20 else (min(1400, y0 + ph - 170), max(190, y0 - 120))

        def draw(g, i):
            return _frame(g, i, cam, vw, vh, scan.h)
    cap_y = float(L.get("y") or cap_y)
    ev = [] if not L.get("subtitles", True) else two_langs(on_timeline([(x, float(x["start"]), float(x["end"]))
                                                                        for x in rec["lines"]], tl), cap_y) \
        if rec.get("lines") else captions(ws, L, cap_y, total)
    if L["title"] != "off":
        ev += title(rec["caption"], {**L, "title_size": rec.get("title_size") or L.get("title_size")}, 0.0,
                    min(total, float(rec.get("title_secs") or L.get("title_secs") or 4.0)), top)
    if rec.get("question"):
        ev += title(rec["question"], L, max(0.0, total - 2.0), total, 760)
    ass, err = out.with_suffix(".ass"), out.with_suffix(".err")
    _ass(ass, ev, L)
    fc = (f"[0:v]scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,eq=contrast=1.03:saturation=1.08,"
          f"unsharp=5:5:0.4:5:5:0,ass='{edit._esc(ass)}':fontsdir='{edit._esc(FONTS)}'[vf];"
          + _audio(segs, total, L, join, punch))
    with err.open("wb") as log_:
        p = subprocess.Popen([FF, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r",
                              str(FPS), "-i", "-", "-i", str(src), "-filter_complex", fc, "-map", "[vf]", "-map", "[ao]",
                              *_enc(total, cfg), "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                              "-t", f"{total:.3f}", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags",
                              "+faststart", "-map_metadata", "-1", str(out)], stdin=subprocess.PIPE, stderr=log_)
        try:
            i = 0
            for a, b, _ in tl:
                for g in _read(src, a, round((b - a) * FPS), col, cols):
                    f = draw(g, i)
                    q = i / FPS - join
                    if join and 0 <= q < 0.2 and L.get("sfx"):  # короткая светлая вспышка на стыке начала и истории
                        f = cv2.addWeighted(f, 1, np.full_like(f, 255), 0.55 * (1 - q / 0.2), 0)
                    p.stdin.write(f.data)
                    i += 1
            p.stdin.close()
        except OSError:
            pass  # ffmpeg упал — причина в файле ошибок
        finally:
            if p.stdin and not p.stdin.closed:
                try:
                    p.stdin.close()
                except OSError:
                    pass
            p.wait()
    text = err.read_text(encoding="utf-8", errors="replace")
    ass.unlink(missing_ok=True)
    err.unlink(missing_ok=True)
    if p.returncode or not out.exists():
        raise RuntimeError(f"монтаж не удался: {text[-400:]}")
    return out


def _audio(segs: list, total: float, L: dict, join: float, punch: float | None) -> str:
    n, fc = len(segs), []
    if n > 1:
        fc.append(f"[1:a]asplit={n}" + "".join(f"[i{i}]" for i in range(n)))
    for i, (a, b) in enumerate(segs):
        d = b - a
        fc.append(f"[{'i' + str(i) if n > 1 else '1:a'}]atrim={a:.4f}:{b:.4f},asetpts=PTS-STARTPTS,"
                  f"aformat=sample_rates=48000:channel_layouts=stereo,afade=t=in:d=0.012,"
                  f"afade=t=out:st={max(0, d - (.012 if i < n - 1 else .1)):.4f}:d={.012 if i < n - 1 else .1},apad=whole_dur={d:.4f}[s{i}]")
    fc.append("".join(f"[s{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1,highpass=f=70,"
              "acompressor=threshold=-20dB:ratio=2.5:attack=8:release=180:makeup=2[voice]")
    fx = []
    if L.get("sfx"):  # свои синтезированные звуки: тихий «вжух» на стыке начала и истории, мягкий удар на панчлайне
        if join:
            ms = int(max(0, join - 0.25) * 1000)
            fc.append(f"anoisesrc=d=0.5:c=pink:a=0.3:r=48000,highpass=f=500,afade=t=in:d=0.25,afade=t=out:st=0.25:d=0.25,"
                      f"aformat=channel_layouts=stereo,adelay={ms}|{ms}[x1]")
            fx.append("[x1]")
        if punch:
            ms = int(punch * 1000)
            fc.append(f"aevalsrc='0.35*sin(2*PI*(50+70*exp(-t*16))*t)*exp(-t*6)':d=0.7:s=48000,"
                      f"aformat=channel_layouts=stereo,adelay={ms}|{ms}[x2]")
            fx.append("[x2]")
    fc.append(f"[voice]{''.join(fx)}" + (f"amix=inputs={1 + len(fx)}:duration=first:normalize=0," if fx else "")
              + "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[ao]")
    return ";".join(fc)


def bleeped(main: Path, rec: dict, cfg: dict, out: Path) -> Path | None:
    """Версия для YouTube: мат запикан. Картинка копируется как есть. Мата нет — None (хватит одного файла)."""
    tl, pad = to_out(_segs(rec)), 0.05
    bad = [(max(0, a - pad), max(b, a + 0.3) + pad) for w, a, b in on_timeline(rec["bleep_words"], tl)
           if "*" in w or star(w, cfg) != w]
    if not bad:
        return None
    en = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in bad)
    d = duration(main)
    fc = (f"[0:a]volume='if({en},0,1)':eval=frame[v];sine=f=1000:r=48000:d={d:.2f},aformat=channel_layouts=stereo,"
          f"volume='if({en},0.22,0)':eval=frame[s];[v][s]amix=inputs=2:duration=first:normalize=0[a]")
    edit._run(["-i", str(main), "-filter_complex", fc, "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a",
               "192k", "-movflags", "+faststart", str(out)], "пик мата")
    log(f"   запикано мест: {len(bad)}")
    return out


def preview(out: Path, text: str = "this is how your subtitles look", names: list | None = None) -> Path:
    """Картинка со всеми стилями рядом — для вкладки «🎨 Стиль»."""
    names, shots = names or list(styles()), []
    for n in names:
        L = look({"look": {"style": n}})
        ws = [(w, i * 0.3, i * 0.3 + 0.28, w == "subtitles") for i, w in enumerate(text.split())]
        ev = captions(ws, L, 1180, 3) + title(f"style *{n}* title", L, 0, 3, 560)
        ass, png = out.with_name(f"{n}.ass"), out.with_name(f"{n}.png")
        _ass(ass, ev, L)
        edit._run(["-f", "lavfi", "-i", f"color=c=0x59616f:s={W}x{H}:r=30:d=3",
                   "-ss", "1.32", "-vf", f"ass='{edit._esc(ass)}':fontsdir='{edit._esc(FONTS)}',crop=1080:1000:0:460,scale=360:-1",
                   "-frames:v", "1", str(png)], "пример стиля")
        shots.append(cv2.imdecode(np.fromfile(png, np.uint8), 1))
        ass.unlink()
        png.unlink()
    cv2.imencode(".jpg", np.hstack(shots), [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tofile(out)
    return out
