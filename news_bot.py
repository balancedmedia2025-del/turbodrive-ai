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
import calendar
import time

import feedparser
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
STATE_PATH = os.path.join(HERE, "state.json")
STYLE_ML = open(os.path.join(HERE, "prompts", "style_ml.md"), encoding="utf-8").read()
STYLE_EN = open(os.path.join(HERE, "prompts", "style_en.md"), encoding="utf-8").read()

def _en_rules():
    t = STYLE_EN
    t = re.sub(r"RESEARCH\n.*?\n\n", "", t, flags=re.S)
    return t.split("OUTPUT")[0].strip()


# Malayalam label -> English-edition label (same names the English theme menu uses)
EN_EDITION_LABEL = {"ഡ്രൈവ് റിപ്പോർട്ട്": "Drive Report", "ഇലക്ട്രിക് ബൈക്ക്": "Electric Bike",
                    "ഇലക്ട്രിക് കാർ": "Electric Car", "മോട്ടോർസ്പോർട്സ്": "Motorsport", "വരാനിരിക്കുന്നവ": "Upcoming",
                    "ഉടമസ്ഥ അനുഭവം": "Ownership", "ബൈക്ക് വീഡിയോ": "Bike Video", "കാർ വീഡിയോ": "Car Video",
                    "ഇവന്റ്സ്": "Events", "താരതമ്യം": "Comparison", "സ്കൂട്ടർ": "Scooters", "വീഡിയോ": "Video",
                    "ഇലക്ട്രിക്": "Electric", "വാർത്ത": "News", "ബൈക്ക്": "Bikes", "നിയമം": "Road Rules",
                    "ഗൈഡ്": "Guide", "വില": "Prices", "ലോഞ്ച്": "News"}
EN_IMPORTANT = re.compile(r"\b(launch|launched|launches|unveil|unveiled|debut|price|prices|priced|vs\.?|versus|"
                          r"review|drive|first look|sales|sold|bookings?|facelift|new|electric|ev|recall|"
                          r"rules?|toll|fastag|licen[cs]e|mvd|kerala)\b", re.I)


def want_english(item, st):
    """Pick the stories that also get an English edition (written in the SAME Gemini request)."""
    if not (CONFIG.get("make_english") and (ENV("BLOG_ID_EN") or CONFIG.get("blog_id_en"))):
        return False
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))
    if st.get("en_day") != today:
        st["en_day"], st["en_count"] = today, 0
    if st.get("en_count", 0) >= CONFIG.get("english_max_per_day", 10):
        return False
    if item.get("source") == "Official press release" or item.get("is_note"):
        return True
    return bool(EN_IMPORTANT.search(item.get("title", "") + " " + (item.get("summary") or "")[:300]))


ENV = os.environ.get
DRY_RUN = ENV("DRY_RUN", "0") == "1"
UA = {"User-Agent": "TurboDriveIndiaBot/1.1 (https://turbodriveindia.com) python-requests"}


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


def publish_ready():
    """Drafts you've checked and labelled PUBLISH: publish them with the English SEO web address,
    then restore the Malayalam title, remove the yellow box and the PUBLISH label."""
    ml_blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not ml_blog:
        return
    res = blogger("GET", f"/blogs/{ml_blog}/posts",
                  params={"status": "draft", "view": "ADMIN", "fetchBodies": "true", "maxResults": 50})
    for p in res.get("items", []):
        labels = p.get("labels") or []
        title, content = p.get("title", ""), p.get("content", "")
        asked = any(all(w in title for w in r) for r in CONFIG.get("publish_draft_titles", []) if r)
        if not asked and not any(l.strip().lower() == "publish" for l in labels):
            # drafts that were held ONLY because no photo was found: publish them now (photo added later)
            box = next((b for b in BeautifulSoup(content, "html.parser").find_all("p")
                        if "BEFORE PUBLISHING" in b.get_text()), None)
            if not (box and CONFIG.get("auto_publish") and not CONFIG.get("auto_publish_requires_image")):
                continue
            notes = [n.strip() for n in box.get_text(" ").split("•")[1:] if n.strip()]
            if not notes or not all(n.startswith(("TO PUBLISH", "No verified photo", "Add a photo",
                                                  "Photo from the brand")) for n in notes):
                continue
            log("📢 Draft held only for a photo - publishing: " + title[:70])
        soup = BeautifulSoup(content, "html.parser")
        slug, q, lab, br = "", "", "", ""
        tag = soup.find("span", class_="td-slug")
        if tag:
            slug = clean_slug(tag.get("data-slug", ""))
            q, lab, br = tag.get("data-q", ""), tag.get("data-label", ""), tag.get("data-brand", "")
            # keep the hidden span: later runs need the model name to add / fix photos
        for box in soup.find_all("p"):
            if "BEFORE PUBLISHING" in box.get_text():
                if not slug:
                    m = re.search(r"(?:enter:|address /)\s*([a-z0-9-]+)", box.get_text())
                    slug = clean_slug(m.group(1)) if m else ""
                box.decompose()
        if not slug:
            slug = clean_slug(" ".join(re.findall(r"[A-Za-z0-9]+", title)))
        if not soup.find("img"):   # you didn't add a photo: the bot adds one
            br = br or next((l for l in labels if l in CONFIG.get("brand_sites", {})), "")
            img = find_image(q or " ".join(slug.split("-")[:3]), lab or next((l for l in labels if l in GENERIC_Q), ""), br)
            if img:
                fig = BeautifulSoup(build_html({"title": title, "body_html": "", "image": img}, {}, "ml", False), "html.parser")
                soup.insert(0, fig)
        keep = [l for l in labels if l.strip().lower() != "publish"]
        body = {"content": str(soup), "labels": keep}
        try:
            if slug and slug != "news":
                blogger("PATCH", f"/blogs/{ml_blog}/posts/{p['id']}", json=dict(body, title=slug.replace("-", " ")))
                blogger("POST", f"/blogs/{ml_blog}/posts/{p['id']}/publish")
                post = blogger("PATCH", f"/blogs/{ml_blog}/posts/{p['id']}", json={"title": title})
            else:
                blogger("PATCH", f"/blogs/{ml_blog}/posts/{p['id']}", json=body)
                post = blogger("POST", f"/blogs/{ml_blog}/posts/{p['id']}/publish")
            log(f"🚀 Published your checked draft: {title}\n🔗 {post.get('url', '')}")
        except Exception as e:
            log(f"❌ Could not publish '{title}': {str(e)[:300]}")


def remove_old_sources(st):
    """One-time clean-up: delete the 'ഉറവിടം: …' / 'Source: …' line from every existing post
    (published and drafts). Photo credits are kept - the photo licences require them."""
    if st.get("sources_removed") or CONFIG.get("show_source", False):
        return
    blogs = [b for b in (ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))) if b]
    if DRY_RUN or not blogs:
        return
    fixed = 0
    for blog in blogs:
        for status in ("live", "draft", "scheduled"):
            token = None
            while True:
                params = {"status": status, "view": "ADMIN", "fetchBodies": "true", "maxResults": 50}
                if token:
                    params["pageToken"] = token
                res = blogger("GET", f"/blogs/{blog}/posts", params=params)
                for p in res.get("items", []):
                    content = p.get("content", "")
                    if "ഉറവിടം" not in content and "Source:" not in content:
                        continue
                    soup = BeautifulSoup(content, "html.parser")
                    hit = False
                    for sm in soup.find_all("small"):
                        t = sm.get_text(" ", strip=True)
                        if t.startswith("ഉറവിടം") or t.startswith("Source:"):
                            (sm.parent if sm.parent and sm.parent.name == "p" else sm).decompose()
                            hit = True
                    if hit:
                        blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                        fixed += 1
                token = res.get("nextPageToken")
                if not token:
                    break
    st["sources_removed"] = True
    log(f"🧹 Removed the source line from {fixed} existing post(s).")


def hide_off_topic(st):
    """One-time clean-up: published posts that are not about vehicles (e.g. the Odisha liquor tragedy)
    are moved back to drafts - nothing is deleted, you can delete or re-publish them in Blogger."""
    if st.get("off_topic_hidden_v1") or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    blog = ENV("BLOG_ID_ML")
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN",
                                                         "fetchBodies": "true", "maxResults": 60})
    for p in res.get("items", []):
        key = BeautifulSoup(p.get("content", ""), "html.parser").find("span", class_="td-key")
        src = key.get("data-t", "") if key else ""
        if src and not looks_auto(src):
            blogger("POST", f"/blogs/{blog}/posts/{p['id']}/revert")
            log(f"🚫 Not a vehicle story - moved back to drafts: {p.get('title', '')[:70]}")
    st["off_topic_hidden_v1"] = True


def unpublish_listed(st):
    """Posts you want taken down: config.json -> unpublish_titles (each entry = words that must all be
    in the title). They go back to drafts - nothing is deleted."""
    rules = [r for r in CONFIG.get("unpublish_titles", []) if r]
    if not rules or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    blog = ENV("BLOG_ID_ML")
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN", "maxResults": 60})
    for p in res.get("items", []):
        t = p.get("title", "")
        if any(all(w in t for w in r) for r in rules):
            blogger("POST", f"/blogs/{blog}/posts/{p['id']}/revert")
            log(f"🗂 Moved back to drafts (listed in unpublish_titles): {t[:70]}")



def unpublish_ids(st):
    """config.json -> unpublish_ids: post IDs to move back to drafts (nothing is deleted).
    Each ID is handled once; remove it from the list to allow re-publishing it later."""
    ids = [str(i) for i in CONFIG.get("unpublish_ids", []) if str(i).isdigit()]
    blog = ENV("BLOG_ID_ML")
    if not ids or DRY_RUN or not blog:
        return
    done = set(st.get("unpublished_ids", []))
    n = 0
    for pid in ids:
        if pid in done:
            continue
        try:
            p = blogger("GET", f"/blogs/{blog}/posts/{pid}", params={"view": "ADMIN", "fetchBody": "false"})
            if p.get("status") == "LIVE":
                blogger("POST", f"/blogs/{blog}/posts/{pid}/revert")
                n += 1
                log(f"🗂 Thin post moved back to drafts: {p.get('title', '')[:70]}")
            done.add(pid)
        except Exception as ex:
            print("unpublish_ids:", pid, ex)
    st["unpublished_ids"] = sorted(done)
    if n:
        log(f"🗂 {n} thin posts moved back to drafts (AdSense clean-up). Nothing deleted.")

def fix_wrong_model_photos(st):
    """One-time repair: posts whose top photo is a car the story is not about (e.g. an EV-charging
    story that got a Honda City photo because 'electricity' contains 'city'). The wrong photo is
    removed; the photo fixer then looks for the right one on later runs."""
    if st.get("model_photo_fix_v1") or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    blog = ENV("BLOG_ID_ML")
    owner = {}
    for name, d in (CONFIG.get("model_photos") or {}).items():
        for ph in (d.get("photos") if isinstance(d, dict) else d) or []:
            owner[ph[0]] = owner[_mirrored(ph[0])] = name
    for status in ("live", "draft"):
        res = blogger("GET", f"/blogs/{blog}/posts", params={"status": status, "view": "ADMIN",
                                                             "fetchBodies": "true", "maxResults": 50})
        for p in res.get("items", []):
            soup = BeautifulSoup(p.get("content", ""), "html.parser")
            fig = soup.find("figure")
            img = fig.find("img") if fig else None
            name = owner.get(img.get("src")) if img else None
            if not name:
                continue
            key = soup.find("span", class_="td-key")
            src = key.get("data-t", "") if key else ""
            k = key.get("data-k", "") if key else ""
            mt = [w for w in _model_tokens(name) if w not in NAME_FILLER]
            if not src or (mt and "".join(mt) in k) or _same_model(model_from_text(src, p.get("title", "")) or "-", name):
                continue
            fig.decompose()
            tag = soup.find("span", class_="td-slug")
            if tag:
                tag["data-q"] = ""
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
            log(f"🖼 Wrong car photo ({name}) removed from: {p.get('title', '')[:70]}")
    st["model_photo_fix_v1"] = True


def swap_photos(st):
    """Photo changes you ask Claude for: config.json -> photo_swaps
    [{"post": "part of the post address", "old": "part of the old photo address", "new": "full new photo URL"}].
    Each is done once."""
    swaps = [w for w in CONFIG.get("photo_swaps", []) if w.get("post") and (w.get("new") or w.get("remove"))]
    done = st.setdefault("photo_swaps_done", [])
    todo = [w for w in swaps if json.dumps(w, sort_keys=True) not in done]
    if not todo or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    cache = {}
    for w in todo:
        blog = (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))) if w.get("blog") == "en" else ENV("BLOG_ID_ML")
        if blog not in cache:   # all live posts, not just the latest 100
            items, tok = [], None
            for _ in range(8):
                prm = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 100}
                if tok:
                    prm["pageToken"] = tok
                r = blogger("GET", f"/blogs/{blog}/posts", params=prm)
                items += r.get("items", [])
                tok = r.get("nextPageToken")
                if not tok:
                    break
            cache[blog] = {"items": items}
        res = cache[blog]
        if not any(w["post"] in p.get("url", "") for p in res.get("items", [])):
            log(f"🖼 photo swap: story not found yet: {w['post']}")
            continue   # try again next run
        for p in res.get("items", []):
            if w["post"] not in p.get("url", ""):
                continue
            soup = BeautifulSoup(p.get("content", ""), "html.parser")
            imgs = [i for i in soup.find_all("img") if not w.get("old") or w["old"] in i.get("src", "")]
            if not imgs and w.get("new") and not w.get("old"):   # story has no photo yet: put one at the top
                fig = BeautifulSoup(f'<figure style="margin:16px 0"><img src="{w["new"]}" alt="{w.get("caption", "")}" '
                                    f'title="{w.get("caption", "")}" loading="lazy" style="width:100%;height:auto"/></figure>',
                                    "html.parser")
                first = soup.find("p")
                (first.insert_after(fig) if first else soup.insert(0, fig))
                imgs = []
                if w.get("gallery"):
                    for g in reversed(w["gallery"]):
                        fig.insert_after(BeautifulSoup(f'<figure style="margin:16px 0"><img src="{g[0]}" alt="{g[1]}" title="{g[1]}" loading="lazy" style="width:100%;height:auto"/></figure>', "html.parser"))
                blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                log(f"🖼 Photo added as asked: {p.get('title', '')[:70]}")
                break
            if imgs and w.get("remove"):   # wrong photo and no right one yet: take it out
                (imgs[0].find_parent("figure") or imgs[0]).decompose()
                blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                log(f"🖼 Wrong photo removed as asked: {p.get('title', '')[:70]}")
            elif imgs:
                imgs[0]["src"] = w["new"]
                for a in ("srcset", "width", "height"):
                    if a in imgs[0].attrs:
                        del imgs[0][a]
                if w.get("drop_later_copies"):   # the same photo also stuck lower in the post: remove that copy
                    for extra in soup.find_all("img")[1:]:
                        if extra.get("src") == w["new"]:
                            (extra.find_parent("figure") or extra).decompose()
                if w.get("caption"):   # also fix the caption under the photo
                    imgs[0]["alt"] = imgs[0]["title"] = w["caption"]
                    fig = imgs[0].find_parent("figure")
                    cap = fig.find("figcaption") if fig else None
                    if cap:
                        cap.string = w["caption"]
                if w.get("gallery"):   # extra photos right after the main one
                    anchor = imgs[0].find_parent("figure") or imgs[0]
                    have = {i.get("src") for i in soup.find_all("img")}
                    for g in reversed(w["gallery"]):
                        if g[0] not in have:
                            anchor.insert_after(BeautifulSoup(f'<figure style="margin:16px 0"><img src="{g[0]}" alt="{g[1]}" title="{g[1]}" loading="lazy" style="width:100%;height:auto"/></figure>', "html.parser"))
                blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                log(f"🖼 Photo changed as asked: {p.get('title', '')[:70]}")
            break
        done.append(json.dumps(w, sort_keys=True))


def topic_backfill(st):
    """Old posts that only have a TurboDrive title card get a matching photo from your library
    (toll plaza, road safety, car modification, traffic police ...: config.json -> topic_photos).
    Matching uses the headline only. Up to 'topic_backfill_per_run' posts per run (default 20)."""
    blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not blog or not CONFIG.get("topic_photos"):
        return
    done = st.setdefault("topic_backfill_done", [])
    limit, changed, page, seen = CONFIG.get("topic_backfill_per_run", 20), 0, None, 0
    lib = _library_files()
    while changed < limit and seen < 600:
        params = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 100}
        if page:
            params["pageToken"] = page
        res = blogger("GET", f"/blogs/{blog}/posts", params=params)
        for p in res.get("items", []):
            seen += 1
            if p["id"] in done or changed >= limit:
                continue
            soup = BeautifulSoup(p.get("content", ""), "html.parser")
            img = soup.find("img")
            if not img or "-card" not in img.get("src", ""):
                continue
            title = p.get("title", "")
            pic = None
            for folder, words in CONFIG["topic_photos"].items():
                if any(_has_word(title, w) for w in words):
                    pics = sorted(f for f in lib if f.lower().startswith(f"library/{folder}/"))
                    if pics:
                        pic = pics[int(p["id"][-6:]) % len(pics)]
                        break
            if not pic:
                continue
            img["src"] = f"https://cdn.jsdelivr.net/gh/{_library_repo()}@main/{pic}"
            for a in ("srcset", "width", "height"):
                if a in img.attrs:
                    del img[a]
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
            done.append(p["id"])
            changed += 1
            log(f"🗂 Title card replaced with library photo ({pic.split('/')[1]}): {title[:70]}")
        page = res.get("nextPageToken")
        if not page:
            break
    if changed:
        print(f"topic backfill: {changed} post(s) updated")


def caption_attr_backfill(st):
    """One-time: move photo captions in published posts into data-cap (see _caption)."""
    blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not blog or not CONFIG.get("caption_attr") or st.get("caption_attr_done"):
        return
    page, n = None, 0
    while True:
        params = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 50}
        if page:
            params["pageToken"] = page
        res = blogger("GET", f"/blogs/{blog}/posts", params=params)
        for p in res.get("items", []):
            soup = BeautifulSoup(p.get("content", ""), "html.parser")
            changed = False
            for fc in soup.find_all("figcaption"):
                txt = fc.get_text(" ", strip=True)
                if txt and not fc.get("data-cap"):
                    fc["data-cap"] = txt
                    fc.clear()
                    changed = True
            fig = soup.find("figure")   # posts written by hand: <p><small>caption</small></p> right after the photo
            nxt = fig.find_next_sibling() if fig else None
            if nxt is not None and nxt.name == "p" and nxt.find("small") and len(nxt.get_text(strip=True)) < 160 \
                    and not fig.find("figcaption"):
                cap = soup.new_tag("figcaption", attrs={"class": "td-cap", "data-cap": nxt.get_text(" ", strip=True),
                                                        "style": "font-size:12px;color:#888;margin-top:4px;text-align:center"})
                fig.append(cap)
                nxt.decompose()
                changed = True
            if changed:
                blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                n += 1
        page = res.get("nextPageToken")
        if not page or time_left() < 2:
            break
    if not page:
        st["caption_attr_done"] = True
    log(f"🏷 Photo captions moved out of Google descriptions in {n} posts" + ("" if not page else " (continuing next run)"))


def restore_posts(st):
    """One-time repairs (8 Dec): wrong photos that replaced title cards (building, other scooters) -> card back."""
    if st.get("restore_v3") or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    blog = ENV("BLOG_ID_ML")
    lib = "https://cdn.jsdelivr.net/gh/" + _library_repo() + "@main/2026/12/"
    fixes = {"italjet-dragster-459": lib + "italjet-dragster-459-silver-black-price-specs-card.jpg",
             "suzuki-e-access": lib + "suzuki-e-access-price-cut-india-card.jpg"}
    bad = ("M%C3%BCnster", "DSC_8248", "Honda_PS125i")
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN",
                                                         "fetchBodies": "true", "maxResults": 100})
    tries = st.setdefault("photo_tries2", {})
    for p in res.get("items", []):
        url, content = p.get("url", ""), p.get("content", "")
        card = next((c for k, c in fixes.items() if k in url), None)
        if not card:
            continue
        soup = BeautifulSoup(content, "html.parser")
        for im in soup.find_all("img"):
            if any(x in im.get("src", "") for x in bad) or im.get("alt", "") == "Suzuki Access":
                (im.find_parent("figure") or im).decompose()
        new = str(soup)
        if card not in new:
            new = (f'<figure style="margin:0 0 16px"><img src="{card}" alt="{html.escape(p.get("title", ""))}" '
                   f'loading="lazy" style="width:100%;height:auto"/></figure>') + new
        tries["card-" + p["id"]] = 24       # no more automatic swaps on these two
        if new != content:
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": new})
            log(f"🔧 Post repaired: {p.get('title', '')[:70]}")
    st["restore_v3"] = True

def strip_rival_photos(st):
    """One-time clean-up: single-model stories (e.g. Innova Hycross facelift) that got photos of their
    rivals (Kia Carens Clavis, BYD eMAX 7...) - those rival photos are removed. Comparisons/lists keep theirs.
    Only model photos (English model name as caption) are touched - never the main photo."""
    if st.get("rival_photo_fix_v2") or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    blog = ENV("BLOG_ID_ML")
    ml_multi = ("താരതമ്യ", "മികച്ച", "വരാനിരിക്കുന്ന", "ടോപ്പ്", "എതിരാളി", " vs ")
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN",
                                                         "fetchBodies": "true", "maxResults": 60})
    for p in res.get("items", []):
        soup = BeautifulSoup(p.get("content", ""), "html.parser")
        key = soup.find("span", class_="td-key")
        src = key.get("data-t", "") if key else ""
        if MULTI_WORDS.search(src) or any(w in p.get("title", "") for w in ml_multi):
            continue
        figs = [f for f in soup.find_all("figure") if f.find("img")]
        if len(figs) < 2:
            continue
        tag = soup.find("span", class_="td-slug")
        keep = set(_tokens(src)) | set(_tokens(tag.get("data-q", "") if tag else ""))
        m = re.search(r"/library/([a-z0-9-]+)/", figs[0].find("img").get("src", ""))
        if m:
            keep |= set(m.group(1).split("-"))
        if not _model_tokens(" ".join(keep)):
            continue          # main model unknown: leave the post alone
        removed = []
        for f in figs[1:]:
            alt = f.find("img").get("alt", "")
            if re.search(r"[\u0D00-\u0D7F]", alt):
                continue      # Malayalam caption = not a model photo
            mt = set(_model_tokens(alt))
            if mt and not mt <= keep:
                removed.append(alt)
                f.decompose()
        if not removed:
            continue
        for h in soup.find_all("h2"):       # an empty 'ചിത്രങ്ങൾ' gallery heading goes too
            if h.get_text(strip=True) in ("ചിത്രങ്ങൾ", "Photos") and not h.find_next("figure"):
                h.decompose()
        blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
        log(f"🧹 Rival photos removed ({', '.join(removed)[:80]}): {p.get('title', '')[:60]}")
    st["rival_photo_fix_v2"] = True

def fix_wrong_brand_photos(st):
    """One-time repair: posts about ONE model that got a general brand photo (e.g. the Kia Carens story
    that got a Carnival photo) - the wrong photo is removed and the correct model photo added, if known."""
    if st.get("brand_photo_fix_v2") or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    blog = ENV("BLOG_ID_ML")
    brand_urls = {ph[0] for d in (CONFIG.get("brand_photos") or {}).values() for ph in d.get("photos", [])}
    brand_urls |= {_mirrored(u) for u in brand_urls}
    for status in ("live", "draft"):
        res = blogger("GET", f"/blogs/{blog}/posts", params={"status": status, "view": "ADMIN",
                                                             "fetchBodies": "true", "maxResults": 50})
        for p in res.get("items", []):
            soup = BeautifulSoup(p.get("content", ""), "html.parser")
            tag = soup.find("span", class_="td-slug")
            key = soup.find("span", class_="td-key")
            q = tag.get("data-q", "") if tag else ""
            if not _curated(q):   # published posts lost the td-slug note - use the source headline instead
                q = model_from_text(q, key.get("data-t", "") if key else "", key.get("data-k", "") if key else "",
                                    p.get("title", "")) or q
            if not _model_tokens(q):
                continue
            bad = [f for f in soup.find_all("figure") if f.find("img") and f.find("img").get("src") in brand_urls
                   and not _curated(q) or (f.find("img") and f.find("img").get("src") in brand_urls
                   and f.find("img").get("src") not in [x["url"] for x in _curated(q, many=True)])]
            if not bad:
                continue
            for f in bad:
                f.decompose()
            html_out = str(soup)
            img = find_image(q, brand=tag.get("data-brand", "") if tag else "")
            if img:
                html_out = _figure(img, img.get("caption") or q).replace("margin:16px 0", "margin:0 0 16px") + html_out
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": html_out})
            log(f"🧹 Wrong brand photo removed{' and correct ' + q + ' photo added' if img else ''}: {p.get('title', '')[:60]}")
    st["brand_photo_fix_v2"] = True


