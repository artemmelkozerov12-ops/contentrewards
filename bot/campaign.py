"""Кампании: читаем бриф по ссылке, скриншотам или файлам → campaigns/<slug>.yaml. Статусы: draft / live / ended."""
from __future__ import annotations

import html
import json
import os
import re
import shutil
from datetime import date

import httpx
import yaml

from .brain import _B, _I, _N, _S, arr, enum, obj
from . import footage, pack, studio
from .util import ROOT

DIR = ROOT / "campaigns"
BRIEF = obj(name=_S, slug=_S, streamer=_S, niche=_S, summary_ru=_S,
            sources=obj(kick=_S, youtube=arr(_S), twitch=_S, instagram=_S, tiktok=_S, other=arr(_S)),
            platforms=arr(_S), required_tags=arr(_S), rules_en=arr(_S), rules_ru=arr(_S),
            flags=obj(must_feature_streamer=_B, no_logos=_B, no_ai_content=_B, no_negative_portrayal=_B,
                      avoid_gambling=_B, needs_disclosure=_B),
            payout=obj(per_1k_usd=_N, min_views=_I, max_usd_per_video=_N), submit_within_minutes=_I,
            min_len=_N, max_len=_N, style=obj(hook_mode=enum("loud", "line", "none"), why_ru=_S), unclear_ru=arr(_S),
            creators=arr(obj(name=_S, aliases=arr(_S))), must_show=_S, banned_words=arr(_S), hashtags_allowed=_B,
            keywords=arr(_S), look=obj(style=enum(*studio.styles()), accent=_S, words=_I, title=_B, subtitles=_B))
GDOC = re.compile(r"https://docs\.google\.com/(document|spreadsheets|presentation)/d/([\w-]+)")
FOOTAGE = re.compile(r"https://drive\.google\.com/\S+")


def all_() -> list[dict]:
    out = []
    for p in sorted(DIR.glob("*.yaml")):
        c = yaml.safe_load(p.read_text(encoding="utf-8"))
        c["slug"] = p.stem
        out.append(c)
    return out


def load(slug: str) -> dict | None:
    p = DIR / f"{slug}.yaml"
    if not p.exists():
        return None
    c = yaml.safe_load(p.read_text(encoding="utf-8"))
    c["slug"] = slug
    return c


def save(c: dict) -> None:
    DIR.mkdir(exist_ok=True)
    (DIR / f"{c['slug']}.yaml").write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")


def page_text(url: str) -> str:
    """Текст страницы. Общий документ Google открываем как текст; у Content Rewards отрезаем чужие кампании снизу."""
    m = GDOC.match(url)
    if m:
        kind = {"document": "txt", "spreadsheets": "csv", "presentation": "txt"}[m.group(1)]
        url = f"https://docs.google.com/{m.group(1)}/d/{m.group(2)}/export" + (f"/{kind}" if m.group(1) == "presentation" else f"?format={kind}")
    try:
        r = httpx.get(url, follow_redirects=True, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    except Exception:
        return ""
    if r.status_code != 200 or "accounts.google.com" in str(r.url):  # закрытый документ — страница входа
        return ""
    if m:
        return r.text
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.text, flags=re.S)
    t = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))).strip()
    return t.split("Similar live campaigns")[0]


def is_rewards(url: str) -> bool:
    return bool(re.match(r"https://(www\.)?contentrewards\.com/c/campaigns/[0-9a-f-]{36}", url or ""))


def budget(url: str) -> tuple[float, float] | None:
    """Content Rewards: (осталось, всего) в долларах — это видно без входа."""
    m = is_rewards(url) and re.search(r"Budget \$ ?([\d,.]+) / \$ ?([\d,.]+)", page_text(url))
    if not m:
        return None
    used, total = (float(x.replace(",", "")) for x in m.groups())
    return max(0.0, total - used), total


