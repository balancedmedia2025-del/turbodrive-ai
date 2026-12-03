# TurboDrive India: AI News Bot setup guide

The bot runs by itself every hour. It finds car and bike news, has Google Gemini AI write an original Malayalam article, and saves it in Blogger as a **draft**. You open your drafts once or twice a day, check it, add a photo and press **Publish**. The bot never publishes anything by itself.

You can also **give the bot your own news** from the Blogger app. Create a new post with a title starting with **AI:**, for example *AI: Hyundai Creta new top variant*. Type the facts in the body (*price ₹X lakh ex-showroom, gets ADAS and 360 camera*) and save it as a draft. The next run rewrites that same draft into a full Malayalam article, ready for you to check.

Setup takes about 45 minutes, and you only do it once.

---

## What you need
| Item | Cost |
|---|---|
| GitHub account (runs the bot) | Free (a run takes about 1–2 minutes, well inside the free monthly minutes) |
| Google Gemini API key (writes the articles) | Free tier |
| Google Cloud project (lets the bot save drafts in Blogger) | Free |

---

## Step 1: Put the files on GitHub
1. Create a free account at **github.com**.
2. Click **New repository**. Name it `turbodrive-ai`, choose **Private**, and click **Create**.
3. Click **uploading an existing file** and drag in everything from this folder **except** the `.github` folder.
4. The workflow file has to be added separately: **Add file → Create new file**, and type the name `.github/workflows/news-bot.yml`. Paste in the contents of that file from this folder, then click **Commit**.

## Step 2: Get a free Gemini API key
1. Go to **aistudio.google.com** and sign in with your Google account.
2. Click **Get API key → Create API key** and copy it. You'll use it in Step 5 as `GEMINI_API_KEY`.
3. **Don't add billing.** With no billing account linked, the key stays on the free tier and can never charge you.

**Good to know about the free tier:**
- It has daily and per-minute limits. The bot paces itself (`pause_seconds`). If it hits the limit, it stops and continues on the next run. It doesn't fail or cost anything.
- Google may use free-tier requests to improve its products. That's fine here, because the bot only sends public news.
- Model names change over time. `config.json` uses `gemini-flash-latest`. If Google retires that name, pick any free **Flash** model listed in AI Studio and put its name in `"model"`.

## Step 3: Find your Blogger blog ID
Open your blog in the Blogger dashboard. The address bar shows `...blogID=1234567890123456789`. Copy that number as `BLOG_ID_ML`.
(For the English edition later: do the same for the English blog to get `BLOG_ID_EN`.)

## Step 4: Give the bot permission to save Blogger drafts
1. Go to **console.cloud.google.com** and create a new project called `turbodrive-bot`.
2. Under **APIs & Services → Library**, search for **Blogger API v3** and click **Enable**.
3. Under **APIs & Services → OAuth consent screen**, choose **External**, fill in the app name and your email, and add yourself as a test user.
   **Important:** when you're done, click **Publish app** so it shows "In production". If the app stays in "Testing", Google stops the bot's access after 7 days. Google will warn that the app is "unverified". That's fine, because only you use it.
4. Under **APIs & Services → Credentials → Create credentials → OAuth client ID**:
   - Application type: **Web application**
   - Authorised redirect URI: `https://developers.google.com/oauthplayground`
   - Click **Create**, then copy the **Client ID** (`GOOGLE_CLIENT_ID`) and the **Client secret** (`GOOGLE_CLIENT_SECRET`).
5. Open **developers.google.com/oauthplayground**:
   - Click the ⚙️ gear (top right), tick **Use your own OAuth credentials**, and paste your Client ID and secret.
   - In the box on the left, type `https://www.googleapis.com/auth/blogger` and click **Authorize APIs**. Sign in with the Google account that owns the blog and allow access.
   - Click **Exchange authorization code for tokens** and copy the **Refresh token** (`GOOGLE_REFRESH_TOKEN`).

