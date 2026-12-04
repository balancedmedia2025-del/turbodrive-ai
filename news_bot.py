"""
TurboDrive India - AI news bot
----------------------------------
Runs on a schedule (GitHub Actions). Each run it:
  1. Reads your news feeds (config.json -> "feeds") and any Blogger drafts whose title starts with "AI:"
  2. Skips items it has already handled
  3. Asks Google Gemini (free tier) to write an original Malayalam article (and optionally an English one)
  4. Saves each article to Blogger as a DRAFT with the right label
  5. Writes a short summary of the run (GitHub -> Actions -> the run)
  6. Links Malayalam and English posts together once both are published

Nothing is ever published without you. Secrets come from environment variables
(GitHub repository secrets) - never put keys in this file.
"""
import hashlib
import html
import json
import os
import re
import sys
import time

import feedparser
import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
STATE_PATH = os.path.join(HERE, "state.json")
STYLE_ML = open(os.path.join(HERE, "prompts", "style_ml.md"), encoding="utf-8").read()
STYLE_EN = open(os.path.join(HERE, "prompts", "style_en.md"), encoding="utf-8").read()

ENV = os.environ.get
DRY_RUN = ENV("DRY_RUN", "0") == "1"
UA = {"User-Agent": "TurboDriveMalayalamBot/1.0 (+https://turbodriveindia.com)"}


# ---------------------------------------------------------------- state
def load_state():
    if os.path.exists(STATE_PATH):
        return json.load(open(STATE_PATH, encoding="utf-8"))
    return {"seen": [], "pairs": []}


def save_state(st):
    st["seen"] = st["seen"][-3000:]
    json.dump(st, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def key_for(text):
    return hashlib.sha1(text.strip().lower().encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- log
def log(text):
    """Print to the run log and to the run summary page on GitHub."""
    print(text)
    path = ENV("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text.replace("\n", "  \n") + "\n\n")


def blogger_notes():
    """Your own notes: in the Blogger app, create a draft whose title starts with
    'AI:' and type the facts in the body. The bot rewrites it into a full article
    in the same draft (it stays a draft for you to check)."""
    ml_blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not ml_blog:
        return []
    res = blogger("GET", f"/blogs/{ml_blog}/posts",
                  params={"status": "draft", "view": "ADMIN", "fetchBodies": "true", "maxResults": 20})
    notes = []
    for p in res.get("items", []):
        title = p.get("title", "")
        if not title.lower().startswith("ai:"):
            continue
        body = BeautifulSoup(p.get("content", ""), "html.parser").get_text(" ", strip=True)
        notes.append({"title": title[3:].strip(), "link": "", "summary": (title[3:] + "\n" + body).strip(),
                      "source": "Editor's note", "is_note": True, "note_post_id": p["id"]})
    return notes


# ---------------------------------------------------------------- sources
def fetch_feed_items():
    items = []
    for f in CONFIG["feeds"]:
        try:
            d = feedparser.parse(f["url"], request_headers=UA)
        except Exception as e:  # keep going if one feed fails
            print("feed error", f["url"], e)
            continue
        for e in d.entries[: f.get("max_items", 5)]:
            title = html.unescape(e.get("title", "")).strip()
            if not title:
                continue
            if f.get("must_include") and not any(w.lower() in title.lower() for w in f["must_include"]):
                continue
            items.append({
                "title": title,
                "link": e.get("link", ""),
                "summary": BeautifulSoup(e.get("summary", ""), "html.parser").get_text(" ", strip=True),
                "source": f.get("name", ""),
                "label_hint": f.get("label", ""),
                "is_note": False,
            })
    return items


def fetch_page_text(url, limit=9000):
    if not url:
        return ""
    try:
        r = requests.get(url, headers=UA, timeout=25)
        r.raise_for_status()
    except Exception:
        return ""
    soup = BeautifulSoup(r.text, "html.parser")
    for t in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
        t.decompose()
    paras = [p.get_text(" ", strip=True) for p in soup.find_all(["p", "li", "td", "h2", "h3"])]
    text = "\n".join(p for p in paras if len(p) > 30)
    return text[:limit]


# ---------------------------------------------------------------- AI
def parse_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


class QuotaReached(Exception):
    pass


def gemini(system, user):
    """Call Google Gemini (free tier). Key comes from the GEMINI_API_KEY secret.
    If a model is busy (503) or out of free quota (429), wait and retry, then try the
    next model in config.json -> "fallback_models"."""
    models = [CONFIG["model"]] + [m for m in CONFIG.get("fallback_models", []) if m != CONFIG["model"]]
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 8192, "temperature": 0.4},
    }
    key = ENV("GEMINI_API_KEY", "").strip()
    quota_hits, last = 0, ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            r = requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=120)
            if r.status_code in (500, 502, 503, 504):  # busy: wait a little, retry, then next model
                last = f"{model} busy ({r.status_code})"
                time.sleep(15 * (attempt + 1))
                continue
            if r.status_code == 429:  # free limit for this model: try the next model
                quota_hits += 1
                last = f"{model} free limit reached"
                break
            if r.status_code == 404:  # model name not available: try the next one
                last = f"{model} not found"
                break
            if r.status_code >= 400:
                raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:300]}")
            data = r.json()
            if not data.get("candidates"):
                raise RuntimeError("Gemini returned no text: " + json.dumps(data)[:300])
            parts = data["candidates"][0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts)
    if quota_hits == len(models):
        raise QuotaReached("Gemini free limit reached on all models; remaining items wait for the next run")
    raise RuntimeError("Gemini unavailable right now (" + last + "). The story will be retried next run.")


