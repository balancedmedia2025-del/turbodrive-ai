"""
Flying Turbo AI news bot  ·  flyingturbo.com

What it does on every run:
  1. Reads aviation news feeds (Google News searches listed in config.json).
  2. Skips stories it has already handled (remembered in seen.json).
  3. Asks Google Gemini (free tier) to write an original Malayalam article
     from the headline and summary only - it is told never to invent facts.
  4. Saves each article as a DRAFT in your Blogger blog, with a yellow
     "EDITOR CHECK" box listing anything you should verify first.
  5. Also turns your own notes into articles: any Blogger draft whose title
     starts with "AI:" is rewritten into a full Malayalam article (still a draft).

Secrets it needs (GitHub -> Settings -> Secrets and variables -> Actions):
  GEMINI_API_KEY, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN,
  FLYINGTURBO_BLOG_ID
"""

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import xml.etree.ElementTree as ET

import requests

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
STYLE = (HERE / "prompts" / "style_ml.md").read_text(encoding="utf-8")
SEEN_FILE = HERE / "seen.json"
UA = {"User-Agent": "Mozilla/5.0 (FlyingTurboBot; +https://www.flyingturbo.com)"}
SUMMARY = []


def log(msg):
    print(msg, flush=True)
    SUMMARY.append(msg)


def env(name):
    val = os.environ.get(name, "").strip()
    if not val:
        sys.exit(f"Missing secret: {name}. Add it in GitHub -> Settings -> Secrets and variables -> Actions.")
    return val


# ---------------------------------------------------------------- memory
def load_seen():
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"links": [], "titles": []}


def save_seen(seen):
    seen["links"] = seen["links"][-1500:]
    seen["titles"] = seen["titles"][-1500:]
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=1), encoding="utf-8")


def norm(title):
    title = re.sub(r"\s+-\s+[^-]+$", "", title)  # drop " - Source name"
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def similar(a, b):
    wa, wb = set(a.split()), set(b.split())
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.7


# ---------------------------------------------------------------- feeds
def strip_tags(text):
    return html.unescape(re.sub(r"<[^>]+>", " ", text or "")).strip()


def read_feeds():
    items = []
    now = datetime.now(timezone.utc)
    for url in CONFIG["feeds"]:
        try:
            r = requests.get(url, headers=UA, timeout=25)
            r.raise_for_status()
            root = ET.fromstring(r.content)
        except Exception as e:  # one bad feed should not stop the run
            log(f"⚠️ Feed skipped ({e.__class__.__name__}): {url[:80]}")
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            source = (it.findtext("source") or "").strip()
            desc = strip_tags(it.findtext("description"))
            pub = it.findtext("pubDate")
            try:
                when = parsedate_to_datetime(pub)
            except Exception:
                when = now
            age_h = (now - when).total_seconds() / 3600
            if title and link and age_h <= CONFIG.get("max_age_hours", 30):
                items.append({"title": title, "link": link, "source": source,
                              "summary": desc, "when": when.isoformat(), "age": age_h})
    items.sort(key=lambda x: x["age"])
    return items


# ---------------------------------------------------------------- Gemini
class QuotaReached(Exception):
    pass


def gemini(system, user):
    key = env("GEMINI_API_KEY")
    models = [CONFIG["model"]] + CONFIG.get("fallback_models", [])
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"temperature": 0.5, "responseMimeType": "application/json"},
    }
    last = ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            r = requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=120)
            if r.status_code == 200:
                try:
                    text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                    return json.loads(text)
                except (KeyError, IndexError, ValueError) as e:
                    last = f"{model}: unreadable answer ({e.__class__.__name__})"
                    break
            if r.status_code == 429:
                raise QuotaReached("Gemini free-tier limit reached for now")
            last = f"{model}: {r.status_code} {r.text[:160]}"
            if r.status_code in (500, 502, 503, 504):
                time.sleep(15 * (attempt + 1))
                continue
            break  # other errors: try the next model
    raise RuntimeError(last)


def write_article(material):
    user = (
        "Allowed labels: " + ", ".join(CONFIG["labels"]) + "\n\n"
        "MATERIAL (the only facts you may use):\n" + material
    )
    art = gemini(STYLE, user)
    for k in ("title", "html"):
        if not art.get(k):
            raise RuntimeError(f"answer had no {k}")
    if art.get("label") not in CONFIG["labels"]:
        art["label"] = "News"
    return art


# ---------------------------------------------------------------- Blogger
def access_token():
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": env("GOOGLE_CLIENT_ID"),
        "client_secret": env("GOOGLE_CLIENT_SECRET"),
        "refresh_token": env("GOOGLE_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Google login failed ({r.status_code}): {r.text[:200]}\n"
                 "Check GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN.")
    return r.json()["access_token"]


