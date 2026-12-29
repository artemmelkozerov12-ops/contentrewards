"""ffmpeg и звук: путь к ffmpeg, длительность, звук в numpy, громкость всей записи по секундам."""
from __future__ import annotations

import functools
import shutil
import subprocess
from pathlib import Path

import numpy as np


def _ffmpeg() -> str:
    """Системный ffmpeg (в GitHub Actions есть), иначе — из пакета imageio-ffmpeg (локально на Windows)."""
    p = shutil.which("ffmpeg")
    if p:
        return p
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


FF = _ffmpeg()

@functools.lru_cache(None)
def encoder() -> str:
    """Видеокарта кодирует в 3–4 раза быстрее процессора; нет её (облако) — процессор."""
    for e in ("h264_nvenc", "h264_amf", "h264_qsv"):
        r = subprocess.run([FF, "-v", "error", "-f", "lavfi", "-i", "color=s=1080x1920:r=30:d=0.3", "-c:v", e, "-f", "null",
                            "-"], capture_output=True)
        if not r.returncode:
            return e
    return "libx264"


@functools.lru_cache(None)
def piece() -> tuple[str, ...]:
    """Как сохраняем вырезанный кусок: почти без потерь и быстро (после монтажа он удаляется)."""
    v = ("h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "16", "-qp_p", "18") if encoder() == "h264_amf" else \
        ("libx264", "-preset", "superfast", "-crf", "15")
    return ("-c:v", *v, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "224k", "-ar", "48000")


def duration(path: Path) -> float:
    r = subprocess.run([FF, "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace")
    for line in r.stderr.splitlines():
        if "Duration:" in line:
            h, m, s = line.split("Duration:")[1].split(",")[0].strip().split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
    raise RuntimeError(f"не узнал длительность {path.name}")


def audio16k(path: Path, a: float | None = None, b: float | None = None) -> np.ndarray:
    """Моно 16 кГц float32 (для Whisper). PyAV не используем — с ним бывают сбои."""
    cmd = [FF, "-nostdin", "-v", "error"]
    if a is not None:
        cmd += ["-ss", f"{a:.2f}"]
    cmd += ["-i", str(path)]
    if b is not None:
        cmd += ["-t", f"{b - (a or 0):.2f}"]
    raw = subprocess.run(cmd + ["-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def loudness_track(url: str, timeout: int = 3600) -> np.ndarray:
    """Громкость всей записи по секундам (RMS, дБ). Качаем самый лёгкий поток (160p) и читаем звук потоком,
    не держа весь стрим в памяти."""
    sr = 8000
    p = subprocess.Popen([FF, "-nostdin", "-v", "error", "-i", url, "-vn", "-ac", "1", "-ar", str(sr),
                          "-f", "s16le", "-"], stdout=subprocess.PIPE)
    out = []
    buf = b""
    assert p.stdout is not None
    while True:
        chunk = p.stdout.read(sr * 2 * 60)
        if not chunk:
            break
        buf += chunk
        n = len(buf) // (sr * 2)
        if n:
            x = np.frombuffer(buf[:n * sr * 2], dtype=np.int16).astype(np.float32).reshape(n, sr)
            out.extend(20 * np.log10(np.sqrt((x ** 2).mean(axis=1)) + 1.0))
            buf = buf[n * sr * 2:]
    p.wait(timeout=timeout)
    return np.array(out, dtype=np.float32)


def light(url: str, a: float, length: float, out: Path) -> Path:
    """Лёгкая копия куска длинного видео для Gemini: 8 минут ≈ 6 МБ. url — файл или поток."""
    r = subprocess.run([FF, "-nostdin", "-v", "error", "-y", "-skip_frame", "noref", "-ss", f"{a:.2f}", "-i", url, "-t", f"{length:.2f}",
                        "-vf", "fps=2,scale=-2:270:flags=fast_bilinear", "-c:v", "libx264", "-preset", "veryfast", "-crf", "33", "-maxrate", "90k",
                        "-bufsize", "400k", "-c:a", "aac", "-b:a", "32k", "-ac", "1", str(out)], capture_output=True, text=True,
                       errors="replace", timeout=1800)
    if r.returncode or not out.exists():
        raise RuntimeError(f"не прочитал видео: {r.stderr[-200:]}")
    return out
