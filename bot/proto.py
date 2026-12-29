"""Проверка без Telegram: python -m bot.proto [--campaign tjr] [--vod <id>] [--n 1] [--env путь к .env]
Готовые ролики — в out/, отчёт — out/<имя>.json."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import campaign, pipeline
from .brain import Brain
from .state import State
from .util import ROOT, load_config, load_dotenv, log


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--campaign", default="gentle-monster")
    ap.add_argument("--vod", help="id записи Kick или видео YouTube")
    ap.add_argument("--n", type=int, default=1)
    ap.add_argument("--env", default=str(ROOT / ".env"))
    ap.add_argument("--tricks", default="", help="включить приёмы: podcast_zoom,proof,question")
    ap.add_argument("--demo", action="store_true", help="сохранить ролик, даже если жюри не понравилось")
    a = ap.parse_args()
    load_dotenv(Path(a.env))
    cfg = load_config()

    def deliver(r: dict) -> None:
        r = {k: v for k, v in r.items() if k != "rec"} | {"tricks": r["rec"]["tricks"]}
        Path(r["video"]).with_suffix(".json").write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
        log("Готово:", r["video"])

    st = State()
    force = {k: k in a.tricks.split(",") for k in pipeline.TRICKS} if a.tricks else None
    s = pipeline.find(Brain(cfg), cfg, campaign.load(a.campaign), st, a.n, log, deliver, a.vod, force, a.demo)
    log("Итог:", s)


if __name__ == "__main__":
    main()
