"""Morning Brief: AI + energy news to Telegram, with a voice version and urgent alerts.

Usage:
    python brief.py daily            # written brief + voice note
    python brief.py alerts           # check for urgent news, push only if something qualifies
    python brief.py daily --dry-run  # print instead of sending (no Telegram needed)

Environment variables (set as GitHub Actions secrets):
    ANTHROPIC_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    CLAUDE_MODEL (optional, defaults to claude-haiku-5-5)
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state" / "seen.json"
CONFIG = yaml.safe_load((ROOT / "config.yaml").read_text())
MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")
TZ = ZoneInfo(os.getenv("BRIEF_TZ", "America/Chicago"))
UA = {"User-Agent": "morning-brief/1.0 (personal news digest)"}
TG_LIMIT = 4000  # Telegram caps messages at 4096 chars


# ---------------------------------------------------------------- collection

def item_id(link: str, title: str) -> str:
    return hashlib.sha1((link or title).encode()).hexdigest()[:16]


def fetch_feed(url: str, section: str, since: datetime) -> list[dict]:
    try:
        resp = requests.get(url, headers=UA, timeout=20)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
    except Exception as exc:  # one bad feed must never kill the run
        print(f"[skip] {url}: {exc}", file=sys.stderr)
        return []

    items = []
    for e in parsed.entries:
        stamp = e.get("published_parsed") or e.get("updated_parsed")
        if not stamp:
            continue
        # feedparser gives UTC struct_time; timegm (not mktime) keeps it UTC on any machine
        published = datetime.fromtimestamp(calendar.timegm(stamp), tz=timezone.utc)
        if published < since:
            continue
        summary = re.sub(r"<[^>]+>", " ", e.get("summary", ""))
        items.append({
            "id": item_id(e.get("link", ""), e.get("title", "")),
            "section": section,
            "source": parsed.feed.get("title", url),
            "title": e.get("title", "").strip(),
            "link": e.get("link", ""),
            "summary": " ".join(summary.split())[:400],
            "published": published.isoformat(),
        })
    return items


def fetch_cisa_kev(since: datetime) -> list[dict]:
    """Vulnerabilities CISA confirms are being exploited right now."""
    try:
        data = requests.get(CONFIG["cisa_kev_url"], headers=UA, timeout=30).json()
    except Exception as exc:
        print(f"[skip] CISA KEV: {exc}", file=sys.stderr)
        return []
    items = []
    for v in data.get("vulnerabilities", []):
        added = datetime.fromisoformat(v["dateAdded"]).replace(tzinfo=timezone.utc)
        if added < since - timedelta(days=1):  # KEV dates have no time component
            continue
        items.append({
            "id": item_id(v["cveID"], v["cveID"]),
            "section": "security",
            "source": "CISA Known Exploited Vulnerabilities",
            "title": f"{v['cveID']}: {v['vendorProject']} {v['product']} actively exploited",
            "link": f"https://nvd.nist.gov/vuln/detail/{v['cveID']}",
            "summary": v.get("shortDescription", "")[:400],
            "published": added.isoformat(),
        })
    return items


def collect(sections: list[str], hours: int, include_kev: bool = False) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    items: list[dict] = []
    for section in sections:
        for url in CONFIG["feeds"].get(section, []):
            items.extend(fetch_feed(url, section, since))
    if include_kev:
        items.extend(fetch_cisa_kev(since))
    unique = {i["id"]: i for i in items}  # dedupe across feeds
    return sorted(unique.values(), key=lambda i: i["published"], reverse=True)


# ---------------------------------------------------------------- state

def load_seen() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"alerted": {}, "scored": {}}


def save_seen(seen: dict) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    for key in ("alerted", "scored"):  # keep the file small
        seen[key] = {k: v for k, v in seen[key].items() if v.get("at", "") > cutoff}
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(seen, indent=1))


# ---------------------------------------------------------------- LLM

def ask_claude(system: str, prompt: str, max_tokens: int = 4000) -> str:
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": MODEL,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=180,
    )
    resp.raise_for_status()
    return "".join(b.get("text", "") for b in resp.json()["content"])


def parse_json(text: str):
    decoder = json.JSONDecoder()
    last_error = None
    for match in re.finditer(r"[\[{]", text):
        try:
            value, _ = decoder.raw_decode(text[match.start():])
            return value
        except json.JSONDecodeError as exc:
            last_error = exc
    if last_error:
        raise last_error
    raise ValueError(f"No JSON in model output: {text[:200]}")


def ask_claude_json(system: str, prompt: str, max_tokens: int = 4000):
    raw = ask_claude(system, prompt, max_tokens)
    try:
        return parse_json(raw)
    except (ValueError, json.JSONDecodeError) as first_error:
        repair_system = (
            "You repair malformed JSON. Return only the corrected JSON, with the same "
            "meaning and structure as the candidate. Escape quotes and control characters "
            "inside strings. Do not use markdown fences or add commentary."
        )
        repair_prompt = (
            f"The candidate JSON is invalid: {first_error}\n\n"
            "Correct this candidate and return one complete valid JSON value:\n"
            f"{raw}"
        )
        return parse_json(ask_claude(repair_system, repair_prompt, max(max_tokens, 5000)))


def ask_claude_structured(
    system: str, prompt: str, tool_name: str, schema: dict, max_tokens: int = 4000
) -> dict:
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": MODEL,
            "max_tokens": max_tokens,
            "system": system,
            "tools": [{"name": tool_name, "input_schema": schema}],
            "tool_choice": {"type": "tool", "name": tool_name},
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=180,
    )
    if not resp.ok:
        raise requests.HTTPError(f"Anthropic API {resp.status_code}: {resp.text[:300]}", response=resp)
    body = resp.json()
    if body.get("stop_reason") == "max_tokens":
        raise ValueError(f"{tool_name}: output cut off at max_tokens={max_tokens}")
    for block in body.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == tool_name:
            return block["input"]
    raise ValueError(f"Claude did not return structured data for {tool_name}")


ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "why": {"type": "string"},
        "link": {"type": "string"},
    },
    "required": ["title", "why", "link"],
}

SOURCE_SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "link": {"type": "string"}},
    "required": ["name", "link"],
}

BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "big_picture": {"type": "string"},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "trend": {"type": "string"},
                    "points": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "sources": {"type": "array", "items": SOURCE_SCHEMA},
                            },
                            "required": ["text", "sources"],
                        },
                    },
                },
                "required": ["name", "trend", "points"],
            },
        },
    },
    "required": ["headline", "big_picture", "sections"],
}

VOICE_SCHEMA = {
    "type": "object",
    "properties": {"voice_script": {"type": "string"}},
    "required": ["voice_script"],
}

# Tool input schemas must be objects, so the list of scores is wrapped in {"scores": [...]}.
# (A bare "array" schema made every alert call fail with HTTP 400, so no alert was ever sent.)
ALERT_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "score": {"type": "integer"},
                    "alert": {"type": "string"},
                },
                "required": ["id", "score", "alert"],
            },
        },
    },
    "required": ["scores"],
}


BRIEF_SYSTEM = """You are the chief editor of a personal morning brief for a data scientist who works at the
intersection of AI and energy (data center power, grids, batteries, ERCOT, AI hardware) and follows Africa,
Côte d'Ivoire first. The reader wants to understand what is happening, not a list of links.