def backfill_photos(st):
    """Published posts that went live without a photo: every run the bot tries again (max 3 posts per run,
    max 4 tries per post). As soon as a correct, AI-checked photo of the model is found - or you add one to
    the photo library - it is put at the top of the post automatically."""
    blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not blog:
        return
    tries = st.setdefault("photo_tries2", {})
    st["_cards_tried"] = 0
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN", "fetchBodies": "true",
                                                         "maxResults": 25})
    items = res.get("items", [])
    for pid in [str(i) for i in CONFIG.get("backfill_ids", [])]:   # older posts listed by hand
        if any(x.get("id") == pid for x in items) or st.get("photo_tries2", {}).get("list-" + pid, 0) >= 4:
            continue
        try:
            x = blogger("GET", f"/blogs/{blog}/posts/{pid}", params={"view": "ADMIN"})
            if x.get("status") == "LIVE" and "<img" not in x.get("content", ""):
                x["_listed"] = True
                items.append(x)
        except Exception as ex:
            print("backfill_ids:", pid, ex)
    done = 0
    for p in items:
        if done >= CONFIG.get("backfill_per_run", 8) + (8 if p.get("_listed") else 0) or time_left() < 7:   # keep time for today's news
            break
        content = p.get("content", "")
        card = re.search(r'<img[^>]+src="[^"]*-card\.(?:png|jpg)', content)
        if card:
            # title-card posts: keep looking for a real photo (up to 24 tries), then swap it in
            ck = "card-" + p["id"]
            if tries.get(ck, 0) >= 24 or st.get("_cards_tried", 0) >= 2:
                continue
            st["_cards_tried"] = st.get("_cards_tried", 0) + 1
            tries[ck] = tries.get(ck, 0) + 1
            last_try = False
        else:
            tk = ("list-" + p["id"]) if p.get("_listed") else p["id"]
            if "<img" in content or tries.get(tk, 0) >= 5:
                continue
            last_try = tries.get(tk, 0) >= (1 if p.get("_listed") else 3)   # if still nothing, a title card
        soup = BeautifulSoup(content, "html.parser")
        tag = soup.find("span", class_="td-slug")
        key = soup.find("span", class_="td-key")
        q = tag.get("data-q", "") if tag else ""
        src_title = key.get("data-t", "") if key else ""
        if not _curated(q):
            found = model_from_text(q, src_title, key.get("data-k", "") if key else "", p.get("title", ""))
            q = found or q
        if card and not _model_tokens(q):
            m = re.search(r'/([a-z0-9-]+)-card\.(?:png|jpg)', content)
            q = (model_from_text(m.group(1).replace("-", " ")) if m else "") or q
            if not _model_tokens(q):
                continue          # a title card is only ever swapped for an exact photo of the model
        if not tag and not key and not q:
            log("🖼 post without bot data and no known model - add a photo by hand: " + p.get("title", "")[:60])
        if not card:
            tries[tk] = tries.get(tk, 0) + 1
        done += 1
        br = tag.get("data-brand", "") if tag else ""
        sl = CONFIG.get("scene_labels", ["മോട്ടോർസ്പോർട്സ്"])
        racing = (tag.get("data-label", "") if tag else "") in sl or any(l in sl for l in p.get("labels", []))
        img, alt = (find_image(q, brand=br), q) if _model_tokens(q) else (None, p.get("title", ""))
        if img and img.get("caption"):
            alt = img["caption"]
        if not img and not card and (racing or not _model_tokens(q)):
            img = place_photo(src_title, p.get("title", ""))
            alt = (img or {}).get("caption") or alt
        if not img and not card and (racing or not _model_tokens(q)):
            img = topic_photo(src_title, p.get("title", ""), br)
        if not img and not card and (not _model_tokens(q) or any(l in CONFIG.get("brand_grid_labels", ["വില"]) for l in p.get("labels", []))):
            img = brand_photo(br, src_title, p.get("title", ""))
        if not img and not card and not _model_tokens(q) and src_title:
            img = official_story_photo(src_title)
            alt = (img or {}).get("caption") or alt
        if not _model_tokens(q):
            q = model_from_text(src_title, p.get("title", "")) or q   # a model story never gets a random scene photo
        if not img and not card and (racing or not _model_tokens(q)):
            sc = (tag.get("data-scene", "") if tag else "") or scene_for(p.get("title", ""))
            img = find_scene_image(sc, src_title)
        if not img and last_try:
            img = last_resort_photo({"image_query": q, "brand": br, "title": p.get("title", ""),
                                     "label": tag.get("data-label", "") if tag else "",
                                     "slug": (tag.get("data-slug", "") if tag else "") or "post-" + p["id"]},
                                    src_title)
        if img and card and img.get("card"):
            img = None
        if img and card:
            # remove the title card, the real photo goes in its place
            for fig in soup.find_all("figure"):
                im = fig.find("img")
                if im and re.search(r"-card\.(?:png|jpg)", im.get("src", "")):
                    fig.decompose()
            content = str(soup)
            log(f"🔁 Title card replaced with a real photo: {p.get('title', '')[:70]}")
        if img:
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}",
                    json={"content": (_grid_html(img) if img.get("grid") else
                                      _figure(img, alt).replace("margin:16px 0", "margin:0 0 16px")) + content})
            log(f"🖼 Photo added to published post: {p.get('title', '')[:70]}")


def fix_old_photos(st):
    """One-time clean-up of posts made by the OLD bot: removes every 'പ്രതീകാത്മക ചിത്രം' /
    'Representative image' stock photo and every title card, then puts in an AI-checked photo of the
    exact model if one can be found (otherwise the post simply has no photo - never a wrong one)."""
    if st.get("old_photos_fixed_v2"):
        return
    blogs = [b for b in (ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))) if b]
    if DRY_RUN or not blogs:
        return
    removed = replaced = 0
    for blog in blogs:
        for status in ("live", "draft", "scheduled"):
            token = None
            while True:
                params = {"status": status, "view": "ADMIN", "fetchBodies": "true", "maxResults": 50}
                if token:
                    params["pageToken"] = token
                res = blogger("GET", f"/blogs/{blog}/posts", params=params)
                for p in res.get("items", []):
                    content = p.get("content", "")
                    if "<figcaption" not in content:
                        continue
                    soup = BeautifulSoup(content, "html.parser")
                    hit = False
                    unlinked = False
                    for fc in soup.find_all("figcaption"):     # credit as plain grey text, not a red link
                        for a_tag in fc.find_all("a"):
                            a_tag.unwrap()
                            unlinked = True
                        fc["style"] = "font-size:11px;color:#777;margin-top:4px"
                        fc["class"] = "td-credit"
                    for fig in soup.find_all("figure"):
                        cap = fig.get_text(" ", strip=True)
                        if "പ്രതീകാത്മക" in cap or "Representative image" in cap or cap == "TurboDrive India":
                            fig.decompose()
                            hit = True
                    if not hit:
                        if unlinked:
                            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                        continue
                    removed += 1
                    tag = soup.find("span", class_="td-slug")
                    q = tag.get("data-q", "") if tag else ""
                    brand = tag.get("data-brand", "") if tag else ""
                    img = None
                    try:
                        img = find_image(q, brand=brand) if q else None
                    except Exception as e:
                        print("photo search failed:", e)
                    html_out = str(soup)
                    if img:
                        lang = "en" if blog == (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))) else "ml"
                        html_out = _figure(img, q, lang).replace('margin:16px 0', 'margin:0 0 16px') + html_out
                        replaced += 1
                    blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": html_out})
                    log(f"🧹 Wrong photo removed{' and exact-model photo added' if img else ''}: {p.get('title', '')[:70]}")
                token = res.get("nextPageToken")
                if not token:
                    break
    st["old_photos_fixed_v2"] = True
    log(f"🧹 Old stock photos removed from {removed} post(s); {replaced} got a checked photo of the exact model.")


def blog_memory():
    """Stories already on the blog (published + drafts, newest 150): their model keys,
    source links and original headlines - so the same story is never written twice."""
    mem = {"models": {}, "src": set(), "titles": []}
    blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not blog:
        return mem
    days = CONFIG.get("same_model_days", 3)
    for status in ("live", "draft"):
        token, got = None, 0
        while got < 150:
            params = {"status": status, "view": "ADMIN", "fetchBodies": "true", "maxResults": 50}
            if token:
                params["pageToken"] = token
            res = blogger("GET", f"/blogs/{blog}/posts", params=params)
            for p in res.get("items", []):
                got += 1
                c = p.get("content", "")
                try:
                    ts = time.mktime(time.strptime(p.get("updated", p.get("published", ""))[:19], "%Y-%m-%dT%H:%M:%S"))
                except Exception:
                    ts = time.time()
                for m in re.finditer(r'class="td-key"[^>]*data-k="([^"]*)"[^>]*data-src="([^"]*)"(?:[^>]*data-t="([^"]*)")?', c):
                    if m.group(1) and time.time() - ts < days * 86400:
                        mem["models"][m.group(1)] = ts
                    if m.group(2):
                        mem["src"].add(m.group(2))
                    if m.group(3):
                        mem["titles"].append(html.unescape(m.group(3)))
                for m in re.finditer(r'data-q="([^"]*)"', c):   # older drafts
                    k = re.sub(r"[^a-z0-9]", "", m.group(1).lower())
                    if k and time.time() - ts < days * 86400:
                        mem["models"][k] = ts
            token = res.get("nextPageToken")
            if not token:
                break
    return mem


def merge_labels(st):
    """One-time: move existing posts from merged labels (e.g. ലോഞ്ച് -> വാർത്ത)."""
    merge = CONFIG.get("label_merge", {})
    done = st.setdefault("merged_labels", [])
    todo = {a: b for a, b in merge.items() if a not in done}
    blogs = [b for b in (ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))) if b]
    if not todo or DRY_RUN or not blogs:
        return
    moved = 0
    for blog in blogs:
        for old, new in todo.items():
            for status in ("live", "draft", "scheduled"):
                token = None
                while True:
                    params = {"status": status, "view": "ADMIN", "labels": old, "maxResults": 50, "fetchBodies": "false"}
                    if token:
                        params["pageToken"] = token
                    res = blogger("GET", f"/blogs/{blog}/posts", params=params)
                    for p in res.get("items", []):
                        labels = p.get("labels") or []
                        if old not in labels:
                            continue
                        newl = [new if l == old else l for l in labels]
                        newl = list(dict.fromkeys(newl))
                        blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"labels": newl})
                        moved += 1
                    token = res.get("nextPageToken")
                    if not token:
                        break
    st["merged_labels"] = done + list(todo)
    log(f"🏷 Moved {moved} post(s): " + ", ".join(f"{a} → {b}" for a, b in todo.items()))


# ---------------------------------------------------------------- press releases (Gmail)
_gtoken = {"v": None, "t": 0}


def gmail_token():
    """Press-release mailbox. If GMAIL_REFRESH_TOKEN is set (a separate email id just for press
    releases), that account is read; otherwise the blog owner's Google account."""
    rt = (ENV("GMAIL_REFRESH_TOKEN") or "").strip()
    if not rt:
        return g_token()
    if _gtoken["v"] and time.time() - _gtoken["t"] < 3000:
        return _gtoken["v"]
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": (ENV("GMAIL_CLIENT_ID") or ENV("GOOGLE_CLIENT_ID") or "").strip(),
        "client_secret": (ENV("GMAIL_CLIENT_SECRET") or ENV("GOOGLE_CLIENT_SECRET") or "").strip(),
        "refresh_token": rt, "grant_type": "refresh_token"}, timeout=30)
    if r.status_code >= 400:
        log(f"❌ Press-release Gmail login failed ({r.status_code}): {r.text[:200]}\n"
            "👉 Make a new GMAIL_REFRESH_TOKEN in OAuth Playground (scope gmail.modify) with the press-release email id.")
        raise PermissionError("gmail login failed")
    _gtoken.update(v=r.json()["access_token"], t=time.time())
    return _gtoken["v"]


def gmail(method, path, **kw):
    r = requests.request(method, "https://gmail.googleapis.com/gmail/v1/users/me" + path,
                         headers={"Authorization": "Bearer " + gmail_token()}, timeout=30, **kw)
    if r.status_code == 403 and "insufficient" in r.text.lower():
        raise PermissionError("no Gmail permission")
    r.raise_for_status()
    return r.json() if r.text else {}


def _label_id(name, create=False):
    for l in gmail("GET", "/labels").get("labels", []):
        if l.get("name", "").lower() == name.lower():
            return l["id"]
    if create:
        return gmail("POST", "/labels", json={"name": name, "labelListVisibility": "labelShow",
                                              "messageListVisibility": "show"})["id"]
    return None


def _b64(data):
    import base64
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _pdf_text(raw):
    try:
        import io
        from pypdf import PdfReader
        return "\n".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(raw)).pages[:15])
    except Exception as e:
        print("PDF read failed:", e)
        return ""


def _docx_text(raw, imgs=None):
    """Text (and photos) from an attached Word file."""
    try:
        import io, zipfile, html as _h
        z = zipfile.ZipFile(io.BytesIO(raw))
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
        paras = []
        for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
            t = "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", p))
            if t.strip():
                paras.append(_h.unescape(t))
        if imgs is not None:
            for n in z.namelist():
                if n.startswith("word/media/") and n.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    imgs.append((n.split("/")[-1], z.read(n)))
        return "\n".join(paras)
    except Exception as e:
        print("Word file read failed:", e)
        return ""


def _mail_text(msg_id, part, out, imgs=None):
    """Collect the email's text (plain text preferred over HTML), the text of attached PDFs,
    and attached / embedded photos (into imgs)."""
    mime, body = part.get("mimeType", ""), part.get("body", {})
    name = (part.get("filename") or "").lower()
    subs = part.get("parts", []) or []
    if imgs is not None and mime.startswith("image/") and body.get("attachmentId") and mime != "image/gif":
        att = gmail("GET", f"/messages/{msg_id}/attachments/{body['attachmentId']}")
        imgs.append((part.get("filename") or "photo.jpg", _b64(att.get("data", ""))))
        return
    if name.endswith(".pdf") and body.get("attachmentId"):
        att = gmail("GET", f"/messages/{msg_id}/attachments/{body['attachmentId']}")
        out.append("ATTACHED PDF (" + part["filename"] + "):\n" + _pdf_text(_b64(att.get("data", ""))))
        return
    if name.endswith(".docx") and body.get("attachmentId"):
        att = gmail("GET", f"/messages/{msg_id}/attachments/{body['attachmentId']}")
        out.append("ATTACHED WORD FILE (" + part["filename"] + "):\n" + _docx_text(_b64(att.get("data", "")), imgs))
        return
    if name:
        return
    if mime == "multipart/alternative" and subs:
        plain = [x for x in subs if x.get("mimeType") == "text/plain"]
        subs = plain or subs
        return _mail_text(msg_id, subs[0] if plain else subs[-1], out, imgs)
    if mime == "text/plain" and body.get("data"):
        out.append(_b64(body["data"]).decode("utf-8", "ignore"))
    elif mime == "text/html" and body.get("data"):
        out.append(BeautifulSoup(_b64(body["data"]).decode("utf-8", "ignore"), "html.parser").get_text("\n", strip=True))
    for sub in subs:
        _mail_text(msg_id, sub, out, imgs)


def host_photo(raw, name, slug, n):
    """Resize a press photo (max 1600px wide, JPEG) and store it in your public images repo on GitHub.
    Returns its web address (served fast by the jsDelivr CDN), or None if it's a tiny logo/icon."""
    repo, token = CONFIG.get("pr_images_repo", ""), ENV("IMAGES_TOKEN", "").strip()
    if not repo or not token:
        return None
    try:
        import io, base64
        from PIL import Image
        try:   # iPhone photos (.HEIC)
            from pillow_heif import register_heif_opener
            register_heif_opener()
        except Exception:
            pass
        im = Image.open(io.BytesIO(raw))
        if im.width < 500 or im.height < 300:          # logos, signatures, icons
            return None
        im = im.convert("RGB")
        im.thumbnail((1600, 1600))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85, optimize=True)
        path = time.strftime("%Y/%m/") + f"{slug[:60]}-{n}.jpg"
        r = requests.put(f"https://api.github.com/repos/{repo}/contents/{path}", timeout=60,
                         headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
                         json={"message": "press photo: " + path, "content": base64.b64encode(buf.getvalue()).decode()})
        if r.status_code not in (200, 201):
            print("photo upload failed:", r.status_code, r.text[:200])
            return None
        return {"url": f"https://cdn.jsdelivr.net/gh/{repo}@main/{path}", "w": im.width, "h": im.height}
    except Exception as e:
        print("photo skipped:", name, e)
        return None


def pr_photo_fix(st):
    """Press photos that were missed (e.g. iPhone .HEIC files): config.json -> pr_photo_fix
    [{"subject": "word in the email subject", "post": "part of the post address"}].
    Puts the email's photos into the post in place of the title card. Only touches posts still showing a card."""
    fixes = [f for f in CONFIG.get("pr_photo_fix", []) if f.get("subject") and f.get("post")]
    blog = ENV("BLOG_ID_ML")
    if not fixes or DRY_RUN or not blog:
        return
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN",
                                                         "fetchBodies": "true", "maxResults": 100})
    for f in fixes:
        p = next((x for x in res.get("items", []) if f["post"] in x.get("url", "")), None)
        if not p:
            continue
        soup = BeautifulSoup(p.get("content", ""), "html.parser")
        first = soup.find("img")
        if not first or "card" not in first.get("src", ""):
            continue   # already fixed
        try:
            found = gmail("GET", "/messages", params={"q": f'subject:({f["subject"]}) newer_than:30d', "maxResults": 5})
        except Exception as e:
            log(f"❌ Photo fix: Gmail search failed: {str(e)[:150]}")
            continue
        photos = []
        for m in found.get("messages", []):
            msg = gmail("GET", f"/messages/{m['id']}", params={"format": "full"})
            _mail_text(m["id"], msg.get("payload", {}), [], photos)
            if photos:
                break
        slug = f["post"].rstrip("/").split("/")[-1].replace(".html", "") + "-pr"
        hosted = [h for h in (host_photo(raw, n, slug, i) for i, (n, raw) in
                              enumerate(photos[:CONFIG.get("pr_max_images", 4)], 1)) if h]
        if not hosted:
            log(f"🖼 Photo fix: no usable photo found in the email for {f['post']}")
            continue
        first["src"] = hosted[0]["url"]
        first["width"], first["height"] = str(hosted[0]["w"]), str(hosted[0]["h"])
        if "srcset" in first.attrs:
            del first["srcset"]
        if len(hosted) > 1:
            alt = html.escape(p.get("title", ""))
            extra = "<h2>ചിത്രങ്ങൾ</h2>" + "".join(
                f'<figure style="margin:0 0 14px"><img src="{h["url"]}" alt="{alt}" width="{h["w"]}" '
                f'height="{h["h"]}" loading="lazy" style="width:100%;height:auto"/></figure>' for h in hosted[1:])
            soup.append(BeautifulSoup(extra, "html.parser"))
        blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
        log(f"🖼 Press photos added ({len(hosted)}): {p.get('title', '')[:70]}\n🔗 {p.get('url', '')}")


LABEL_EN = {"വാർത്ത": "NEWS", "വരാനിരിക്കുന്നവ": "UPCOMING", "ഇലക്ട്രിക്": "ELECTRIC", "ബൈക്ക്": "BIKES",
            "സ്കൂട്ടർ": "SCOOTERS", "വില": "PRICES", "നിയമം": "ROAD RULES", "മോട്ടോർസ്പോർട്സ്": "MOTORSPORT",
            "ഇവന്റ്സ്": "EVENTS", "ഗൈഡ്": "GUIDE", "ഡ്രൈവ് റിപ്പോർട്ട്": "DRIVE REPORT", "ഉടമസ്ഥ അനുഭവം": "OWNERSHIP"}


def branded_card(a):
    """When no photo of the exact vehicle exists: a clean TurboDrive title card (1200x675) with the
    model / topic name, instead of an unrelated stock photo. Needs the photo storage (IMAGES_TOKEN)."""
    if not ENV("IMAGES_TOKEN", "").strip() or not CONFIG.get("pr_images_repo"):
        return None
    try:
        import io
        from PIL import Image, ImageDraw, ImageFont
        W, H = 1200, 675
        im = Image.new("RGB", (W, H), (11, 11, 11))
        d = ImageDraw.Draw(im)
        red = (200, 16, 46)
        d.polygon([(W - 300, 0), (W, 0), (W, H), (W - 460, H)], fill=(24, 24, 24))
        d.polygon([(W - 340, 0), (W - 304, 0), (W - 464, H), (W - 500, H)], fill=red)
        d.rectangle([0, H - 14, W, H], fill=red)

        def font(size, bold=True):
            for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                      "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
                try:
                    return ImageFont.truetype(f, size)
                except Exception:
                    pass
            return ImageFont.load_default(size)
        d.text((64, 56), "TURBO", font=font(40), fill=(255, 255, 255))
        d.text((64 + d.textlength("TURBO", font=font(40)), 56), "DRIVE", font=font(40), fill=red)
        d.text((64 + d.textlength("TURBODRIVE ", font=font(40)), 66), "INDIA", font=font(26, False), fill=(170, 170, 170))
        tag = LABEL_EN.get(a.get("label", ""), "NEWS")
        tw = d.textlength(tag, font=font(26))
        d.rounded_rectangle([64, 250, 64 + tw + 36, 296], radius=8, fill=red)
        d.text((82, 257), tag, font=font(26), fill=(255, 255, 255))
        name = (a.get("image_query") or a.get("brand") or "").strip().upper() or "AUTO NEWS"
        def wrap(sz):
            lines, cur = [], ""
            for w in name.split():
                t = (cur + " " + w).strip()
                if d.textlength(t, font=font(sz)) > 660 and cur:
                    lines.append(cur)
                    cur = w
                else:
                    cur = t
            return lines + [cur]
        size = 88
        lines = wrap(size)
        while (len(lines) > 2 or max(d.textlength(x, font=font(size)) for x in lines) > 660) and size > 40:
            size -= 6
            lines = wrap(size)
        y = 330
        for ln in lines[:2]:
            d.text((64, y), ln, font=font(size), fill=(255, 255, 255))
            y += size + 14
        d.text((64, H - 70), "turbodriveindia.com", font=font(24, False), fill=(170, 170, 170))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        h = host_photo(buf.getvalue(), "card.png", a.get("slug", "news"), "card")
        if h:
            return {"url": h["url"], "page": h["url"], "card": True, "credit": "TurboDrive India",
                    "w": h["w"], "h": h["h"]}
    except Exception as e:
        print("title card failed:", e)
    return None


def last_resort_photo(a, *texts):
    """Every post must have a photo. When nothing exact was found: a topic photo for general
    stories, else a clean TurboDrive title card with the model / topic name (never a wrong car)."""
    if a.get("image"):
        return a["image"]
    if not _model_tokens(a.get("image_query") or ""):
        im = topic_photo(*texts, a.get("title", ""), a.get("brand") or "")
        if im:
            return im
    if CONFIG.get("title_cards", True):
        im = branded_card(a)
        if im:
            print("🪧 no exact photo - TurboDrive title card used")
            return im
    return None


EV_RX = re.compile(r"(\belectric\b|\bev\b|\bevs\b|\be-|\bkwh\b|ather|ola s1|ola electric|iqube|chetak|vida|ultraviolette|"
                   r"revolt|e vitara|xev|be 6|nexon ev|ev6|ev9|ioniq|byd|tesla|vinfast|windsor|comet ev|zs ev|tvs x\b|"
                   r"ഇലക്ട്രിക്|ഇവി\b|ഇ-സ്കൂട്ടർ|ചാർജിങ്)", re.I)
TWO_W_RX = re.compile(r"(scooter|motorcycle|\bbike|two-wheeler|2w\b|ather|ola s1|iqube|chetak|vida|ultraviolette|revolt|"
                      r"e-access|tvs x\b|activa e|qc1|സ്കൂട്ടർ|ബൈക്ക്|ഇരുചക്ര)", re.I)


def ev_labels(labels, *texts):
    """Electric stories also go to 'ഇലക്ട്രിക് കാർ' or 'ഇലക്ട്രിക് ബൈക്ക്' (scooters + motorcycles)."""
    t = " ".join(x for x in texts if x)
    two_w = any(l in labels for l in ("ബൈക്ക്", "സ്കൂട്ടർ")) or bool(TWO_W_RX.search(t))
    is_ev = "ഇലക്ട്രിക്" in labels or bool(EV_RX.search(t))
    if not is_ev:
        return labels
    out = list(labels) + ["ഇലക്ട്രിക്", "ഇലക്ട്രിക് ബൈക്ക്" if two_w else "ഇലക്ട്രിക് കാർ"]
    return list(dict.fromkeys(out))


def ev_relabel(st):
    """One-time: sort existing posts into the new Electric cars / Electric bikes sections, and video posts
    into Car videos / Bike videos."""
    if st.get("ev_relabel_v1") or DRY_RUN or not ENV("BLOG_ID_ML"):
        return
    blog = ENV("BLOG_ID_ML")
    token, n = None, 0
    while True:
        params = {"status": "live", "view": "ADMIN", "maxResults": 100, "fetchBodies": "false"}
        if token:
            params["pageToken"] = token
        res = blogger("GET", f"/blogs/{blog}/posts", params=params)
        for p in res.get("items", []):
            labels = p.get("labels") or []
            text = p.get("title", "") + " " + p.get("url", "").replace("-", " ")
            new = labels
            if any(l in labels for l in ("ഇലക്ട്രിക്", "ബൈക്ക്", "സ്കൂട്ടർ", "വാർത്ത", "വില", "വരാനിരിക്കുന്നവ")):
                new = ev_labels(labels, text)
            if "വീഡിയോ" in labels:
                new = list(dict.fromkeys(new + ["ബൈക്ക് വീഡിയോ" if TWO_W_RX.search(text) else "കാർ വീഡിയോ"]))
            if new != labels:
                blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"labels": new})
                n += 1
        token = res.get("nextPageToken")
        if not token:
            break
    log(f"⚡ Sorted {n} older posts into Electric cars / Electric bikes / Car videos / Bike videos")
    st["ev_relabel_v1"] = True


def send_mail(to, subject, body):
    import base64
    from email.mime.text import MIMEText
    msg = MIMEText(body, "plain", "utf-8")
    msg["To"], msg["Subject"] = to, subject
    gmail("POST", "/messages/send", json={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()})


