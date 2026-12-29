"""Работа в GitHub Actions. Запуск живёт меньше 6 часов, поэтому бот сам закрывается вовремя, а следующий запуск продолжает.
Память (state.json, campaigns/) лежит в ветке memory одним ЗАШИФРОВАННЫМ файлом: даже в открытом репозитории её не прочитать.
Ключ шифра получается из токена бота; поменяешь токен — старую память не открыть (копия есть там, откуда переносили).
Команды на компьютере: python -m bot.cloud push — отправить память в облако, pull — забрать, log — журнал облака."""
from __future__ import annotations

import base64
import hashlib
import io
import os
import subprocess
import sys
import tarfile
import time

from .util import ROOT, load_dotenv, log, redact

ON = os.getenv("GITHUB_ACTIONS") == "true"
CLOSE = time.time() + 5.2 * 3600   # после этого новое не начинаем: доделываем ролик и закрываемся
HARD = CLOSE + 30 * 60             # дольше не ждём: GitHub убьёт запуск на 355-й минуте
BRANCH, FILE, LOG = "memory", "memory.enc", ROOT / "bot.log"
_last = ""


def _git(*a: str, data: bytes | None = None, ok: bool = False) -> bytes:
    who = {"GIT_AUTHOR_NAME": "content-rewards-bot", "GIT_COMMITTER_NAME": "content-rewards-bot",
           "GIT_AUTHOR_EMAIL": "bot@users.noreply.github.com", "GIT_COMMITTER_EMAIL": "bot@users.noreply.github.com"}
    r = subprocess.run(["git", *a], cwd=ROOT, input=data, capture_output=True, timeout=300, env={**os.environ, **who})
    if r.returncode and not ok:
        raise RuntimeError(f"git {a[0]}: {redact(r.stderr.decode(errors='replace'))[-200:]}")
    return r.stdout


def _box():
    from cryptography.fernet import Fernet

    key = hashlib.sha256(b"content-rewards-bot memory " + os.environ["TELEGRAM_BOT_TOKEN"].strip().encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _pack(with_log: bool) -> tuple[bytes, str]:
    """→ (архив памяти, отпечаток содержимого без журнала)."""
    buf, h = io.BytesIO(), hashlib.sha256()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        def add(name: str, b: bytes) -> None:
            i = tarfile.TarInfo(name)
            i.size = len(b)
            t.addfile(i, io.BytesIO(b))
        for p in [ROOT / "state.json", *sorted((ROOT / "campaigns").rglob("*"))]:
            if p.is_file():
                b = p.read_bytes()
                h.update(p.name.encode() + b)
                add(p.relative_to(ROOT).as_posix(), b)
        if with_log and LOG.exists():
            add("bot.log", redact(LOG.read_text(encoding="utf-8", errors="replace")[-40000:]).encode())
    return buf.getvalue(), h.hexdigest()


def save(force: bool = False) -> None:
    """Отправить память в ветку memory (одним коммитом, без истории). Ничего не изменилось — не отправляем."""
    global _last
    data, mark = _pack(ON)
    if mark == _last and not force:
        return
    blob = _git("hash-object", "-w", "--stdin", data=_box().encrypt(data)).decode().strip()
    tree = _git("mktree", data=f"100644 blob {blob}\t{FILE}\n".encode()).decode().strip()
    sha = _git("commit-tree", tree, "-m", "память бота (зашифрована)").decode().strip()
    _git("push", "--quiet", "origin", f"+{sha}:refs/heads/{BRANCH}")
    _last = mark


def load() -> bool:
    """Забрать память из облака. → была ли она. Не расшифровалась — ошибка: затирать чужую память пустой нельзя."""
    if not _git("ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}").strip():
        return False
    _git("fetch", "--quiet", "--depth=1", "origin", f"refs/heads/{BRANCH}")
    raw = _git("cat-file", "blob", f"FETCH_HEAD:{FILE}")
    try:
        data = _box().decrypt(raw)
    except Exception:
        raise RuntimeError("память бота не расшифровалась: сменился TELEGRAM_BOT_TOKEN. Верни старый токен или удали ветку memory.")
    root = ROOT.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        for m in t.getmembers():
            p = (root / m.name).resolve()
            if m.isfile() and root in p.parents and (m.name in ("state.json", "bot.log") or m.name.startswith("campaigns/")):
                p = root / "work" / "cloud.log" if m.name == "bot.log" else p
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(t.extractfile(m).read())
    return True


def safe_save(force: bool = False) -> None:
    try:
        save(force)
    except Exception as e:  # сеть моргнула — отправим в следующий раз
        log(f"   память не сохранилась в облако: {type(e).__name__}: {e}")


if __name__ == "__main__":
    load_dotenv()
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "push":
        save(True)
        print("Память отправлена в облако (зашифрована).")
    elif cmd in ("pull", "log"):
        keep = {p: p.read_bytes() for p in [ROOT / "state.json", *(ROOT / "campaigns").rglob("*")] if p.is_file()} if cmd == "log" else {}
        print("Память получена." if load() else "В облаке памяти ещё нет.")
        for p, b in keep.items():
            p.write_bytes(b)
        if cmd == "log" and (ROOT / "work" / "cloud.log").exists():
            print((ROOT / "work" / "cloud.log").read_text(encoding="utf-8")[-6000:])
    else:
        print(__doc__)