def open_links(text: str) -> tuple[str, list[str]]:
    """Открыть всё, на что ссылается бриф: документы Google → текст правил, Dropbox и Google Drive → футаж на скачивание.
    → (текст без секретных ссылок + содержимое документов, ссылки на футаж)."""
    urls = list(dict.fromkeys(u.rstrip(").,;»\"'") for u in re.findall(r"https?://\S+", text)))
    videos = [u for u in urls if footage.is_dropbox(u) or FOOTAGE.match(u)]
    for u in videos:  # в таких ссылках бывает ключ доступа — дальше они не идут
        text = text.replace(u, "[footage link]")
    for u in [u for u in urls if GDOC.match(u)][:5]:
        t = page_text(u)
        text += f"\n\n=== document {u} ===\n" + (t[:30000] or "(closed: needs access)")
    return text, videos


def delete(slug: str) -> None:
    (DIR / f"{slug}.yaml").unlink(missing_ok=True)
    shutil.rmtree(DIR / slug, ignore_errors=True)


def env_footage(slug: str) -> tuple[str, str] | None:
    """Ссылка на футаж из .env, подходящая кампании: FOOTAGE_COCO_JONES → ("coco-jones", "FOOTAGE_COCO_JONES")."""
    for k in sorted((k for k in os.environ if k.startswith("FOOTAGE_") and os.environ[k].strip()), key=len, reverse=True):
        name = k[8:].lower().replace("_", "-").strip("-")
        if name and f"-{name}-" in f"-{slug}-":
            return name, k
    return None


def from_brief(ai, url: str, note: str, images: list[bytes], cfg: dict,
               files: dict[str, bytes] | None = None) -> tuple[dict | None, str]:
    """→ (кампания-черновик, «») или (None, что не так — по-русски). files — присланные файлы {имя: содержимое}.
    Программы (.py) только читаем как текст правил и никогда не запускаем."""
    texts, docs, pdfs = None, {}, []
    for name, b in (files or {}).items():
        if name.lower().endswith(".pdf"):
            pdfs.append((b, "application/pdf"))
            continue
        s = b.decode("utf-8-sig", "replace")
        if name.lower().endswith(".json"):
            try:
                t = json.loads(s)
            except ValueError:
                return None, f"Файл {name} повреждён — это не JSON. Пришли его ещё раз."
            if pack.valid(t):
                texts = t
                continue
        docs[name] = s
    if texts and not docs and not pdfs and not images and not url:
        return None, "Вижу список одобренных текстов, но без правил. Пришли все файлы кампании одним сообщением."
    text = page_text(url) if url else ""
    text += "".join(f"\n\n=== file {n} ===\n{s[:30000]}" for n, s in docs.items())
    if len(text) + len(note) < 200 and not images and not pdfs:
        return None, ("Страница не открылась без входа в аккаунт (или там почти нет текста). "
                      "Скопируй правила текстом или пришли скриншоты — я прочитаю их.")
    user = f"Brief URL: {url or '-'}\nMessage from the clipper:\n{note[:40000] or '-'}\n\nPage text:\n{text[:90000] or '-'}"
    d = ai.ask(cfg["brief_prompt"], user, BRIEF, media=[(b, "image/jpeg") for b in images] + pdfs)
    if not d:
        return None, "Gemini сейчас перегружен — пришли бриф ещё раз через пару минут."
    d["slug"] = re.sub(r"[^a-z0-9]+", "-", d["slug"].lower()).strip("-")[:40] or "campaign"
    link = env_footage(d["slug"])
    if link:  # имя кампании берём из .env, чтобы правила и уже скачанное видео не разошлись по разным папкам
        d["slug"], d["sources"]["footage_env"] = link
    d["sources"]["kick"] = d["sources"]["kick"] if "kick.com/" in d["sources"]["kick"] else ""
    d.pop("model", None)
    d.update(brief_url=url, added=str(date.today()), status="draft")
    d["creators"] = {x["name"]: x["aliases"] for x in d["creators"]}
    words = [rf"(?<!\w){re.escape(w.strip())}(?!\w)" for w in d.pop("banned_words") if w.strip()]
    d["banned"], d["replace"] = words, [[w, ""] for w in words]
    d["hashtags"] = d.pop("hashtags_allowed") or bool(d["required_tags"])
    k = d["look"]  # вид роликов: берём только то, о чём сказано в брифе
    d["look"] = {"style": k["style"], **({"accent": k["accent"]} if k["accent"] else {}), **({"words": k["words"]} if k["words"] else {}),
                 **({} if k["title"] else {"title": "off"}), **({} if k["subtitles"] else {"subtitles": False})}
    old = load(d["slug"])  # повторный бриф той же кампании: обновляем правила, остальное бережём
    if old:
        d = {**old, **d, "status": old.get("status", "draft")}
    box = DIR / d["slug"]
    if texts or docs:
        box.mkdir(parents=True, exist_ok=True)
    if texts:
        (box / "texts.json").write_text(json.dumps(texts, ensure_ascii=False, indent=1), encoding="utf-8")
        d["tricks_off"] = ["question", "proof"]  # вопрос в конце — свой текст, а можно только одобренные
        d["edit"] = {**{"title_secs": 99, "title_size": 60}, **(d.get("edit") or {})}
    full = [note] + [s for n, s in docs.items() if n.lower().endswith((".md", ".txt"))] + ([text] if url and not docs else [])
    full = "\n\n".join(x.strip() for x in full if x.strip())
    if full:  # правила слово в слово: Gemini видит их при каждом выборе момента, а не только пересказ
        box.mkdir(parents=True, exist_ok=True)
        (box / "prompt.md").write_text(full, encoding="utf-8")
    save(d)
    return d, ""