def write_article(item, source_text, style, lang):
    labels = CONFIG["labels_ml"] if lang == "ml" else CONFIG["labels_en"]
    material = (
        f"SOURCE NAME: {item['source']}\n"
        f"SOURCE URL: {item['link'] or '(editor note, no URL)'}\n"
        f"HEADLINE: {item['title']}\n"
        f"SUMMARY: {item['summary']}\n\n"
        f"FULL TEXT (may be empty):\n{source_text}"
    )
    out = parse_json(gemini(style + "\n\nAllowed labels (pick exactly one): " + ", ".join(labels), material))
    if out.get("skip"):
        return None
    if out.get("label") not in labels:
        out["label"] = labels[0]
    out["slug"] = clean_slug(out.get("slug") or item["title"])
    return out


def clean_slug(text):
    """lowercase English words joined by hyphens, max 8 words (for SEO-friendly web addresses)"""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:8]) or "news"


def build_html(a, item, lang, draft=True):
    parts = [a["body_html"]]
    if item.get("link"):
        src = "ഉറവിടം" if lang == "ml" else "Source"
        parts.append(f'<p><small>{src}: <a href="{html.escape(item["link"])}" rel="nofollow noopener" '
                      f'target="_blank">{html.escape(item["source"] or item["link"])}</a></small></p>')
    if draft:
        notes = list(a.get("needs_check") or [])
        if lang == "ml":
            notes.append("SEO: in Post settings → Permalink → Custom permalink, enter: " + a["slug"])
        notes.append("Add a photo with alt text: " + a["title"])
        parts.insert(0, '<p style="background:#FFF4D6;padding:10px;border-radius:6px">'
                        '<b>BEFORE PUBLISHING (delete this box):</b><br>'
                        + "<br>".join("• " + html.escape(n) for n in notes) + "</p>")
    return "\n".join(parts)


# ---------------------------------------------------------------- blogger
_token = {"v": None, "t": 0}


def g_token():
    if _token["v"] and time.time() - _token["t"] < 3000:
        return _token["v"]
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": (ENV("GOOGLE_CLIENT_ID") or "").strip(),
        "client_secret": (ENV("GOOGLE_CLIENT_SECRET") or "").strip(),
        "refresh_token": (ENV("GOOGLE_REFRESH_TOKEN") or "").strip(),
        "grant_type": "refresh_token",
    }, timeout=30)
    if r.status_code >= 400:
        err = r.text[:300]
        hint = ""
        if "invalid_client" in err:
            hint = "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET don't match each other (or the client was deleted)."
        elif "invalid_grant" in err:
            hint = "GOOGLE_REFRESH_TOKEN is wrong, expired, or was made with a different client. Make a new one in OAuth Playground."
        elif "unauthorized_client" in err:
            hint = "The refresh token was made with a different Client ID/secret than the ones saved in GitHub."
        log(f"❌ Google login failed ({r.status_code}): {err}\n👉 {hint}")
        raise SystemExit(1)
    _token.update(v=r.json()["access_token"], t=time.time())
    return _token["v"]


def blogger(method, path, **kw):
    r = requests.request(method, "https://www.googleapis.com/blogger/v3" + path,
                         headers={"Authorization": "Bearer " + g_token()}, timeout=30, **kw)
    r.raise_for_status()
    return r.json()


def create_draft(blog_id, title, content, label, draft=True, slug=None):
    if DRY_RUN:
        kind = "draft" if draft else "PUBLISHED"
        addr = f"/{time.strftime('%Y/%m')}/{slug}.html" if (slug and not draft) else ""
        print(f"[{kind}:{blog_id}] {title} [{label}] {addr}\n{content[:400]}...\n")
        return {"id": "dry-" + key_for(title), "url": "https://www.turbodriveindia.com" + (addr or "/dry-run.html")}
    if draft or not slug:
        return blogger("POST", f"/blogs/{blog_id}/posts", params={"isDraft": "true" if draft else "false"},
                       json={"title": title, "content": content, "labels": [label]})
    # Blogger builds the web address from the title at first publish. Publish with the
    # English slug as the title, then switch to the real title: the clean address stays.
    post = blogger("POST", f"/blogs/{blog_id}/posts", params={"isDraft": "false"},
                   json={"title": slug.replace("-", " "), "content": content, "labels": [label]})
    return blogger("PATCH", f"/blogs/{blog_id}/posts/{post['id']}", json={"title": title})


