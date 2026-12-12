import os
import json
import time
import base64
import asyncio
import hashlib
import subprocess
import html as html_lib
from datetime import datetime, timezone, timedelta

import feedparser
import requests
import edge_tts
import cloudinary
import cloudinary.uploader
import tweepy
from playwright.async_api import async_playwright
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ==========================================
# 1. CONFIGURATION, FEEDS & QUOTA GUARD
# ==========================================
HISTORY_FILE = "posted_history.json"
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = "gemini-3.1-flash-lite"

# Har level ke alag news sources (Google News + Google Trends India)
FEED_POOLS = {
    "gaon": [
        "https://news.google.com/rss/search?q=Gram+Panchayat+OR+Kisan+OR+Gaon+OR+Tehsil+news+India&hl=hi&gl=IN&ceid=IN:hi",
        "https://news.google.com/rss/search?q=Mirzapur+OR+Sonbhadra+OR+Varanasi+OR+Bhilwara+news&hl=hi&gl=IN&ceid=IN:hi",
    ],
    "shahar": [
        "https://news.google.com/rss/search?q=Uttar+Pradesh+OR+Rajasthan+OR+Delhi+OR+Mumbai+city+news&hl=hi&gl=IN&ceid=IN:hi",
        "https://news.google.com/rss/headlines/section/topic/NATION?hl=hi&gl=IN&ceid=IN:hi",
    ],
    "trending": [
        "https://trends.google.com/trending/rss?geo=IN",
        "https://news.google.com/rss?hl=hi&gl=IN&ceid=IN:hi",
        "https://news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=hi&gl=IN&ceid=IN:hi",
        "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=hi&gl=IN&ceid=IN:hi",
    ],
    "international": [
        "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-IN&gl=IN&ceid=IN:en",
        "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-IN&gl=IN&ceid=IN:en",
    ],
}

# Free API Quota Guard (IST ghante jab YouTube aur X par post jayega)
# YouTube free tier: ~5-6 video uploads/day (10,000 units/day limit)
YOUTUBE_PRIME_HOURS_IST = {7, 10, 13, 18, 21}

# X (Twitter) free tier monthly limit bachane ke liye prime 12 ghante
X_PRIME_HOURS_IST = {7, 8, 9, 10, 12, 13, 15, 17, 18, 19, 20, 21}


# ==========================================
# 2. HELPERS & MEMORY (DUPLICATE PREVENTION)
# ==========================================
def get_ist_hour():
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).hour


def resolve_category(requested_category, ist_hour):
    if requested_category and requested_category != "auto":
        return requested_category.strip().lower()
    rotation = ["gaon", "shahar", "trending", "international"]
    return rotation[ist_hour % 4]


def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history[-400:], f, ensure_ascii=False, indent=2)


def news_id(text):
    return hashlib.md5(text.strip().lower().encode("utf-8")).hexdigest()


def call_gemini_json(prompt, timeout=40):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    res = requests.post(url, json=payload, timeout=timeout)
    res.raise_for_status()
    raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:].strip()
    return json.loads(raw)


# ==========================================
# 3. PUBLIC ATTENTION RESEARCH ENGINE
# ==========================================
def fetch_high_attention_news(category, history):
    candidates = []
    seen_batch = set()

    for url in FEED_POOLS.get(category, FEED_POOLS["trending"]):
        try:
            parsed = feedparser.parse(url)
            for entry in parsed.entries[:8]:
                title = (entry.get("title") or "").strip()
                if not title:
                    continue
                nid = news_id(title)
                if nid in history or nid in seen_batch:
                    continue
                seen_batch.add(nid)
                candidates.append({
                    "id": nid,
                    "category": category,
                    "title": title,
                    "summary": entry.get("summary", title),
                    "link": entry.get("link", ""),
                })
                if len(candidates) == 12:
                    break
        except Exception as e:
            print(f"Feed parse warning ({url}): {e}")
        if len(candidates) == 12:
            break

    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    numbered_list = "\n".join(f"{i}. {c['title']}" for i, c in enumerate(candidates))
    prompt = f"""
    You are the chief news editor of Lumora News. Current slot category: {category}.
    From the list below, select the SINGLE news headline that currently has the highest public attention, mass impact, curiosity, or viral potential for Indian audiences.
    Avoid duplicates, clickbait ads, or low-impact stories.

    Headlines:
    {numbered_list}

    Return ONLY valid JSON: {{"selected_index": 0}}
    """
    try:
        picked = call_gemini_json(prompt, timeout=25)
        idx = int(picked.get("selected_index", 0))
        if 0 <= idx < len(candidates):
            return candidates[idx]
    except Exception as e:
        print(f"Attention picker fallback: {e}")

    return candidates[0]