def blogger(method, path, token, **kw):
    url = "https://www.googleapis.com/blogger/v3/blogs/" + env("FLYINGTURBO_BLOG_ID") + path
    r = requests.request(method, url, headers={"Authorization": "Bearer " + token}, timeout=60, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"Blogger {r.status_code}: {r.text[:200]}")
    return r.json() if r.text else {}


def build_html(art, source_line):
    checks = [c for c in (art.get("check") or []) if str(c).strip()]
    box = ""
    if checks:
        lis = "".join(f"<li>{html.escape(str(c))}</li>" for c in checks)
        box = ('<div style="background:#fff7cc;border:2px solid #f5c400;border-radius:10px;padding:12px 16px;margin-bottom:18px">'
               "<strong>EDITOR CHECK (delete this box before publishing):</strong><ul>" + lis + "</ul></div>")
    return box + art["html"] + source_line


# ---------------------------------------------------------------- jobs
def do_note_drafts(token, budget):
    """Turn your own 'AI:' drafts into full articles."""
    done = 0
    data = blogger("GET", "/posts", token, params={"status": "draft", "fetchBodies": "true", "maxResults": 20})
    for post in data.get("items", []):
        if done >= budget:
            break
        if not post.get("title", "").strip().upper().startswith("AI:"):
            continue
        notes = strip_tags(post.get("content", ""))
        topic = post["title"].split(":", 1)[1].strip()
        material = f"Topic: {topic}\nEditor's notes:\n{notes}"
        art = write_article(material)
        body = build_html(art, "")
        blogger("PUT", f"/posts/{post['id']}", token, json={
            "id": post["id"], "title": art["title"], "content": body,
            "labels": [art["label"]],
        })
        log(f"✍️ Your note turned into a draft: {art['title']}")
        done += 1
        time.sleep(CONFIG.get("pause_seconds", 15))
    return done


def do_feed_news(token, budget, seen):
    made = 0
    items = read_feeds()
    log(f"📰 Found {len(items)} recent aviation stories in the feeds")
    for it in items:
        if made >= budget:
            break
        n = norm(it["title"])
        if it["link"] in seen["links"] or any(similar(n, t) for t in seen["titles"]):
            continue
        seen["links"].append(it["link"])
        seen["titles"].append(n)
        material = (f"Headline: {it['title']}\nPublished: {it['when']}\n"
                    f"Source: {it['source']}\nSummary: {it['summary']}")
        try:
            art = write_article(material)
        except QuotaReached:
            seen["links"].pop(); seen["titles"].pop()  # retry next run
            raise
        except Exception as e:
            seen["links"].pop(); seen["titles"].pop()
            log(f"⏭️ Could not write '{it['title'][:70]}': {e}. Will retry next run.")
            continue
        src = (f'<p style="font-size:14px;color:#5a6b80">Source: '
               f'<a href="{html.escape(it["link"])}" rel="nofollow noopener" target="_blank">'
               f'{html.escape(it["source"] or "original report")}</a></p>')
        post = {"title": art["title"], "content": build_html(art, src), "labels": [art["label"]]}
        publish = bool(CONFIG.get("auto_publish")) and not art.get("check")
        res = blogger("POST", "/posts", token, params={"isDraft": "false" if publish else "true"}, json=post)
        log(f"{'✅ Published' if publish else '📝 New draft'}: {art['title']}  [{art['label']}]  {res.get('url', '')}")
        made += 1
        save_seen(seen)
        time.sleep(CONFIG.get("pause_seconds", 15))
    return made


def main():
    if not os.environ.get("FLYINGTURBO_BLOG_ID", "").strip():
        log("⏸️ FLYINGTURBO_BLOG_ID secret not added yet. Skipping this run. "
            "Add it in Settings -> Secrets and variables -> Actions.")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("## Flying Turbo bot\n\n- " + SUMMARY[-1] + "\n")
        return
    seen = load_seen()
    token = access_token()
    budget = int(CONFIG.get("max_drafts_per_run", 4))
    try:
        budget -= do_note_drafts(token, budget)
        if budget > 0:
            do_feed_news(token, budget, seen)
    except QuotaReached as e:
        log(f"⏸️ {e}. The bot stops here and continues on the next run. No charge.")
    finally:
        save_seen(seen)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("## Flying Turbo bot run\n\n" + "\n".join(f"- {m}" for m in SUMMARY) + "\n")


if __name__ == "__main__":
    main()
