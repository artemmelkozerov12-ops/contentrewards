"""Футаж папкой: footage/<slug>/ на диске. Видео можно положить руками или скачать по ссылке Dropbox.
Ссылка на папку — секрет (в ней ключ доступа): она живёт в .env и никогда не попадает в журнал и в state.json."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
import numpy as np

from . import media, moments, transcribe
from .media import FF
from .util import ROOT, log

VIDEO = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
SPARE = 3 * 1024 ** 3  # столько места на диске оставляем свободным


def folder(camp: dict) -> Path:
    return ROOT / "footage" / camp["slug"]


def files(camp: dict) -> list[Path]:
    return sorted(p for p in folder(camp).rglob("*") if p.suffix.lower() in VIDEO) if folder(camp).exists() else []


def is_dropbox(url: str) -> bool:
    u = urlsplit(url)
    return u.scheme == "https" and (u.hostname or "") in ("dropbox.com", "www.dropbox.com")


def env_name(key: str) -> str:
    return "FOOTAGE_" + re.sub(r"\W", "_", key).upper()


def remember(st, key: str, urls: list[str]) -> str:
    """Запомнить ссылки на видео кампании или одного ролика. Лежат в памяти бота (в облаке она зашифрована) и в окружении —
    поэтому util.redact вырезает их из журнала. В Gemini ссылки не попадают."""
    name = env_name(key)
    old = st.d["links"].get(name, "").split()
    st.d["links"][name] = os.environ[name] = " ".join(dict.fromkeys(old + urls))
    return name


def load_links(st) -> None:
    """При запуске: ссылки из памяти — в окружение, а ссылки кампаний из .env — в память (чтобы переехали в облако)."""
    for k, v in os.environ.items():
        if k.startswith("FOOTAGE_") and v.strip():
            st.d["links"].setdefault(k, v.strip())
    for k, v in st.d["links"].items():
        os.environ.setdefault(k, v)


def ensure(camp: dict, say=log) -> None:
    """Если видео кампании на диске нет, а ссылка известна — скачать."""
    urls = (os.getenv((camp.get("sources") or {}).get("footage_env") or "", "") or os.getenv(env_name(camp["slug"]), "")).split()
    if urls and not files(camp):
        from . import source

        say("⬇️ Скачиваю футаж кампании — это может занять много времени…")
        for u in urls:
            source.download(u, camp)
        say(f"✅ Видео скачано: {len(files(camp))}")


def fetch(url: str, camp: dict) -> int:
    """Скачать общую папку (придёт архивом) или один файл. → сколько видео теперь в папке кампании."""
    if not is_dropbox(url):
        raise RuntimeError("это не ссылка Dropbox")
    u = urlsplit(url)
    q = urlencode({**dict(parse_qsl(u.query)), "dl": "1"})
    d = folder(camp)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "download.part"
    try:
        with httpx.stream("GET", urlunsplit((u.scheme, u.netloc, u.path, q, "")), follow_redirects=True,
                          timeout=120) as r:
            kind = r.headers.get("content-type", "")
            if r.status_code != 200 or "html" in kind:
                raise RuntimeError(f"Dropbox не отдал файлы (код {r.status_code}): ссылка устарела, нужен вход или папка "
                                   f"слишком большая. Скачай её в браузере и положи видео в footage/{camp['slug']}/")
            if int(r.headers.get("content-length") or 0) > shutil.disk_usage(d).free - SPARE:
                raise RuntimeError("на диске не хватит места для этой папки")
            m = re.search(r"filename\*=UTF-8''([^;]+)", r.headers.get("content-disposition", ""))
            name = Path(unquote(m.group(1)) if m else Path(u.path).name).name
            got = 0
            with tmp.open("wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
                    got += len(chunk)
                    if got % (200 << 20) < len(chunk) and shutil.disk_usage(d).free < SPARE:
                        raise RuntimeError("на диске кончается место — скачивание остановлено")
        if zipfile.is_zipfile(tmp):
            _unzip(tmp, d)
        elif Path(name).suffix.lower() in VIDEO:
            tmp.replace(d / name)
    except httpx.HTTPError as e:  # в тексте ошибки была бы ссылка с ключом — показываем только вид ошибки
        raise RuntimeError(f"Dropbox: {type(e).__name__}") from None
    finally:
        tmp.unlink(missing_ok=True)
    return len(files(camp))


def _unzip(z: Path, d: Path) -> None:
    """Достаём только видео и только внутрь своей папки."""
    with zipfile.ZipFile(z) as f:
        vids = [i for i in f.infolist() if not i.is_dir() and Path(i.filename).suffix.lower() in VIDEO
                and not Path(i.filename).name.startswith("._")]
        if sum(i.file_size for i in vids) > shutil.disk_usage(d).free - SPARE:
            raise RuntimeError("на диске не хватит места, чтобы распаковать видео")
        for i in vids:
            f.extract(i, d)  # zipfile сам убирает «..» и абсолютные пути


def size(path: Path) -> tuple[int, int]:
    """Ширина и высота картинки (с учётом поворота телефона)."""
    err = subprocess.run([FF, "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace").stderr
    m = re.search(r"Video:.*?\b(\d{3,5})x(\d{3,5})\b", err)
    w, h = (int(m.group(1)), int(m.group(2))) if m else (1920, 1080)
    return (h, w) if re.search(r"rotation of -?(90|270)", err) else (w, h)


def vods(camp: dict) -> list[dict]:
    out = []
    for p in files(camp):
        try:
            out.append(vod(p))
        except RuntimeError as e:
            log(f"   {p.name}: {e}")
    return out


def vod(p: Path) -> dict:
    """Видеофайл на диске → «запись», с которой работает бот."""
    rel = p.relative_to(ROOT).as_posix()
    key = re.sub(r"[^a-zA-Z0-9]+", "-", p.stem).strip("-")[:30] + "-" + hashlib.sha1(rel.encode()).hexdigest()[:6]
    return {"kind": "folder", "key": key, "path": rel, "title": p.stem, "duration": media.duration(p), "height": size(p)[1]}


def candidates(vod: dict, cfg: dict) -> list[dict]:
    """Короткое видео смотрим целиком. В длинном ищем места, где звучат ключевые слова кампании и где громко."""
    d, win = vod["duration"], float(cfg["moments"]["window"])
    if d <= win * 4:
        n = max(1, int(-(-d // win)))
        return [{"a": i * d / n, "b": (i + 1) * d / n, "source": "всё видео", "signal": ""} for i in range(n)]
    path, spoken = ROOT / vod["path"], []
    keys = [k.lower() for k in cfg.get("_keywords") or []]
    if keys:
        rx = re.compile(r"\b(" + "|".join(map(re.escape, keys)) + r")\b")
        t = 0.0
        while t < d:  # речь по 10 минут, чтобы не держать весь стрим в памяти
            ws = transcribe.words(path, cfg, "fast", t, min(d, t + 600))
            text, at = "", []
            for w, a, _ in ws:
                at.append((len(text), a))
                text += w.lower() + " "
            for m in rx.finditer(text):
                a = max(x for pos, x in at if pos <= m.start())
                spoken.append({"start": a, "end": a + 5, "views": 5})
            t += 600
    n = int(d // 10) + 1
    return moments.candidates(vod, spoken, media.loudness_track(str(path)), np.zeros(n, np.float32),
                              np.zeros(n, np.float32), cfg)


def cut(vod: dict, a: float, b: float, out: Path) -> Path:
    """Кусок a..b в настоящем качестве (до 1440p). Вертикальное видео остаётся вертикальным, сверхширокое — до 16:9."""
    p = ROOT / vod["path"]
    w, h = size(p)
    fit = "scale='min(1440,iw)':-2" if h > w else "crop='min(iw,trunc(ih*8/9)*2)':ih,scale=-2:'min(1440,ih)'"
    info = subprocess.run([FF, "-hide_banner", "-i", str(p)], capture_output=True, text=True, errors="replace").stderr
    quiet = [] if "Audio:" in info else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]  # видео без звука
    r = subprocess.run([FF, "-nostdin", "-v", "error", "-y", "-ss", f"{a:.3f}", "-i", str(p), *quiet, "-t", f"{b - a:.3f}",
                        "-map", "0:v:0", "-map", "1:a:0" if quiet else "0:a:0", "-vf", f"{fit}:flags=lanczos,setsar=1,fps=30",
                        *media.piece(), str(out)], capture_output=True, text=True, errors="replace", timeout=1800)
    if r.returncode or not out.exists():
        raise RuntimeError(f"не вырезал кусок: {r.stderr[-300:]}")
    return out