def fetch_background_photo(keyword, orientation="portrait"):
    api_key = os.environ.get("PEXELS_API_KEY")
    if not (api_key and keyword):
        return None
    try:
        res = requests.get(
            "[https://api.pexels.com/v1/search](https://api.pexels.com/v1/search)",
            headers={"Authorization": api_key},
            params={"query": keyword, "orientation": orientation, "per_page": 3},
            timeout=15,
        )
        res.raise_for_status()
        photos = res.json().get("photos", [])
        if not photos:
            return None
        img_url = photos[0]["src"].get("large2x") or photos[0]["src"].get("original")
        img_res = requests.get(img_url, timeout=20)
        img_res.raise_for_status()
        encoded = base64.b64encode(img_res.content).decode("utf-8")
        return f"data:image/jpeg;base64,{encoded}"
    except Exception as e:
        print(f"Pexels photo fallback: {e}")
        return None


# ==========================================
# 4. AI EDITOR & LANGUAGE POLICY BRAIN
# ==========================================
def ai_editor_plan(news):
    if news["category"] == "international":
        lang_rule = (
            "This is International news. Generate complete content in BOTH "
            "'en' (clear global news English) and 'hi' (natural Hindi in Devanagari script)."
        )
    else:
        lang_rule = (
            "This is Local/City/National Indian news. Generate complete content ONLY in "
            "'hi' (natural Hindi in Devanagari script). Set 'en' strictly to null."
        )

    prompt = f"""
    You are the autonomous Chief Editor and Social Media Manager of 'Lumora News'.
    News Category: {news['category']}
    Headline: {news['title']}
    Details: {news['summary']}

    Language Rule: {lang_rule}
    Format Decision: Decide whether social feeds (FB/IG) should get a 'VIDEO' (major breaking, high-emotion, or explainer news) or 'IMAGE' (quick news update).

    Return ONLY valid JSON with this exact schema:
    {{
      "recommended_format": "VIDEO" or "IMAGE",
      "photo_keyword": "2-3 simple English words to find a relevant stock photo on Pexels (e.g., indian village farm, parliament india, city highway, world map diplomacy)",
      "hi": {{
        "badge": "ब्रेकिंग न्यूज़" or "बड़ी खबर" or "गाँव-शहर" or "अंतरराष्ट्रीय",
        "card_headline": "8-12 words punchy headline in Devanagari Hindi",
        "card_subtext": "20-25 words crisp summary in Devanagari Hindi",
        "ticker_text": "15-20 words single-line breaking ticker in Devanagari Hindi",
        "social_caption": "Engaging Hindi caption for Instagram & Facebook with 5 relevant hashtags including #LumoraNews",
        "linkedin_post": "Professional analytical Hindi post for LinkedIn with 3 hashtags including #LumoraNews",
        "x_post": "Crisp Hindi tweet under 230 characters with 2 hashtags including #LumoraNews",
        "yt_title": "Catchy Hindi YouTube Shorts title under 70 characters ending with #shorts",
        "yt_tags": ["LumoraNews", "HindiNews", "Shorts", "topic_tag_1", "topic_tag_2", "topic_tag_3"],
        "voice_script": "25-35 seconds natural Hindi news anchor script for text-to-speech (no emojis, no hashtags, no special symbols)"
      }},
      "en": null or same object structure in clear English with #LumoraNews hashtags
    }}
    """
    return call_gemini_json(prompt, timeout=45)