def usage_check(st):
    """Once a day: count this month's GitHub Actions minutes (private repo: 2,000 free) and email a warning
    at 1,500 / 1,800 / 1,950 minutes, before the bot stops."""
    token, repo, to = ENV("GITHUB_TOKEN"), ENV("GITHUB_REPOSITORY"), CONFIG.get("usage_alert_email", "")
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))
    if not token or not repo or not to or st.get("usage_day") == today:
        return
    import math, datetime
    month = today[:7]
    mins, page = 0, 1
    while page <= 20:
        r = requests.get(f"https://api.github.com/repos/{repo}/actions/runs",
                         params={"created": f">={month}-01", "per_page": 100, "page": page},
                         headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}, timeout=30)
        runs = r.json().get("workflow_runs", []) if r.ok else []
        for x in runs:
            if x.get("run_started_at") and x.get("status") == "completed":
                a = datetime.datetime.fromisoformat(x["run_started_at"].replace("Z", "+00:00"))
                b = datetime.datetime.fromisoformat(x["updated_at"].replace("Z", "+00:00"))
                mins += max(1, math.ceil((b - a).total_seconds() / 60))
        if len(runs) < 100:
            break
        page += 1
    st["usage_day"] = today
    st["usage_minutes"] = mins
    limit = CONFIG.get("actions_free_minutes", 2000)
    sent = st.setdefault("usage_alerts", {}).setdefault(month, [])
    print(f"⏱ GitHub minutes used this month: about {mins} of {limit}")
    for level in (1500, 1800, 1950):
        if mins >= level and level not in sent:
            left = max(0, limit - mins)
            try:
                send_mail(to, f"TurboDrive bot: {mins} of {limit} free GitHub minutes used",
                          f"This month the bot has used about {mins} of its {limit} free GitHub Actions minutes "
                          f"({left} left).\n\nWhen they run out, GitHub stops ALL bot runs (news and press releases) "
                          f"until your next billing month.\n\nTo keep it running free: make the turbodrive-ai repo public "
                          f"(Settings > Danger Zone > Change visibility), or ask Claude to reduce the number of runs.\n\n- TurboDrive bot")
                sent.append(level)
                log(f"📧 Minutes warning emailed ({mins} used)")
            except Exception as e:
                print("Minutes warning email failed:", str(e)[:150])
            break


def notify_published(title, url, subject=""):
    """Email you when a forwarded press release goes live (config notify_email, until notify_until)."""
    to, until = CONFIG.get("notify_email", ""), CONFIG.get("notify_until", "")
    if not to or (until and time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800)) > until):
        return
    try:
        import base64
        from email.mime.text import MIMEText
        body = (f"Your press release is now live on TurboDrive India.\n\n{title}\n{url}\n\n"
                f"Original email: {subject}\n\n- TurboDrive bot")
        msg = MIMEText(body, "plain", "utf-8")
        msg["To"], msg["Subject"] = to, "Published: " + title[:120]
        gmail("POST", "/messages/send", json={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()})
        print("📧 Notification sent to", to)
    except Exception as e:
        print("Notification email failed:", str(e)[:150])


def press_releases(st):
    """Press releases you forward (Gmail label "TurboDrive PR") are rewritten in Malayalam and
    PUBLISHED straight away - no approval needed. Each email is marked "TD-Published" afterwards."""
    ml_blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not ml_blog or not CONFIG.get("press_releases", True):
        return 0
    label = CONFIG.get("pr_label", "TurboDrive PR")
    try:
        lid = _label_id(label)
        if not lid:
            log(f"ℹ️ Press releases: Gmail label '{label}' not found in the press-release inbox - create it with exactly this name")
            return 0
        done = _label_id("TD-Published", create=True)
        senders = [x.strip() for x in CONFIG.get("pr_senders", []) if x.strip()]
        if senders:   # no Gmail filter needed: mail from your own address(es) counts as a press release
            who = " OR ".join(f"from:{x}" for x in senders)
            res = gmail("GET", "/messages", params={"q": f'(label:"{label}" OR {who}) -label:TD-Published newer_than:14d',
                                                     "maxResults": CONFIG.get("pr_max_per_run", 3)})
        else:
            res = gmail("GET", "/messages", params={"labelIds": lid, "q": "-label:TD-Published newer_than:14d",
                                                     "maxResults": CONFIG.get("pr_max_per_run", 3)})
    except PermissionError:
        log("ℹ️ Press releases: the bot doesn't have Gmail permission yet (see setup step for press releases).")
        return 0
    count = 0
    print(f"📧 Press-release inbox connected: {len(res.get('messages', []))} new mail(s) with label '{label}'")
    for m in res.get("messages", []):
        msg = gmail("GET", f"/messages/{m['id']}", params={"format": "full"})
        heads = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
        if lid not in (msg.get("labelIds") or []):
            # picked up by sender address only: accept it only if Gmail confirms it really came from that address
            auth = " ".join(h["value"] for h in msg.get("payload", {}).get("headers", [])
                            if h["name"].lower() == "authentication-results").lower()
            if "dmarc=pass" not in auth and not ("spf=pass" in auth and "dkim=pass" in auth):
                gmail("POST", f"/messages/{m['id']}/modify", json={"addLabelIds": [done]})
                log(f"🛡 Press release ignored - sender could not be verified: {heads.get('from', '')[:60]}")
                continue
        parts, photos = [], []
        _mail_text(m["id"], msg.get("payload", {}), parts, photos)
        text = "\n\n".join(p for p in parts if p.strip())[:15000]
        subject = re.sub(r"^\s*(fwd?|fw|re)\s*:\s*", "", heads.get("subject", ""), flags=re.I).strip()
        item = {"title": subject or "Press release", "link": "", "source": "Official press release",
                "summary": "This is an OFFICIAL PRESS RELEASE from the company. Its facts are confirmed - "
                           "do not list them in needs_check. From: " + heads.get("from", ""),
                "is_note": False}
        try:
            a = write_article(item, text, STYLE_ML, "ml")
        except QuotaReached as e:
            log("⏸ " + str(e))
            break
        except Exception as e:
            log(f"❌ Press release '{subject[:60]}' failed (retry next run): {str(e)[:200]}")
            try:   # 'TD-Wait': the Gmail watcher stops re-starting the bot for it; the 11 AM / 7 PM runs retry it
                gmail("POST", f"/messages/{m['id']}/modify", json={"addLabelIds": [_label_id("TD-Wait", create=True)]})
            except Exception:
                pass
            continue
        if not a:
            gmail("POST", f"/messages/{m['id']}/modify", json={"addLabelIds": [done]})
            log(f"⏭ Press release skipped: {subject[:80]} (remove the TD-Published label from that email to try again)")
            continue
        a["needs_check"] = []
        hosted = []
        for i, (fname, raw) in enumerate(photos[:CONFIG.get("pr_max_images", 4)], 1):
            h = host_photo(raw, fname, a["slug"], i)
            if h:
                hosted.append(h)
        who = a.get("brand") or "Company"
        if hosted:
            first = hosted[0]
            a["image"] = {"url": first["url"], "page": first["url"], "official": True,
                          "credit": f"{who} (official website)", "w": first["w"], "h": first["h"]}
            if len(hosted) > 1:
                a["body_html"] += "<h2>ചിത്രങ്ങൾ</h2>" + "".join(
                    f'<figure style="margin:0 0 14px"><img src="{h["url"]}" alt="{html.escape(a["title"])}" '
                    f'width="{h["w"]}" height="{h["h"]}" loading="lazy" style="width:100%;height:auto" '
                    f'title="ചിത്രം: {html.escape(who)}"/></figure>'
                    for h in hosted[1:])
        else:
            a["image"] = find_image(a.get("image_query"), a.get("label", ""), a.get("brand", ""))
        a["image"] = last_resort_photo(a, a.get("title", ""))
        post = create_draft(ml_blog, a["title"], build_html(a, item, "ml", False), a["labels"],
                            draft=not CONFIG.get("pr_auto_publish", True), slug=a["slug"])
        gmail("POST", f"/messages/{m['id']}/modify", json={"addLabelIds": [done]})
        count += 1
        log(f"📨 Press release published: {a['title']}\n🖼 {len(hosted)} press photo(s) used\n🔗 {post.get('url', '')}")
        notify_published(a["title"], post.get("url", ""), subject)
        time.sleep(CONFIG.get("pause_seconds", 15))
    return count


# ---------------------------------------------------------------- sources
AUTO_WORDS = {"car", "cars", "suv", "suvs", "sedan", "hatchback", "mpv", "bike", "bikes", "motorcycle", "motorcycles",
              "scooter", "scooters", "ev", "evs", "electric", "vehicle", "vehicles", "automobile", "auto", "automotive",
              "bus", "buses", "truck", "trucks", "lorry", "taxi", "cab", "cabs", "rickshaw", "tractor", "tyre", "tyres",
              "tire", "tires", "fuel", "petrol", "diesel", "cng", "lpg", "charging", "charger", "battery", "highway",
              "expressway", "road", "roads", "traffic", "toll", "fastag", "licence", "license", "driving", "driver",
              "drivers", "rider", "riders", "helmet", "challan", "rto", "mvd", "ksrtc", "metro", "ferry", "boat",
              "launch", "launched", "variant", "variants", "price", "prices", "sales", "bookings", "deliveries",
              "showroom", "dealer", "dealership", "motorsport", "racing", "f1", "rally", "airbag", "airbags", "adas",
              "ncap", "crash", "engine", "mileage", "range", "maruti", "suzuki", "tata", "mahindra", "hyundai", "kia",
              "toyota", "honda", "mg", "skoda", "volkswagen", "renault", "nissan", "jeep", "citroen", "byd", "bmw",
              "mercedes", "audi", "volvo", "porsche", "lexus", "jsw", "vinfast", "tesla", "yamaha", "bajaj", "tvs",
              "hero", "ather", "ola", "ultraviolette", "triumph", "ktm", "harley", "kawasaki", "ducati", "enfield",
              "jawa", "yezdi", "aprilia", "vespa", "piaggio", "ashok", "leyland", "eicher", "force", "isuzu",
              "transport", "parking", "airport", "airports", "aviation", "flight", "flights", "airline",
              "airlines", "aircraft", "dgca", "train", "trains", "railway", "railways", "vande", "flyover", "bypass", "nh", "nhai", "pothole", "potholes", "registration"}
NON_AUTO_WORDS = {"liquor", "hooch", "spurious", "murder", "murdered", "rape", "raped", "cricket", "ipl", "football",
                  "film", "movie", "actor", "actress", "election", "elections", "poll", "polls", "sensex", "nifty",
                  "gold", "temple", "festival", "covid", "dengue", "school", "exam", "exams", "weather", "rain",
                  "cyclone", "earthquake", "terror", "terrorist", "army", "war", "protest", "strike", "stabbed",
                  "suicide", "drugs", "smuggling", "court", "verdict", "bail"}


USED_LISTING = re.compile(r"\b(used 20\d\d|pre-owned|preowned|second[- ]hand|for sale|olx|cars24|spinny)\b", re.I)
LAUNCH_CLAIM = re.compile(r"(വിപണിയിൽ|പുറത്തിറക്കി|അവതരിപ്പിച്ചു|launched|launches|unveiled)", re.I)
LAUNCH_SRC = re.compile(r"\b(launch|launched|launches|introduce[sd]?|unveil(?:s|ed)?|debut(?:s|ed)?|rolls out|"
                        r"rolled out|price[sd]? at|priced|arrives|goes on sale|on sale|bookings open)\b", re.I)


def looks_auto(title, summary=""):
    """Keeps the site about vehicles only: a story whose headline is about something else
    (e.g. a liquor tragedy, cricket, an election) is skipped before the AI writes it."""
    t = set(re.findall(r"[a-z0-9]+", (title or "").lower()))
    s = set(re.findall(r"[a-z0-9]+", (summary or "").lower()[:600]))
    if t & NON_AUTO_WORDS and not (t & AUTO_WORDS - {"road", "roads", "toll", "driver", "drivers", "launch",
                                                      "price", "prices", "range", "transport", "metro"}):
        return False
    return bool((t | s) & AUTO_WORDS)



TREND_STRICT = re.compile(r"\b(car|cars|bike|bikes|scooter|scooters|motorcycle|motorcycles|suv|suvs|sedan|hatchback|mpv|"
                          r"electric vehicle|automobile|auto expo|showroom|mvd|rto|challan|traffic fine|"
                          r"driving licen[cs]e|fastag|toll plaza|petrol price|diesel price|road accident)\b", re.I)
TREND_BRANDS = re.compile(r"\b(maruti|suzuki|tata motors|tata|mahindra|hyundai|kia|toyota|honda|mg motor|mg|skoda|volkswagen|"
                          r"renault|nissan|citroen|jeep|bmw|mercedes|audi|volvo|lexus|porsche|jaguar|land rover|byd|tesla|"
                          r"vinfast|ola electric|ather|tvs|bajaj|hero motocorp|royal enfield|yamaha|ktm|kawasaki|triumph|"
                          r"harley|jawa|yezdi|ultraviolette|ducati|lamborghini|ferrari|mclaren|formula 1|f1|motogp)\b", re.I)


def trend_items(st):
    """Google Trends 'Trending now' (India): vehicle searches people are making right now.
    Each becomes a news item; while config trends_auto_publish is false they are saved as DRAFTS
    and listed in turbodrive-images/site/trends.json, which the TurboDrive Follow script emails."""
    if not CONFIG.get("trends_watch", True) or DRY_RUN:
        return []
    try:
        r = requests.get(CONFIG.get("trends_rss", "https://trends.google.com/trending/rss?geo=IN"), timeout=20,
                         headers={"User-Agent": "Mozilla/5.0 (TurboDrive news bot)"})
        soup = BeautifulSoup(r.text, "html.parser")
    except Exception as e:
        print("trends fetch failed:", str(e)[:120])
        return []
    seen = st.setdefault("trends_seen", {})
    now = time.time()
    for k in [k for k, t in seen.items() if now - t > 7 * 86400]:
        seen.pop(k, None)
    out = []
    for it in soup.find_all("item")[:40]:
        q = it.find("title").get_text(" ", strip=True) if it.find("title") else ""
        if not q or q.lower() in seen:
            continue
        traffic = it.find("ht:approx_traffic").get_text(strip=True) if it.find("ht:approx_traffic") else ""
        news = []
        for n in it.find_all("ht:news_item"):
            t = n.find("ht:news_item_title")
            u = n.find("ht:news_item_url")
            s = n.find("ht:news_item_source")
            if t and u:
                news.append((html.unescape(t.get_text(" ", strip=True)), u.get_text(strip=True),
                             s.get_text(" ", strip=True) if s else ""))
        if not news:
            continue
        joined = q + " " + " ".join(n[0] for n in news)
        if not (TREND_STRICT.search(joined) or TREND_BRANDS.search(joined)):
            continue
        seen[q.lower()] = now
        title, link, src = news[0]
        out.append({"published": "", "title": title, "link": link,
                    "summary": f"Trending on Google in India: '{q}' ({traffic} searches). " + " | ".join(n[0] for n in news[1:3]),
                    "source": src, "label_hint": "", "is_note": False, "trend": q, "traffic": traffic})
        log(f"🔥 Google Trends vehicle topic: {q} ({traffic}) - {title[:70]}")
        if len(out) >= CONFIG.get("trends_per_run", 2):
            break
    return out


def save_trend_alerts(st):
    """Writes the latest trend drafts to turbodrive-images/site/trends.json (read by the email alert)."""
    alerts = st.get("trend_alerts", [])[-30:]
    repo, token = _library_repo(), ENV("IMAGES_TOKEN", "").strip()
    if not alerts or not repo or not token or DRY_RUN or not st.get("_trend_new"):
        return
    try:
        import base64
        path = "site/trends.json"
        hdr = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
        g = requests.get(f"https://api.github.com/repos/{repo}/contents/{path}", headers=hdr, timeout=30)
        body = {"message": "trends: update alerts", "content": base64.b64encode(
            json.dumps({"updated": int(time.time()), "alerts": alerts}, ensure_ascii=False, indent=1).encode()).decode()}
        if g.status_code == 200:
            body["sha"] = g.json().get("sha")
        r = requests.put(f"https://api.github.com/repos/{repo}/contents/{path}", headers=hdr, json=body, timeout=30)
        print("trends.json saved" if r.status_code in (200, 201) else f"trends.json failed {r.status_code}")
        st.pop("_trend_new", None)
    except Exception as e:
        print("trends.json skipped:", str(e)[:120])

def fetch_feed_items(start=0):
    """Reads every feed, then mixes them in turn (car, bike, EV, Kerala…) so each run
    covers different topics instead of only the first feed. 'start' rotates the order each run."""
    per_feed = []
    feeds = CONFIG["feeds"]
    feeds = feeds[start % len(feeds):] + feeds[:start % len(feeds)] if feeds else []
    for f in feeds:
        items = []
        try:
            d = feedparser.parse(f["url"], request_headers=UA)
        except Exception as e:  # keep going if one feed fails
            print("feed error", f["url"], e)
            continue
        for e in d.entries[: f.get("max_items", 5)]:
            title = html.unescape(e.get("title", "")).strip()
            pub = e.get("published_parsed") or e.get("updated_parsed")
            if pub and time.time() - calendar.timegm(pub) > CONFIG.get("max_news_age_hours", 48) * 3600:
                continue   # old news (e.g. last year's race result) is never posted as today's news
            publisher = (e.get("source") or {}).get("title", "") if isinstance(e.get("source"), dict) else ""
            if publisher and title.endswith(" - " + publisher):
                title = title[: -len(" - " + publisher)].strip()
            if not title:
                continue
            if f.get("must_include") and not any(w.lower() in title.lower() for w in f["must_include"]):
                continue
            items.append({
                "published": time.strftime("%d %b %Y %H:%M IST", time.gmtime(calendar.timegm(pub) + 19800)) if pub else "",
                "title": title,
                "link": e.get("link", ""),
                "summary": BeautifulSoup(e.get("summary", ""), "html.parser").get_text(" ", strip=True),
                "source": publisher or f.get("name", ""),
                "label_hint": f.get("label", ""),
                "is_note": False,
            })
        per_feed.append(items)
    mixed = []
    for i in range(max((len(x) for x in per_feed), default=0)):
        for x in per_feed:
            if i < len(x):
                mixed.append(x[i])
    return mixed


EV_WORDS = ("electric", " ev", "ev ", "e-scooter", "e-bike", "e-bus", "battery", "charging", "hybrid",
            "ather", "ola s1", "iqube", "chetak", "vida", "byd", "tesla", "vinfast", "nexon.ev", "be 6",
            "xev", "windsor", "e vitara", "ioniq", "kwh")


def ev_first(items):
    """More EV news: the first few EV stories (config ev_per_run, default 2) are tried first each run."""
    n = CONFIG.get("ev_per_run", 2)
    if not n:
        return items
    ev = [x for x in items if any(w in (" " + x["title"].lower() + " ") for w in EV_WORDS)][:n]
    return ev + [x for x in items if x not in ev]


STOP = {"the", "a", "an", "in", "at", "of", "for", "to", "and", "with", "on", "is", "india", "launched",
        "launch", "price", "rs", "lakh", "new", "its", "from", "by", "as", "will", "be", "how", "what"}


def words_of(title):
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if w not in STOP and len(w) > 1}


