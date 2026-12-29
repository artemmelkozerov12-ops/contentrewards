"""Раскадровка ролика (12 кадров одной картинкой): python -m bot.sheet out/ролик.mp4"""
import subprocess
import sys
from pathlib import Path

from .media import FF, duration

v = Path(sys.argv[1])
subprocess.run([FF, "-v", "error", "-y", "-i", str(v), "-vf", f"fps=12/{duration(v):.2f},scale=270:480,tile=6x2",
                "-frames:v", "1", str(v.with_suffix(".jpg"))], check=True)
