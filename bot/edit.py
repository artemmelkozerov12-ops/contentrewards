"""Разбор куска видео: план истории (где начать и закончить, чтобы не резать фразу), лица, кто говорит, раскладка стрима.
Сам монтаж — в studio.py."""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from .media import FF
from .util import ROOT, log

W, H = 1080, 1920
SRC_W, SRC_H = 1920, 1080


# ---------- 1. план ----------
def _snap(t: float, words: list, start: bool) -> float:
    """Граница не должна резать слово: внутри слова → к его началу (для начала) или концу (для конца)."""
    for w, a, b in words:
        if a - 0.05 < t < b + 0.05:
            return max(0.0, a - 0.08) if start else b + 0.12
    return t


def sentences(words: list) -> list[tuple[float, float]]:
    """Предложения: (начало, конец). Граница — точка, вопрос, восклицание или долгая пауза."""
    out, first = [], 0
    for i, w in enumerate(words):
        last = i == len(words) - 1
        if last or re.search(r"[.!?][\"')]*$", w[0]) or words[i + 1][1] - w[2] > 0.8:
            out.append((words[first][1], w[2]))
            first = i + 1
    return out


def whole(a: float, b: float, words: list, dur: float, lo: float, hi: float, tail: float) -> tuple[float, float]:
    """Отрезок a..b → законченная история: внутри предложения не начинаем и не кончаем НИКОГДА. Короче lo — добираем
    соседние предложения (сначала то, что было раньше: завязка важнее). После последнего слова — до tail секунд
    реакции, но так, чтобы не зацепить следующую фразу."""
    ss = sentences(words)
    if not ss:
        return a, b
    stop = dur
    if len(ss) > 2:  # кусок вырезан из середины речи: первое и последнее предложение могут быть обрывками
        if ss[-1][1] > dur - 1 and not re.search(r"[.!?]", words[-1][0]):
            stop = ss.pop()[0]
        if ss[0][0] < 0.5 and a > 2:
            ss.pop(0)
    n = len(ss)
    i = next((k for k in range(n) if ss[k][1] > a), n - 1)  # предложение, в которое попало начало (или следующее)
    if i + 1 < n and ss[i][0] < a - 0.1 and ss[i + 1][0] - a < (a - ss[i][0]) * 0.6:
        i += 1  # до следующего намного ближе
    j = next((k for k in range(n - 1, -1, -1) if ss[k][0] < b), 0)  # предложение, в котором конец (или прошлое)
    inside = ss[j][1] > b + 0.1
    if inside and j > i and (b - ss[j - 1][1] < (ss[j][1] - b) * 1.5 or ss[j][1] - ss[i][0] > hi):
        j -= 1
    j = max(i, j)
    while ss[j][1] - ss[i][0] < lo:
        if i > 0 and ss[j][1] - ss[i - 1][0] <= hi and ss[i][0] - ss[i - 1][1] < 3:
            i -= 1
        elif j + 1 < n and ss[j + 1][1] - ss[i][0] <= hi and ss[j + 1][0] - ss[j][1] < 3:
            j += 1
        else:
            break
    prev, nxt = (ss[i - 1][1] if i else 0.0), (ss[j + 1][0] if j + 1 < n else stop)
    a = max(prev, 0.0, min(ss[i][0] - 0.1, max(a, ss[i][0] - 3)))  # до 3 с картинки без слов в начале — если так задумано
    b = max(ss[j][1], min(nxt - 0.06, dur, max(ss[j][1] + 0.35, min(b, ss[j][1] + tail))))
    return a, b


FILLER = re.compile(r"^(?:(?:thank you|thanks|okay|ok|all ?right|um+|uh+|hi|hello)(?: (?:so much|guys|everybody|everyone))?\b ?)+")