def similar(a, b):
    """True if two headlines are about the same story (shared key words)."""
    wa, wb = words_of(a), words_of(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.6


BRAND_WORDS = {"mahindra", "tata", "maruti", "suzuki", "hyundai", "toyota", "kia", "honda", "mg", "skoda",
               "volkswagen", "vw", "renault", "nissan", "citroen", "byd", "jeep", "bmw", "mercedes", "benz", "audi",
               "royal", "enfield", "tvs", "bajaj", "hero", "yamaha", "ktm", "ather", "ola", "motors",
               "motor", "india", "jsw", "motocorp", "and", "the"}
NOT_VEHICLE = {"resort", "hotel", "building", "office", "headquarters", "hq", "logo", "plant", "factory", "store",
               "tower", "station", "airport", "stadium", "map", "chart", "signboard", "sign", "banner", "club",
               "hospital", "school", "college", "university", "temple", "church", "beach", "house", "villa"}


def _tokens(text):
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _model_tokens(query):
    """The model part of a query: 'Mahindra BE 6' -> ['be', '6']; 'Mahindra & Mahindra' -> []."""
    return [w for w in _tokens(query) if w not in BRAND_WORDS]


def _match(query, text):
    """True only if the text names this exact model (whole words, e.g. 'BE 6' / 'BE6' / 'be-6'),
    and is not a building, logo, resort, factory etc."""
    model = _model_tokens(query)
    if not model:
        return False                      # only a company name - never pick a 'brand' photo
    toks = _tokens(text)
    if set(toks) & NOT_VEHICLE:
        return False
    joined = "".join(toks)
    whole = all(w in toks for w in model)
    glued = "".join(model) in joined and len("".join(model)) >= 3
    brand = [w for w in _tokens(query) if w in BRAND_WORDS and w not in ("and", "the", "india")]
    has_brand = not brand or any(b in toks for b in brand)
    return (whole or glued) and has_brand


def _commons(query, many=False, strict=True):
    """Wikimedia Commons: free-licence photos (CC BY / BY-SA / public domain)."""
    found = []
    r = requests.get("https://commons.wikimedia.org/w/api.php", headers=UA, timeout=20, params={
        "action": "query", "format": "json", "generator": "search", "gsrnamespace": 6, "gsrlimit": 10,
        "gsrsearch": "filetype:bitmap " + query, "prop": "imageinfo",
        "iiprop": "url|size|extmetadata", "iiurlwidth": 960})
    pages = (r.json().get("query") or {}).get("pages") or {}
    for pg in sorted(pages.values(), key=lambda x: x.get("index", 99)):
        info = (pg.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        lic = (meta.get("LicenseShortName") or {}).get("value", "")
        if strict and not _match(query, pg.get("title", "")):
            continue
        if info.get("width", 0) < 800 or not lic or "fair use" in lic.lower():
            continue
        if set(_tokens(pg.get("title", ""))) & BAD_PHOTO:
            continue
        artist = BeautifulSoup((meta.get("Artist") or {}).get("value", ""), "html.parser").get_text(" ", strip=True)
        found.append({"url": info.get("thumburl") or info.get("url"), "page": info.get("descriptionurl", ""),
                      "credit": f"{artist or 'Unknown'} / Wikimedia Commons ({lic})",
                      "w": info.get("thumbwidth") or info.get("width"), "h": info.get("thumbheight") or info.get("height")})
        if not many:
            break
    return found if many else (found[0] if found else None)


BAD_PHOTO = {"accident", "crash", "crashed", "wreck", "wrecked", "damaged", "damage", "collision", "fire", "burnt",
             "burning", "flood", "flooded", "broken", "injured", "dead", "death", "rescue", "debris", "overturned",
             "toy", "model", "lego", "diecast", "scale", "drawing", "cartoon", "sketch", "render", "poster"}
NEED_WORDS = {"car": {"car", "suv", "sedan", "hatchback", "mpv", "automobile", "vehicle"},
              "motorcycle": {"motorcycle", "motorbike", "bike"}, "scooter": {"scooter"},
              "electric": {"electric", "ev", "charging", "charger"}, "racing": {"racing", "race", "motorsport", "formula", "f1"},
              "police": {"police", "traffic"}, "show": {"show", "expo", "motor"}, "showroom": {"showroom", "dealership"},
              "dashboard": {"dashboard", "interior", "cockpit"}}


def _openverse(query, strict=True, many=False):
    """Openverse (Flickr and other open collections): only licences that allow use on an ad-supported site.
    Never accident/crash/damage photos; representative photos must clearly show the topic."""
    r = requests.get("https://api.openverse.org/v1/images/", headers=UA, timeout=20, params={
        "q": query, "license_type": "commercial", "page_size": 30, "mature": "false"})
    want = [v for k, v in NEED_WORDS.items() if k in _tokens(query)]
    found = []
    for it in r.json().get("results") or []:
        words = (it.get("title") or "") + " " + " ".join(t.get("name", "") for t in it.get("tags") or [])
        toks = set(_tokens(words))
        if toks & BAD_PHOTO:
            continue
        if strict and not _match(query, words):
            continue
        if not strict and want and not all(toks & group for group in want):
            continue
        w, h = it.get("width") or 0, it.get("height") or 0
        if (w and w < 800) or (w and h and h > w):   # big enough, landscape
            continue
        lic = ("CC " + (it.get("license") or "").upper() + " " + (it.get("license_version") or "")).strip()
        if lic.upper().startswith("CC CC0") or lic.upper().startswith("CC PDM"):
            lic = (it.get("license") or "").upper()
        found.append({"url": it.get("url"), "page": it.get("foreign_landing_url") or it.get("url"),
                      "credit": f"{it.get('creator') or 'Unknown'} / {it.get('source', 'Openverse').title()} ({lic})",
                      "w": w or 1200, "h": h or 675})
        if not many:
            break
    return found if many else (found[0] if found else None)


_sitemap_cache = {}


def _sitemap_urls(domain, max_files=8):
    """All page addresses listed in a brand website's sitemap (cached per run)."""
    if domain in _sitemap_cache:
        return _sitemap_cache[domain]
    base = "https://" + domain.strip("/") + "/"
    host = urlparse(base).scheme + "://" + urlparse(base).netloc + "/"
    maps = []
    try:
        rob = requests.get(urljoin(host, "robots.txt"), headers=UA, timeout=15).text
        maps = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", rob)
    except Exception:
        pass
    maps = maps or [urljoin(base, "sitemap.xml"), urljoin(host, "sitemap.xml")]
    urls, done = [], 0
    while maps and done < max_files:
        m = maps.pop(0)
        done += 1
        try:
            x = requests.get(m, headers=UA, timeout=20).text
        except Exception:
            continue
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", x)
        if "<sitemapindex" in x:   # an index of sitemaps: look at model/vehicle/product ones first
            locs.sort(key=lambda u: 0 if re.search(r"model|vehicle|car|bike|product|page", u, re.I) else 1)
            maps.extend(locs)
        else:
            urls.extend(locs)
    _sitemap_cache[domain] = urls
    return urls


def _page_photos(page, brand, soup=None):
    """All big photos on an official model page: share image + hero/gallery pictures."""
    if soup is None:
        try:
            soup = BeautifulSoup(requests.get(page, headers=BROWSER_UA, timeout=25).text, "html.parser")
        except Exception:
            return []
    srcs = []
    for tag in (soup.find("meta", property="og:image"), soup.find("meta", attrs={"name": "twitter:image"}),
                soup.find("meta", property="og:image:url")):
        if tag and tag.get("content"):
            srcs.append(tag["content"].strip())
    for im in soup.find_all(["img", "source"])[:150]:
        for u in (im.get("data-src"), im.get("src"), (im.get("srcset") or im.get("data-srcset") or "").split(" ")[0]):
            u = (u or "").strip()
            if re.search(r"\.(jpe?g|webp|png)(\?|$|/)", u, re.I) and not re.search(
                    r"logo|icon|sprite|offer|emi|badge|award|qr|thumb|-mobile|_mobile|mob[-_]", u, re.I):
                srcs.append(u)
    out, seen = [], set()
    for u in srcs:
        u = urljoin(page, u)
        if u not in seen:
            seen.add(u)
            out.append({"url": u, "page": page, "official": True, "credit": f"{brand} (official website)",
                        "w": 1200, "h": 675})
    return out


def _official(query, brand, many=False):
    """Photo from the brand's own website: finds the model's page in the site's sitemap
    and uses the page's main share image (og:image). Credited to the brand."""
    sites = CONFIG.get("brand_sites", {})
    key = next((k for k in sites if brand and k.lower() == brand.lower()), None) or \
        next((k for k in sites if brand and (k.lower() in brand.lower() or brand.lower() in k.lower())), None)
    if not key:
        key = next((k for k in sites if k.lower() in (query or "").lower()), None)
    if not key:
        return None
    brand_words = set(re.findall(r"[a-z0-9]+", key.lower())) | BRAND_WORDS
    model = [w for w in _tokens(query) if w not in brand_words]
    if not model:
        return None
    found = []
    for name, page in CONFIG.get("model_pages", {}).items():     # exact model pages you/I listed
        if _same_model(name, query):
            found += _page_photos(page, key)
    if found and not many:
        return found[0]
    for domain in sites[key] if isinstance(sites[key], list) else [sites[key]]:
        prefix = urlparse("https://" + domain).path.rstrip("/").lower()   # e.g. /in/en for Hyundai India
        def fits(u):
            pt = _tokens(urlparse(u).path)
            return all(w in pt for w in model) or ("".join(model) in "".join(pt) and len("".join(model)) >= 3)
        pages = [u for u in _sitemap_urls(domain) if urlparse(u).path.lower().startswith(prefix) and fits(u)]
        pages.sort(key=len)   # the shortest address is usually the model's main page
        for page in pages[:3]:
            soup = None
            for f in _page_photos(page, key, soup):
                if f["url"] not in [x["url"] for x in found]:
                    found.append(f)
            if found and not many:
                return found[0]
            if len(found) >= 8:
                return found
    return found if many else (found[0] if found else None)


GENERIC_Q = {"ഇലക്ട്രിക്": "electric car charging", "ബൈക്ക്": "motorcycle", "സ്കൂട്ടർ": "scooter",
             "നിയമം": "traffic police", "മോട്ടോർസ്പോർട്സ്": "racing car", "ഇവന്റ്സ്": "motor show car",
             "വില": "car showroom", "ഗൈഡ്": "car dashboard", "വാർത്ത": "new car", "വരാനിരിക്കുന്നവ": "new car"}


_library_cache = {}
PHOTO_LOG = []


def _library_repo():
    return CONFIG.get("photo_library_repo") or CONFIG.get("pr_images_repo", "")


def _library_files():
    """Your photo library: the folder 'library' in your public images repo on GitHub.
    One sub-folder per model, e.g. library/kia-carnival/front.jpg, library/maruti-suzuki-ertiga/1.jpg"""
    if "files" in _library_cache:
        return _library_cache["files"]
    repo, files = _library_repo(), []
    if repo:
        try:
            hdr = {"Accept": "application/vnd.github+json"}
            if ENV("IMAGES_TOKEN", "").strip():
                hdr["Authorization"] = "Bearer " + ENV("IMAGES_TOKEN").strip()
            r = requests.get(f"https://api.github.com/repos/{repo}/git/trees/main?recursive=1", headers=hdr, timeout=30)
            files = [t["path"] for t in r.json().get("tree", []) if t.get("type") == "blob"
                     and t["path"].lower().startswith("library/") and re.search(r"\.(jpe?g|png|webp)$", t["path"], re.I)]
        except Exception as e:
            print("photo library not readable:", e)
    _library_cache["files"] = files
    return files


NAME_FILLER = {"mpv", "suv", "muv", "sedan", "hatchback", "new", "facelift", "launch", "launched",
               "price", "prices", "india", "indian", "car", "cars", "model", "2024", "2025", "2026", "2027",
               "petrol", "diesel", "cng", "bike", "scooter", "motorcycle", "update", "updated"}
# note: EV / electric / hybrid are NOT filler - a Nexon EV looks different from a Nexon


def _same_model(a, b):
    """'Kia Carens MPV' = 'Kia Carens' = 'carens'. Filler words (MPV, SUV, new, 2026...) are ignored,
    but the model itself must match exactly - 'Carens' never matches 'Carnival'."""
    ma = [w for w in _model_tokens(a) if w not in NAME_FILLER]
    mb = [w for w in _model_tokens(b) if w not in NAME_FILLER]
    return bool(ma) and ("".join(ma) == "".join(mb))


def _library(query, many=False):
    """Photos YOU put in the library are trusted: used first, no AI check needed.
    Several photos in one folder are used in turn, so posts don't all look the same."""
    folders = {}
    for f in _library_files():
        parts = f.split("/")
        if len(parts) >= 3 and _same_model(parts[1].replace("-", " "), query):
            folders.setdefault(parts[1], []).append(f)
    if not folders:
        return [] if many else None
    folder = sorted(folders)[0]
    pics = sorted(folders[folder])
    st = _library_cache.setdefault("turn", {})
    k = st.get(folder, int(time.time() // 3600)) % len(pics)
    st[folder] = k + 1
    pics = pics[k:] + pics[:k]
    brand = _brand_of(query) or folder.split("-")[0].title()
    out = [{"url": f"https://cdn.jsdelivr.net/gh/{_library_repo()}@main/{p}", "page": f"https://github.com/{_library_repo()}",
            "credit": f"{brand} (official website)" if CONFIG.get("library_is_official", True) else "TurboDrive India",
            "official": CONFIG.get("library_is_official", True), "library": True, "w": 1200, "h": 675} for p in pics]
    return out if many else out[0]


def save_to_library(img, query, name=None):
    """Every AI-checked photo is also saved into your library, so the library grows by itself
    (needs the IMAGES_TOKEN secret). You can delete any photo you don't like from GitHub."""
    if not img or img.get("library") or not CONFIG.get("grow_library", True):
        return
    repo, token = _library_repo(), ENV("IMAGES_TOKEN", "").strip()
    if not repo or not token or DRY_RUN:
        return
    try:
        import base64
        raw, w, h = _photo_bytes(img["url"], max_side=1600)
        folder = "-".join(_tokens(query))[:60]
        path = f"library/{folder}/{name or time.strftime('%Y%m%d%H%M%S')}.jpg"
        r = requests.put(f"https://api.github.com/repos/{repo}/contents/{path}", timeout=60,
                         headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
                         json={"message": "library: " + query, "content": base64.b64encode(raw).decode()})
        if r.status_code in (200, 201):
            print("📚 saved to photo library:", path)
            _library_cache.setdefault("files", []).append(path)
            return path
        if r.status_code == 422:       # already there
            return path
        log(f"📚 library save failed ({r.status_code}) - check the IMAGES_TOKEN secret: {r.text[:120]}")
    except Exception as e:
        log(f"📚 library save skipped for {query}: {str(e)[:100]}")
    return None


MIRROR = {}


def mirror_curated(st):
    """Copies every photo on the official photo list (config.json -> model_photos / brand_photos) into
    YOUR library (turbodrive-images/library/<model>/). Posts then load the photos from your own copy,
    so they keep working even if a car maker changes or removes its web page. ~20 photos per run."""
    global MIRROR
    MIRROR = st.setdefault("mirrored", {})
    if DRY_RUN or not ENV("IMAGES_TOKEN", "").strip():
        if not ENV("IMAGES_TOKEN", "").strip():
            log("📚 IMAGES_TOKEN secret not found - photo library cannot be filled")
        return
    todo = []
    for group in ("model_photos", "brand_photos"):
        for name, d in (CONFIG.get(group) or {}).items():
            for n, ph in enumerate(d.get("photos", []), 1):
                if ph[0] not in MIRROR:
                    todo.append((name, n, ph[0]))
    done = 0
    for name, n, url in todo[:CONFIG.get("mirror_per_run", 20)]:
        path = save_to_library({"url": url}, name, name=f"official-{n}")
        if path:
            MIRROR[url] = path
            done += 1
    if done:
        log(f"📚 {done} official photos copied to your library ({len(MIRROR)} in total, {max(0, len(todo) - done)} to go)")


def _mirrored(url):
    """Your library copy of an official photo, if it has been copied already."""
    path = MIRROR.get(url)
    if path and _library_files() and path not in _library_files():   # copy was deleted (e.g. a wrong photo)
        return url
    return f"https://cdn.jsdelivr.net/gh/{_library_repo()}@main/{path}" if path else url


def build_library(st):
    """Builds your photo library by itself: every run it takes a few popular Indian models from
    config.json -> "library_models", collects photos from the brand's OFFICIAL website, lets the AI
    check each one (exact model, real, undamaged, no text banner) and saves up to 3 good ones per model.
    After a few days, almost every story about a popular model gets a correct official photo."""
    if DRY_RUN or not ENV("IMAGES_TOKEN", "").strip() or not CONFIG.get("library_models"):
        return
    tried = st.setdefault("lib_tried", {})
    have = {f.split("/")[1] for f in _library_files() if f.count("/") >= 2}
    todo = [m for m in CONFIG["library_models"]
            if not any(_same_model(h.replace("-", " "), m) for h in have) and time.time() - tried.get(m, 0) > 7 * 86400]
    for model in todo[:CONFIG.get("library_per_run", 4)]:
        tried[model] = time.time()
        brand = _brand_of(model)
        try:
            cands = _official(model, brand, many=True) or []
        except Exception as e:
            print("library: official site failed for", model, e)
            continue
        saved = checks = 0
        for img in cands:
            if saved >= 3 or checks >= CONFIG.get("library_checks_per_model", 5):
                break
            checks += 1
            if verify_photo(img["url"], model):
                save_to_library(img, model)
                saved += 1
        log(f"📚 Photo library: {model} - {saved} official photo(s) saved" if saved else
            f"📚 Photo library: {model} - no clear official photo found (add one yourself in library/)")


def _curated(query, many=False):
    """Hand-picked OFFICIAL photos (config.json -> "model_photos"), like the ones used in the
    MG Hector Tomahawk drive report. Used first, without any checking. Each entry:
    "Kia Carens Clavis": {"aliases": ["Kia Carens"], "credit": "Kia India", "photos": [[url, caption], ...]}"""
    for name, d in (CONFIG.get("model_photos") or {}).items():
        if any(_same_model(n, query) for n in [name] + d.get("aliases", [])):
            out = [{"url": _mirrored(ph[0]), "page": ph[0], "official": True, "curated": True,
                    "caption": ph[1] if len(ph) > 1 else name, "section": ph[2] if len(ph) > 2 else "",
                    "small": d.get("small", False),
                    "credit": f"{d.get('credit') or _brand_of(name) or 'Official'} (official website)",
                    "w": 1200, "h": 675} for ph in d.get("photos", [])]
            if out:
                return out if many else out[0]
    return [] if many else None


COMMON_NAMES = {"city", "alpha", "shine", "unicorn", "hornet", "amaze", "elevate", "combat", "neo", "classic", "safari",
                "punch", "venue", "aura", "swift", "compass", "comet", "windsor", "terrain", "sierra", "glamour",
                "passion", "splendor", "pleasure", "destini", "jupiter", "ronin", "raider", "apache", "scorpio",
                "xtreme", "maverick", "hunter", "bullet", "meteor", "guerrilla", "bear", "shotgun", "super", "star",
                "sport", "avenger", "platina", "chetak", "freedom", "dominar", "rider", "dio", "legend", "vision",
                "magnite", "exter", "verna", "creta", "alto", "dzire", "ignis", "ertiga", "jimny", "invicto", "astor",
                "hector", "gloster", "kushaq", "slavia", "kylaq", "taigun", "virtus", "tiguan", "glanza", "camry",
                "carnival", "carens", "sonet", "seltos", "syros", "clavis", "nexon", "harrier", "curvv", "altroz",
                "tiago", "tigor", "thar", "bolero", "triber", "kiger", "kwid", "duster", "fortuner", "innova", "hycross",
                "crysta", "rumion", "hyryder", "fronx", "brezza", "baleno", "celerio", "wagon", "grand", "vitara",
                "kodiaq", "octavia", "superb", "elantra", "tucson", "ioniq", "kona", "zs", "mt", "fz", "r15", "ray",
                "fascino", "aerox", "himalayan", "interceptor", "continental", "scram", "classic", "x", "e", "q", "s"}


def model_from_text(*texts):
    """Finds which model on the hand-picked photo list a post is about, from its English source
    headline, hidden model key or title. The longest (most specific) name wins, so a
    'Creta Electric' story never gets a plain Creta photo."""
    raw = " ".join(t for t in texts if t)
    toks = set(_tokens(raw))
    compact = re.sub(r"[^a-z0-9]", "", raw.lower())
    best, size = "", 0
    for name, d in (CONFIG.get("model_photos") or {}).items():
        brand = [w for w in _tokens(name) if w in BRAND_WORDS]
        for n in [name] + d.get("aliases", []):
            mt = [w for w in _model_tokens(n) if w not in NAME_FILLER]
            if not mt:
                continue
            # whole words only ('electricity' is not a Honda City); joined spelling only for 2+ words ('XUV 700' = 'XUV700')
            hit = all(w in toks for w in mt) or (len(mt) >= 2 and "".join(mt) in toks)
            if hit and len(mt) == 1 and mt[0] in COMMON_NAMES and not (set(brand) & toks):
                hit = False   # 'city', 'venue', 'punch'... count only when the brand is named too
            if hit and len("".join(mt)) > size:
                best, size = name, len("".join(mt))
    return best


def bing_pages(query, sites):
    """Like searching Google yourself, but only on OFFICIAL websites (government press office,
    ministries, car makers). Returns page addresses from those sites only."""
    from urllib.parse import parse_qs
    q = query + " (" + " OR ".join("site:" + d for d in sites) + ")"
    try:
        r = requests.get("https://www.bing.com/search", headers=BROWSER_UA, timeout=25,
                         params={"q": q, "format": "rss", "cc": "IN", "setlang": "en-IN"})
        feed = feedparser.parse(r.text)
    except Exception as e:
        print("official search failed:", e)
        return []
    out = []
    for e in feed.entries[:10]:
        u = e.get("link", "")
        if "bing.com" in u and "url=" in u:
            u = parse_qs(urlparse(u).query).get("url", [u])[0]
        host = urlparse(u).netloc.lower()
        if u and any(host == d or host.endswith("." + d) for d in sites) and u not in out:
            out.append(u)
    return out


def official_story_photo(*texts):
    """Government / policy / road-rules / aviation stories: the photo or infographic from the official
    press release on PIB (Press Information Bureau) or a ministry website - published by the
    government for the media to use. Found the same way you would on Google Images, but only
    from official sites, so there are no copyright problems."""
    query = next((t for t in texts if t and re.search(r"[A-Za-z]{4}", t)), "")
    query = re.sub(r"\s+-\s+[^-]+$", "", query)[:120]
    if not query or not CONFIG.get("official_photos", True):
        return None
    sites = CONFIG.get("official_photo_sites", ["pib.gov.in", "morth.nic.in", "civilaviation.gov.in", "mygov.in"])
    for page in bing_pages(query, sites)[:3]:
        try:
            soup = BeautifulSoup(requests.get(page, headers=BROWSER_UA, timeout=25).text, "html.parser")
        except Exception:
            continue
        for im in soup.find_all("img"):
            u = urljoin(page, (im.get("src") or im.get("data-src") or "").strip())
            if not re.search(r"\.(jpe?g|png|webp)(\?|$)", u, re.I):
                continue
            if "pib.gov.in" in page and "/userfiles/image/" not in u:
                continue          # skip PIB logos, emblem and footer banners - keep the release's own pictures
            if re.search(r"logo|emblem|icon|banner|footer|header|play|ios|android|qr", u, re.I):
                continue
            try:
                raw, w, h = _photo_bytes(u)
            except Exception:
                continue
            if w < 500:
                continue
            log(f"🏛 official photo from {urlparse(page).netloc}: {query[:60]}")
            return {"url": u, "page": page, "official": True, "caption": "",
                    "credit": "PIB" if "pib.gov.in" in page else urlparse(page).netloc, "w": w, "h": h}
    return None


def _has_word(text, word):
    """Whole-word match for English names ('MG' is not inside 'imgs', 'city' is not 'electricity');
    Malayalam words are matched as written (they take endings like -യുടെ, -ക്ക്)."""
    w = word.lower()
    if re.search(r"[a-z0-9]", w):
        return re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text.lower()) is not None
    return w in text.lower()


def topic_photo(*texts):
    """Your own photos by topic, from the library: library/traffic-police/, library/toll-plaza/,
    library/ev-charging/, library/formula-1/, library/tvs/ ... (folder names in config.json -> topic_photos).
    Put a few of your own (or Turbodrive TV) photos in each folder - the bot uses them in turn."""
    t = " ".join(x for x in texts if x)
    for folder, words in (CONFIG.get("topic_photos") or {}).items():
        if any(_has_word(t, w) for w in words):
            pics = sorted(f for f in _library_files() if f.lower().startswith(f"library/{folder}/"))
            if pics:
                p = pics[int(time.time() // 3600) % len(pics)]   # photos used in turn
                print("🗂 topic photo from your library:", p)
                return {"url": f"https://cdn.jsdelivr.net/gh/{_library_repo()}@main/{p}", "library": True,
                        "page": f"https://github.com/{_library_repo()}", "credit": "TurboDrive India",
                        "official": False, "w": 1200, "h": 675}
    return None


def place_photo(*texts):
    """Stories about a known place (Paliyekkara toll plaza, Vyttila hub, Kochi Metro...):
    1) your own photo in the library folder library/<place-name>/ (e.g. library/paliyekkara-toll-plaza/1.jpg),
    2) a photo on the list in config.json -> place_photos,
    3) a free-licence photo of that kind of place (searched, then checked by the AI)."""
    t = " ".join(x for x in texts if x)
    for place, d in (CONFIG.get("place_photos") or {}).items():
        if not any(_has_word(t, n) for n in [place] + d.get("aliases", [])):
            continue
        lib = _library(place)
        if lib:
            lib.update({"credit": "TurboDrive India", "official": False, "caption": d.get("caption", place)})
            print("📍 place photo from your library:", place)
            return lib
        if d.get("photos"):
            u, cap = d["photos"][0][:2]
            return {"url": _mirrored(u), "page": u, "curated": True, "caption": cap, "official": False,
                    "credit": d.get("credit", ""), "w": 1200, "h": 675}
        for q in d.get("search", []):
            img = find_scene_image(q, q)
            if img:
                img["caption"] = d.get("caption", place)
                return img
        log(f"📍 No photo yet for {place} - add one to library/{re.sub(r'[^a-z0-9]+', '-', place.lower()).strip('-')}/ in turbodrive-images")
        return None
    return None


def brand_photo(*texts):
    """Company / sales / price-hike / brand stories: an official photo of that brand's car
    (config.json -> "brand_photos"). Brand names are matched in English or Malayalam."""
    t = " ".join(x for x in texts if x).lower()
    for brand, d in (CONFIG.get("brand_photos") or {}).items():
        names = [brand] + d.get("aliases", [])
        needs = d.get("needs")   # e.g. Honda: car words -> Honda Cars photo, bike words -> Honda 2W photo
        if needs and not any(_has_word(t, w) for w in needs):
            continue
        if any(_has_word(t, n) for n in names) and d.get("photos"):
            pics = d["photos"]
            u, cap = pics[0][:2]   # first photo in the list = the brand's main photo
            n = CONFIG.get("brand_grid_photos", 4)
            gp = [list(x[:2]) for x in pics]
            if len(gp) < n:   # fill the grid with other models of the same brand from model_photos
                allm = CONFIG.get("model_photos") or {}
                names = d.get("grid_models") or [m for m in allm if any(
                    m.lower().startswith(b.lower() + " ") for b in [brand] + d.get("aliases", []))]
                names = sorted(names, key=lambda m: m.lower().endswith((" ev", " electric")))  # petrol/diesel first
                for mname in names:
                    md = allm.get(mname) or {}
                    mp = (md.get("photos") if isinstance(md, dict) else md) or []
                    if len(gp) < n and mp and all(mp[0][0] != g[0] for g in gp):
                        gp.append(list(mp[0][:2]))
            grid = [{"url": _mirrored(x[0]), "caption": x[1]} for x in gp[:n]] if len(gp) >= 2 and n >= 2 else []
            return {"url": _mirrored(u), "page": u, "official": True, "curated": True, "caption": cap, "brand_photo": True,
                    "small": d.get("small", False), "grid": grid,
                    "credit": f"{d.get('credit') or brand} (official website)", "w": 1200, "h": 675}
    return None


def _grid_html(img, title=""):
    """Brand-wide stories (price hikes, sales, offers): several of the brand's cars together,
    2 per row, each with its name - instead of one car standing for the whole brand."""
    cells = "".join(
        f'<div style="background:#E6E8EB;border-radius:10px;padding:6px;text-align:center">'
        f'<img src="{html.escape(g["url"])}" alt="{html.escape(g["caption"])}" title="{html.escape(img.get("credit", "").replace(" (official website)", ""))}" '
        f'style="width:100%;height:auto;margin:0;padding:0;border-radius:6px;background:transparent"/>'
        f'<div style="color:#222;font-size:14px;line-height:1.3;padding:4px 2px 2px">{html.escape(g["caption"])}</div></div>'
        for g in img["grid"])
    return (f'<figure class="td-grid" style="margin:0 0 16px"><div style="display:grid;'
            f'grid-template-columns:repeat(2,minmax(0,1fr));gap:10px">{cells}</div></figure>')


def _photo_bytes(url, max_side=900):
    """Download a candidate photo and shrink it for the AI check. Returns (jpeg bytes, width, height)."""
    from io import BytesIO
    from PIL import Image
    wiki = "wikimedia.org" in url
    # Wikimedia blocks fake-browser requests from servers (429): use our honest bot name, go slowly
    hdr = {"User-Agent": "TurboDriveIndiaBot/1.1 (https://turbodriveindia.com; news photo check) python-requests"} \
        if wiki else BROWSER_UA
    for attempt in range(3):
        if wiki:
            time.sleep(1.5)
        r = requests.get(url, headers=hdr, timeout=25)
        if r.status_code == 429 and attempt < 2:
            time.sleep(min(int(r.headers.get("Retry-After", "5") or 5), 20) + 3 * attempt)
            continue
        break
    r.raise_for_status()
    im = Image.open(BytesIO(r.content))
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    w, h = im.size
    im.thumbnail((max_side, max_side))
    buf = BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue(), w, h


def verify_photo(url, query, scene=False):
    """The AI LOOKS at the photo and confirms it really shows this exact vehicle
    (right brand, right model and generation, real and undamaged, not a toy/render/logo/building).
    Anything doubtful is rejected - better no photo than a wrong one."""
    import base64
    try:
        raw, w, h = _photo_bytes(url)
    except Exception as e:
        print("photo download failed:", url[:90], e)
        PHOTO_LOG.append(f"download failed: {urlparse(url).netloc}")
        return None
    if w < 600 or h > w * 1.1:          # too small, or a tall/portrait image
        PHOTO_LOG.append(f"too small/portrait {w}x{h}")
        return None
    prompt = (f'Look at this photo. Does it clearly show the vehicle "{query}" (this exact brand AND model, '
              'current generation as sold in India)? Reject if it shows a different model, only a logo, a building, '
              'a person without the vehicle, a toy/scale model/render/drawing, an accident or damaged vehicle, '
              'mostly text/price banner, or if you are not sure. Reply JSON only: '
              '{"exact_model": true/false, "model_seen": "...", "confidence": 0-100, "reason": "..."}')
    if scene:
        prompt = (f'This photo would illustrate a news story. Does it clearly and realistically show: "{query}"? '
                  'It must be a real, good-quality, recent-looking photo that fits the story. Reject accidents, crashes, '
                  'damaged vehicles, injured people, police violence, protests, toys/renders/drawings, logos, text '
                  'or price banners, unrelated scenes, and anything not clearly matching. Reply JSON only: '
                  '{"exact_model": true/false, "model_seen": "what the photo shows", "confidence": 0-100, "reason": "..."}')
    key = ENV("GEMINI_API_KEY", "").strip()
    models = [CONFIG["model"]] + [m for m in CONFIG.get("fallback_models", []) if m != CONFIG["model"]]
    body = {"contents": [{"role": "user", "parts": [
        {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(raw).decode()}}, {"text": prompt}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 600}}
    if time_left() < 0:
        PHOTO_LOG.append("out of time")
        return None
    models = [m for m in (CONFIG.get("vision_models") or models) if m not in EXHAUSTED]
    for model in models:
        for attempt in range(2):
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                  headers={"x-goog-api-key": key}, json=body, timeout=90)
            except Exception:
                continue
            if r.status_code == 429:
                if "PerDay" in r.text or attempt:
                    EXHAUSTED.add(model)       # free daily limit used up: don't wait, use the next model
                    break
                time.sleep(8)
                continue
            if r.status_code in (500, 502, 503, 504):
                time.sleep(8 * (attempt + 1))
                continue
            if r.status_code >= 400:
                PHOTO_LOG.append(f"AI check error {r.status_code} ({model})")
                break
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
                v = parse_json("".join(p.get("text", "") for p in parts if not p.get("thought")))
            except Exception:
                break
            ok = v.get("exact_model") is True and int(v.get("confidence") or 0) >= CONFIG.get("photo_min_confidence", 85)
            print(("✔ photo OK " if ok else "✘ photo rejected ") + f"({v.get('model_seen')}, {v.get('confidence')}): {url[:90]}")
            if not ok:
                PHOTO_LOG.append(f"rejected: AI saw '{v.get('model_seen')}' ({v.get('confidence')}%)")
            return {"w": w, "h": h} if ok else None
    print("photo check unavailable - photo not used:", url[:90])
    PHOTO_LOG.append("AI photo check unavailable (Gemini busy/quota)")
    return None   # could not check -> do not use


def find_scene_image(scene, title=""):
    """Stories that are not about one model (traffic rules, fuel prices, roads, EV charging, policy):
    a real photo of the SCENE the story is about (e.g. 'motorcycles riding on an Indian expressway'),
    from Wikimedia Commons / Openverse. The AI looks at each photo and only accepts one that clearly
    shows that scene - never accidents, damage or unrelated pictures."""
    scene = re.sub(r"^\s*search\s*phrase\s*:?\s*", "", scene or "", flags=re.I).strip()
    scene = (scene or "").strip()
    if not scene or not CONFIG.get("scene_photos", True):
        return None
    words = set(re.findall(r"[a-z0-9]+", (scene + " " + (title or "")).lower()))
    words |= {w[:-2] for w in words if w.endswith("es")} | {w[:-1] for w in words if w.endswith("s")}
    queries = [scene]
    for key, qs in (CONFIG.get("scene_queries") or {}).items():   # simpler phrases that photo sites know
        if set(key.lower().split()) <= words:
            queries += qs
    short = " ".join(scene.split()[-3:])
    if short != scene:
        queries.append(short)
    queries = list(dict.fromkeys(q for q in queries if q))[:5]
    cands, seen = [], set()
    for q in queries:
        for fn in (lambda q: _commons(q, many=True, strict=False), lambda q: _openverse(q, strict=False, many=True)):
            try:
                for img in fn(q) or []:
                    if img.get("url") and img["url"] not in seen:
                        seen.add(img["url"])
                        cands.append(img)
            except Exception as e:
                print("scene photo search failed:", q, e)
    checks = 0
    for img in cands:
        if checks >= CONFIG.get("max_scene_checks", 8):
            break
        checks += 1
        size = verify_photo(img["url"], scene, scene=True)
        if size:
            img.update(size)
            return img
    log(f"🖼 No scene photo for '{scene}' (tried {', '.join(queries)}): {len(cands)} found, {checks} checked")
    return None


def scene_for(title):
    """Asks the AI for a short photo description for a headline (used for older posts)."""
    try:
        out = gemini("You write photo search phrases.", "Give ONE short English photo search phrase (3-7 words) "
                     "describing a real photo that would illustrate this Indian motoring news headline. No brand "
                     "names unless one specific vehicle is the topic. Reply with the phrase only.\n\n" + title,
                     search=False)
        return re.sub(r"[^A-Za-z0-9 \-]", "", out or "").strip()[:80]
    except Exception:
        return ""


def find_image(query, label="", brand="", max_checks=None):
    """Only a photo of the EXACT model named in the story:
    1) the brand's official website, 2) Wikimedia Commons, 3) Openverse (free licences).
    Every candidate is checked by the AI looking at the picture; doubtful photos are rejected.
    No stock/representative photos, no title cards. If nothing passes, the post gets no photo
    (and stays a draft so you can add the right press photo)."""
    if not CONFIG.get("auto_images", True):
        return None
    query = (query or "").strip()
    if not _model_tokens(query):
        print("no specific model named - no photo searched")
        return None
    lib = _library(query)          # your own photos first (newest model, your shoot)
    if lib:
        print("📚 photo from your library:", query)
        return lib
    cur = _curated(query)
    if cur:
        print("⭐ hand-picked official photo:", query)
        return cur
    candidates = []
    if CONFIG.get("official_images", True):
        try:
            candidates += _official(query, brand, many=True) or []
        except Exception as e:
            print("official image search failed:", e)
    for fn in (_commons, _openverse):
        try:
            candidates += fn(query, many=True) or []
        except Exception as e:
            print("image search failed:", fn.__name__, e)
    checks = 0
    for img in candidates:
        if not img.get("url"):
            continue
        if not CONFIG.get("verify_photos", True):
            return img
        if checks >= (max_checks or CONFIG.get("max_photo_checks", 8)):
            break
        checks += 1
        size = verify_photo(img["url"], query)
        if size:
            img.update(size)
            save_to_library(img, query)
            return img
    print(f"no verified photo of {query} ({len(candidates)} candidates, {checks} checked)")
    from collections import Counter
    why = "; ".join(f"{k} x{n}" for k, n in Counter(PHOTO_LOG[-checks:] if checks else []).most_common(3))
    log(f"🖼 No photo for {query}: {len(candidates)} found, {checks} checked" + (f" – {why}" if why else
        " – nothing found on brand site / Wikimedia / Openverse"))
    return None


def _figure(img, alt, lang="ml"):
    cap = ("ചിത്രം" if lang == "ml" else "Photo") + ": " + html.escape(img["credit"].replace(" (official website)", "")) \
        + ((" (ഔദ്യോഗികം)" if lang == "ml" else " (official)") if img.get("official") else "")
    small = ' class="td-small"' if img.get("small") else ""
    return (f'<figure style="margin:16px 0"><img{small} src="{html.escape(img["url"])}" alt="{html.escape(alt)}" loading="lazy" '
            f'width="{img.get("w") or 1200}" height="{img.get("h") or 675}" style="width:100%;height:auto" '
            f'title="{cap}"/>' + _caption(alt) + '</figure>')   # photo name only; source kept only as a hover tooltip


def _caption(text):
    """Photo caption. With config caption_attr the text sits in data-cap and the theme shows it,
    so Google's post description starts with the news instead of the caption."""
    t = html.escape(text)
    if CONFIG.get("caption_attr"):
        return f'<figcaption class="td-cap" data-cap="{t}" style="font-size:12px;color:#888;margin-top:4px"></figcaption>'
    return f'<figcaption class="td-cap" style="font-size:12px;color:#888;margin-top:4px">{t}</figcaption>'


def _brand_of(model):
    sites = CONFIG.get("brand_sites", {})
    return next((k for k in sorted(sites, key=len, reverse=True) if k.lower() in model.lower()), "")


VS_RX = re.compile(r"([A-Za-z0-9][A-Za-z0-9 .\-+&']{1,40}?)\s+(?:vs\.?|versus)\s+([A-Za-z0-9][A-Za-z0-9 .\-+&']{1,40}?)(?=\s*(?::|,|\||-\s|\s[^\x00-\x7F]|$))", re.I)


def comparison_models(*texts):
    """'JSW Combat vs Kia Sorento: ...' -> ('JSW Combat', 'Kia Sorento')."""
    for t in texts:
        m = VS_RX.search(t or "")
        if m:
            a, b = m.group(1).strip(" -"), m.group(2).strip(" -")
            if _model_tokens(a) and _model_tokens(b):
                return a, b
    return None


def _font(size, heavy=False):
    from PIL import ImageFont
    here = os.path.dirname(os.path.abspath(__file__))
    paths = ([os.path.join(here, "fonts", "Anton-Regular.ttf")] if heavy else []) + [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
    for f in paths:
        try:
            return ImageFont.truetype(f, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def _split_name(name):
    """'Kia Sorento' -> ('KIA', 'SORENTO'); 'Maruti Suzuki Fronx' -> ('MARUTI SUZUKI', 'FRONX')."""
    two = ("maruti suzuki", "mercedes benz", "mercedes-benz", "land rover", "royal enfield", "aston martin",
           "harley davidson", "harley-davidson", "rolls royce", "rolls-royce", "mini cooper", "great wall")
    low = name.lower()
    for t in two:
        if low.startswith(t + " "):
            return name[:len(t)].upper(), name[len(t):].strip().upper()
    parts = name.split(" ", 1)
    return (parts[0].upper(), parts[1].upper()) if len(parts) == 2 else ("", name.upper())


def render_comparison(paths, names):
    """Thumbnail-style comparison poster (1600x900): both cars on a diagonal split, big model names on
    top, a yellow VS with a light streak, and a 'DETAILED COMPARISON' banner. Returns JPEG bytes."""
    import io
    from PIL import Image, ImageDraw, ImageFilter
    W, H = 1600, 900
    canvas = Image.new("RGB", (W, H), (14, 20, 32))
    shift = 110                                    # diagonal: top of the split is right of the bottom
    for i, raw in enumerate(paths):
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        bw = W // 2 + shift + 20
        s = max(bw / im.width, H / im.height)
        im = im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))), Image.LANCZOS)
        l, t = (im.width - bw) // 2, (im.height - H) // 2
        im = im.crop((l, t, l + bw, t + H))
        mask = Image.new("L", (W, H), 0)
        md = ImageDraw.Draw(mask)
        if i == 0:
            md.polygon([(0, 0), (W // 2 + shift, 0), (W // 2 - shift, H), (0, H)], fill=255)
            canvas.paste(im, (0, 0), mask.crop((0, 0, bw, H)))
        else:
            md.polygon([(W // 2 + shift, 0), (W, 0), (W, H), (W // 2 - shift, H)], fill=255)
            x0 = W - bw
            canvas.paste(im, (x0, 0), mask.crop((x0, 0, W, H)))
    # dark fades top and bottom so the text reads on any photo
    fade = Image.new("L", (1, H))
    for y in range(H):
        a = 0
        if y < 360:
            a = int(215 * (1 - y / 360) ** 1.3)
        elif y > 560:
            a = int(235 * ((y - 560) / 340) ** 1.2)
        fade.putpixel((0, y), a)
    canvas = Image.composite(Image.new("RGB", (W, H), (6, 8, 14)), canvas, fade.resize((W, H)))
    # glowing split line
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.line([(W // 2 + shift, 0), (W // 2 - shift, H)], fill=(255, 120, 0, 255), width=26)
    glow = glow.filter(ImageFilter.GaussianBlur(14))
    canvas.paste(glow, (0, 0), glow)
    d = ImageDraw.Draw(canvas, "RGBA")
    d.line([(W // 2 + shift, 0), (W // 2 - shift, H)], fill=(255, 214, 0), width=6)

    def text_fit(txt, size, maxw):
        f = _font(size, heavy=True)
        while size > 28 and d.textlength(txt, font=f) > maxw:
            size -= 4
            f = _font(size, heavy=True)
        return f

    def shadowed(xy, txt, f, fill, anchor="mm", sh=5):
        d.text((xy[0] + sh, xy[1] + sh), txt, font=f, fill=(0, 0, 0, 200), anchor=anchor)
        d.text(xy, txt, font=f, fill=fill, anchor=anchor)

    for i, name in enumerate(names):
        brand, model = _split_name(name)
        cx = W // 4 - 30 if i == 0 else 3 * W // 4 + 30
        if brand:
            shadowed((cx, 70), brand, text_fit(brand, 58, 520), (255, 255, 255), sh=3)
        fm = text_fit(model, 150, 600)
        shadowed((cx, 185), model, fm, (255, 255, 255), sh=6)
        wl = min(560, int(d.textlength(model, font=fm)))
        d.rectangle((cx - wl // 2, 272, cx + wl // 2, 280), fill=(255, 214, 0))
    # VS: yellow, slanted, with a dark red outline and glow
    vs = Image.new("RGBA", (520, 400), (0, 0, 0, 0))
    vd = ImageDraw.Draw(vs)
    fv = _font(300, heavy=True)
    vd.text((260, 200), "VS", font=fv, fill=(255, 214, 0), anchor="mm", stroke_width=10, stroke_fill=(150, 20, 10))
    vs = vs.transform(vs.size, Image.AFFINE, (1, 0.22, -45, 0, 1, 0), Image.BICUBIC)
    halo = vs.filter(ImageFilter.GaussianBlur(18))
    canvas.paste((255, 90, 0), (W // 2 - 260, H // 2 - 230), halo.split()[-1].point(lambda v: int(v * 0.8)))
    canvas.paste(vs, (W // 2 - 260, H // 2 - 230), vs)
    # yellow brush banner
    d = ImageDraw.Draw(canvas, "RGBA")
    by = 760
    d.polygon([(W // 2 - 470, by - 52), (W // 2 + 490, by - 62), (W // 2 + 470, by + 50), (W // 2 - 490, by + 58)],
              fill=(255, 212, 0))
    d.line([(W // 2 - 420, by + 58), (W // 2 + 380, by + 50)], fill=(200, 16, 46), width=6)
    d.text((W // 2, by), "DETAILED COMPARISON", font=text_fit("DETAILED COMPARISON", 92, 900), fill=(10, 10, 10), anchor="mm")
    items = ["DESIGN", "FEATURES", "PERFORMANCE", "PRICE"]
    fs = _font(46, heavy=True)
    gap = 70
    widths = [d.textlength(t, font=fs) for t in items]
    x = (W - (sum(widths) + gap * (len(items) - 1))) / 2
    for k, t in enumerate(items):
        d.text((x, 862), t, font=fs, fill=(255, 255, 255), anchor="lm")
        x += widths[k]
        if k < len(items) - 1:
            d.rectangle((x + gap / 2 - 2, 842, x + gap / 2 + 2, 882), fill=(255, 212, 0))
            x += gap
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def comparison_photo(a_name, b_name, slug):
    """Comparison stories: the exact photo of BOTH vehicles (library first, then official/AI-checked),
    made into one thumbnail-style 'X VS Y' picture. Hosted in your images repo.
    Returns None unless both photos are found (never a look-alike)."""
    imgs = []
    for name in (a_name, b_name):
        img = find_image(name, brand=_brand_of(name), max_checks=CONFIG.get("max_photo_checks_per_model", 4))
        if not img:
            print("comparison photo: no verified photo of", name)
            return None
        imgs.append(img)
    try:
        raws = [_photo_bytes(img["url"], max_side=1600)[0] for img in imgs]
        hosted = host_photo(render_comparison(raws, (a_name, b_name)), "comparison", slug or "comparison",
                            int(time.time()) % 100000)
    except Exception as e:
        print("comparison photo failed:", e)
        return None
    if not hosted:
        return None
    creds = " / ".join(dict.fromkeys(i.get("credit", "").replace(" (official website)", "") for i in imgs if i.get("credit")))
    print("🆚 comparison photo made:", a_name, "vs", b_name)
    return {"url": hosted["url"], "page": hosted["url"], "w": hosted["w"], "h": hosted["h"],
            "credit": creds or "TurboDrive India", "official": all(i.get("official") for i in imgs), "comparison": True}


def comparison_backfill(st):
    """Published 'X vs Y' posts whose top photo shows only one vehicle get the joined comparison photo."""
    blog = ENV("BLOG_ID_ML")
    if DRY_RUN or not blog or not CONFIG.get("comparison_photos", True):
        return
    done = st.setdefault("comparison_done", [])
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN", "fetchBodies": "true",
                                                         "maxResults": 100})
    n = 0
    for p in res.get("items", []):
        redo = [r for r in CONFIG.get("comparison_redo", []) if r and r in p.get("url", "")]
        redone = st.setdefault("comparison_redone", [])
        if redo and p["id"] + redo[0] not in redone:
            pass                       # listed in config.json -> comparison_redo: make it again (new style/photo)
        elif p["id"] in done or n >= CONFIG.get("comparison_backfill_per_run", 3) or time_left() < 3:
            continue
        pair = comparison_models(p.get("title", ""))
        if not pair:
            continue
        if p["id"] not in done:
            done.append(p["id"])
        soup = BeautifulSoup(p.get("content", ""), "html.parser")
        img = soup.find("img")
        if not img:
            continue
        slug = p.get("url", "").rstrip("/").split("/")[-1].replace(".html", "") + "-vs"
        c = comparison_photo(pair[0], pair[1], slug)
        if not c:
            continue
        img["src"] = c["url"]
        img["alt"] = f"{pair[0]} vs {pair[1]}"
        for k in ("srcset", "width", "height"):
            if k in img.attrs:
                del img[k]
        img["width"], img["height"] = str(c["w"]), str(c["h"])
        fig = img.find_parent("figure")
        cap = fig.find("figcaption") if fig else None
        if cap is not None:
            if cap.get("data-cap") is not None:
                cap["data-cap"] = f"{pair[0]} vs {pair[1]}"
            else:
                cap.string = f"{pair[0]} vs {pair[1]}"
        blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
        if redo:
            redone.append(p["id"] + redo[0])
        n += 1
        log(f"🆚 Comparison photo added: {p.get('title', '')[:70]}\n🔗 {p.get('url', '')}")


MULTI_WORDS = re.compile(r"\b(vs|versus|rivals?|compared?|comparison|top \d+|best|upcoming|list|\d+ (new|cars|bikes|scooters|suvs|evs|models))\b", re.I)


def add_model_photos(a, lang="ml", src_title=""):
    """Stories about several vehicles (comparisons, upcoming lists): every model named gets its own
    AI-checked photo, placed right after the paragraph that talks about it. Models with no verified
    photo (e.g. not launched yet) simply get none - never a look-alike."""
    main = re.sub(r"[^a-z0-9]", "", (a.get("image_query") or "").lower())
    done, added = {main}, []
    used = {(a.get("image") or {}).get("url")}
    limit = CONFIG.get("max_model_photos", 6)
    body = a["body_html"]
    # a story about ONE model (e.g. Innova Hycross facelift) never shows photos of its rivals:
    # only comparisons / lists ('X vs Y', 'top 5', 'upcoming') get a photo for every model named
    multi = bool(MULTI_WORDS.search(src_title or "")) or len(_model_tokens(a.get("image_query") or "")) == 0
    title_toks = set(_tokens(src_title or ""))
    for model in a.get("models") or []:
        if len(added) >= limit:
            break
        same_brand = bool(a.get("brand")) and _brand_of(model).lower().split()[:1] == (a.get("brand") or "").lower().split()[:1]
        if not multi and not same_brand and not set(_model_tokens(model)) <= title_toks:
            print("rival/side model - no photo in a single-model story:", model)
            continue
        key = re.sub(r"[^a-z0-9]", "", (model or "").lower())
        if not key or key in done or not _model_tokens(model):
            continue
        done.add(key)
        img = find_image(model, brand=_brand_of(model), max_checks=CONFIG.get("max_photo_checks_per_model", 4))
        if not img or img.get("url") in used or img.get("url") in body:
            continue       # never the same photo twice in one story
        used.add(img.get("url"))
        fig = _figure(img, model, lang)
        # find where the article first names this model (model names are written in English)
        toks = _model_tokens(model)
        pos = -1
        for m in re.finditer(r"<(p|h2|h3|li)\b[^>]*>(.*?)</\1>", body, re.S | re.I):
            t = _tokens(BeautifulSoup(m.group(2), "html.parser").get_text(" "))
            if all(w in t for w in toks) or "".join(toks) in "".join(t):
                pos = m.end()
                if m.group(1).lower() in ("h2", "h3"):          # put it after the paragraph under the heading
                    nxt = body.find("</p>", pos)
                    pos = nxt + 4 if nxt != -1 else pos
                break
        if pos != -1:
            before = body[:pos].lower()
            if before.count("<table") > before.count("</table>"):   # never inside a table / list
                pos = body.lower().find("</table>", pos) + 8
            elif before.count("<ul") + before.count("<ol") > before.count("</ul>") + before.count("</ol>"):
                pos = min(x for x in (body.lower().find("</ul>", pos), body.lower().find("</ol>", pos)) if x != -1) + 5
        if pos <= 0:
            added.append(fig)          # not found in text: goes into the gallery at the end
            continue
        body = body[:pos] + fig + body[pos:]
        print("🖼 photo added for", model)
    if added:
        body += "<h2>" + ("ചിത്രങ്ങൾ" if lang == "ml" else "Photos") + "</h2>" + "".join(added)
    a["body_html"] = body
    return a


SECTION_WORDS = {   # photo section -> word stems found in the article's sub-headings
    "exterior": ["പുതിയത", "ഡിസൈ", "രൂപ", "എക്സ്റ്റീരിയ", "design", "exterior"],
    "interior": ["ഫീച്ച", "ഇന്റീരിയ", "ക്യാബി", "ഉൾവശ", "feature", "interior", "cabin"],
    "engine": ["എഞ്ചി", "എൻജി", "പ്രകടന", "ബാറ്ററി", "റേഞ്ച", "പവർട്രെയി", "engine", "battery", "performance"],
    "safety": ["സുരക്ഷ", "safety"],
    "space": ["അളവ", "സീറ്റ", "ബൂട്ട", "സ്ഥല", "പ്രായോഗി", "dimension", "boot", "seat", "space"],
}


def place_section_photos(a, photos, lang="ml"):
    """Puts each official photo under the matching sub-heading (exterior under the design / what's-new
    section, cabin photos under features, boot/seats under dimensions...), after that section's first
    paragraph, list or table - like the MG Hector Tomahawk drive report. Max 2 photos per section;
    photos with no matching heading go into a 'ചിത്രങ്ങൾ' gallery at the end."""
    body, left, count = a["body_html"], [], {}
    used = {(a.get("image") or {}).get("url")}
    for ph in photos:
        if ph.get("url") in used or ph.get("url") in body:
            continue       # never the same photo twice in one story
        used.add(ph.get("url"))
        words = SECTION_WORDS.get(ph.get("section") or "", [])
        fig = _figure(ph, ph.get("caption") or a.get("image_query") or "", lang)
        pos = -1
        for m in re.finditer(r"<h[23][^>]*>(.*?)</h[23]>", body, re.S):
            t = BeautifulSoup(m.group(1), "html.parser").get_text(" ").lower()
            if words and any(w.lower() in t for w in words) and count.get(m.group(1), 0) < 2:
                nxt = re.search(r"</(p|ul|table)>", body[m.end():])
                pos = m.end() + nxt.end() if nxt else m.end()
                while body.startswith("<figure", pos):            # keep earlier photos first
                    pos = body.index("</figure>", pos) + 9
                count[m.group(1)] = count.get(m.group(1), 0) + 1
                break
        if pos == -1:
            left.append(fig)
        else:
            body = body[:pos] + fig + body[pos:]
    if left:
        body += "<h2>" + ("ചിത്രങ്ങൾ" if lang == "ml" else "Photos") + "</h2>" + "".join(left)
    a["body_html"] = body
    return a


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


EXHAUSTED = set()          # Gemini models whose free limit ran out during this run: skip them, no waiting
RUN_START = time.time()


def time_left():
    """Minutes left before GitHub stops the run (we stop extra photo work ~4 min before)."""
    return CONFIG.get("run_budget_min", 11) - (time.time() - RUN_START) / 60


def gemini(system, user, search=None):
    """Call Google Gemini (free tier). Key comes from the GEMINI_API_KEY secret.
    With search on, Gemini looks up prices and specs on Google Search (free daily allowance);
    if search isn't available it carries on without it.
    If a model is busy (503) or out of free quota (429), wait and retry, then try the
    next model in config.json -> "fallback_models"."""
    if search is None:
        search = CONFIG.get("use_google_search", True)
    models = [CONFIG["model"]] + [m for m in CONFIG.get("fallback_models", []) if m != CONFIG["model"]]
    key = ENV("GEMINI_API_KEY", "").strip()
    quota_hits, last = 0, ""

    def make_body(with_search):
        gen = {"maxOutputTokens": 16000, "temperature": 0.5}
        b = {"systemInstruction": {"parts": [{"text": system}]},
             "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": gen}
        if with_search:
            b["tools"] = [{"google_search": {}}]   # JSON mode can't be combined with search
        else:
            gen["responseMimeType"] = "application/json"
        return b

    for model in models:
        if model in EXHAUSTED:
            continue
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        attempt = 0
        while attempt < 2:
            r = requests.post(url, headers={"x-goog-api-key": key}, json=make_body(search), timeout=180)
            if r.status_code in (500, 502, 503, 504):  # busy: wait a little, retry, then next model
                last = f"{model} busy ({r.status_code})"
                attempt += 1
                time.sleep(15 * attempt)
                continue
            if r.status_code in (400, 429) and search:  # search not allowed / search allowance used up
                print(f"Google Search not available on {model} ({r.status_code}); writing without it")
                search = False
                continue
            if r.status_code == 429:  # free limit for this model: try the next model
                if "PerDay" in r.text:
                    EXHAUSTED.add(model)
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
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if quota_hits == len(models):
        raise QuotaReached("Gemini free limit reached on all models; remaining items wait for the next run")
    raise RuntimeError("Gemini unavailable right now (" + last + "). The story will be retried next run.")


BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/131.0 Safari/537.36", "Accept-Language": "en-IN,en;q=0.9"}
TRUSTED = ("autocarindia", "overdrive", "carwale", "bikewale", "zigwheels", "team-bhp", "rushlane", "autocarpro",
           "cardekho", "bikedekho", "timesofindia", "hindustantimes", "livemint", "economictimes", "financialexpress",
           "news18", "indianexpress", "ndtv", "thehindu", "business-standard", "motorbeam", "evo", "gaadiwaadi",
           "drivespark", "91wheels", "v3cars", "autox", "cartoq", "manoramaonline", "mathrubhumi", "onmanorama")
_research_note = {"said": False}


def _page_facts(url, limit=5000):
    """Article text INCLUDING spec/price tables (short cells kept)."""
    try:
        r = requests.get(url, headers=BROWSER_UA, timeout=25)
        if r.status_code >= 400:
            return ""
    except Exception:
        return ""
    soup = BeautifulSoup(r.text, "html.parser")
    for t in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript"]):
        t.decompose()
    out = []
    for el in soup.find_all(["h1", "h2", "h3", "p", "li", "tr"]):
        if el.name == "tr":
            cells = [c.get_text(" ", strip=True) for c in el.find_all(["th", "td"])]
            line = " | ".join(c for c in cells if c)
        else:
            line = el.get_text(" ", strip=True)
        if len(line) > 6 and line not in out:
            out.append(line)
    return "\n".join(out)[:limit]


def web_research(item):
    """Free fallback when Gemini's Google Search isn't available: find the same story on trusted
    Indian auto sites through Bing News, and read those pages directly. Real pages, not AI memory."""
    q = re.sub(r"\s+-\s+[^-]+$", "", item["title"])[:150]
    try:
        r = requests.get("https://www.bing.com/news/search", headers=BROWSER_UA, timeout=25,
                         params={"q": q, "format": "rss", "cc": "IN", "setlang": "en-IN"})
        feed = feedparser.parse(r.text)
    except Exception as e:
        print("web research search failed:", e)
        return ""
    from urllib.parse import parse_qs
    links = []
    for e in feed.entries[:15]:
        u = e.get("link", "")
        if "bing.com" in u and "url=" in u:
            u = parse_qs(urlparse(u).query).get("url", [u])[0]
        host = urlparse(u).netloc.lower()
        if u and any(t in host for t in TRUSTED) and u not in links:
            links.append(u)
    notes = []
    for u in links[:4]:
        text = _page_facts(u)
        if len(text) > 400:
            notes.append(f"SOURCE: {urlparse(u).netloc}\n{text}")
        if len(notes) >= 3:
            break
    return "\n\n".join(notes)[:12000]


def research(item, source_text):
    """Step 1: Gemini looks the story up on Google Search and lists the current, real facts
    (prices, specs, launch status). Returns notes ONLY if Google Search was really used -
    otherwise "" so nothing is filled in from the AI's memory."""
    if not CONFIG.get("use_google_search", True):
        return web_research(item)
    ask = ("Use Google Search to research this Indian automotive news item in depth, like an Autocar India "
           "journalist preparing a full story. Search the brand's official India website/press release and "
           "Indian auto media. List the CURRENT facts:\n"
           "1. Status: already on sale in India? Launch date? Or upcoming (expected launch timing)?\n"
           "2. Prices: every variant with its official ex-showroom price (city), introductory offers, warranty, buy-back\n"
           "3. Powertrain: engine cc/type, power, torque, gearbox options, claimed mileage - OR for EVs: battery kWh "
           "and chemistry, claimed range (IDC/MIDC), motor power/torque, top speed, charging times (AC and DC), ride modes\n"
           "4. What is new vs the previous model / petrol version; design changes; colours\n"
           "5. Features: infotainment screen size, connectivity, comfort and convenience features\n"
           "6. Safety: airbags, ABS, ADAS, crash-test rating\n"
           "7. Dimensions: length, width, height, wheelbase, ground clearance, boot/storage, kerb weight\n"
           "8. Main rivals in India with their starting prices and one key spec each\n"
           "9. Bookings, deliveries, dealer network, availability in Kerala\n"
           "Only write facts you found in search results, with the source name after each line. "
           "If something is not available, write 'not found'. Plain text, short lines.\n\n"
           f"HEADLINE: {item['title']}\nSUMMARY: {item['summary'][:1500]}\nTEXT: {source_text[:3000]}")
    key = ENV("GEMINI_API_KEY", "").strip()
    models = [CONFIG["model"]] + [m for m in CONFIG.get("fallback_models", []) if m != CONFIG["model"]]
    if CONFIG.get("_no_research"):
        return web_research(item)
    for model in models:
        if model in EXHAUSTED:
            continue
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            try:
                r = requests.post(url, headers={"x-goog-api-key": key}, timeout=180, json={
                    "contents": [{"role": "user", "parts": [{"text": ask}]}],
                    "tools": [{"google_search": {}}],
                    "generationConfig": {"maxOutputTokens": 6000, "temperature": 0.2}})
            except Exception as e:
                print("research request failed:", e)
                break
            if r.status_code in (500, 502, 503, 504):
                time.sleep(15 * (attempt + 1))
                continue
            if r.status_code >= 400:
                print(f"research not available on {model}: HTTP {r.status_code} {r.text[:200]}")
                break
            cand = (r.json().get("candidates") or [{}])[0]
            meta = cand.get("groundingMetadata") or {}
            text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
            if text.strip() and (meta.get("groundingChunks") or meta.get("webSearchQueries")):
                return text.strip()[:9000]
            print("research answer had no Google Search results - not used")
            break
    if not _research_note["said"]:
        _research_note["said"] = True
        CONFIG["_no_research"] = True   # don't spend more calls on it this run
        log("ℹ️ Gemini's Google Search isn't available on this key - reading trusted auto websites directly instead.")
    return web_research(item)


def write_article(item, source_text, style, lang):
    labels = CONFIG["labels_ml"] if lang == "ml" else CONFIG["labels_en"]
    now_ist = time.strftime("%A %d %B %Y, %H:%M IST", time.gmtime(time.time() + 19800))
    material = (
        f"NOW (India time): {now_ist}\n"
        f"SOURCE PUBLISHED: {item.get('published') or 'unknown'}\n"
        f"SOURCE NAME: {item['source']}\n"
        f"SOURCE URL: {item['link'] or '(editor note, no URL)'}\n"
        f"HEADLINE: {item['title']}\n"
        f"SUMMARY: {item['summary']}\n\n"
        f"FULL TEXT (may be empty):\n{source_text}"
    )
    notes = item.get("_research")
    if notes is None:
        notes = item["_research"] = research(item, source_text)
    if notes:
        material += ("\n\nWEB RESEARCH (found on Google Search just now - use these facts for prices, specs and "
                     "launch status; they override older or vaguer information):\n" + notes)
    extra = ('\n\nAlso add to the JSON: "image_query": the brand and model name in English for a photo search. '
             'For a list or comparison of several models, give the FIRST or most important model named. '
             '(2-4 words, e.g. "Honda Elevate", "Royal Enfield Himalayan"), or "" if the story is not about one specific vehicle. '
             'Also add "brand": the main vehicle brand in English (e.g. "Toyota", "Royal Enfield"), or "" if none. '
             'Also add "models": a list of EVERY specific vehicle model discussed in the article, in the order they '
             'appear, brand + model in English (e.g. ["Kia Carnival", "Maruti Suzuki Ertiga", "Renault Triber"]); '
             '[] if none. Use the exact English names as written in the article. '
             'Also add "prices": ONLY if the article states an OFFICIAL India ex-showroom price, a list of '
             '{"variant": "variant name in English", "ex_showroom": price in rupees as a plain number (e.g. 1188490), '
             '"fuel": "petrol"|"diesel"|"cng"|"electric"|"hybrid"|"phev", "vehicle": "car"|"two_wheeler", '
             '"battery_rental": true/false} for each variant (max 8); [] for expected/estimated prices or none. '
             'Also add "photo_scene": a short English description (3-7 words) of a real photo that would illustrate '
             'the story if it is NOT about one specific vehicle, e.g. "motorcycles riding on Indian expressway", '
             '"electric car charging station India", "petrol pump India"; "" if it is about one vehicle.')
    extra += ('\n\nTIMING (very important): compare NOW with the story. Write every time word (today/ഇന്ന്, '
              'tomorrow/നാളെ, this weekend) from NOW, not from the source. If the story previews an event, race, '
              'launch or deadline that has ALREADY happened by NOW, or the source is old news, return {"skip": true}. '
              'Never present an old result as new, and never change the year of an event.'
              '\n\nFACTS (very important): the title and every number must match the SOURCE. Never write that a '
              'vehicle "launched" or give a price, rank or "No.1" unless the source says exactly that. For a list or '
              'comparison article, the title must describe the list (e.g. best EVs under 30 lakh), not one model in it. '
              'If the source says brand A leads, never write that brand B leads.')
    guide = CONFIG.get("label_rules_ml" if lang == "ml" else "label_rules_en", "")
    system = style + extra + "\n\nAllowed labels (pick exactly one): " + ", ".join(labels) + \
        ("\nHow to choose the label (follow strictly, check in this order):\n" + guide if guide else "")
    if item.get("source") == "Official press release":
        system += ("\n\nEDITOR'S CHOICE: the editor forwarded this press release to be published. Never return skip - "
                   "always write the article (automotive technology, EV, powertrain, mobility, brand and business news all count).")
    if lang == "ml" and item.get("_want_en"):
        system += ('\n\nENGLISH EDITION (same request): ALSO add to the JSON a key "en": an object with "title", '
                   '"body_html" and "needs_check" for the English edition of the SAME article, written for '
                   'en.turbodriveindia.com. It must carry exactly the same facts, figures, tables and sections as the '
                   'Malayalam body_html (not a word-by-word translation - natural Indian English). Write model names '
                   'once in plain English (no brackets). Follow these English rules:\n' + _en_rules())
    out = parse_json(gemini(system, material, search=False))
    if out.get("skip") and item.get("source") == "Official press release":
        out = parse_json(gemini(system + "\nYou MUST write it. Do not skip.", material, search=False))
    if out.get("skip"):
        return None
    out["label"] = CONFIG.get("label_merge", {}).get(out.get("label"), out.get("label"))
    if out.get("label") not in labels:
        out["label"] = labels[0]
    out["slug"] = clean_slug(out.get("slug") or item["title"])
    out["researched"] = bool(notes)
    # Quality gate: a vehicle already on sale should not have empty spec cells
    blanks = out.get("body_html", "").count("പ്രഖ്യാപിച്ചിട്ടില്ല") + out.get("body_html", "").count("Not announced")
    if blanks >= 2 and out.get("label") not in ("വരാനിരിക്കുന്നവ", "Upcoming"):
        out["needs_check"] = list(out.get("needs_check") or []) + [
            f"{blanks} spec/price cells say 'not announced' - fill them in from the brand website before publishing"]
        out["incomplete"] = True
    if not notes and item.get("source") != "Official press release":
        out.setdefault("needs_check", [])
        out["needs_check"] = list(out["needs_check"] or []) + [
            "Prices/specs NOT checked on the web (Google Search was unavailable) - verify every figure before publishing"]
        out["incomplete"] = True
    ms = out.get("models") if isinstance(out.get("models"), list) else []
    out["models"] = [str(m).strip() for m in ms if str(m).strip()][:10]
    brand = out["brand"] = str(out.get("brand") or "").strip()
    out["labels"] = [out["label"]]
    if lang == "ml":
        out["labels"] = ev_labels(out["labels"], out.get("title", ""), out.get("image_query", ""),
                                  " ".join(out["models"]), item.get("title", "") if isinstance(item, dict) else "")
    if brand and len(brand) <= 25 and re.fullmatch(r"[A-Za-z0-9 .&-]+", brand) and CONFIG.get("brand_labels", True):
        out["labels"].append(brand.title() if brand.islower() else brand)
    if lang == "ml" and any(all(w in out["title"] for w in r) for r in CONFIG.get("unpublish_titles", []) if r):
        print("matches a take-down rule, not posted:", out["title"])
        return None
    en = out.pop("en", None)
    if lang == "ml" and isinstance(en, dict) and en.get("title") and len(en.get("body_html") or "") > 400:
        lab = [EN_EDITION_LABEL[l] for l in out["labels"] if l in EN_EDITION_LABEL] or ["News"]
        lab += [l for l in out["labels"] if l not in EN_EDITION_LABEL and re.fullmatch(r"[A-Za-z0-9 .&-]+", l)]
        lab = list(dict.fromkeys(lab))
        out["_en"] = {"title": str(en["title"]).strip()[:150], "body_html": en["body_html"],
                      "needs_check": list(en.get("needs_check") or []), "label": lab[0], "labels": lab,
                      "slug": out["slug"], "image_query": out.get("image_query"), "brand": brand,
                      "models": out["models"], "photo_scene": out.get("photo_scene")}
    return out


def _slab(price, slabs):
    for upto, rate in slabs:
        if upto is None or price <= upto:
            return rate
    return slabs[-1][1]


def kochi_onroad_row(p):
    """Estimated on-road price in Kochi (Ernakulam RTO) from the ex-showroom price.
    Kerala lifetime road tax (private vehicles) + registration/HSRP/FASTag + insurance (+1% TCS above ₹10 lakh).
    Rates live in config.json -> "kerala_tax" so they can be updated when the state changes them."""
    kt = CONFIG["kerala_tax"]
    ex = int(p["ex_showroom"])
    fuel = (p.get("fuel") or "petrol").lower()
    two = (p.get("vehicle") or "car") == "two_wheeler"
    ev = fuel == "electric"
    if two:
        rate = kt["ev_two_wheeler"] if ev else _slab(ex, kt["two_wheeler"])
        reg = kt["reg_two_wheeler"]
        ins = round(ex * kt["ins_two_wheeler_pct"] / 100 + kt["ins_two_wheeler_tp"])
    else:
        rate = kt["ev_battery_rental"] if ev and p.get("battery_rental") else \
            _slab(ex, kt["ev_car"] if ev else kt["car"])
        reg = kt["reg_car"]
        ins = round(ex * _slab(ex, kt["ins_car_pct"]) / 100)
    tax = round(ex * rate / 100)
    tcs = round(ex * 0.01) if ex > 1000000 else 0
    return {"variant": p.get("variant") or "", "ex": ex, "rate": rate, "tax": tax, "reg": reg, "ins": ins,
            "tcs": tcs, "total": ex + tax + reg + ins + tcs}


def _inr(n):
    """Indian style: 40,99,000 -> ₹40.99 ലക്ഷം for big numbers, ₹1,88,490 otherwise."""
    if n >= 10000000:
        return f"₹{n / 10000000:.2f} കോടി"
    if n >= 1000000:
        return f"₹{n / 100000:.2f} ലക്ഷം"
    s_ = str(int(n))
    if len(s_) > 3:
        head, tail = s_[:-3], s_[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        s_ = head + "," + tail
    return "₹" + s_


def add_kochi_onroad(a):
    """Adds 'കൊച്ചിയിലെ ഓൺ-റോഡ് വില (ഏകദേശം)' right after the price table of the article."""
    if not CONFIG.get("kochi_onroad", True) or not CONFIG.get("kerala_tax"):
        return a
    rows = []
    for p in (a.get("prices") or [])[:8]:
        try:
            if int(p.get("ex_showroom") or 0) >= 30000:
                rows.append(kochi_onroad_row(p))
        except Exception:
            continue
    if not rows:
        return a
    tr = "".join(
        f"<tr><td>{html.escape(r['variant'])}</td><td>{_inr(r['ex'])}</td>"
        f"<td>{_inr(r['tax'])} ({r['rate']:g}%)</td><td>{_inr(r['reg'] + r['ins'] + r['tcs'])}</td>"
        f"<td><b>{_inr(r['total'])}</b></td></tr>" for r in rows)
    tcs_note = " ₹10 ലക്ഷത്തിന് മുകളിലുള്ള വാഹനങ്ങൾക്ക് 1% TCS ഉൾപ്പെടുത്തിയിട്ടുണ്ട് (ആദായനികുതി റിട്ടേണിൽ തിരികെ ലഭിക്കും)." \
        if any(r["tcs"] for r in rows) else ""
    block = ('<h2>കൊച്ചിയിലെ ഓൺ-റോഡ് വില (ഏകദേശം)</h2>'
             '<table class="td-onroad"><tr><th>വേരിയന്റ്</th><th>എക്സ്-ഷോറൂം</th><th>റോഡ് ടാക്സ് (കേരളം)</th>'
             '<th>രജിസ്ട്രേഷൻ + ഇൻഷുറൻസ്</th><th>ഓൺ-റോഡ് (കൊച്ചി)</th></tr>' + tr + '</table>'
             '<p><small>കേരള മോട്ടോർ വാഹന വകുപ്പിന്റെ നിലവിലെ ആജീവനാന്ത നികുതി നിരക്കുകൾ അടിസ്ഥാനമാക്കി '
             'TurboDrive India കണക്കാക്കിയ ഏകദേശ വില. ഇൻഷുറൻസ്, ആക്സസറികൾ, ഡീലർ ഓഫറുകൾ എന്നിവ അനുസരിച്ച് '
             'യഥാർത്ഥ വിലയിൽ മാറ്റം വരാം.' + tcs_note + '</small></p>')
    body = a["body_html"]
    pos = -1
    for m in re.finditer(r"<h[23][^>]*>(.*?)</h[23]>", body, re.S):
        if "വില" in m.group(1) or "price" in m.group(1).lower():
            end = body.find("</table>", m.end())
            pos = end + 8 if end != -1 else -1
            if pos == -1:
                nxt = body.find("</p>", m.end())
                pos = nxt + 4 if nxt != -1 else -1
            break
    if pos == -1:
        end = body.find("</table>")
        pos = end + 8 if end != -1 else len(body)
    a["body_html"] = body[:pos] + block + body[pos:]
    return a


def clean_slug(text):
    """lowercase English words joined by hyphens, max 8 words (for SEO-friendly web addresses)"""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:8]) or "news"


def build_html(a, item, lang, draft=True):
    parts = [a["body_html"]]
    img = a.get("image")
    if img:
        if img.get("card"):
            cap = "TurboDrive India"
        elif img.get("representative"):
            cap = ("പ്രതീകാത്മക ചിത്രം" if lang == "ml" else "Representative image") + " · " + html.escape(img["credit"])
        elif img.get("official"):
            cap = ("ചിത്രം" if lang == "ml" else "Image") + ": " + html.escape(img["credit"].replace(" (official website)", "")) \
                + (" (ഔദ്യോഗികം)" if lang == "ml" else " (official)")
        else:
            cap = ("ചിത്രം" if lang == "ml" else "Photo") + ": " + html.escape(img["credit"])
        if img.get("grid"):
            parts.insert(0, _grid_html(img, a["title"]))
        else:
            parts.insert(0, f'<figure style="margin:0 0 16px"><img{" class=\"td-small\"" if img.get("small") else ""} '
                            f'src="{html.escape(img["url"])}" alt="{html.escape(a["title"])}" '
                            f'width="{img.get("w") or 1200}" height="{img.get("h") or 675}" style="width:100%;height:auto" '
                            f'title="{cap}"/></figure>')
    if item.get("link") and CONFIG.get("show_source", False):
        src = "ഉറവിടം" if lang == "ml" else "Source"
        parts.append(f'<p><small>{src}: <a href="{html.escape(item["link"])}" rel="nofollow noopener" '
                      f'target="_blank">{html.escape(item["source"] or item["link"])}</a></small></p>')
    if draft:
        notes = list(a.get("needs_check") or [])
        if lang == "ml":
            notes.append("TO PUBLISH: check the article, then add the label PUBLISH (Labels box on the right) and "
                         "click Update. The bot publishes it within the hour with the SEO web address /"
                         + a["slug"] + ".html and removes this box. (Faster: GitHub -> Actions -> Run workflow.)")
        if img and img.get("representative"):
            notes.append("A representative photo was added (no free photo of this exact model yet). "
                         "Replace it with an official press photo if you have one.")
        elif img and img.get("official"):
            notes.append("Photo from the brand's official website (AI-checked as the exact model).")
        elif img:
            notes.append("Photo added automatically (free licence) - check it shows the right model; "
                         "replace it with an official press photo if you have one.")
        else:
            notes.append("No verified photo of this exact model was found. Add the official press photo "
                         "(alt text: " + a["title"] + "), then add the PUBLISH label.")
        parts.insert(0, '<p style="background:#FFF4D6;padding:10px;border-radius:6px">'
                        '<b>BEFORE PUBLISHING (delete this box):</b><br>'
                        + "<br>".join("• " + html.escape(n) for n in notes) + "</p>")
        parts.append(f'<span class="td-slug" data-slug="{html.escape(a["slug"])}" '
                     f'data-q="{html.escape(a.get("image_query") or "")}" data-label="{html.escape(a.get("label", ""))}" '
                     f'data-brand="{html.escape(a.get("brand") or "")}" '
                     f'data-scene="{html.escape(a.get("photo_scene") or "")}" '
                     f'style="display:none">&#160;</span>')
    mk = re.sub(r"[^a-z0-9]", "", (a.get("image_query") or "").lower())
    src = key_for(item["link"]) if item.get("link") else ""
    parts.append(f'<span class="td-key" data-k="{mk}" data-src="{src}" '
                 f'data-t="{html.escape(item.get("title", "")[:150])}" style="display:none">&#160;</span>')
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
    if r.status_code >= 400:
        print(f"Blogger {method} {path.split('?')[0]} -> {r.status_code}: {r.text[:400]}")
    r.raise_for_status()
    return r.json() if r.content else {}


def upsert_page(meta, body):
    """Blogger static pages (/p/contact.html etc.). mode 'upsert' replaces the page if it exists;
    'create_if_missing' never touches a page you already made."""
    blog = ENV("BLOG_ID_ML")
    path = f"/p/{meta['slug']}.html"
    pages = []
    for status in ("live", "draft"):
        pages += blogger("GET", f"/blogs/{blog}/pages", params={"status": status, "view": "ADMIN"}).get("items", [])
    old = next((p for p in pages if p.get("url", "").endswith(path)), None)
    if meta.get("mode") == "replace_text":
        if not old:
            log(f"📄 Page not found for text change: {path}")
            return ""
        full = blogger("GET", f"/blogs/{blog}/pages/{old['id']}", params={"view": "ADMIN"})
        text = full.get("content", "")
        for f in meta.get("find", []):
            text = text.replace(f, meta["replace"]).replace("mailto:" + f, "mailto:" + meta["replace"])
        if text != full.get("content", ""):
            blogger("PATCH", f"/blogs/{blog}/pages/{old['id']}", json={"content": text})
            log(f"📄 Page text changed: {old.get('title', '')} → {old.get('url', '')}")
        else:
            log(f"📄 Nothing to change on: {old.get('url', '')}")
        return old.get("url", "")
    if old:
        if meta.get("mode") == "create_if_missing":
            log(f"📄 Page already exists, left as it is: {path}")
            return old.get("url", "")
        blogger("PATCH", f"/blogs/{blog}/pages/{old['id']}", json={"title": meta["title"], "content": body})
        log(f"📄 Page updated: {meta['title']} → {old.get('url', '')}")
        return old.get("url", "")
    pg = blogger("POST", f"/blogs/{blog}/pages", params={"isDraft": "false"},
                 json={"title": meta["slug"].replace("-", " "), "content": body})
    blogger("PATCH", f"/blogs/{blog}/pages/{pg['id']}", json={"title": meta["title"]})
    log(f"📄 Page created: {meta['title']} → {pg.get('url', '')}")
    return pg.get("url", "")


def queued_posts(st):
    """Posts Claude prepares for you (press releases, drive reports): queue/<name>.json + .html in this repo.
    Each is published once, with its clean English web address (slug)."""
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue")
    if not os.path.isdir(folder) or not ENV("BLOG_ID_ML"):
        return
    done = st.setdefault("queued_done", {})
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json") or name in done:
            continue
        try:
            meta = json.load(open(os.path.join(folder, name), encoding="utf-8"))
            body = open(os.path.join(folder, meta["html"]), encoding="utf-8").read() if meta.get("html") else ""
            if meta.get("type") == "page":
                done[name] = upsert_page(meta, body)
                continue
            post = create_draft(ENV("BLOG_ID_ML"), meta["title"], body, meta.get("labels", ["വാർത്ത"]),
                                draft=bool(meta.get("draft")), slug=meta.get("slug"))
            done[name] = post.get("url", "")
            log(f"📮 Published from queue: {meta['title'][:70]}\n🔗 {post.get('url', '')}")
        except Exception as e:
            log(f"❌ Queued post failed ({name}): {str(e)[:200]}")


def create_draft(blog_id, title, content, label, draft=True, slug=None):
    labels = label if isinstance(label, list) else [label]
    if DRY_RUN:
        kind = "draft" if draft else "PUBLISHED"
        addr = f"/{time.strftime('%Y/%m')}/{slug}.html" if (slug and not draft) else ""
        print(f"[{kind}:{blog_id}] {title} [{label}] {addr}\n{content[:400]}...\n")
        return {"id": "dry-" + key_for(title), "url": "https://www.turbodriveindia.com" + (addr or "/dry-run.html")}
    if draft or not slug:
        return blogger("POST", f"/blogs/{blog_id}/posts", params={"isDraft": "true" if draft else "false"},
                       json={"title": title, "content": content, "labels": labels})
    # Blogger builds the web address from the title at first publish. Publish with the
    # English slug as the title, then switch to the real title: the clean address stays.
    post = blogger("POST", f"/blogs/{blog_id}/posts", params={"isDraft": "false"},
                   json={"title": slug.replace("-", " "), "content": content, "labels": labels})
    return blogger("PATCH", f"/blogs/{blog_id}/posts/{post['id']}", json={"title": title})


def can_auto_publish(st, article):
    """Auto-publish complete, web-checked articles within the daily limit.
    publish_policy "researched": small editor notes don't block a Google-checked, complete article.
    publish_policy "strict": any note at all keeps it as a draft."""
    if not CONFIG.get("auto_publish") or article.get("incomplete"):
        return False
    if CONFIG.get("publish_policy", "researched") == "strict" and article.get("needs_check"):
        return False
    if not article.get("researched") and article.get("needs_check") and not CONFIG.get("auto_publish_unchecked"):
        return False
    words = len(re.sub(r"<[^>]+>", " ", article.get("body_html") or "").split())
    if words < CONFIG.get("min_words_to_publish", 350):   # thin stories hurt AdSense approval
        print(f"too short to publish ({words} words)")
        return False
    # a photo is required only when the story is about a specific vehicle model;
    # policy / scheme / industry stories (e.g. PM E-DRIVE) can go live without one
    if CONFIG.get("auto_publish_requires_image", True) and not article.get("image") \
            and _model_tokens(article.get("image_query") or ""):
        return False
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))  # India date
    if st.get("pub_day") != today:
        st["pub_day"], st["pub_count"] = today, 0
    return st["pub_count"] < CONFIG.get("auto_publish_max_per_day", 3)


# On Google Translate pages (Hindi, Tamil and other languages) embedded YouTube players are blocked,
# so the video becomes a tap-to-play YouTube thumbnail there. Normal pages keep the player.
TD_YT_FALLBACK = (
    '<script class="td-yt-fallback">(function(){if(!/translate\\.goog$/.test(location.hostname))return;'
    'var v=document.querySelectorAll(".td-video");for(var i=0;i<v.length;i++){var d=v[i],f=d.querySelector("iframe"),'
    'm=f&&(f.getAttribute("src")||"").match(/embed\\/([\\w-]{11})/),id=d.getAttribute("data-yt")||(m&&m[1]);if(!id)continue;'
    'd.outerHTML=\'<a href="https://www.youtube.com/watch?v=\'+id+\'" target="_blank" rel="noopener" '
    'style="display:block;position:relative;margin:16px 0"><img src="https://i.ytimg.com/vi/\'+id+\'/hqdefault.jpg" '
    'alt="YouTube video" style="width:100%;display:block;border-radius:8px"/><span style="position:absolute;left:50%;'
    'top:50%;transform:translate(-50%,-50%);background:#d7141a;color:#fff;border-radius:14px;padding:10px 22px;'
    'font:700 20px sans-serif">&#9654; YouTube</span></a>\'}})();</script>')


def video_fallback(st):
    """Give every live story that has a YouTube player (both sites) the translate fallback, once."""
    if DRY_RUN or st.get("video_fallback_v1_done"):
        return
    blogs = [ENV("BLOG_ID_ML"), ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))]
    for blog in [b for b in blogs if b]:
        items, tok = [], None
        for _ in range(8):
            prm = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 100}
            if tok:
                prm["pageToken"] = tok
            r = blogger("GET", f"/blogs/{blog}/posts", params=prm)
            items += r.get("items", [])
            tok = r.get("nextPageToken")
            if not tok:
                break
        for p in items:
            c = p.get("content", "")
            if "youtube.com/embed/" not in c or "td-yt-fallback" in c:
                continue
            soup = BeautifulSoup(c, "html.parser")
            for f in soup.find_all("iframe"):
                m = re.search(r"embed/([\w-]{11})", f.get("src", ""))
                if not m:
                    continue
                box = f.find_parent("div", class_="td-video")
                if not box:   # wrap a bare player so the fallback can find it
                    box = soup.new_tag("div", attrs={"class": "td-video"})
                    f.wrap(box)
                box["data-yt"] = m.group(1)
            soup.append(BeautifulSoup(TD_YT_FALLBACK, "html.parser"))
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
            log(f"🎬 Video kept for other languages: {p.get('title', '')[:60]}")
    st["video_fallback_v1_done"] = True


def video_embeds(st):
    """Add a YouTube video to a live story (config.json -> video_embeds: [{"post": "slug part",
    "youtube": "VIDEO_ID", "title": "...", "blog": "ml"|"en"}]): the player goes right after the
    first paragraph, and a 'watch the full video' link goes at the end. Each one is done once."""
    done = set(st.setdefault("video_embeds_done", []))
    for v in CONFIG.get("video_embeds", []):
        key = f"{v.get('blog', 'ml')}:{v['post']}:{v['youtube']}"
        blog = (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))) if v.get("blog") == "en" else ENV("BLOG_ID_ML")
        if DRY_RUN or not blog or key in done:
            continue
        try:
            items, tok = [], None
            for _ in range(8):
                prm = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 100}
                if tok:
                    prm["pageToken"] = tok
                r = blogger("GET", f"/blogs/{blog}/posts", params=prm)
                items += r.get("items", [])
                tok = r.get("nextPageToken")
                if not tok:
                    break
            p = next((x for x in items if v["post"] in x.get("url", "")), None)
            if not p:
                log(f"🎬 video: story not live yet: {v['post']}")
                continue
            soup = BeautifulSoup(p.get("content", ""), "html.parser")
            if v["youtube"] in str(soup):
                st["video_embeds_done"].append(key)
                continue
            vid, title = v["youtube"], v.get("title", "TurboDrive video")
            player = BeautifulSoup(
                f'<div class="td-video" data-yt="{vid}" style="position:relative;padding-bottom:56.25%;height:0;overflow:hidden;margin:16px 0;border-radius:8px">'
                f'<iframe src="https://www.youtube.com/embed/{vid}" title="{title}" loading="lazy" '
                f'style="position:absolute;top:0;left:0;width:100%;height:100%;border:0" '
                f'allow="accelerometer; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" '
                f'allowfullscreen></iframe></div>', "html.parser")
            first = soup.find("p")
            (first.insert_after(player) if first else soup.insert(0, player))
            label = v.get("link_text", "▶ മുഴുവൻ വീഡിയോ റിവ്യൂ YouTube-ൽ കാണാം")
            link = BeautifulSoup(f'<p><b><a href="https://youtu.be/{vid}" target="_blank" rel="noopener">{label}</a></b></p>', "html.parser")
            src = soup.find(class_="td-src")
            (src.insert_before(link) if src else soup.append(link))
            if "td-yt-fallback" not in str(soup):
                soup.append(BeautifulSoup(TD_YT_FALLBACK, "html.parser"))
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
            log(f"🎬 YouTube video added: {p.get('title', '')[:70]}")
            st["video_embeds_done"].append(key)
        except Exception as ex:
            log(f"could not add video {v}: {str(ex)[:150]}")


def section_inserts(st):
    """Add a block to a live story just before a heading (config.json -> section_inserts:
    [{"key": "...", "post": "slug part", "before_h2": "heading text", "html": "...", "blog": "ml"|"en"}]).
    Each one is done once."""
    done = set(st.setdefault("section_inserts_done", []))
    for v in CONFIG.get("section_inserts", []):
        blog = (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))) if v.get("blog") == "en" else ENV("BLOG_ID_ML")
        if DRY_RUN or not blog or v["key"] in done:
            continue
        try:
            items, tok = [], None
            for _ in range(8):
                prm = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 100}
                if tok:
                    prm["pageToken"] = tok
                r = blogger("GET", f"/blogs/{blog}/posts", params=prm)
                items += r.get("items", [])
                tok = r.get("nextPageToken")
                if not tok:
                    break
            p = next((x for x in items if v["post"] in x.get("url", "")), None)
            if not p:
                log(f"🧩 section insert: story not found: {v['post']}")
                continue
            soup = BeautifulSoup(p.get("content", ""), "html.parser")
            if soup.find(attrs={"data-td-insert": v["key"]}):
                st["section_inserts_done"].append(v["key"])
                continue
            block = BeautifulSoup(f'<div data-td-insert="{v["key"]}">{v["html"]}</div>', "html.parser")
            h = next((x for x in soup.find_all("h2") if v["before_h2"] in x.get_text()), None)
            (h.insert_before(block) if h else soup.append(block))
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
            log(f"🧩 Section added: {p.get('title', '')[:70]}")
            st["section_inserts_done"].append(v["key"])
        except Exception as ex:
            log(f"could not add section {v.get('key')}: {str(ex)[:150]}")


def title_fixes(st):
    """Correct a live story's headline (config.json -> title_fixes: [{"blog": "ml"|"en", "path": ..., "title": ...}])."""
    done = set(st.setdefault("title_fixes_done", []))
    for x in CONFIG.get("title_fixes", []):
        blog = (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))) if x.get("blog") == "en" else ENV("BLOG_ID_ML")
        key = f"{x.get('blog', 'ml')}:{x['path']}:{x['title']}"
        if DRY_RUN or not blog or key in done:
            continue
        try:
            p = blogger("GET", f"/blogs/{blog}/posts/bypath", params={"path": x["path"], "view": "ADMIN"})
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"title": x["title"]})
            log(f"✏️ Headline corrected: {x['title'][:80]}")
            st["title_fixes_done"].append(key)
        except Exception as ex:
            log(f"could not fix title {x['path']}: {str(ex)[:120]}")


def strip_live_boxes(st):
    """Readers must never see the yellow 'BEFORE PUBLISHING' editor note. Every run, remove it from live
    stories on both sites (also catches drafts Kevin publishes by hand). First run checks all stories,
    later runs the newest 100."""
    blogs = [ENV("BLOG_ID_ML"), ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))]
    pages = 1 if st.get("strip_boxes_full_done") else 8
    for blog in [b for b in blogs if b]:
        if DRY_RUN:
            return
        items, tok = [], None
        for _ in range(pages):
            prm = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 100}
            if tok:
                prm["pageToken"] = tok
            r = blogger("GET", f"/blogs/{blog}/posts", params=prm)
            items += r.get("items", [])
            tok = r.get("nextPageToken")
            if not tok:
                break
        for p in items:
            if "BEFORE PUBLISHING" not in p.get("content", ""):
                continue
            soup = BeautifulSoup(p["content"], "html.parser")
            n = 0
            for el in soup.find_all(["p", "div"]):
                if el.parent is not None and "BEFORE PUBLISHING" in el.get_text() and len(el.get_text()) < 1500:
                    el.decompose()
                    n += 1
            if n:
                try:
                    blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                    log(f"🧹 Editor box removed from live story: {p.get('title', '')[:70]}")
                except Exception as ex:
                    log(f"could not clean {p.get('url', '')}: {str(ex)[:100]}")
    st["strip_boxes_full_done"] = True


def log_pageviews(st):
    """Print Blogger's own view counts (all time, last 30 days, last 7 days) for both sites."""
    if DRY_RUN:
        return
    for name, blog in (("Malayalam", ENV("BLOG_ID_ML")), ("English", ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))):
        if not blog:
            continue
        try:
            r = blogger("GET", f"/blogs/{blog}/pageviews", params={"range": ["all", "30DAYS", "7DAYS"]})
            counts = {c.get("timeRange"): c.get("count") for c in r.get("counts", [])}
            log(f"📊 Views {name}: all-time {counts.get('ALL_TIME')}, 30 days {counts.get('THIRTY_DAYS')}, 7 days {counts.get('SEVEN_DAYS')}")
            try:
                import datetime as _dt
                day = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
                hist = st.setdefault("pv_hist", {})
                hist.setdefault(day, {})[name] = counts.get("ALL_TIME")
                for k in sorted(hist)[:-120]:
                    hist.pop(k, None)
            except Exception:
                pass
        except Exception as ex:
            log(f"📊 views {name}: {str(ex)[:120]}")


def pair_links(st):
    """Stories posted on both sites by hand or by Claude (config.json -> pair_links:
    [{"ml": "/2026/12/x.html", "en": "/2026/12/y.html"}]) get the hidden language link both ways,
    so the theme shows 'Read in English' / 'Read in Malayalam'. Each pair is done once."""
    ml_blog, en_blog = ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))
    done = set(st.setdefault("pair_links_done", []))
    for x in CONFIG.get("pair_links", []):
        key = f"{x.get('ml')}|{x.get('en')}"
        if DRY_RUN or not en_blog or key in done:
            continue
        try:
            ml = blogger("GET", f"/blogs/{ml_blog}/posts/bypath", params={"path": x["ml"], "view": "ADMIN"})
            en = blogger("GET", f"/blogs/{en_blog}/posts/bypath", params={"path": x["en"], "view": "ADMIN"})
            for post, blog, lang, other in ((ml, ml_blog, "en", en), (en, en_blog, "ml", ml)):
                soup = BeautifulSoup(post.get("content", ""), "html.parser")
                for old in soup.select("span.td-alt"):
                    old.decompose()
                tag = soup.new_tag("span", attrs={"class": "td-alt", "data-lang": lang, "data-url": other["url"]})
                tag.string = lang
                soup.append(tag)
                blogger("PATCH", f"/blogs/{blog}/posts/{post['id']}", json={"content": str(soup)})
            log(f"🔗 Linked Malayalam ↔ English: {ml.get('title', '')[:70]}")
            st["pair_links_done"].append(key)
        except Exception as ex:
            log(f"could not link {x}: {str(ex)[:150]}")


def auto_pair(st):
    """Standard for every story: find Malayalam and English posts of the same story (same address, or
    published within 3 hours with mostly the same English model/brand words in the title) and add the
    hidden language link both ways, so 'Read in English' always shows when an English version exists."""
    ml_blog, en_blog = ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))
    if DRY_RUN or not en_blog:
        return
    def live(blog):
        r = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN",
                                                           "fetchBodies": "true", "maxResults": 100})
        return r.get("items", [])
    def toks(t):
        return {w for w in re.findall(r"[a-z0-9]{2,}", (t or "").lower()) if w not in ("the", "and", "india", "new", "in", "to", "of", "for", "with")}
    def when(p):
        from datetime import datetime
        try:
            return datetime.fromisoformat(p["published"].replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0
    try:
        mls, ens = live(ml_blog), live(en_blog)
    except Exception as ex:
        log(f"auto pair: {str(ex)[:120]}")
        return
    free_en = [e for e in ens if "td-alt" not in e.get("content", "")]
    n = 0
    for m in mls:
        if "td-alt" in m.get("content", "") or not free_en:
            continue
        slug = m.get("url", "").rsplit("/", 1)[-1]
        best = None
        for e in free_en:
            if e.get("url", "").rsplit("/", 1)[-1] == slug:
                best = e
                break
            a, b = toks(m.get("title")), toks(e.get("title"))
            if a and b and abs(when(m) - when(e)) <= 3 * 3600 and len(a & b) >= 2 and len(a & b) / min(len(a), len(b)) >= 0.6:
                best = e
                break
        if not best:
            continue
        for post, blog, lang, other in ((m, ml_blog, "en", best), (best, en_blog, "ml", m)):
            soup = BeautifulSoup(post.get("content", ""), "html.parser")
            tag = soup.new_tag("span", attrs={"class": "td-alt", "data-lang": lang, "data-url": other["url"]})
            tag.string = lang
            soup.append(tag)
            blogger("PATCH", f"/blogs/{blog}/posts/{post['id']}", json={"content": str(soup)})
        free_en.remove(best)
        n += 1
        log(f"🔗 Auto-linked Malayalam ↔ English: {m.get('title', '')[:60]} ↔ {best.get('title', '')[:50]}")
        if n >= 25:
            break


def link_published_pairs(st):
    """When both the Malayalam and English versions are live, add the hidden
    language link to the Malayalam post so the theme shows 'Read in English'."""
    ml_blog, en_blog = ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))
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
            if "td-alt" not in en.get("content", ""):
                back = f'<span class="td-alt" data-lang="ml" data-url="{ml["url"]}">ml</span>'
                blogger("PATCH", f"/blogs/{en_blog}/posts/{p['en']}", json={"content": en["content"] + back})
        elif ml.get("status") == "LIVE" and en.get("status") == "DRAFT" and CONFIG.get("auto_publish"):
            # the Malayalam post went live later (e.g. you published the draft): publish the English one too
            try:
                soup = BeautifulSoup(en.get("content", ""), "html.parser")
                for box in soup.find_all("p"):
                    if "BEFORE PUBLISHING" in box.get_text():
                        box.decompose()
                slug = ml.get("url", "").rsplit("/", 1)[-1].replace(".html", "")
                body = {"content": str(soup)}
                if slug:
                    body["title"] = slug.replace("-", " ")
                blogger("PATCH", f"/blogs/{en_blog}/posts/{p['en']}", json=body)
                blogger("POST", f"/blogs/{en_blog}/posts/{p['en']}/publish")
                blogger("PATCH", f"/blogs/{en_blog}/posts/{p['en']}", json={"title": en["title"]})
                log(f"🇬🇧 English edition published (Malayalam is live): {en['title'][:70]}")
            except Exception as ex:
                log(f"🇬🇧 could not publish English draft: {str(ex)[:150]}")
            keep.append(p)  # linked on the next run
        elif time.time() - p.get("t", 0) < 30 * 86400:
            keep.append(p)  # keep waiting up to 30 days
    st["pairs"] = keep