def can_auto_publish(st, article):
    """Auto-publish only clean articles (nothing flagged), within the daily limit."""
    if not CONFIG.get("auto_publish") or article.get("needs_check"):
        return False
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))  # India date
    if st.get("pub_day") != today:
        st["pub_day"], st["pub_count"] = today, 0
    return st["pub_count"] < CONFIG.get("auto_publish_max_per_day", 3)


def link_published_pairs(st):
    """When both the Malayalam and English versions are live, add the hidden
    language link to the Malayalam post so the theme shows 'Read in English'."""
    ml_blog, en_blog = ENV("BLOG_ID_ML"), ENV("BLOG_ID_EN")
    if DRY_RUN or not en_blog:
        return
    keep = []
    for p in st["pairs"]:
        try:
            ml = blogger("GET", f"/blogs/{ml_blog}/posts/{p['ml']}", params={"view": "ADMIN"})
            en = blogger("GET", f"/blogs/{en_blog}/posts/{p['en']}", params={"view": "ADMIN"})
        except Exception:
            continue  # deleted or not reachable: drop the pair
        if ml.get("status") == "LIVE" and en.get("status") == "LIVE":
            tag = f'<span class="td-alt" data-lang="en" data-url="{en["url"]}">en</span>'
            if "td-alt" not in ml.get("content", ""):
                blogger("PATCH", f"/blogs/{ml_blog}/posts/{p['ml']}", json={"content": ml["content"] + tag})
                log(f"🔗 Linked Malayalam ↔ English: {ml['title']}")
        elif time.time() - p.get("t", 0) < 30 * 86400:
            keep.append(p)  # keep waiting up to 30 days
    st["pairs"] = keep


# ---------------------------------------------------------------- main
def main():
    st = load_state()
    ml_blog, en_blog = ENV("BLOG_ID_ML"), ENV("BLOG_ID_EN")
    make_en = CONFIG.get("make_english", False) and bool(en_blog)

    items = blogger_notes() + fetch_feed_items()
    made = errors = skipped = 0
    log(f"Found {len(items)} news item(s) to look at.")
    for item in items:
        if made >= CONFIG["max_drafts_per_run"]:
            break
        if not item["is_note"]:
            k = key_for(item["link"] or item["title"])
            if k in st["seen"]:
                continue
            st["seen"].append(k)

        text = "" if item["is_note"] else fetch_page_text(item["link"])
        try:
            a = write_article(item, text, STYLE_ML, "ml")
        except QuotaReached as e:
            st["seen"] = [x for x in st["seen"] if x != key_for(item["link"] or item["title"])]  # retry next run
            log("⏸ " + str(e))
            break
        except Exception as e:
            if not item["is_note"]:  # don't lose the story: retry it next run
                st["seen"] = [x for x in st["seen"] if x != key_for(item["link"] or item["title"])]
            errors += 1
            log(f"❌ AI error ({item['title'][:60]}): {str(e)[:400]}")
            if errors >= 3:
                log("Stopping this run after 3 AI errors. Fix the error above, then run again.")
                break
            continue
        if not a:
            skipped += 1
            print("skipped (not relevant):", item["title"])
            continue

        publish = can_auto_publish(st, a) and not item["is_note"]
        if item["is_note"]:
            # rewrite your 'AI:' note draft in place; it stays a draft
            post = blogger("PATCH", f"/blogs/{ml_blog}/posts/{item['note_post_id']}",
                           json={"title": a["title"], "content": build_html(a, item, "ml", True), "labels": [a["label"]]})
        else:
            post = create_draft(ml_blog, a["title"], build_html(a, item, "ml", not publish), a["label"],
                                draft=not publish, slug=a["slug"])
        if publish:
            st["pub_count"] += 1
            line = f"✅ Published automatically: {a['title']}\n🏷 {a['label']}\n🔗 {post.get('url', '')}"
        else:
            line = f"📝 New draft: {a['title']}\n🏷 {a['label']}"
            if a.get("needs_check"):
                line += "\n⚠️ Check: " + "; ".join(a["needs_check"])

        if make_en:
            try:
                e = write_article(item, text, STYLE_EN, "en")
                if e:
                    en_live = publish and not e.get("needs_check")
                    en_post = create_draft(en_blog, e["title"], build_html(e, item, "en", not en_live), e["label"],
                                           draft=not en_live, slug=e["slug"])
                    st["pairs"].append({"ml": post["id"], "en": en_post["id"], "t": time.time()})
                    line += "\n🇬🇧 English draft ready too"
            except Exception as ex:
                print("English draft failed:", ex)

        log(line)
        made += 1
        time.sleep(CONFIG.get("pause_seconds", 15))  # stay under free-tier per-minute limits

    link_published_pairs(st)
    save_state(st)
    log(f"Skipped as not relevant: {skipped}. AI errors: {errors}.")
    log(f"Done: {made} article(s) this run. Drafts are waiting in Blogger → Posts → Drafts.")


if __name__ == "__main__":
    sys.exit(main())
