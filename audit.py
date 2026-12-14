"""Read-only audit: list every post (live, draft, scheduled) with simple quality signals. Writes audit.json."""
import json, os, re, requests

def token():
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["GOOGLE_CLIENT_ID"].strip(), "client_secret": os.environ["GOOGLE_CLIENT_SECRET"].strip(),
        "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"].strip(), "grant_type": "refresh_token"}, timeout=30)
    r.raise_for_status(); return r.json()["access_token"]

H = {"Authorization": "Bearer " + token()}
out = []
for blog in [os.environ.get("BLOG_ID_ML"), "5462924928753133459"]:
    for status in ("live", "draft", "scheduled"):
        page = None
        while True:
            p = {"status": status, "view": "ADMIN", "maxResults": 100, "fetchBodies": "true"}
            if page: p["pageToken"] = page
            r = requests.get(f"https://www.googleapis.com/blogger/v3/blogs/{blog}/posts", headers=H, params=p, timeout=60)
            r.raise_for_status(); d = r.json()
            for it in d.get("items", []):
                body = it.get("content", "")
                text = re.sub(r"<[^>]+>", " ", body)
                out.append({"blog": "en" if blog.startswith("546") else "ml", "status": status, "id": it["id"],
                            "title": it.get("title", ""), "url": it.get("url", ""), "published": it.get("published", ""),
                            "labels": it.get("labels", []), "words": len(text.split()),
                            "imgs": body.count("<img"), "beforebox": "BEFORE PUBLISHING" in body,
                            "start": body.lstrip()[:30], "src": (re.search(r'data-src="([^"]*)"', body) or [None, ""])[1]})
            page = d.get("nextPageToken")
            if not page: break
json.dump(out, open("audit.json", "w"), ensure_ascii=False, indent=1)
print(len(out), "posts")
for x in out:
    print("AUD\t" + json.dumps(x, ensure_ascii=False))
import os as _os
for part in [p for p in _os.environ.get("SHOW", "").split(",") if p]:
    for blog in [_os.environ.get("BLOG_ID_ML")]:
        r = requests.get(f"https://www.googleapis.com/blogger/v3/blogs/{blog}/posts/search", headers=H,
                         params={"q": part, "fetchBodies": "true"}, timeout=60).json()
        for it in r.get("items", [])[:3]:
            print("SHOW\t" + it["url"] + "\t" + json.dumps(it["content"], ensure_ascii=False))