# ==========================================
# 5. MEDIA STUDIO (GRAPHIC CARD + TICKER VIDEO)
# ==========================================
async def render_graphic(badge, headline, subtext, lang, output_path, vertical_video=False, bg_data_uri=None):
    width = 1080
    height = 1920 if vertical_video else 1350
    footer_text = "ल्युमोरा न्यूज़  •  तेज़ और सटीक खबरें" if lang == "hi" else "LUMORA NEWS  •  VERIFIED GLOBAL UPDATES"
    font_family = "'Noto Sans Devanagari', sans-serif" if lang == "hi" else "'DejaVu Sans', sans-serif"

    safe_badge = html_lib.escape(badge)
    safe_headline = html_lib.escape(headline)
    safe_subtext = html_lib.escape(subtext)

    if bg_data_uri:
        bg_css = (
            f"linear-gradient(180deg, rgba(2,6,23,0.78) 0%, rgba(2,6,23,0.48) 38%, "
            f"rgba(2,6,23,0.92) 78%, rgba(2,6,23,0.98) 100%), "
            f"url('{bg_data_uri}') center/cover no-repeat"
        )
    else:
        bg_css = "radial-gradient(circle at top right, #1E293B, #020617 70%)"

    ticker_bar_html = '<div class="ticker-bar"></div>' if vertical_video else ""
    bottom_padding = "240px" if vertical_video else "70px"

    html_content = f"""
    <html>
    <head>
      <meta charset="utf-8" />
      <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
          position: relative;
          width: {width}px; height: {height}px;
          background: {bg_css};
          color: #F8FAFC; font-family: {font_family};
          display: flex; flex-direction: column; justify-content: space-between;
          padding: 70px 70px {bottom_padding} 70px;
        }}
        .topbar {{
          display: flex; justify-content: space-between; align-items: center;
          border-bottom: 4px solid #DC2626; padding-bottom: 26px;
        }}
        .brand {{ font-size: 46px; font-weight: 900; letter-spacing: 2px; color: #FFFFFF; }}
        .brand span {{ color: #EF4444; }}
        .badge {{
          background: #DC2626; color: #FFFFFF; padding: 14px 28px;
          border-radius: 10px; font-size: 32px; font-weight: 800;
        }}
        .content {{ margin-top: auto; margin-bottom: 40px; }}
        .headline {{
          font-size: {'72px' if vertical_video else '64px'};
          font-weight: 900; line-height: 1.28; margin-bottom: 36px;
          color: #FFFFFF; text-shadow: 0 4px 18px rgba(0,0,0,0.85);
        }}
        .subtext {{
          font-size: {'40px' if vertical_video else '36px'};
          line-height: 1.48; color: #E2E8F0;
          background: rgba(15, 23, 42, 0.72);
          border-left: 8px solid #EF4444; padding: 24px 28px; border-radius: 0 12px 12px 0;
        }}
        .ticker-bar {{
          position: absolute; left: 0; top: 1710px;
          width: 1080px; height: 100px;
          background: #DC2626;
          border-top: 4px solid #FACC15; border-bottom: 4px solid #FACC15;
        }}
        .footer {{
          position: {'absolute' if vertical_video else 'static'};
          bottom: 30px; left: 70px; right: 70px;
          border-top: 2px solid rgba(148, 163, 184, 0.35); padding-top: 22px;
          font-size: 30px; color: #CBD5E1; display: flex; justify-content: space-between;
        }}
      </style>
    </head>
    <body>
      <div class="topbar">
        <div class="brand">LUMORA <span>NEWS</span></div>
        <div class="badge">{safe_badge}</div>
      </div>
      <div class="content">
        <div class="headline">{safe_headline}</div>
        <div class="subtext">{safe_subtext}</div>
      </div>
      {ticker_bar_html}
      <div class="footer">
        <div>{footer_text}</div>
        <div>@LumoraNews</div>
      </div>
    </body>
    </html>
    """

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": width, "height": height})
        await page.set_content(html_content)
        await page.screenshot(path=output_path)
        await browser.close()