def card(c: dict) -> str:
    """Карточка кампании для Telegram (HTML)."""
    e = html.escape
    pay = c.get("payout") or {}
    src = c.get("sources") or {}
    links = [src.get("kick")] + list(src.get("youtube") or []) + [src.get("twitch"), src.get("instagram"),
                                                                    src.get("tiktok")] + list(src.get("other") or [])
    s = (f"<b>{e(c['name'])}</b> · {e(c['streamer'])} · {e(c.get('niche', ''))}\n{e(c.get('summary_ru', ''))}\n\n"
         + (f"💵 ${pay['per_1k_usd']}/1K · от {pay.get('min_views', 0):,} просмотров · до ${pay.get('max_usd_per_video', 0)}\n"
            if pay.get("per_1k_usd") else "💵 Оплата не указана\n") +
         
         f"📲 {', '.join(c.get('platforms', []))} · теги: <code>{e(' '.join(c.get('required_tags', [])))}</code>\n"
         f"🎞 Футаж: {e(', '.join(x for x in links if x)) or '—'}\n"
         f"🎨 Стиль: {(c.get('look') or {}).get('style') or 'общий'} · начало: "
         f"{ {'loud': 'с самого громкого момента', 'line': 'с ключевой фразы', 'none': 'сразу история'}[c.get('style', {}).get('hook_mode', 'line')]}\n\n"
         "<b>Правила:</b>\n" + "\n".join(f"• {e(r)}" for r in c.get("rules_ru", [])))
    t = pack.texts(c)
    if t:
        n = [sum(len(g) for g in t[k].values()) for k in ("onscreen", "caption")]
        s += f"\n\n📚 Одобренные тексты: {n[0]} надписей и {n[1]} подписей — бот берёт только их, сам не пишет."
    if is_rewards(c.get("brief_url", "")) and len(c.get("rules_en", [])) < 3:
        s += ("\n\n🔒 На Content Rewards полные правила и файлы видны только после вступления. Вступи, скопируй раздел "
              "требований и пришли мне текстом — дополню.")
    vids = len(footage.files(c))
    if vids:
        s += f"\n\n📁 Видео в папке кампании: {vids}"
    elif not src.get("kick") and not src.get("youtube"):
        s += "\n\n⚠️ Футажа пока нет. Пришли ссылку на видео или папку (Dropbox, Google Drive, YouTube)."
    if (c.get("flags") or {}).get("needs_disclosure"):
        s += "\n\n🏷 При публикации включай метку «Платное партнёрство»."
    if c.get("unclear_ru"):
        s += "\n\n<b>Непонятно:</b>\n" + "\n".join(f"❓ {e(q)}" for q in c["unclear_ru"])
    return s