Write like The Economist's Espresso or Axios: you synthesize. Connect stories that point the same way, say what
changed and why it matters, and give the numbers. Every claim must come from the articles; never invent facts.
Sources are supporting evidence, cited after the point, never the point itself.
Rules: never use em dashes. Skip fluff, listicles and funding rounds under $50M. Merge duplicate stories."""

BRIEF_PROMPT = """Today is {today}. Write the brief in {language}.

Fill the morning_brief tool:
- "headline": one sentence, the single most important development today.
- "big_picture": 3 to 5 sentences tying the day together: the main trends across sections and what they mean
  for someone working on AI and energy.
- "sections", in this order: "AI x Energy" (stories touching both), "AI", "Energy",
  "Africa" (Côte d'Ivoire first, then West Africa, then the rest), "Security". For each:
  - "trend": a 2 to 4 sentence paragraph summarizing what is happening in this area today: the pattern,
    the most important facts with numbers and names, and why it matters. This is the core of the brief.
  - "points": up to {max_items} key developments, each "text" being one or two sentences with the concrete
    facts (who, what, how much, so what), and "sources": 1 to 3 short outlet names with their article links
    copied exactly from the list below.
  If a section has nothing worth reading, write one sentence in "trend" saying so and leave "points" empty.
  Translate French titles into the brief's language.

Articles:
{articles}"""

VOICE_PROMPT = """Turn this written morning brief into a spoken version for a voice note, in {language}.
350 to 500 words, natural radio style, start with a greeting and the date ({today}). Tell the story of the day:
lead with the big picture, then the main trends, using the concrete facts. No URLs, no lists, no symbols,
no outlet names unless essential, numbers written so they read well aloud. Never use em dashes.

Brief:
{brief}"""


ALERT_SYSTEM = """You triage news for urgency. Urgent (score 8 to 10) means a reader should know within the
hour: a major exchange or DeFi hack, a critical vulnerability being exploited in widely used software
(PHP, OpenSSL, Linux kernel, major browsers, cloud providers), a large AI provider outage, or a grid
emergency (ERCOT EEA, large blackout). Routine CVEs, minor breaches, opinion pieces and product news score
low. Be strict: a false alarm costs more than a late one. Never use em dashes."""

ALERT_PROMPT = """Score each item. Already alerted recently (do not re-alert the same story):
{recent}

Return {{"scores": [{{"id": str, "score": int, "alert": str}}]}} with one entry per item.
"alert" is two short sentences in {language}: what happened, and what to do or watch (empty if score < 8).

Items:
{items}"""


# ---------------------------------------------------------------- Telegram

def tg(method: str, data: dict, files: dict | None = None, dry: bool = False) -> None:
    if dry:
        print(f"\n===== telegram.{method} =====")
        print(data.get("text") or data.get("caption") or data)
        if files:
            print(f"[file attached: {list(files)}]")
        return
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    data = {"chat_id": os.environ["TELEGRAM_CHAT_ID"], **data}
    resp = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=data, files=files, timeout=60)
    if not resp.ok:
        raise RuntimeError(f"Telegram {method} failed: {resp.text}")


def send_text(text: str, dry: bool = False, silent: bool = False) -> None:
    chunks, current = [], ""
    blocks = []
    for block in text.split("\n\n"):  # split on paragraph boundaries so HTML tags stay intact
        while len(block) > TG_LIMIT:  # a single huge paragraph: cut on line breaks
            cut = block.rfind("\n", 0, TG_LIMIT)
            cut = cut if cut > 0 else TG_LIMIT
            blocks.append(block[:cut])
            block = block[cut:].lstrip("\n")
        blocks.append(block)
    for block in blocks:
        if len(current) + len(block) + 2 > TG_LIMIT and current:
            chunks.append(current)
            current = ""
        current += block + "\n\n"
    if current.strip():
        chunks.append(current)
    for chunk in chunks:
        tg("sendMessage", {
            "text": chunk.strip(),
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
            "disable_notification": "true" if silent else "false",
        }, dry=dry)


def _sources(srcs) -> str:
    e = html.escape
    out = []
    for src in (srcs or [])[:3]:
        if not isinstance(src, dict):
            continue
        name, link = e(str(src.get("name") or "source")), str(src.get("link") or "")
        out.append(f'<a href="{e(link, quote=True)}">{name}</a>' if link.startswith("http") else name)
    return f" ({', '.join(out)})" if out else ""


def render_brief(brief: dict, today: str) -> str:
    e = html.escape
    parts = [f"<b>☀️ Morning Brief · {e(today)}</b>", f"<b>{e(str(brief.get('headline', '')))}</b>"]
    if brief.get("big_picture"):
        parts.append(f"<i>{e(str(brief['big_picture']))}</i>")
    for section in brief.get("sections") or []:
        if not isinstance(section, dict):
            continue
        trend, points = str(section.get("trend") or "").strip(), section.get("points") or []
        if not trend and not points:
            continue
        lines = [f"<b>▌{e(str(section.get('name', '')))}</b>"]
        if trend:
            lines.append(e(trend))
        for p in points:
            if isinstance(p, dict) and p.get("text"):
                lines.append(f"• {e(str(p['text']))}{_sources(p.get('sources'))}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def brief_as_text(brief: dict) -> str:
    """Plain text of the written brief, used to write the voice script."""
    out = [str(brief.get("headline", "")), str(brief.get("big_picture", ""))]
    for section in brief.get("sections") or []:
        if isinstance(section, dict):
            out.append(f"{section.get('name', '')}: {section.get('trend', '')}")
            out += [f"- {p.get('text', '')}" for p in section.get("points") or [] if isinstance(p, dict)]
    return "\n".join(out)


# ---------------------------------------------------------------- voice

async def _tts(text: str, voice: str, out: Path) -> None:
    import edge_tts
    await edge_tts.Communicate(text, voice).save(str(out))


def send_voice(script: str, caption: str, voice: str | None = None) -> None:
    """Speak the script and send it. Voice note if ffmpeg exists, otherwise a regular audio file."""
    tmp = Path(tempfile.mkdtemp())
    mp3, ogg = tmp / "brief.mp3", tmp / "brief.ogg"
    asyncio.run(_tts(script, voice or CONFIG["brief"]["voice"], mp3))
    if shutil.which("ffmpeg"):
        # Telegram only shows a playable voice note for OGG/Opus
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3), "-c:a", "libopus", "-b:a", "48k", str(ogg)],
            check=True,
        )
        with ogg.open("rb") as f:
            tg("sendVoice", {"caption": caption}, files={"voice": f})
    else:
        with mp3.open("rb") as f:
            tg("sendAudio", {"caption": caption, "title": caption}, files={"audio": f})


# ---------------------------------------------------------------- modes

def run_daily(dry: bool) -> None:
    cfg = CONFIG["brief"]
    items = collect(["ai", "energy", "africa", "security"], cfg["lookback_hours"], include_kev=True)
    print(f"Collected {len(items)} items", file=sys.stderr)
    # cap each section so a busy one (arXiv, security) cannot crowd out the others
    per_section: dict[str, int] = {}
    balanced = []
    for i in items:
        per_section[i["section"]] = per_section.get(i["section"], 0) + 1
        if per_section[i["section"]] <= 35:
            balanced.append(i)
    items = balanced
    today = datetime.now(TZ).strftime("%A, %B %d, %Y")
    if not items:
        send_text(f"<b>☀️ Morning Brief · {today}</b>\n\nNo new items from your feeds today.", dry)
        return

    articles = "\n".join(
        f"[{i['section']}] {i['title']} | {i['source']} | {i['link']}\n  {i['summary'][:300]}" for i in items
    )
    prompt = BRIEF_PROMPT.format(today=today, language=cfg["language"], max_items=cfg["max_items_per_section"],
                                 articles=articles)
    brief = None
    for attempt in (1, 2):  # one retry: a bad sample should not cost you the brief
        try:
            brief = ask_claude_structured(BRIEF_SYSTEM, prompt, "morning_brief", BRIEF_SCHEMA, max_tokens=8000)
            if isinstance(brief, dict) and brief.get("sections"):
                break
            raise ValueError("brief came back without sections")
        except (ValueError, requests.RequestException) as exc:
            print(f"[warn] brief attempt {attempt} failed: {exc}", file=sys.stderr)
            brief = None

    if brief is None:
        # last resort: still a written summary (plain text), never just a list of links
        try:
            text = ask_claude(BRIEF_SYSTEM, prompt.replace("Fill the morning_brief tool:", (
                "Write the brief as plain text paragraphs (no JSON, no markdown): a headline, the big picture, "
                "then one short trend paragraph per section, citing outlet names in parentheses. Structure:")),
                max_tokens=4000)
            send_text(f"<b>☀️ Morning Brief · {html.escape(today)}</b>\n\n{html.escape(text.strip())}", dry)
        except Exception as exc:
            print(f"[warn] plain-text brief failed: {exc}", file=sys.stderr)
            lines = [f"<b>☀️ Morning Brief · {html.escape(today)}</b>",
                     "<i>The summary could not be written today (the AI service failed). Latest headlines:</i>"]
            lines += [f"• <a href=\"{html.escape(i['link'], quote=True)}\">{html.escape(i['title'])}</a>"
                      f" ({html.escape(i['source'])})" for i in items[:12]]
            send_text("\n\n".join(lines), dry)
        return

    send_text(render_brief(brief, today), dry)

    try:
        script = ask_claude_structured(BRIEF_SYSTEM, VOICE_PROMPT.format(
            language=cfg["language"], today=today, brief=brief_as_text(brief)), "voice", VOICE_SCHEMA,
            max_tokens=2000).get("voice_script", "").strip()
    except Exception as exc:
        print(f"[warn] voice script failed: {exc}", file=sys.stderr)
        script = ""
    if dry:
        print("\n===== voice script =====\n" + script)
        return
    if not script:
        return
    try:  # the written brief is already delivered; a TTS hiccup should not fail the whole run
        send_voice(script, f"🎧 Audio brief · {today}")
    except Exception as exc:
        print(f"[warn] voice note failed: {exc}", file=sys.stderr)


def run_alerts(dry: bool) -> None:
    cfg = CONFIG["alerts"]
    seen = load_seen()
    now = datetime.now(timezone.utc).isoformat()
    keywords = [k.lower() for k in CONFIG["urgent_keywords"]]

    items = collect(["security", "ai", "energy", "africa"], cfg["lookback_hours"], include_kev=True)
    candidates = [
        i for i in items
        if i["id"] not in seen["scored"]
        and any(k in f"{i['title']} {i['summary']}".lower() for k in keywords)
    ]
    print(f"{len(items)} items, {len(candidates)} new keyword matches", file=sys.stderr)
    if not candidates:
        save_seen(seen)
        return

    recent = "\n".join(f"- {v['title']}" for v in seen["alerted"].values()) or "(none)"
    listing = "\n".join(f"id={i['id']} | {i['title']} ({i['source']})\n  {i['summary']}" for i in candidates[:40])
    try:
        scores = ask_claude_structured(ALERT_SYSTEM, ALERT_PROMPT.format(
            recent=recent, language=CONFIG["brief"]["language"], items=listing,
        ), "alert_scores", ALERT_SCHEMA, max_tokens=2000).get("scores")
        if not isinstance(scores, list):
            raise ValueError("Alert JSON is not a list")
    except (ValueError, json.JSONDecodeError, requests.RequestException) as exc:
        print(f"[warn] alert scoring skipped: {exc}", file=sys.stderr)
        save_seen(seen)
        return

    by_id = {i["id"]: i for i in candidates}
    for s in scores:
        item = by_id.get(str(s.get("id", "")).strip())
        if not item:
            continue
        seen["scored"][item["id"]] = {"at": now}
        try:
            score = int(s.get("score", 0))
        except (TypeError, ValueError):
            score = 0
        if score >= cfg["threshold"]:
            text = (
                f"🚨 <b>{html.escape(item['title'])}</b>\n\n{html.escape(s.get('alert', ''))}\n\n"
                f"<a href=\"{html.escape(item['link'], quote=True)}\">{html.escape(item['source'])}</a>"
                f" · urgency {score}/10"
            )
            send_text(text, dry)
            seen["alerted"][item["id"]] = {"at": now, "title": item["title"]}
    save_seen(seen)


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in {"daily", "alerts"}:
        sys.exit(__doc__)
    dry_run = "--dry-run" in sys.argv
    {"daily": run_daily, "alerts": run_alerts}[sys.argv[1]](dry_run)