async def render_ticker_strip(ticker_text, lang, output_path):
    font_family = "'Noto Sans Devanagari', sans-serif" if lang == "hi" else "'DejaVu Sans', sans-serif"
    prefix = "ब्रेकिंग न्यूज़  •  " if lang == "hi" else "BREAKING NEWS  •  "
    safe_line = html_lib.escape(f"{prefix}{ticker_text}   •   LUMORA NEWS")

    html_content = f"""
    <html>
    <head>
      <meta charset="utf-8" />
      <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
          background: transparent; height: 100px;
          display: flex; align-items: center; font-family: {font_family};
        }}
        #ticker-text {{
          white-space: nowrap; font-size: 42px; font-weight: 800;
          color: #FFFFFF; padding: 0 40px;
        }}
      </style>
    </head>
    <body>
      <div id="ticker-text">{safe_line}</div>
    </body>
    </html>
    """

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": 4500, "height": 100})
        await page.set_content(html_content)
        text_width = await page.evaluate("document.getElementById('ticker-text').scrollWidth")
        await page.set_viewport_size({"width": max(int(text_width) + 20, 1200), "height": 100})
        await page.screenshot(path=output_path, omit_background=True)
        await browser.close()


async def create_short_video(badge, headline, subtext, ticker_text, script, lang, prefix, bg_data_uri=None):
    frame_path = f"{prefix}_frame.png"
    ticker_path = f"{prefix}_ticker.png"
    audio_path = f"{prefix}_voice.mp3"
    video_path = f"{prefix}_short.mp4"

    await render_graphic(
        badge, headline, subtext, lang, frame_path,
        vertical_video=True, bg_data_uri=bg_data_uri
    )
    await render_ticker_strip(ticker_text or headline, lang, ticker_path)

    voice = "hi-IN-MadhurNeural" if lang == "hi" else "en-IN-PrabhatNeural"
    communicate = edge_tts.Communicate(script, voice=voice, rate="+5%")
    await communicate.save(audio_path)

    # 30 FPS smooth scrolling breaking news ticker overlay
    cmd = [
        "ffmpeg", "-y",
        "-framerate", "30", "-loop", "1", "-i", frame_path,
        "-framerate", "30", "-loop", "1", "-i", ticker_path,
        "-i", audio_path,
        "-filter_complex", "[0:v][1:v]overlay=x='W-mod(t*220,W+w)':y=1710[v]",
        "-map", "[v]", "-map", "2:a",
        "-c:v", "libx264", "-preset", "veryfast",
        "-c:a", "aac", "-b:a", "192k",
        "-pix_fmt", "yuv420p", "-shortest",
        video_path
    ]
    subprocess.run(cmd, check=True)
    return video_path


# ==========================================
# 6. CLOUDINARY TEMP HOST + AUTO-CLEANUP
# ==========================================
def upload_to_cloudinary(file_path, resource_type="image"):
    if not os.environ.get("CLOUDINARY_URL"):
        return None, None
    cloudinary.config(secure=True)
    result = cloudinary.uploader.upload(file_path, resource_type=resource_type)
    return result.get("secure_url"), result.get("public_id")


def delete_from_cloudinary(public_id, resource_type="image"):
    if not public_id:
        return
    try:
        cloudinary.config(secure=True)
        cloudinary.uploader.destroy(public_id, resource_type=resource_type)
        print(f"Cloudinary auto-cleanup done: {public_id}")
    except Exception as e:
        print(f"Cloudinary cleanup warning: {e}")


# ==========================================
# 7. MULTI-PLATFORM PUBLISHERS
# ==========================================
def publish_facebook(caption, media_path, is_video=False):
    page_id = os.environ.get("FB_PAGE_ID")
    token = os.environ.get("FB_ACCESS_TOKEN")
    if not (page_id and token):
        return
    try:
        if is_video:
            url = f"[https://graph-video.facebook.com/v20.0/](https://graph-video.facebook.com/v20.0/){page_id}/videos"
            with open(media_path, "rb") as f:
                res = requests.post(url, data={"description": caption, "access_token": token}, files={"source": f}, timeout=120)
        else:
            url = f"[https://graph.facebook.com/v20.0/](https://graph.facebook.com/v20.0/){page_id}/photos"
            with open(media_path, "rb") as f:
                res = requests.post(url, data={"caption": caption, "access_token": token}, files={"source": f}, timeout=60)
        res.raise_for_status()
        print("Facebook published.")
    except Exception as e:
        print(f"Facebook error: {e}")