## Step 5: Add your keys to GitHub (kept secret)
In your repository, go to **Settings → Secrets and variables → Actions → New repository secret** and add each of these:

```
GEMINI_API_KEY
GOOGLE_CLIENT_ID
GOOGLE_CLIENT_SECRET
GOOGLE_REFRESH_TOKEN
BLOG_ID_ML
BLOG_ID_EN        (only when you start the English edition)
```
Never paste these keys into any file or share them with anyone.

## Step 6: Test it
1. Go to the **Actions** tab, click **TurboDrive AI news bot**, then **Run workflow**.
2. After 1–2 minutes, click the finished run. Its summary lists every article it wrote. The drafts appear under **Blogger → Posts → Drafts**.
3. If a run fails, click on it to see the red error line, and send that line to me.

---

## Your daily routine (about 10 minutes)
1. Open the **Blogger app → Drafts**, morning and evening.
2. Pick a draft written by the bot.
3. Read it. If there's a yellow **EDITOR CHECK** box at the top, check those points against the source link at the bottom, then **delete the yellow box**.
4. Add a photo, using official manufacturer press images (with credit) or your own photos.
5. Press **Publish**, then share the link on WhatsApp and your social pages.

Drafts you don't want can simply be deleted.

## Fully automatic mode (optional)
If you want industry news to go live **without you touching it**:

1. In `config.json`, set `"auto_publish": true`.
2. To see what was published, open GitHub → **Actions** → the latest run. Its summary lists every article and link.

**How it stays safe:**
- Only **clean** articles go live by themselves, meaning the AI found nothing uncertain. Anything with a doubt (price, date, figures) still comes to you as a draft with the yellow check box.
- There's a **daily limit**, `auto_publish_max_per_day` (default 8). Anything beyond it waits as a draft. A few good posts a day is safer for Google and AdSense than a flood.
- Notes you send to the bot always come back as drafts, so you can check your own facts.
- Auto-published posts have no photo yet. Add one in the Blogger app when you can, because posts with real photos do much better.

My advice: run in draft mode for the first 2–3 weeks while you apply for AdSense. Turn auto mode on once you've seen the quality is consistently good.

## SEO: how the bot helps Google find you
- **Clean web addresses.** Blogger normally turns Malayalam titles into addresses like `/2026/12/blog-post_02.html`, which tell Google nothing. Auto-published posts get an English address such as `/2026/12/jsw-combat-plug-in-hybrid-suv-launch.html`. For drafts, the yellow box tells you the exact words to paste into **Post settings → Permalink → Custom permalink** before you publish.
- **Search-friendly headlines.** The brand and model come first, and the first paragraph is written as the summary Google shows in results.
- **Photo alt text.** The yellow box reminds you to add a photo with the headline as its alt text, which helps Google Images.

## Settings (`config.json`)
| Setting | What it does |
|---|---|
| `auto_publish` / `auto_publish_max_per_day` | Fully automatic mode (see above). Off by default. |
| `max_drafts_per_run` | How many drafts each hourly run can create (default 2). Lower it to 1 if that's too many to review. |
| `feeds` | Where news comes from. Add any RSS feed, ideally official manufacturer newsrooms and government press releases. |
| `make_english` | Set to `true` (and add `BLOG_ID_EN`) to get an English draft for every story too. Once you publish both, the bot links them automatically, so "Read in English →" appears on the Malayalam post. |
| `model` | Which Gemini model writes the articles (use a free Flash model). |
| `pause_seconds` | Wait between articles to stay inside free-tier limits (default 15). |

To change how articles are written (tone, length, structure), edit `prompts/style_ml.md` (Malayalam) or `prompts/style_en.md` (English).

## Ground rules the bot follows
- It only uses facts from the source, and it flags anything uncertain for you to check.
- It writes in its own words and always credits the source at the bottom.
- It **never writes drive reports, reviews or owner stories**. Those come from you and from real owners.
- It skips anything that isn't automotive news.