_LIVE_TITLES = None
_TOK_STOP = {"the", "and", "for", "with", "from", "new", "launched", "launch", "launches", "india", "indian", "price",
             "prices", "priced", "lakh", "unveiled", "revealed", "spotted", "ahead", "into", "gets", "get", "its", "all",
             "what", "how", "why", "you", "now", "more", "first", "look", "review", "officially", "here", "check", "out",
             "details", "specs", "features", "variant", "variants", "edition", "today", "this", "that", "will", "has",
             "have", "are", "was", "can", "bike", "car", "suv", "electric", "turbodrive",
             # brand names alone don't make two stories the same
             "maruti", "suzuki", "tata", "mahindra", "hyundai", "kia", "toyota", "honda", "royal", "enfield", "bajaj",
             "tvs", "hero", "volkswagen", "skoda", "mercedes", "benz", "bmw", "audi", "renault", "nissan", "jsw",
             "ola", "ather", "yamaha", "motors", "motor", "motocorp", "citroen", "jeep", "byd", "vinfast", "lexus"}


def _toks(t):
    return {w for w in re.findall(r"[a-z0-9]{3,}", (t or "").lower()) if w not in _TOK_STOP}


def already_on_blog(item, blog_id):
    """True if a post from the last 3 days (incl. ones Kevin posted by hand) already covers this story."""
    global _LIVE_TITLES
    if _LIVE_TITLES is None:
        _LIVE_TITLES = []
        try:
            d = blogger("GET", f"/blogs/{blog_id}/posts", params={"maxResults": 40, "fetchBodies": "false",
                                                                     "status": "live"})
            cut = time.time() - 3 * 86400
            for p in d.get("items", []):
                try:
                    ts = time.mktime(time.strptime(p["published"][:19], "%Y-%m-%dT%H:%M:%S"))
                except Exception:
                    ts = time.time()
                if ts >= cut:
                    _LIVE_TITLES.append(p.get("title", ""))
        except Exception as ex:
            print("could not read recent posts:", ex)
    mine = _toks(item.get("title"))
    for t in _LIVE_TITLES:
        if len(mine & _toks(t)) >= 2:
            return t
    return None