def publish_instagram(caption, media_path, is_video=False):
    ig_id = os.environ.get("IG_USER_ID")
    token = os.environ.get("FB_ACCESS_TOKEN")
    if not (ig_id and token):
        return

    resource_type = "video" if is_video else "image"
    public_url, public_id = upload_to_cloudinary(media_path, resource_type=resource_type)
    if not public_url:
        print("Instagram skipped: CLOUDINARY_URL missing.")
        return

    try:
        create_url = f"[https://graph.facebook.com/v20.0/](https://graph.facebook.com/v20.0/){ig_id}/media"
        payload = {"caption": caption, "access_token": token}
        if is_video:
            payload["media_type"] = "REELS"
            payload["video_url"] = public_url
        else:
            payload["image_url"] = public_url

        res = requests.post(create_url, data=payload, timeout=60).json()
        creation_id = res.get("id")
        if not creation_id:
            print(f"Instagram container error: {res}")
            return

        # Reels/Image processing status polling (max 60 seconds)
        status_url = f"[https://graph.facebook.com/v20.0/](https://graph.facebook.com/v20.0/){creation_id}"
        for _ in range(12):
            time.sleep(5)
            status_res = requests.get(
                status_url,
                params={"fields": "status_code", "access_token": token},
                timeout=30
            ).json()
            code = status_res.get("status_code")
            if code == "FINISHED":
                break
            if code == "ERROR":
                print(f"Instagram processing failed: {status_res}")
                return

        pub_url = f"[https://graph.facebook.com/v20.0/](https://graph.facebook.com/v20.0/){ig_id}/media_publish"
        pub_res = requests.post(pub_url, data={"creation_id": creation_id, "access_token": token}, timeout=60)
        pub_res.raise_for_status()
        print("Instagram published.")
    except Exception as e:
        print(f"Instagram error: {e}")
    finally:
        # Publish attempt ke baad temporary Cloudinary file hamesha delete karein
        delete_from_cloudinary(public_id, resource_type=resource_type)


def publish_youtube_short(video_path, title, description, tags=None):
    client_id = os.environ.get("YT_CLIENT_ID")
    client_secret = os.environ.get("YT_CLIENT_SECRET")
    refresh_token = os.environ.get("YT_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token):
        return
    try:
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="[https://oauth2.googleapis.com/token](https://oauth2.googleapis.com/token)",
            client_id=client_id,
            client_secret=client_secret,
            scopes=["[https://www.googleapis.com/auth/youtube.upload](https://www.googleapis.com/auth/youtube.upload)"],
        )
        youtube = build("youtube", "v3", credentials=creds)
        clean_tags = list(dict.fromkeys(["LumoraNews", "News", "Shorts"] + (tags or [])))[:12]
        body = {
            "snippet": {
                "title": title[:95],
                "description": description,
                "tags": clean_tags,
                "categoryId": "25",  # News & Politics
            },
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        }
        media = MediaFileUpload(video_path, chunksize=-1, resumable=True, mimetype="video/mp4")
        youtube.videos().insert(part="snippet,status", body=body, media_body=media).execute()
        print("YouTube Short published.")
    except Exception as e:
        print(f"YouTube error: {e}")


def publish_linkedin(text):
    token = os.environ.get("LINKEDIN_ACCESS_TOKEN")
    urn = os.environ.get("LINKEDIN_AUTHOR_URN")
    if not (token and urn):
        return
    try:
        url = "[https://api.linkedin.com/v2/ugcPosts](https://api.linkedin.com/v2/ugcPosts)"
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }
        payload = {
            "author": urn,
            "lifecycleState": "PUBLISHED",
            "specificContent": {
                "com.linkedin.ugc.ShareContent": {
                    "shareCommentary": {"text": text},
                    "shareMediaCategory": "NONE",
                }
            },
            "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
        }
        res = requests.post(url, headers=headers, json=payload, timeout=30)
        res.raise_for_status()
        print("LinkedIn published.")
    except Exception as e:
        print(f"LinkedIn error: {e}")