def skip_filler(a: float, b: float, words: list, lo: float) -> float:
    """Начало без «thank you», «okay», «um»: ролик открывается первым словом по делу (если он не станет слишком коротким)."""
    head = [w for w in words if a - 0.05 <= w[1] < b][:14]
    text, starts = "", {}
    for w in head:
        starts[len(text)] = w[1]
        text += re.sub(r"[^a-z' ]", "", w[0].lower()) + " "
    m = FILLER.match(text)
    t = starts.get(m.end()) if m else None
    return max(a, t - 0.1) if t is not None and b - t >= lo else a


def plan(d: dict, words: list, cfg: dict, dur: float) -> dict | None:
    """Ответ Gemini → точные границы ролика в секундах куска: {story, hook, zoom_src}. Не вышло — None."""
    e = cfg["edit"]
    hi = float(d.get("_max") or e["max_video"])
    # слабая модель иногда ставит время за пределами куска — такие отрезки выкидываем
    story = sorted((max(0.0, float(s["start"])), min(dur, float(s["end"]))) for s in d.get("story") or [])
    story = [(a, b) for a, b in story if b - a > 0.8]
    if not story:
        return None
    merged = [list(story[0])]
    for a, b in story[1:]:
        if a <= merged[-1][1] + 0.4:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged[-1][1], a = _snap(merged[-1][1], words, False), _snap(a, words, True)
            merged.append([a, b])
    su, pu = float(d.get("setup_at") or 0), float(d.get("punch_at") or 0)  # завязка и развязка обязаны попасть в ролик
    if 0 < su < merged[0][0]:
        merged[0][0] = su
    if merged[-1][1] < pu + 0.8 < dur:
        merged[-1][1] = pu + 1.0
    gaps = sum(q[0] - p[1] for p, q in zip(merged, merged[1:]))
    a, b = whole(merged[0][0], merged[-1][1], words, dur, float(e["min_video"]) + gaps, hi + gaps, float(e["reaction"]))
    a = skip_filler(a, b, words, float(e["min_video"]) * 0.75 + gaps)
    if a >= merged[0][1] or b <= merged[-1][0]:
        return None
    merged[0][0], merged[-1][1] = a, b
    total = sum(y - x for x, y in merged)
    if total < e["min_video"] * 0.75 or total > hi:
        log(f"   ⏭ история {total:.0f} с — не подходит по длине")
        return None
    hs, he = float(d["hook"]["start"]), float(d["hook"]["end"])
    if not 1.0 <= he - hs <= 4.0 or he < a or hs > b:
        z = min(max(float(d.get("zoom_at") or b - 1.5), a + 1.2), b - 1.0)
        hs, he = z - 1.2, z + 1.0
    return {"hook": (max(a, _snap(hs, words, True)), min(b, _snap(he, words, False))), "story": [tuple(x) for x in merged],
            "zoom_src": float(d.get("zoom_at") or 0)}


# ---------- 2. кроп по лицам ----------
_det = []


def _detectors():
    if not _det:
        import cv2

        tmp = Path(tempfile.gettempdir())  # OpenCV не открывает пути с кириллицей — модели во временную папку
        for name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
            dst = tmp / f"kcb_{name}"
            if not dst.exists():
                shutil.copy(Path(cv2.__file__).parent / "data" / name, dst)
            _det.append(cv2.CascadeClassifier(str(dst)))
    return _det


_yn = []


def _yunet():
    """Детектор лиц YuNet (OpenCV, модель assets/models — проверена по хешу 04.12): точнее Haar, видит профиль,
    даёт точку носа. Нет модели — None (тогда старый Haar)."""
    if not _yn:
        import cv2

        src = ROOT / "assets" / "models" / "face_detection_yunet_2023mar.onnx"
        try:
            dst = Path(tempfile.gettempdir()) / "kcb_yunet.onnx"  # OpenCV не открывает пути с кириллицей
            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                shutil.copy(src, dst)
            _yn.append(cv2.FaceDetectorYN.create(str(dst), "", (960, 540), 0.6, 0.3, 50))
        except Exception as e:
            log(f"   YuNet не загрузился ({type(e).__name__}) — Haar")
            _yn.append(None)
    return _yn[0]