_BRANDS = {"maruti", "suzuki", "tata", "mahindra", "hyundai", "kia", "toyota", "honda", "royal", "enfield", "bajaj",
           "tvs", "hero", "volkswagen", "skoda", "mercedes", "benz", "bmw", "audi", "renault", "nissan", "jsw", "mg",
           "ola", "ather", "yamaha", "motors", "motor", "motocorp", "citroen", "jeep", "byd", "vinfast", "lexus", "auto",
           "india", "cars", "car", "the", "and", "new"}


def _subject(t):
    head = (t or "").split(":", 1)[0] if ":" in (t or "") else ""
    return " ".join(re.findall(r"[a-z0-9]+", head.lower()))


def _wset(t):
    return {w for w in re.split(r"[\s:;,.!?()\[\]'\"|/₹-]+", (t or "").lower()) if len(w) >= 3}


def written_duplicate(title, blog_id):
    """After writing: is this the same story as a recent live post? Catches repeats like two
    'Honda QC3: ...' or two 'India-EU FTA: ...' posts on the same day from different sources."""
    if _LIVE_TITLES is None:
        already_on_blog({"title": ""}, blog_id)
    subj = _subject(title)
    key = {w for w in subj.split() if w not in _BRANDS and len(w) >= 2}
    words = _wset(title)
    latin = set(re.findall(r"[a-z0-9]{2,}", (title or "").lower()))
    for t in (_LIVE_TITLES or []):
        if key and _subject(t) == subj:
            return t
        tw = _wset(t)
        tl = set(re.findall(r"[a-z0-9]{2,}", (t or "").lower()))
        if words and tw and (latin & tl) and len(words & tw) / min(len(words), len(tw)) >= 0.6:
            return t
    return None


