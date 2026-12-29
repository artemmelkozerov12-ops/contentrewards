"""Источники футажа кампании: папка с видео (Dropbox или файлы на диске), YouTube, Kick. Единый вид «записи»:
{kind, key (строка без двоеточий), title, duration, height (настоящее качество, узнаём при скачивании), …}.
YouTube лучше: там 1080p/4K, а у Kick часто 720p и крошечное окно вебки."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

from . import footage, kick, media, moments, tg
from .media import FF
from .util import ROOT, Http, log

# deno нужен yt-dlp, чтобы получать с YouTube все качества; он ставится в папку окружения Python
os.environ["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])


def _ffdir() -> str:
    """yt-dlp ищет файл именно с именем ffmpeg(.exe): у ffmpeg из imageio имя длинное — кладём копию."""
    import tempfile

    if Path(FF).stem == "ffmpeg":
        return str(Path(FF).parent)
    d = Path(tempfile.gettempdir()) / "crb_ffmpeg"
    exe = d / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not exe.exists() or exe.stat().st_size != Path(FF).stat().st_size:
        d.mkdir(exist_ok=True)
        shutil.copy(FF, exe)
    if str(d) not in os.environ["PATH"]:  # проверка «есть ли ffmpeg» в yt-dlp смотрит только PATH
        os.environ["PATH"] = str(d) + os.pathsep + os.environ["PATH"]
    return str(d)


def ytdl_opts(**extra) -> dict:
    return {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "ffmpeg_location": _ffdir(),
            **extra}


def _yt(opts: dict, url: str, download: bool) -> tuple[dict, object]:
    import yt_dlp

    y = yt_dlp.YoutubeDL(ytdl_opts(**opts))
    return y.extract_info(url, download=download), y


def kick_slug(camp: dict) -> str:
    m = re.search(r"kick\.com/([\w-]+)", (camp.get("sources") or {}).get("kick") or "")
    return m.group(1) if m else ""


def vods(camp: dict, cfg: dict) -> list[dict]:
    """Записи кампании в порядке config.yaml → sources.order (сначала самое качественное)."""
    s = cfg["sources"]
    lists = {"folder": footage.vods(camp), "youtube": [], "kick": []}
    for url in (camp.get("sources") or {}).get("youtube") or []:
        lists["youtube"] += _yt_list(url, s)
    slug = kick_slug(camp)
    if slug:
        try:
            for v in kick.vods(Http(cfg), slug)[: s["per_channel"]]:
                lists["kick"].append({**v, "kind": "kick", "key": f"kick_{v['id']}"})
        except Exception as e:
            log(f"   Kick недоступен: {type(e).__name__}")
    return [v for k in s["order"] for v in lists.get(k, [])]


def _yt_list(url: str, s: dict) -> list[dict]:
    """Канал YouTube → последние видео и записи стримов; ссылка на одно видео → оно само."""
    out = []
    pages = [url] if "watch?v=" in url or "youtu.be/" in url else \
        [url.rstrip("/") + "/videos", url.rstrip("/") + "/streams"]
    for page in pages:
        try:
            info, _ = _yt({"extract_flat": True, "playlistend": s["per_channel"]}, page, False)
        except Exception as e:
            log(f"   YouTube {page}: {type(e).__name__}")
            continue
        for e in info.get("entries") or [info]:
            d = float(e.get("duration") or 0)
            if e.get("live_status") in ("is_live", "is_upcoming") or not s["yt_min_sec"] <= d <= s["yt_max_sec"]:
                continue
            out.append({"kind": "youtube", "key": f"yt_{e['id']}", "yt": e["id"], "title": e.get("title") or "",
                        "url": f"https://www.youtube.com/watch?v={e['id']}", "duration": d})
    return out


def candidates(vod: dict, cfg: dict) -> list[dict]:
    """Где в записи стоит смотреть: Kick — чат и громкость; YouTube — «самые пересматриваемые» места и громкость."""
    if vod["kind"] == "kick":
        db = media.loudness_track(kick.playlist(vod, "160p30"))
        msgs, laugh = kick.chat_track(vod)
        return moments.candidates(vod, [], db, msgs, laugh, cfg)
    if vod["kind"] == "folder":
        return footage.candidates(vod, cfg)
    info, _ = _yt({}, vod["url"], False)
    vod["duration"] = float(info.get("duration") or vod["duration"])
    audio = ROOT / "work" / f"{vod['key']}.m4a"
    (ROOT / "work").mkdir(exist_ok=True)
    try:
        _yt({"format": "ba[ext=m4a]/ba", "outtmpl": str(audio)}, vod["url"], True)
        db = media.loudness_track(str(audio))
    finally:
        audio.unlink(missing_ok=True)
    hm = info.get("heatmap") or []
    top = sorted(x["value"] for x in hm)[int(len(hm) * 0.85):] if hm else []
    clips = [{"start": x["start_time"], "end": x["end_time"], "views": int(x["value"] * 3000)}
             for x in hm if top and x["value"] >= top[0]]
    n = int(vod["duration"] // 10) + 1
    return moments.candidates(vod, clips, db, np.zeros(n, np.float32), np.zeros(n, np.float32), cfg)


def cut(vod: dict, a: float, b: float, out: Path) -> Path:
    """Кусок a..b в лучшем качестве (до 1440p). Запоминает настоящую высоту кадра в vod['height']."""
    if vod["kind"] == "kick":
        return kick.cut(vod, a, b, out)
    if vod["kind"] == "folder":
        return footage.cut(vod, a, b, out)
    info, _ = _yt({"format": "bv*[height<=1440][vcodec!*=av01]+ba/b[height<=1440]"}, vod["url"], False)
    vod["height"] = int(info.get("height") or 1080)
    fmts = info.get("requested_formats") or [info]
    cmd = [FF, "-nostdin", "-v", "error", "-y"]
    for f in fmts:  # видео и звук YouTube отдаёт отдельно: берём оба сразу с нужной секунды
        head = "".join(f"{k}: {v}\r\n" for k, v in (f.get("http_headers") or {}).items())
        cmd += ["-headers", head, "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", f["url"]]
    cmd += ["-map", "0:v:0", "-map", f"{len(fmts) - 1}:a:0", "-vf", "setsar=1,fps=30", *media.piece(), str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode or not out.exists():
        raise RuntimeError(f"не скачал кусок YouTube: {r.stderr[-300:]}")
    return out


def again(rec_vod: dict, cfg: dict) -> dict:
    """Запись по данным из рецепта ролика (для правки)."""
    if rec_vod["kind"] in ("youtube", "folder"):
        return dict(rec_vod)
    return {**next(v for v in kick.vods(Http(cfg), rec_vod["slug"]) if v["id"] == rec_vod["id"]),
            "kind": "kick", "key": rec_vod["key"]}


INBOX = {"slug": "_inbox"}  # видео, которые хозяин прислал сам: footage/_inbox/


def from_url(url: str) -> list[dict]:
    """Ссылка на видео → записи. YouTube режем прямо с сайта; Dropbox, Google Drive, Twitch, прямой файл — скачиваем."""
    if re.search(r"(youtube\.com|youtu\.be)/", url):
        info, _ = _yt({}, url, False)
        return [{"kind": "youtube", "key": f"yt_{info['id']}", "yt": info["id"], "title": info.get("title") or "",
                 "url": f"https://www.youtube.com/watch?v={info['id']}", "duration": float(info.get("duration") or 0)}]
    before = set(footage.files(INBOX))
    download(url, INBOX)
    new = [p for p in footage.files(INBOX) if p not in before]
    if not new:
        raise RuntimeError("Нового видео по ссылке нет — если ты его уже присылал, оно в «✂️ Нарезать видео».")
    src = {} if footage.is_dropbox(url) else {"src": url}  # ссылка Dropbox — с ключом, её не запоминаем
    return [{**footage.vod(p), **src} for p in new]


def restore(vod: dict, camp: dict, say=log) -> None:
    """Файл видео стёрся (облако после перезапуска пустое) — скачать заново оттуда же."""
    if vod["kind"] != "folder" or (ROOT / vod["path"]).exists():
        return
    src = vod.get("src", "")
    if src.startswith("tg:"):
        (ROOT / vod["path"]).parent.mkdir(parents=True, exist_ok=True)
        data = tg.download(src[3:])
        if data:
            (ROOT / vod["path"]).write_bytes(data)
    elif src:
        say("⬇️ Скачиваю видео заново…")
        download(src, INBOX)
    else:
        footage.ensure(camp, say)
    if not (ROOT / vod["path"]).exists():
        raise RuntimeError(f"видео «{vod['title'][:60]}» больше нет на диске — пришли ссылку на него ещё раз")


def download(url: str, camp: dict) -> None:
    """Скачать видео (или папку) в папку кампании: Dropbox, Google Drive, Twitch, прямой файл — до 1440p."""
    if footage.is_dropbox(url):
        footage.fetch(url, camp)
        return
    d = footage.folder(camp)
    d.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(d).free - footage.SPARE
    if free < 0:
        raise RuntimeError("На диске почти нет места — освободи хотя бы 3 ГБ.")
    _yt({"format": "bv*[height<=1440]+ba/b[height<=1440]/b", "merge_output_format": "mp4", "restrictfilenames": True,
         "noplaylist": False, "playlistend": 30, "max_filesize": free, "outtmpl": str(d / "%(title).60s_%(id).20s.%(ext)s")}, url, True)


def low(vod: dict) -> tuple[str, Path | None]:
    """Откуда читать лёгкую копию всего видео: (адрес, временный файл — удалить потом)."""
    if vod["kind"] == "folder":
        return str(ROOT / vod["path"]), None
    if vod["kind"] == "kick":
        return kick.playlist(vod, "160p30"), None
    f = ROOT / "work" / f"{vod['key']}_low.mp4"
    if not f.exists():
        _yt({"format": "b[height<=360]/bv*[height<=360]+ba/wv*+wa/w", "merge_output_format": "mp4", "outtmpl": str(f)}, vod["url"], True)
    return str(f), f