def publish_x(text, image_path=None):
    api_key = os.environ.get("X_API_KEY")
    api_secret = os.environ.get("X_API_SECRET")
    access_token = os.environ.get("X_ACCESS_TOKEN")
    access_secret = os.environ.get("X_ACCESS_SECRET")
    if not (api_key and api_secret and access_token and access_secret):
        return
    try:
        client = tweepy.Client(
            consumer_key=api_key,
            consumer_secret=api_secret,
            access_token=access_token,
            access_token_secret=access_secret,
        )
        media_ids = None
        if image_path:
            try:
                auth = tweepy.OAuth1UserHandler(api_key, api_secret, access_token, access_secret)
                api_v1 = tweepy.API(auth)
                media = api_v1.media_upload(filename=image_path)
                media_ids = [media.media_id]
            except Exception as media_err:
                print(f"X media upload fallback to text-only: {media_err}")

        client.create_tweet(text=text[:275], media_ids=media_ids)
        print("X (Twitter) published.")
    except Exception as e:
        print(f"X error: {e}")


# ==========================================
# 8. MAIN AUTONOMOUS CLONE RUNNER
# ==========================================
async def run_clone():
    ist_hour = get_ist_hour()
    requested = os.environ.get("NEWS_CATEGORY", "auto")
    category = resolve_category(requested, ist_hour)
    history = load_history()

    news = fetch_high_attention_news(category, history)
    if not news:
        print(f"No fresh news found for category={category}.")
        return

    print(f"Selected [{category}] news: {news['title']}")
    plan = ai_editor_plan(news)
    bg_photo = fetch_background_photo(plan.get("photo_keyword", ""), orientation="portrait")
    use_video_for_social = plan.get("recommended_format") == "VIDEO"

    languages_to_publish = ["en", "hi"] if category == "international" else ["hi"]
    allow_youtube = ist_hour in YOUTUBE_PRIME_HOURS_IST
    allow_x = ist_hour in X_PRIME_HOURS_IST

    for lang in languages_to_publish:
        pack = plan.get(lang)
        if not pack:
            continue

        # Fixed brand hashtag pakka karna
        brand_tag = "#LumoraNews #HindiNews" if lang == "hi" else "#LumoraNews #WorldNews"
        if "#LumoraNews" not in pack.get("social_caption", ""):
            pack["social_caption"] = f"{pack.get('social_caption', '')}\n{brand_tag}".strip()
        if "#LumoraNews" not in pack.get("linkedin_post", ""):
            pack["linkedin_post"] = f"{pack.get('linkedin_post', '')}\n#LumoraNews".strip()

        prefix = f"lumora_{category}_{lang}"
        card_path = f"{prefix}_card.png"

        # 1. Branded 4:5 poster card
        await render_graphic(
            pack["badge"], pack["card_headline"], pack["card_subtext"],
            lang, card_path, vertical_video=False, bg_data_uri=bg_photo
        )

        # 2. Video sirf tab render karein jab YouTube ya Social Video ki zaroorat ho
        video_path = None
        if allow_youtube or use_video_for_social:
            video_path = await create_short_video(
                pack["badge"], pack["card_headline"], pack["card_subtext"],
                pack.get("ticker_text", pack["card_headline"]),
                pack["voice_script"], lang, prefix, bg_data_uri=bg_photo
            )

        is_social_video = bool(use_video_for_social and video_path)
        social_media = video_path if is_social_video else card_path

        # 3. Har ghante publish hone wale platforms
        publish_facebook(pack["social_caption"], social_media, is_video=is_social_video)
        publish_instagram(pack["social_caption"], social_media, is_video=is_social_video)
        publish_linkedin(pack["linkedin_post"])

        # 4. Quota-guarded platforms
        if allow_youtube and video_path:
            publish_youtube_short(
                video_path,
                pack["yt_title"],
                pack["social_caption"],
                tags=pack.get("yt_tags", []),
            )
        if allow_x:
            publish_x(pack["x_post"], image_path=card_path)

    history.append(news["id"])
    save_history(history)
    print(f"Autonomous run complete | IST={ist_hour}:00 | Category={category} | Langs={languages_to_publish}")


if __name__ == "__main__":
    asyncio.run(run_clone())