def english_from_urls(st):
    """Make English editions of chosen Malayalam posts: config.json -> english_from_urls (post addresses).
    One Gemini request per post; the English post keeps the same photo and web address and is linked both ways."""
    want = [u for u in CONFIG.get("english_from_urls", []) if u]
    en_blog = ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))
    ml_blog = ENV("BLOG_ID_ML")
    if not want or DRY_RUN or not (en_blog and ml_blog):
        return
    done = st.setdefault("en_from_done", [])
    for u in want:
        path = "/" + re.sub(r"^https?://[^/]+/", "", u.strip()).split("?")[0].lstrip("/")
        if path in done:
            continue
        try:
            make_english_edition(st, path, "asked for")
        except Exception as ex:
            log(f"🇬🇧 English edition failed for {path}: {str(ex)[:150]}")


def make_english_edition(st, path, why="asked for"):
    en_blog = ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))
    ml_blog = ENV("BLOG_ID_ML")
    done = st.setdefault("en_from_done", [])
    if True:
        p = blogger("GET", f"/blogs/{ml_blog}/posts/bypath", params={"path": path, "view": "ADMIN"})
        body = p.get("content", "")
        soup = BeautifulSoup(body, "html.parser")
        fig = soup.find("figure") or (soup.find("img").find_parent("p") if soup.find("img") else None)
        fig_html = str(fig) if fig else ""
        if fig:
            fig.decompose()
        for sp in soup.select("span.td-key, span.td-alt, span.td-slug, script.td-yt-fallback"):
            sp.decompose()
        vids = []
        for vbox in soup.select("div.td-video"):
            vids.append(str(vbox))
            vbox.decompose()
        system = ("You are the English editor of TurboDrive India (en.turbodriveindia.com). Rewrite the Malayalam "
                  "article below as a natural Indian-English news article with exactly the same facts, figures, "
                  "tables and sections - add nothing, drop nothing. Keep the HTML structure (h2, p, ul, table). "
                  'Return only JSON: {"title": "...", "body_html": "..."}.\n\nEnglish rules:\n' + _en_rules())
        out = parse_json(gemini(system, "TITLE: " + p.get("title", "") + "\n\nARTICLE HTML:\n" + str(soup),
                                search=False))
        if not out.get("title") or len(out.get("body_html") or "") < 300:
            log(f"🇬🇧 English edition not made (empty answer): {p.get('title', '')[:60]}")
            return False
        labels = [EN_EDITION_LABEL[l] for l in p.get("labels", []) if l in EN_EDITION_LABEL] or ["News"]
        labels += [l for l in p.get("labels", []) if l not in EN_EDITION_LABEL and re.fullmatch(r"[A-Za-z0-9 .&-]+", l)]
        e = {"title": str(out["title"]).strip()[:150], "body_html": out["body_html"], "slug": path.rsplit("/", 1)[-1][:-5]}
        fig_html = re.sub(r'alt="[^"]*"', 'alt="' + html.escape(str(out["title"]).strip()[:150]) + '"', fig_html)
        content = (fig_html.replace("ചിത്രം", "Image").replace("(ഔദ്യോഗികം)", "(official)") + "\n" if fig_html else "") \
            + build_html(e, {"title": e["title"]}, "en", False)
        if vids:   # keep the YouTube video in the English version
            content = content.replace("</p>", "</p>" + "".join(vids), 1) + TD_YT_FALLBACK
        en_post = create_draft(en_blog, e["title"], content, list(dict.fromkeys(labels)), draft=False, slug=e["slug"])
        st.setdefault("pairs", []).append({"ml": p["id"], "en": en_post["id"], "t": time.time()})
        done.append(path)
        st["en_count"] = st.get("en_count", 0) + 1
        log(f"🇬🇧 English edition published ({why}): {en_post.get('url', '')}")
        return True


def english_backfill(st):
    """Standard: every Malayalam story should have an English version and a 'Read in English' link.
    Each run translates a few older Malayalam stories that have none yet (newest first, last 60 days,
    real articles only). config.json -> english_backfill_per_run (0 = off)."""
    n = int(CONFIG.get("english_backfill_per_run", 0) or 0)
    ml_blog, en_blog = ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))
    if n <= 0 or DRY_RUN or not (ml_blog and en_blog):
        return
    day = time.strftime("%Y-%m-%d")
    if st.get("en_backfill_day") != day:
        st["en_backfill_day"], st["en_backfill_today"] = day, 0
    cap = int(CONFIG.get("english_backfill_per_day", 20) or 20)
    if st["en_backfill_today"] >= cap:
        return
    done = set(st.setdefault("en_from_done", [])) | set(st.setdefault("en_backfill_skip", []))
    paired = {x.get("ml") for x in st.get("pairs", [])}
    items, tok = [], None
    for _ in range(4):
        prm = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 100}
        if tok:
            prm["pageToken"] = tok
        r = blogger("GET", f"/blogs/{ml_blog}/posts", params=prm)
        items += r.get("items", [])
        tok = r.get("nextPageToken")
        if not tok:
            break
    cutoff = time.time() - 60 * 86400
    made = 0
    for p in items:
        if made >= n or st["en_backfill_today"] >= cap:
            break
        path = "/" + re.sub(r"^https?://[^/]+/", "", p.get("url", "")).lstrip("/")
        if path in done or p.get("id") in paired or "td-alt" in p.get("content", "") or "/p/" in path:
            continue
        try:
            from datetime import datetime
            if datetime.fromisoformat(p["published"].replace("Z", "+00:00")).timestamp() < cutoff:
                continue
        except Exception:
            pass
        words = len(re.sub(r"<[^>]+>", " ", p.get("content", "")).split())
        if words < 200:
            st["en_backfill_skip"].append(path)
            continue
        try:
            ok = make_english_edition(st, path, "older story")
        except Exception as ex:
            log(f"🇬🇧 backfill failed for {path}: {str(ex)[:120]}")
            ok = False
        if not ok:
            st["en_backfill_skip"].append(path)
        else:
            made += 1
            st["en_backfill_today"] += 1


def custom_pairs(st):
    """Link a Malayalam post and its English edition that were posted separately:
    config.json -> custom_pairs ({"ml": path, "en": path}). Each pair is added once;
    link_published_pairs then adds the 'Read in English' / Malayalam links when both are live."""
    ml_blog, en_blog = ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))
    if DRY_RUN or not (ml_blog and en_blog):
        return
    done = st.setdefault("custom_pairs_done", [])
    for x in CONFIG.get("custom_pairs", []):
        key = f"{x.get('ml')}|{x.get('en')}"
        if key in done:
            continue
        try:
            ml = blogger("GET", f"/blogs/{ml_blog}/posts/bypath", params={"path": x["ml"], "view": "ADMIN"})
            en = blogger("GET", f"/blogs/{en_blog}/posts/bypath", params={"path": x["en"], "view": "ADMIN"})
        except Exception:
            continue  # not published yet: try again next run
        if ml.get("id") and en.get("id"):
            st.setdefault("pairs", []).append({"ml": ml["id"], "en": en["id"], "t": time.time()})
            done.append(key)
            log(f"🔗 Paired Malayalam ↔ English: {ml.get('title', '')[:70]}")


def custom_posts(st):
    """Articles Kevin asks for in chat: config.json -> custom_posts, each posted once (live)."""
    ml_blog = ENV("BLOG_ID_ML")
    done = st.setdefault("custom_done", [])
    for c in CONFIG.get("custom_posts", []):
        if DRY_RUN or not ml_blog or c.get("key") in done:
            continue
        blog_id = ENV("BLOG_ID_EN") or CONFIG.get("blog_id_en") if c.get("blog") == "en" else ml_blog
        if not blog_id:
            continue
        post = create_draft(blog_id, c["title"], c["html"], c.get("labels", []), draft=False, slug=c.get("slug"))
        done.append(c.get("key"))
        log(f"✅ Published (asked for): {c['title']}\n🔗 {post.get('url', '')}")