def _faces(g, sx: float) -> list[tuple[float, float]]:
    """Лица на кадре → [(x носа, ширина лица)] в координатах исходного кадра (× sx). g — BGR (YuNet) или серый (Haar)."""
    import cv2

    if g.ndim == 3:
        yn = _yunet()
        if yn is not None:
            yn.setInputSize((g.shape[1], g.shape[0]))
            _, f = yn.detect(g)
            return [] if f is None else [(float(r[8]) * sx, float(r[2]) * sx) for r in f]
        g = cv2.cvtColor(g, cv2.COLOR_BGR2GRAY)
    front, profile = _detectors()
    out = []
    for (x, y, w, h) in front.detectMultiScale(g, 1.1, 5, minSize=(40, 40)):
        out.append(((x + w / 2) * sx, w * sx))
    for (x, y, w, h) in profile.detectMultiScale(g, 1.1, 5, minSize=(40, 40)):
        out.append(((x + w / 2) * sx, w * sx))
    for (x, y, w, h) in profile.detectMultiScale(cv2.flip(g, 1), 1.1, 5, minSize=(40, 40)):
        out.append(((g.shape[1] - x - w / 2) * sx, w * sx))
    return out


def _frames(path: Path, a: float | None, b: float | None, fps: float, w: int, h: int):
    cmd = [FF, "-v", "error"] + (["-ss", f"{a:.2f}", "-t", f"{b - a:.2f}"] if a is not None else []) + \
        ["-i", str(path), "-vf", f"fps={fps},scale={w}:{h}", "-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    fr = np.frombuffer(raw, dtype=np.uint8)
    return fr[: len(fr) // (w * h * 3) * w * h * 3].reshape(-1, h, w, 3)


def _faces_lm(g) -> list[tuple]:
    """YuNet: [(x носа, ширина лица, x0, y0, x1, y1 рта)] в пикселях кадра g (BGR)."""
    yn = _yunet()
    if yn is None or g.ndim != 3:
        return []
    yn.setInputSize((g.shape[1], g.shape[0]))
    _, f = yn.detect(g)
    out = []
    for r in f if f is not None else []:
        mx0, mx1 = min(r[10], r[12]), max(r[10], r[12])
        my = (r[11] + r[13]) / 2
        pw = max(6.0, (mx1 - mx0) * 0.35)
        out.append((float(r[8]), float(r[2]), mx0 - pw, my - r[3] * 0.12, mx1 + pw, my + r[3] * 0.18))
    return out


def _talker(frames, sx: float, fps: float, marks: list | None = None) -> list[float | None]:
    """Кто сейчас говорит/орёт: у каждого лица меряем, как двигается рот (кадр к кадру), сглаживаем ~1 с и берём
    самого «говорящего», если он явно активнее остальных. → x носа (1920) на каждый кадр или None (непонятно)."""
    import cv2

    tracks: list[dict] = []  # {x, last, energy: {кадр: e}, prev: патч рта}
    n = len(frames)
    for i, g in enumerate(frames):
        gray = cv2.cvtColor(g, cv2.COLOR_BGR2GRAY)
        for who, x, w, x0, y0, x1, y1 in (marks[i] if marks else [(None, *f) for f in _faces_lm(g)]):
            if w < 28:
                continue
            x0, y0 = int(max(0, x0)), int(max(0, y0))
            x1, y1 = int(min(gray.shape[1], x1)), int(min(gray.shape[0], y1))
            if x1 - x0 < 4 or y1 - y0 < 3:
                continue
            patch = cv2.resize(gray[y0:y1, x0:x1], (24, 12)).astype(np.float32)
            patch = (patch - patch.mean()) / (patch.std() + 6)
            if who is not None:  # лица узнаны: дорожка — это человек
                tr = next((t for t in tracks if t["who"] == who), None)
            else:
                tr = min((t for t in tracks if abs(t["x"] - x) < max(40, w * 0.8) and i - t["last"] <= 3),
                         key=lambda t: abs(t["x"] - x), default=None)
            if tr is None:
                tr = {"x": x, "last": i, "energy": {}, "prev": None, "pos": {}, "w": w, "ws": [], "who": who}
                tracks.append(tr)
            if tr["prev"] is not None and i - tr["last"] == 1:
                tr["energy"][i] = float(np.abs(patch - tr["prev"]).mean())
            tr["x"], tr["last"], tr["prev"], tr["pos"][i], tr["w"] = x, i, patch, x, max(tr["w"], w)
            tr["ws"].append(w)
    # короткий всплеск — это смех или рука у лица: на другого переходим, если он активнее нынешнего 1,5 с подряд
    for t in tracks:
        t["mw"] = float(np.median(t["ws"]))
    out: list[float | None] = [None] * n
    k, need = max(3, int(fps)), max(3, round(1.5 * fps))
    cur, rival, streak = None, None, 0
    # главный — кто дольше и крупнее всех в кадре (портрет на стене губами не шевелит); ему фора: на другого уходим,
    # только если тот явно говорит
    live = [float(np.median(list(t["energy"].values()) or [0])) for t in tracks]
    norm = float(np.median([e for e in live if e] or [1]))
    power = [len(t["pos"]) * t["mw"] ** 2 * min(1.0, e / norm) for t, e in zip(tracks, live)]
    main = int(np.argmax(power)) if power else None
    for i in range(n):
        sc = {}
        for q, t in enumerate(tracks):
            e = [t["energy"][j] for j in range(max(0, i - k), min(n, i + k + 1)) if j in t["energy"]]
            if len(e) >= k // 2:
                sc[q] = float(np.mean(e)) * t["mw"] ** 0.5 * (1.4 if q == main else 1)  # крупное лицо важнее фона
        if cur is not None and cur not in sc and tracks[cur]["who"] is None:  # лицо потерялось на миг (рука, поворот) — ищем его же рядом
            last = tracks[cur]["x"]
            same = [q for q in sc if abs(tracks[q]["pos"].get(i, 1e9) - last) < tracks[cur]["w"] * 1.5]
            if same:
                cur, streak = min(same, key=lambda q: abs(tracks[q]["pos"][i] - last)), 0
        near = [f for f in tracks[main]["pos"] if abs(f - i) <= 2 * fps] if main is not None else []
        if near and cur is not None and cur != main and main not in sc and cur not in sc:
            cur = main
        if not sc or (cur == main and near and main not in sc):  # отвернулся или закрыли рукой — ждём его на месте
            if cur is not None and cur == main and near:
                out[i] = tracks[main]["pos"][min(near, key=lambda f: abs(f - i))] * sx
            continue
        best = max(sc, key=sc.get)
        if cur is None:
            cur = best
        elif best != cur and sc[best] > sc.get(cur, 0.0) * 1.35:
            streak = streak + 1 if best == rival else 1
            rival = best
            if streak >= need:
                cur, streak = best, 0
        else:
            streak = 0
        if cur in sc:
            pos = tracks[cur]["pos"]
            out[i] = pos[min(pos, key=lambda f: abs(f - i))] * sx
    return out


# ---------- общее ----------
def _run(args: list[str], what: str) -> None:
    r = subprocess.run([FF, "-nostdin", "-v", "error", "-y"] + args, capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise RuntimeError(f"ffmpeg ({what}): {r.stderr[-1500:]}")


def _esc(p: Path) -> str:
    return str(p).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


POP = "{\\fad(100,0)\\t(0,220,\\fscx110\\fscy110)\\t(220,450,\\fscx100\\fscy100)}"  # надпись «выпрыгивает»


SUBPOP = r"{\fscx118\fscy118\t(0,90,\fscx100\fscy100)}"  # слово чуть «выпрыгивает» в момент, когда его говорят


# ---------- 2. основной монтаж ----------


def split_geom(cfg: dict) -> tuple[int, int, int]:
    """«Вебка + игра» (образец автора 04.12): две половины на весь кадр, без размытых полос и пятен —
    сверху вебка крупно, снизу центр экрана (прицел/рулетка). → (y верха, высота вебки, высота игры)."""
    th = int(cfg["edit"].get("split_cam_h", 900))
    return 0, th, H - th


def _cam_x(src: Path, s: float, t: float, cfg: dict, cw: int, box: list | None = None) -> int:
    """x кропа внутри окошка вебки: чтобы люди были в центре половинки с вебкой."""
    bx, by, bw, bh = box or cfg["edit"].get("cam_box", [0, 0, 625, 351])
    xs = []
    try:
        for g in _frames(src, s, t, max(0.3, 3 / max(t - s, 1.0)), 960, 540):
            xs += [x for x, w in _faces(g, 2.0) if bx <= x <= bx + bw and w >= 20]
    except Exception:
        pass
    cx = float(np.median(xs)) if xs else bx + bw / 2
    return int(min(max(bx, cx - cw / 2), bx + bw - cw))


_layouts: dict[tuple, dict | None] = {}


def _line_v(st, x: int, y0: int, y1: int) -> float:
    """Доля строк y0..y1, где в столбце x (±1) есть неподвижная граница."""
    y0, y1 = max(0, y0), min(st.shape[0], y1)
    if y1 - y0 < 5 or not 1 <= x < st.shape[1] - 1:
        return 0.0
    return float(st[y0:y1, x - 1:x + 2].max(axis=1).mean())


def _line_h(st, y: int, x0: int, x1: int) -> float:
    x0, x1 = max(0, x0), min(st.shape[1], x1)
    if x1 - x0 < 5 or not 1 <= y < st.shape[0] - 1:
        return 0.0
    return float(st[y - 1:y + 2, x0:x1].max(axis=0).mean())


def _pane(st, cx: int, cy: int, need: float = 0.6) -> list[int]:
    """Окно (панель) раскладки стрима вокруг точки: ищем ближайшие неподвижные рамки во все 4 стороны.
    Граница засчитывается, только если тянется ≥ need длины стороны (край стола/телевизора в камере — нет).
    → [x0, y0, x1, y1] в пикселях карты st (960x540)."""
    h, w = st.shape
    box = [cx - 50, cy - 50, cx + 50, cy + 50]  # сначала — рамки, проходящие рядом с точкой
    for _ in range(4):  # уточняем: длина сторон зависит от найденного окна
        x0, y0, x1, y1 = box
        nx0 = next((x for x in range(cx - 20, 0, -1) if _line_v(st, x, y0, y1) >= need), 0)
        nx1 = next((x for x in range(cx + 20, w - 1) if _line_v(st, x, y0, y1) >= need), w - 1)
        ny0 = next((y for y in range(cy - 20, 0, -1) if _line_h(st, y, nx0, nx1) >= need), 0)
        ny1 = next((y for y in range(cy + 20, h - 1) if _line_h(st, y, nx0, nx1) >= need), h - 1)
        nb = [nx0, ny0, nx1, ny1]
        if nb == box:
            break
        box = nb
    return box


def layout(src: Path, a: float, b: float) -> dict | None:
    """Где на стриме окошко вебки и где игра (раскладки у стримов разные: вебка слева сверху, справа снизу в рамке…).
    Ищем лица (YuNet) → окно вокруг них по неподвижным рамкам; игра — самое «живое» окно вне вебки.
    → {"cam": [x, y, w, h], "game": [x, y, w, h]} в пикселях 1920x1080, или None (обычная камера на комнату)."""
    key = (str(src), round(a), round(b))
    if key in _layouts:
        return _layouts[key]
    import cv2

    res = None
    try:
        fr = _frames(src, a, b, max(0.5, 12 / max(b - a, 1.0)), 960, 540)[:16]
        if len(fr) >= 4:
            gray = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in fr]
            ed = np.mean([cv2.Canny(g, 40, 120) > 0 for g in gray], axis=0)
            st = ed >= 0.5  # границы, которые стоят на месте почти во всех кадрах (рамки окон раскладки)
            mot = np.mean([cv2.absdiff(gray[i], gray[i - 1]) for i in range(1, len(gray))], axis=0)
            yn = _yunet()
            pts = []
            if yn is not None:
                yn.setInputSize((960, 540))
                for f in fr:
                    _, ff = yn.detect(f)
                    pts += [(float(r[0] + r[2] / 2), float(r[1] + r[3] / 2)) for r in (ff if ff is not None else [])
                            if r[2] >= 14]
            cams: dict[tuple, int] = {}  # окно вебки → сколько раз в нём нашлось лицо (вебок бывает две)
            for fx, fy in pts:
                bx = tuple(_pane(st, int(fx), int(fy)))
                x0, y0, x1, y1 = bx
                area = (x1 - x0) * (y1 - y0) / (960 * 540)
                if 0.04 <= area <= 0.45 and x1 - x0 >= 120 and y1 - y0 >= 90:
                    def inter(k):
                        iw = min(k[2], bx[2]) - max(k[0], bx[0])
                        ih = min(k[3], bx[3]) - max(k[1], bx[1])
                        small = min((k[2] - k[0]) * (k[3] - k[1]), (x1 - x0) * (y1 - y0))
                        return max(0, iw) * max(0, ih) / max(1, small)
                    same = next((k for k in cams if inter(k) >= 0.5), None)  # то же окно (внутренняя линия сбила)
                    if same is None:
                        cams[bx] = 1
                    else:
                        big = max(same, bx, key=lambda k: (k[2] - k[0]) * (k[3] - k[1]))
                        cams[big] = cams.pop(same) + 1
            cams = {k: v for k, v in cams.items() if v >= max(2, len(fr) // 4)}
            if cams:
                order = sorted(cams, key=lambda k: -cams[k])
                m = mot.copy()
                for x0, y0, x1, y1 in order:
                    m[max(0, y0 - 4):y1 + 4, max(0, x0 - 4):x1 + 4] = -1
                best = None  # окно игры: самое большое «живое» окно раскладки вне вебок
                for sy in range(40, 540, 60):
                    for sx in range(40, 960, 60):
                        if m[sy, sx] < 0:
                            continue
                        g = _pane(st, sx, sy)
                        ga = (g[2] - g[0]) * (g[3] - g[1]) / (960 * 540)
                        if not 0.12 <= ga <= 0.9:
                            continue
                        sub = m[g[1]:g[3], g[0]:g[2]]
                        mv = float(sub[sub >= 0].mean()) if (sub >= 0).any() else 0.0
                        if best is None or ga * min(1.0, mv / 3) > best[0]:
                            best = (ga * min(1.0, mv / 3), g)
                g0, g1, g2, g3 = best[1] if best else (0, 0, 959, 539)  # нет отдельного окна — игра на весь экран
                # внутрь на 6 px (×2): без цветной рамки окна
                cl = [[x0 * 2 + 12, y0 * 2 + 12, (x1 - x0) * 2 - 24, (y1 - y0) * 2 - 24] for x0, y0, x1, y1 in order]
                res = {"cam": cl[0], "cams": cl, "game": [g0 * 2, g1 * 2, (g2 - g0) * 2, (g3 - g1) * 2]}
    except Exception as e:
        log(f"   раскладка стрима: {type(e).__name__}: {e}")
    _layouts[key] = res
    return res


def game_crop(lay: dict | None, cfg: dict, gw_ratio: float) -> tuple[int, int, int, int]:
    """Кроп игры для нижней половины (пропорция gw_ratio = ширина/высота): в окне игры, мимо вебки."""
    bx, by, bw, bh = (lay or {}).get("cam") or cfg["edit"].get("cam_box", [0, 0, 625, 351])
    gx, gy, gw, gh = (lay or {}).get("game") or [0, 0, SRC_W, SRC_H]
    if gw * gh < 0.4 * SRC_W * SRC_H:  # нашлось лишь маленькое окошко (список цен, чат) — берём весь экран
        gx, gy, gw, gh = 0, 0, SRC_W, SRC_H
    ch = gh
    cw = int(round(ch * gw_ratio / 2) * 2)
    if cw > gw:  # окно игры узкое — по ширине
        cw = gw - gw % 2
        ch = int(round(cw / gw_ratio / 2) * 2)
    x = gx + (gw - cw) * float(cfg["edit"].get("game_x", 0.5))
    y = gy + (gh - ch) / 2
    for bx, by, bw, bh in (lay or {}).get("cams") or [[bx, by, bw, bh]]:  # все вебки (их бывает две)
        bx, by, bw, bh = bx - 14, by - 14, bw + 28, bh + 28  # с рамкой окна
        if x < bx + bw and x + cw > bx and y < by + bh and y + ch > by:  # вебка поверх кропа — сдвигаем вбок
            right, left = bx + bw, bx - cw
            x = right if right + cw <= max(gx + gw, SRC_W) else max(0, left)
    x = int(min(max(0, x), SRC_W - cw))
    y = int(min(max(0, y), SRC_H - ch))
    return cw, ch, x, y


def loud_peak(src: Path, a: float, b: float) -> tuple[float, float]:
    """Самое громкое место (окно 0,5 с) в a..b. → (секунда, дБ)."""
    raw = subprocess.run([FF, "-v", "error", "-ss", f"{max(0.0, a):.2f}", "-t", f"{max(0.5, b - a):.2f}", "-i", str(src),
                          "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], capture_output=True).stdout
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    n = len(x) // 400
    if n < 2:
        return a, -99.0
    rms = np.sqrt((x[: n * 400].reshape(n, 400) ** 2).mean(axis=1) + 1)
    win = np.convolve(rms, np.ones(10) / 10, mode="same")  # 0,5 с
    i = int(np.argmax(win))
    return max(0.0, a) + i * 0.05, float(20 * np.log10(win[i] + 1))


SUB_COLORS = {  # ASS: &H00BBGGRR
    "pink": ("&H00C86BFF&", "🩷 Розовые"), "purple": ("&H00FF6CB4&", "💜 Фиолетовые"),
    "yellow": ("&H0000E6FF&", "💛 Жёлтые"), "blue": ("&H00FFD24F&", "🩵 Голубые"),
    "green": ("&H004FFF7C&", "💚 Зелёные"), "classic": ("", "🤍 Белые + жёлтые"),
}


def split_top(cfg: dict) -> int:
    """y стыка вебки и игры (там надпись-заголовок)."""
    y0, th, _ = split_geom(cfg)
    return y0 + th


def curse_words(d: dict) -> list[tuple[str, float, float]]:
    """Мат, который Gemini услышала сама (Whisper пропускает многое), → «слова» со звёздочкой — их тоже пикаем."""
    out = []
    for x in d.get("curses") or []:
        try:
            a, b = float(x["start"]), float(x["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= a < b and b - a <= 2.5:
            out.append(("*", round(a - 0.1, 2), round(b + 0.1, 2)))
    return out


# ---------- 3. баннер посередине ----------


def proxy(src: Path, out: Path, secs: float = 0, h: int = 360) -> Path:
    """Лёгкая копия для Gemini (360p, ~3 МБ на минуту). h=854 — готовый вертикальный ролик: чтобы читались субтитры."""
    _run([*(["-t", str(secs)] if secs else []), "-i", str(src), "-vf", f"scale=-2:{h},fps=10", "-c:v", "libx264", "-preset", "veryfast", "-crf", "32",
          "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(out)], "превью для Gemini")
    return out