def english_names_backfill(st):
    """Older Malayalam posts: rewrite car / bike / brand names written in Malayalam script into English
    (e.g. മാരുതി സുസുക്കി ബലേനോ -> Maruti Suzuki Baleno). A few posts per run, newest first, only
    with time to spare after the news. Nothing else in the post is changed."""
    n_max = CONFIG.get("names_backfill_per_run", 4)
    if DRY_RUN or not n_max or time_left() < 4:
        return
    blog = ENV("BLOG_ID_ML")
    done = st.setdefault("names_done", [])
    page, fixed, looked = None, 0, 0
    system = ("You edit Malayalam car/bike news HTML for TurboDrive India. Rewrite ONLY the names of vehicles, "
              "vehicle brands and car/bike companies that are written in Malayalam script into their official "
              "English names in Latin letters (e.g. മാരുതി സുസുക്കി ബലേനോ -> Maruti Suzuki Baleno, ടാറ്റ സിയറ ഇവി -> "
              "Tata Sierra EV, കിയ -> Kia, റോയൽ എൻഫീൽഡ് -> Royal Enfield). Where a Malayalam name is followed by the "
              "English name in brackets, keep just the English name once. Keep Malayalam case endings by attaching "
              "them after a hyphen if needed (ക്രെറ്റയുടെ -> Creta-യുടെ). Change NOTHING else: same words, numbers, "
              "HTML tags, attributes, links, images and order. People, places and organisations that are not "
              "vehicle companies stay as they are. Return JSON: {\"html\": \"<the full edited HTML>\"}.")
    while fixed < n_max and looked < 60 and time_left() > 3:
        p = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 20}
        if page:
            p["pageToken"] = page
        res = blogger("GET", f"/blogs/{blog}/posts", params=p)
        for post in res.get("items", []):
            looked += 1
            if post["id"] in done:
                continue
            if fixed >= n_max or time_left() < 3:
                break
            body = post.get("content", "")
            try:
                out = gemini(system, body, search=False).strip()
            except Exception as ex:
                log(f"🔤 names: AI not available now ({str(ex)[:80]})")
                return
            try:
                out = str(json.loads(out).get("html") or "")
            except Exception:
                out = ""
            ok = (out and not out.lstrip().startswith("{") and "<" in out[:200]
                  and abs(len(out) - len(body)) < 0.2 * len(body) and out.count("<img") == body.count("<img")
                  and out.count("<table") == body.count("<table") and out.count("<a ") == body.count("<a ")
                  and out.count("td-key") == body.count("td-key"))
            if ok and out != body:
                blogger("PATCH", f"/blogs/{blog}/posts/{post['id']}", json={"content": out})
                log(f"🔤 Names now in English: {post.get('title', '')[:70]}")
                fixed += 1
            done.append(post["id"])
            time.sleep(4)
        page = res.get("nextPageToken")
        if not page:
            break


def post_inserts(st):
    """Additions Kevin asks for to an existing post: config.json -> post_inserts
    [{"key", "post": part of the address, "html": what to add}] - added after the post's first table
    (or at the end if it has none). Each once."""
    blog = ENV("BLOG_ID_ML")
    done = st.setdefault("inserts_done", [])
    todo = [w for w in CONFIG.get("post_inserts", []) if w.get("key") not in done]
    if not todo or DRY_RUN or not blog:
        return
    res = blogger("GET", f"/blogs/{blog}/posts", params={"status": "live", "view": "ADMIN",
                                                         "fetchBodies": "true", "maxResults": 60})
    for w in todo:
        for p in res.get("items", []):
            if w["post"] not in p.get("url", ""):
                continue
            body = p.get("content", "")
            i = body.find("</table>")
            if i != -1:
                end = body.find("</div>", i) if body.rfind("<div", 0, i) > body.rfind("</div>", 0, i) else -1
                cut = (end + 6) if end != -1 and end - i < 40 else i + 8
                body = body[:cut] + "\n" + w["html"] + body[cut:]
            else:
                body += "\n" + w["html"]
            blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": body})
            done.append(w["key"])
            log(f"➕ Added to post as asked: {p.get('title', '')[:70]}")
            break


def repair_json_posts(st):
    """Undo the names-backfill mistake of 13 Dec: some posts were saved as '{"html": "..."}' text.
    Take the HTML back out of that wrapper and save it properly."""
    if st.get("json_repair_v1") or DRY_RUN:
        return
    blog = ENV("BLOG_ID_ML")
    bad_insert = [w.get("html", "") for w in CONFIG.get("post_inserts", [])]
    fixed = failed = 0
    for pid in list(st.get("names_done", [])):
        try:
            post = blogger("GET", f"/blogs/{blog}/posts/{pid}", params={"view": "ADMIN"})
        except Exception:
            continue
        c = post.get("content", "")
        if not c.lstrip().startswith("{") or '"html"' not in c[:40]:
            continue
        extra = ""
        for h in bad_insert:          # an addition made after the damage: lift it out first
            if h and h in c:
                c = c.replace("\n" + h, "").replace(h, "")
                extra = h
        html_out = None
        try:
            html_out = json.loads(c).get("html")
        except Exception:
            m = re.search(r'"html"\s*:\s*"', c)
            if m:
                tail = c[m.end():].rstrip().rstrip("}").rstrip()
                tail = tail[:-1] if tail.endswith('"') else tail
                try:
                    html_out = json.loads('"' + tail + '"')
                except Exception:
                    html_out = None
        if not html_out or "<" not in html_out:
            failed += 1
            log(f"⚠️ Could not repair automatically: {post.get('title', '')[:60]} {post.get('url', '')}")
            continue
        if extra:
            i = html_out.find("</table>")
            html_out = (html_out[:i + 8] + "\n" + extra + html_out[i + 8:]) if i != -1 else html_out + "\n" + extra
        blogger("PATCH", f"/blogs/{blog}/posts/{pid}", json={"content": html_out})
        fixed += 1
        log(f"🛠 Repaired post text: {post.get('title', '')[:70]}")
    st["json_repair_v1"] = True
    log(f"🛠 Repair done: {fixed} fixed, {failed} need a manual look.")


def _unwrap_html(c):
    """'{"content": "<p>..."}', '["{\\"output\\": ...}"]' etc. -> the HTML inside, or None."""
    try:
        v = json.loads(c)
    except Exception:
        return None
    for _ in range(4):
        if isinstance(v, list) and v:
            v = v[0]
        elif isinstance(v, dict):
            v = next((x for x in v.values() if isinstance(x, (str, list, dict))), None)
        elif isinstance(v, str) and v.lstrip()[:1] in "[{":
            try:
                v = json.loads(v)
            except Exception:
                break
        else:
            break
    return v if isinstance(v, str) and "<" in v[:300] else None


def repair_json_posts_v2(st):
    if st.get("json_repair_v2") or DRY_RUN:
        return
    blog = ENV("BLOG_ID_ML")
    for pid in list(st.get("names_done", [])):
        try:
            post = blogger("GET", f"/blogs/{blog}/posts/{pid}", params={"view": "ADMIN"})
        except Exception:
            continue
        c = post.get("content", "")
        if c.lstrip()[:1] not in "[{":
            continue
        h = _unwrap_html(c)
        if h:
            blogger("PATCH", f"/blogs/{blog}/posts/{pid}", json={"content": h})
            log(f"🛠 Repaired post text: {post.get('title', '')[:70]}")
        else:
            log(f"⚠️ Could not repair automatically: {post.get('title', '')[:60]} {post.get('url', '')}")
    st["json_repair_v2"] = True


def move_to_drafts(st):
    """Repeat posts Kevin or Claude list in config.json -> move_to_drafts ({"blog": "ml"|"en", "path": ...})
    go back to drafts (nothing deleted). Each one is done once."""
    done = set(st.setdefault("moved_to_drafts", []))
    for x in CONFIG.get("move_to_drafts", []):
        blog = (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", ""))) if x.get("blog") == "en" else ENV("BLOG_ID_ML")
        key = f"{x.get('blog', 'ml')}:{x.get('path', '')}"
        if not blog or key in done or DRY_RUN:
            continue
        try:
            p = blogger("GET", f"/blogs/{blog}/posts/bypath", params={"path": x["path"], "view": "ADMIN"})
            if p.get("id") and p.get("status", "LIVE") == "LIVE":
                blogger("POST", f"/blogs/{blog}/posts/{p['id']}/revert")
                log(f"🗂 Moved to drafts (repeat post): {p.get('title', '')[:70]}")
            st["moved_to_drafts"].append(key)
        except Exception as ex:
            log(f"could not move {x.get('path')} to drafts: {str(ex)[:150]}")


def quality_cleanup(st):
    """AdSense 'low-value content' clean-up Kevin asked for (15 Dec): listed weak / repeat posts go back
    to drafts (nothing deleted), and editor checklist boxes are removed from every live post."""
    if st.get("quality_cleanup_v1") or DRY_RUN:
        return
    blog = ENV("BLOG_ID_ML")
    hide = [u for u in CONFIG.get("unpublish_urls", []) if u]
    page, hidden, boxes = None, 0, 0
    while True:
        prm = {"status": "live", "view": "ADMIN", "fetchBodies": "true", "maxResults": 50}
        if page:
            prm["pageToken"] = page
        res = blogger("GET", f"/blogs/{blog}/posts", params=prm)
        for p in res.get("items", []):
            path = "/" + p.get("url", "").split("/", 3)[-1]
            if path in hide:
                blogger("POST", f"/blogs/{blog}/posts/{p['id']}/revert")
                hidden += 1
                log(f"🗂 Moved to drafts (weak / repeat post): {p.get('title', '')[:70]}")
                continue
            body = p.get("content", "")
            if "BEFORE PUBLISHING" in body:
                soup = BeautifulSoup(body, "html.parser")
                for el in soup.find_all(["div", "p", "aside", "section"]):
                    if el.parent and "BEFORE PUBLISHING" in el.get_text() and len(el.get_text()) < 1500:
                        el.decompose()
                if "BEFORE PUBLISHING" not in str(soup):
                    blogger("PATCH", f"/blogs/{blog}/posts/{p['id']}", json={"content": str(soup)})
                    boxes += 1
                    log(f"🧹 Editor box removed: {p.get('title', '')[:70]}")
        page = res.get("nextPageToken")
        if not page:
            break
    st["quality_cleanup_v1"] = True
    log(f"🧹 Clean-up done: {hidden} posts moved to drafts, {boxes} editor boxes removed.")


def blogger_can_post(blog_id):
    """Cheap check (no Gemini request): can we create a post on this blog right now?
    Makes a tiny draft and deletes it at once. Returns True / False (403/429) / None (other error)."""
    try:
        p = blogger("POST", f"/blogs/{blog_id}/posts", params={"isDraft": "true"},
                    json={"title": "TurboDrive bot check (auto-deleted)", "content": "<p>check</p>"})
    except requests.HTTPError as ex:
        code = ex.response.status_code if ex.response is not None else 0
        return False if code in (403, 429) else None
    except Exception:
        return None
    try:
        blogger("DELETE", f"/blogs/{blog_id}/posts/{p['id']}")
    except Exception as ex:
        print("could not delete check draft:", ex)
    return True


# ---------------------------------------------------------------- main
def main():
    st = load_state()
    st["_refused_run"] = 0
    st.pop("_draft_fallback_failed", None)
    ml_blog, en_blog = ENV("BLOG_ID_ML"), (ENV("BLOG_ID_EN") or str(CONFIG.get("blog_id_en", "")))
    make_en = CONFIG.get("make_english", False) and bool(en_blog)

    try:
        usage_check(st)
    except Exception as e:
        print("minutes check failed:", str(e)[:150])
    try:
        hide_off_topic(st)
        unpublish_listed(st)
        unpublish_ids(st)
        try:
            custom_posts(st)
        except Exception as ex:
            log(f"❌ Asked-for article failed: {str(ex)[:150]}")
        try:
            custom_pairs(st)
        except Exception as ex:
            log(f"❌ Pairing failed: {str(ex)[:150]}")
        try:
            quality_cleanup(st)
            move_to_drafts(st)
        except Exception as ex:
            log(f"❌ Clean-up failed: {str(ex)[:150]}")
        try:
            repair_json_posts_v2(st)
        except Exception as ex:
            log(f"❌ Repair v2 failed: {str(ex)[:150]}")
        try:
            repair_json_posts(st)
        except Exception as ex:
            log(f"❌ Repair failed: {str(ex)[:150]}")
        try:
            post_inserts(st)
        except Exception as ex:
            log(f"❌ Adding to post failed: {str(ex)[:150]}")
        try:
            english_from_urls(st)
            english_backfill(st)
        except Exception as ex:
            log(f"🇬🇧 English edition (asked for) failed: {str(ex)[:150]}")
        restore_posts(st)
        swap_photos(st)
        caption_attr_backfill(st)
        comparison_backfill(st)
        topic_backfill(st)
        ev_relabel(st)
    except Exception as e:
        log(f"🚫 off-topic check failed: {str(e)[:150]}")
    try:
        mirror_curated(st)          # runs first, on its own, so nothing else can stop it
    except Exception as e:
        log(f"📚 library copy failed: {str(e)[:200]}")
    try:
        remove_old_sources(st)
        try:
            fix_old_photos(st)
            build_library(st)
            fix_wrong_brand_photos(st)
            fix_wrong_model_photos(st)
            backfill_photos(st)
        except Exception as e:
            log(f"🖼 photo clean-up failed: {str(e)[:200]}")
    except Exception as e:
        log(f"❌ Source clean-up failed (will retry next run): {str(e)[:200]}")
    try:
        merge_labels(st)
    except Exception as e:
        log(f"❌ Label merge failed (will retry next run): {str(e)[:200]}")
    publish_ready()
    queued_posts(st)
    if not CONFIG.get("pr_fast"):      # with pr_fast on, the 5-minute press-release run handles them
        try:
            press_releases(st)
        except Exception as e:
            log(f"❌ Press releases failed (will retry next run): {str(e)[:200]}")
    st["feed_turn"] = st.get("feed_turn", 0) + 1
    try:
        trends = trend_items(st)
    except Exception as e:
        trends = []
        log(f"🔥 trends check failed: {str(e)[:150]}")
    items = blogger_notes() + trends + ev_first(fetch_feed_items(st["feed_turn"]))
    made = errors = skipped = 0
    try:
        mem = blog_memory()
    except Exception as e:
        print("could not read recent posts:", e)
        mem = {"models": {}, "src": set(), "titles": []}
    for k, ts in mem["models"].items():
        if ts > st.setdefault("models", {}).get(k, 0):
            st["models"][k] = ts
    log(f"Found {len(items)} news item(s) to look at.")
    if not DRY_RUN and time.time() - st.get("blogger_blocked_at", 0) < 3 * 86400:
        ok = blogger_can_post(ml_blog)
        if ok is False:
            en_ok = blogger_can_post(en_blog) if en_blog else None
            log("⛔ Blogger is still refusing new posts - no articles written this run (saves the free AI quota)."
                + (" English blog: " + ("accepts posts" if en_ok else "refused too") if en_blog else ""))
            items = []
        elif ok:
            st.pop("blogger_blocked_at", None)
            log("✅ Blogger accepts new posts again.")
    for item in items:
        if made >= CONFIG["max_drafts_per_run"]:
            break
        if time_left() < 1.5:
            log("⏱ Time is up for this run - the remaining news will be looked at next run.")
            break
        if not item["is_note"]:
            k = key_for(item["link"] or item["title"])
            if k in st["seen"] or (item["link"] and key_for(item["link"]) in mem["src"]):
                continue
            st["seen"].append(k)
            recent = st.setdefault("recent_titles", [])
            if any(similar(item["title"], t) for t in recent + mem["titles"]):
                print("duplicate story, skipped:", item["title"])
                continue
            recent.append(item["title"])
            st["recent_titles"] = recent[-400:]

        if not item["is_note"] and USED_LISTING.search(item["title"]):
            skipped += 1
            print("skipped (used-vehicle listing, not news):", item["title"])
            continue
        if not item["is_note"] and not looks_auto(item["title"], item.get("summary", "")):
            skipped += 1
            print("skipped (not about vehicles):", item["title"])
            continue
        dup = None if item["is_note"] else already_on_blog(item, ml_blog)
        if dup:
            skipped += 1
            log(f"⏭ Already on the site, skipped: {item['title'][:70]}  (= {dup[:60]})")
            continue
        text = "" if item["is_note"] else fetch_page_text(item["link"])
        item["_want_en"] = want_english(item, st)
        try:
            a = write_article(item, text, STYLE_ML, "ml")
        except QuotaReached as e:
            st["seen"] = [x for x in st["seen"] if x != key_for(item["link"] or item["title"])]  # retry next run
            st["recent_titles"] = [t for t in st.get("recent_titles", []) if t != item["title"]]
            log("⏸ " + str(e))
            break
        except Exception as e:
            if not item["is_note"]:  # don't lose the story: retry it next run
                st["seen"] = [x for x in st["seen"] if x != key_for(item["link"] or item["title"])]
                st["recent_titles"] = [t for t in st.get("recent_titles", []) if t != item["title"]]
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
        dup2 = written_duplicate(a.get("title", ""), ml_blog)
        if dup2:
            skipped += 1
            log(f"⏭ Same story already live: {a.get('title', '')[:60]} = {dup2[:60]}")
            continue

        mkey = re.sub(r"[^a-z0-9]", "", (a.get("image_query") or "").lower())
        seen_models = st.setdefault("models", {})
        days = CONFIG.get("same_model_days", 3)
        if mkey and not item["is_note"] and time.time() - seen_models.get(mkey, 0) < days * 86400:
            skipped += 1
            log(f"⏭ Already covered {a.get('image_query')} in the last {days} days - skipped: {item['title'][:70]}")
            continue
        if mkey:
            seen_models[mkey] = time.time()
        if a.get("incomplete") and CONFIG.get("incomplete_action", "skip") == "skip" and not item["is_note"]:
            skipped += 1
            seen_models.pop(mkey, None)
            st["seen"] = [x for x in st["seen"] if x != key_for(item["link"] or item["title"])]  # try again later
            log(f"⏭ Not enough verified facts yet - not posted (will retry next run): {item['title'][:80]}")
            continue
        add_kochi_onroad(a)
        if not _curated(a.get("image_query")):
            listed = model_from_text(a.get("image_query"), item.get("title", ""))
            if listed:
                a["image_query"] = listed
        pair = comparison_models(a.get("title", ""), item.get("title", "")) if CONFIG.get("comparison_photos", True) else None
        a["image"] = comparison_photo(pair[0], pair[1], a.get("slug") or "") if pair else None
        if not a["image"]:
            a["image"] = find_image(a.get("image_query"), a.get("label", ""), a.get("brand", ""))
        racing = a.get("label") in CONFIG.get("scene_labels", ["മോട്ടോർസ്പോർട്സ്"])
        if not a["image"] and (racing or not _model_tokens(a.get("image_query") or "")):
            a["image"] = place_photo(item.get("title", ""), a.get("title", ""))
        if not a["image"] and (racing or not _model_tokens(a.get("image_query") or "")):
            a["image"] = topic_photo(item.get("title", ""), a.get("title", ""), a.get("brand") or "")
        if not a["image"] and not _model_tokens(a.get("image_query") or "") and a.get("label") in \
                CONFIG.get("official_photo_labels", ["നിയമം", "ഇലക്ട്രിക്", "വാർത്ത"]):
            a["image"] = official_story_photo(item.get("title", ""), a.get("photo_scene"))
        if not a["image"] and (len(a.get("models") or []) > 1 or a.get("label") in CONFIG.get("brand_grid_labels", ["വില"])):
            # offers / price changes / several models of one brand: the brand's cars together
            a["image"] = brand_photo(a.get("brand"), a.get("title"), item.get("title", ""))
        if not a["image"] and not _model_tokens(a.get("image_query") or ""):
            # company / sales stories only - a story about one model never gets another model's photo
            a["image"] = brand_photo(a.get("brand"), a.get("title"), item.get("title", ""))
        if not a["image"] and (racing or not _model_tokens(a.get("image_query") or "")):
            a["image"] = find_scene_image(a.get("photo_scene") or scene_for(a.get("title", "")), item.get("title", ""))
            if a["image"]:
                a["image"]["scene"] = True
        if not a["image"]:
            a["image"] = last_resort_photo(a, item.get("title", ""))
        if len(a.get("models") or []) > 1:
            add_model_photos(a, "ml", item.get("title", ""))
        elif a["image"] and a["image"].get("curated"):
            extra = _curated(a.get("image_query"), many=True)[1:CONFIG.get("gallery_photos", 6) + 1]
            if extra:
                place_section_photos(a, extra, "ml")
        publish = can_auto_publish(st, a) and not item["is_note"] and \
            (not item.get("trend") or CONFIG.get("trends_auto_publish", False))
        if publish and LAUNCH_CLAIM.search(a.get("title", "")) and not LAUNCH_SRC.search(item["title"]) \
                and not CONFIG.get("auto_publish_unchecked"):
            publish = False   # headline says "launched" but the source didn't: keep for you to check
            log(f"✋ Kept as draft - headline says launched, the source headline doesn't: {item['title'][:80]}")
        if item["is_note"]:
            # rewrite your 'AI:' note draft in place; it stays a draft
            post = blogger("PATCH", f"/blogs/{ml_blog}/posts/{item['note_post_id']}",
                           json={"title": a["title"], "content": build_html(a, item, "ml", True), "labels": a["labels"]})
        else:
            try:
                post = create_draft(ml_blog, a["title"], build_html(a, item, "ml", not publish), a["labels"],
                                    draft=not publish, slug=a["slug"])
            except requests.HTTPError as ex:
                if ex.response is not None and ex.response.status_code in (403, 429) and not st.get("_draft_fallback_failed"):
                    try:      # can't publish? save it as a draft so you can publish it from Blogger
                        post = create_draft(ml_blog, a["title"], build_html(a, item, "ml", True), a["labels"],
                                            draft=True, slug=a["slug"])
                        publish = False
                        log(f"📝 Blogger refused to publish - saved as DRAFT instead: {a['title'][:80]}")
                        ex = None
                    except requests.HTTPError:
                        st["_draft_fallback_failed"] = True
                if ex is not None:
                    if ex.response is not None and ex.response.status_code in (403, 429):
                        refused = st.get("_refused_run", 0) + 1
                        st["_refused_run"] = refused
                        st["blogger_blocked_at"] = time.time()
                        k = key_for(item["link"] or item["title"])
                        st["seen"] = [x for x in st["seen"] if x != k]   # keep the story: try again next run
                        log(f"⛔ Blogger refused this post ({ex.response.status_code}), will retry next run: {a['title'][:80]}")
                        if make_en and a.get("_en") and k not in st.setdefault("en_done", []):
                            try:   # the English blog may still accept posts
                                e = a["_en"]
                                e["image"] = a.get("image")
                                en_post = create_draft(en_blog, e["title"], build_html(e, item, "en", not publish),
                                                       e["labels"], draft=not publish, slug=e["slug"])
                                st["en_done"] = (st["en_done"] + [k])[-300:]
                                st["en_count"] = st.get("en_count", 0) + 1
                                st["_en_orphans"] = (st.get("_en_orphans", []) + [{"k": k, "en": en_post["id"]}])[-100:]
                                log(f"🇬🇧 English blog still accepts posts - English edition live: {en_post.get('url', '')}")
                            except requests.HTTPError as ex2:
                                log(f"🇬🇧 English blog refused too ({ex2.response.status_code if ex2.response is not None else '?'})"
                                    " - Blogger is blocking new posts for the whole account")
                        log("⛔ Stopping new posts this run - Blogger is refusing new posts (check the Blogger dashboard).")
                        break
                    raise
            st["_refused_run"] = 0
        if publish:
            st["pub_count"] += 1
            line = f"✅ Published automatically: {a['title']}\n🏷 {a['label']}\n🔗 {post.get('url', '')}"
        else:
            im = a.get("image") or {}
            pic = (("🖼 official brand photo (AI-checked)" if im.get("official")
                    else "🖼 free-licence photo of the exact model (AI-checked)")
                   if im else "🖼 no verified photo of this model - add an official press photo")
            line = f"📝 New draft: {a['title']}\n🏷 {', '.join(a['labels'])}\n{pic}\n" + \
                ("🔎 specs & prices checked on Google" if a.get("researched") else "⚠️ not web-checked - verify figures")
            if a.get("needs_check"):
                line += "\n⚠️ Check: " + "; ".join(a["needs_check"])

        _k = key_for(item["link"] or item["title"])
        _orph = [o for o in st.get("_en_orphans", []) if o["k"] == _k]
        if make_en and _orph:
            st.setdefault("pairs", []).append({"ml": post["id"], "en": _orph[0]["en"], "t": time.time()})
            st["_en_orphans"] = [o for o in st["_en_orphans"] if o["k"] != _k]
        elif make_en and a.get("_en"):
            try:
                e = a["_en"]
                e["image"] = a.get("image")
                en_live = publish and not (CONFIG.get("english_hold_if_unsure", False) and e.get("needs_check"))
                en_post = create_draft(en_blog, e["title"], build_html(e, item, "en", not en_live), e["labels"],
                                       draft=not en_live, slug=e["slug"])
                st.setdefault("pairs", []).append({"ml": post["id"], "en": en_post["id"], "t": time.time()})
                st["en_count"] = st.get("en_count", 0) + 1
                line += f"\n🇬🇧 English edition {'published' if en_live else 'saved as draft'}: {en_post.get('url', '')}"
            except Exception as ex:
                log(f"🇬🇧 English edition failed: {str(ex)[:200]}")

        if item.get("trend"):
            st.setdefault("trend_alerts", []).append({
                "t": int(time.time()), "query": item["trend"], "traffic": item.get("traffic", ""),
                "title": a.get("title", ""), "source": item.get("source", ""), "source_url": item.get("link", ""),
                "edit": f"https://www.blogger.com/blog/post/edit/{ml_blog}/{post.get('id', '')}",
                "status": "published" if publish else "draft"})
            st["trend_alerts"] = st["trend_alerts"][-60:]
            st["_trend_new"] = True
        log(line)
        made += 1
        time.sleep(CONFIG.get("pause_seconds", 15))  # stay under free-tier per-minute limits

    try:
        save_trend_alerts(st)
    except Exception as e:
        print("trend alerts:", e)
    link_published_pairs(st)

    log_pageviews(st)
    strip_live_boxes(st)
    pair_links(st)
    video_embeds(st)
    video_fallback(st)
    section_inserts(st)
    title_fixes(st)
    auto_pair(st)
    try:
        english_names_backfill(st)
    except Exception as ex:
        log(f"🔤 names backfill stopped: {str(ex)[:150]}")
    save_state(st)
    log(f"Skipped as not relevant: {skipped}. AI errors: {errors}.")
    log(f"Done: {made} article(s) this run. Drafts are waiting in Blogger → Posts → Drafts.")


def pr_only():
    """Quick run (every 5 minutes): only forwarded press releases. Exits in seconds when there is no new mail."""
    st = load_state()
    try:
        pr_photo_fix(st)
    except Exception as e:
        log(f"❌ Photo fix failed: {str(e)[:200]}")
    try:
        n = press_releases(st)
    except Exception as e:
        log(f"❌ Press releases failed (will retry next run): {str(e)[:200]}")
        n = 0
    print(f"Press-release check done: {n} published")
    return 0


if __name__ == "__main__":
    sys.exit(pr_only() if "--pr-only" in sys.argv else main())
