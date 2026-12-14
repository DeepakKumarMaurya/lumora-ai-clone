import os
import re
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
# Split rakha hai taaki copy-paste mein URL Markdown link na bane
HTTPS = "https" + "://"

HISTORY_FILE = "posted_history.json"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-3.1-flash-lite"

# Har 30 min par international slot mein alternating 'en' / 'hi' (~48 posts/day total).
# Dono ek saath post karni hon (~60 posts/day) toh ise True kar dein.
BILINGUAL_INTERNATIONAL = False

CATEGORY_ROTATION = ["gaon", "shahar", "trending", "international"]

# Har level ke alag news sources (Google News + Google Trends India)
FEED_POOLS = {
    "gaon": [
        f"{HTTPS}news.google.com/rss/search?q=Gram+Panchayat+OR+Kisan+OR+Gaon+OR+Tehsil+news+India&hl=hi&gl=IN&ceid=IN:hi",
        f"{HTTPS}news.google.com/rss/search?q=Mirzapur+OR+Sonbhadra+OR+Varanasi+OR+Bhilwara+news&hl=hi&gl=IN&ceid=IN:hi",
    ],
    "shahar": [
        f"{HTTPS}news.google.com/rss/search?q=Uttar+Pradesh+OR+Rajasthan+OR+Delhi+OR+Mumbai+city+news&hl=hi&gl=IN&ceid=IN:hi",
        f"{HTTPS}news.google.com/rss/headlines/section/topic/NATION?hl=hi&gl=IN&ceid=IN:hi",
    ],
    "trending": [
        f"{HTTPS}trends.google.com/trending/rss?geo=IN",
        f"{HTTPS}news.google.com/rss?hl=hi&gl=IN&ceid=IN:hi",
        f"{HTTPS}news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=hi&gl=IN&ceid=IN:hi",
        f"{HTTPS}news.google.com/rss/headlines/section/topic/SPORTS?hl=hi&gl=IN&ceid=IN:hi",
    ],
    "international": [
        f"{HTTPS}news.google.com/rss/headlines/section/topic/WORLD?hl=en-IN&gl=IN&ceid=IN:en",
        f"{HTTPS}news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-IN&gl=IN&ceid=IN:en",
    ],
}

# Free API Quota Guard (IST ghante jab YouTube aur X par post jayega — per hour max 1 baar)
YOUTUBE_PRIME_HOURS_IST = {7, 10, 13, 18, 21}
X_PRIME_HOURS_IST = {7, 8, 9, 10, 12, 13, 15, 17, 18, 19, 20, 21}


# ==========================================
# 2. HELPERS & MEMORY (DUPLICATE PREVENTION)
# ==========================================
def get_ist_now():
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist)


def get_slot_index(ist_hour, ist_minute):
    # Har 30 minute ka alag slot (0 se 47)
    return ist_hour * 2 + (1 if ist_minute >= 30 else 0)


def resolve_category(requested_category, slot_index):
    if requested_category and requested_category != "auto":
        return requested_category.strip().lower()
    return CATEGORY_ROTATION[slot_index % len(CATEGORY_ROTATION)]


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
        json.dump(history[-500:], f, ensure_ascii=False, indent=2)


def news_id(text):
    return hashlib.md5(text.strip().lower().encode("utf-8")).hexdigest()


def strip_html(text):
    clean = html_lib.unescape(text or "")
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def call_gemini_json(prompt, timeout=40):
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY missing")
    url = f"{HTTPS}generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    fence = "`" * 3
    last_err = None
    for attempt in range(2):
        try:
            res = requests.post(url, json=payload, timeout=timeout)
            res.raise_for_status()
            raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
            if raw.startswith(fence):
                raw = raw.strip("`")
                if raw.startswith("json"):
                    raw = raw[4:].strip()
            return json.loads(raw)
        except Exception as e:
            last_err = e
            print(f"Gemini attempt {attempt + 1} failed: {e}")
            if attempt == 0:
                time.sleep(2)
    raise last_err


# ==========================================
# 3. PUBLIC ATTENTION RESEARCH ENGINE
# ==========================================
def _collect_candidates(category, history):
    candidates = []
    seen_batch = set()

    for url in FEED_POOLS.get(category, FEED_POOLS["trending"]):
        try:
            parsed = feedparser.parse(url)
            for entry in parsed.entries[:10]:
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
                    "summary": strip_html(entry.get("summary", title)) or title,
                    "link": entry.get("link", ""),
                })
                if len(candidates) == 12:
                    break
        except Exception as e:
            print(f"Feed parse warning ({url}): {e}")
        if len(candidates) == 12:
            break

    return candidates


def fetch_high_attention_news(category, history):
    # Agar primary category mein fresh news na mile toh baki categories try karein
    categories_to_try = [category] + [c for c in CATEGORY_ROTATION if c != category]
    candidates = []
    chosen_category = category

    for cat in categories_to_try:
        found = _collect_candidates(cat, history)
        if found:
            candidates = found
            chosen_category = cat
            if cat != category:
                print(f"Category fallback used: {category} -> {cat}")
            break

    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    numbered_list = "\n".join(f"{i}. {c['title']}" for i, c in enumerate(candidates))
    prompt = f"""
    You are the chief news editor of Lumora News. Current slot category: {chosen_category}.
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
            f"{HTTPS}api.pexels.com/v1/search",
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
# 4. AI EDITOR & FALLBACK PLAN
# ==========================================
def build_fallback_plan(news):
    title = strip_html(news.get("title", "ताज़ा अपडेट"))[:120]
    summary = strip_html(news.get("summary", title))[:180]
    if not summary:
        summary = title

    badge_hi = "अंतरराष्ट्रीय" if news["category"] == "international" else "बड़ी खबर"
    caption_hi = f"{title}\n\n{summary}\n\n#LumoraNews #HindiNews #BreakingNews #IndiaNews"
    caption_en = f"{title}\n\n{summary}\n\n#LumoraNews #WorldNews #BreakingNews #GlobalUpdates"

    return {
        "recommended_format": "IMAGE",
        "photo_keyword": "breaking news india",
        "hi": {
            "badge": badge_hi,
            "card_headline": title,
            "card_subtext": summary,
            "ticker_text": title,
            "social_caption": caption_hi,
            "linkedin_post": f"{title}\n\n{summary}\n#LumoraNews #India",
            "x_post": f"{title[:200]} #LumoraNews #News",
            "yt_title": f"{title[:60]} #shorts",
            "yt_tags": ["LumoraNews", "HindiNews", "Shorts"],
            "voice_script": f"नमस्कार, आप देख रहे हैं ल्युमोरा न्यूज़। बड़ी खबर: {title}",
        },
        "en": {
            "badge": "WORLD NEWS",
            "card_headline": title,
            "card_subtext": summary,
            "ticker_text": title,
            "social_caption": caption_en,
            "linkedin_post": f"{title}\n\n{summary}\n#LumoraNews #WorldNews",
            "x_post": f"{title[:200]} #LumoraNews #WorldNews",
            "yt_title": f"{title[:60]} #shorts",
            "yt_tags": ["LumoraNews", "WorldNews", "Shorts"],
            "voice_script": f"Hello, this is Lumora News. Top update: {title}",
        },
    }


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

    safe_badge = html_lib.escape(str(badge or ""))
    safe_headline = html_lib.escape(str(headline or ""))
    safe_subtext = html_lib.escape(str(subtext or ""))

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
        html, body, div, span {{ box-sizing: border-box; margin: 0; padding: 0; }}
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
    safe_line = html_lib.escape(f"{prefix}{ticker_text or ''}   •   LUMORA NEWS")

    html_content = f"""
    <html>
    <head>
      <meta charset="utf-8" />
      <style>
        html, body, div {{ margin: 0; padding: 0; box-sizing: border-box; }}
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


async def generate_voice_safe(script, audio_path, lang="hi"):
    clean_script = (script or "").strip()
    if not clean_script:
        return False

    voices = (
        [("hi-IN-MadhurNeural", 2), ("hi-IN-SwaraNeural", 1)]
        if lang == "hi"
        else [("en-IN-PrabhatNeural", 2), ("en-IN-NeerjaNeural", 1)]
    )

    for voice_name, attempts in voices:
        for attempt in range(1, attempts + 1):
            try:
                communicate = edge_tts.Communicate(clean_script, voice=voice_name, rate="+5%")
                await communicate.save(audio_path)
                if os.path.exists(audio_path) and os.path.getsize(audio_path) > 500:
                    return True
            except Exception as e:
                print(f"edge_tts failed ({voice_name}, try {attempt}): {e}")
                await asyncio.sleep(3)

    # Backup voiceover via free gTTS (agar requirements.txt mein gTTS added ho)
    try:
        from gtts import gTTS
        gTTS(text=clean_script, lang=lang).save(audio_path)
        if os.path.exists(audio_path) and os.path.getsize(audio_path) > 500:
            print("Voice generated via gTTS fallback.")
            return True
    except Exception as e:
        print(f"gTTS fallback failed: {e}")

    return False


async def create_short_video(badge, headline, subtext, ticker_text, script, lang, prefix, bg_data_uri=None):
    frame_path = f"{prefix}_frame.png"
    ticker_path = f"{prefix}_ticker.png"
    audio_path = f"{prefix}_voice.mp3"
    video_path = f"{prefix}_short.mp4"

    try:
        await render_graphic(
            badge, headline, subtext, lang, frame_path,
            vertical_video=True, bg_data_uri=bg_data_uri
        )
        await render_ticker_strip(ticker_text or headline, lang, ticker_path)

        voice_ok = await generate_voice_safe(script, audio_path, lang=lang)
        if not voice_ok:
            print("Video skipped: voiceover could not be generated (falling back to Image/Text).")
            return None

        # 30 FPS smooth scrolling breaking news ticker overlay
        cmd = [
            "ffmpeg", "-y",
            "-framerate", "30", "-loop", "1", "-i", frame_path,
            "-framerate", "30", "-loop", "1", "-i", ticker_path,
            "-i", audio_path,
            "-filter_complex", "[0:v][1:v]overlay=x='W-mod(t*220,W+w)':y=1710[v]",
            "-map", "[v]", "-map", "2:a",
            "-c:v", "libx264", "-preset", "veryfast",
            "-c:a", "aac", "-b:a", "64k",
            "-pix_fmt", "yuv420p", "-shortest",
            video_path
        ]
        subprocess.run(cmd, check=True)
        if os.path.exists(video_path) and os.path.getsize(video_path) > 1000:
            return video_path
        return None
    except Exception as e:
        print(f"Video creation failed (falling back to Image/Text): {e}")
        return None


# ==========================================
# 6. CLOUDINARY TEMP HOST + AUTO-CLEANUP
# ==========================================
def upload_to_cloudinary(file_path, resource_type="image"):
    if not os.environ.get("CLOUDINARY_URL"):
        return None, None
    try:
        cloudinary.config(secure=True)
        result = cloudinary.uploader.upload(file_path, resource_type=resource_type)
        return result.get("secure_url"), result.get("public_id")
    except Exception as e:
        print(f"Cloudinary upload error ({resource_type}): {e}")
        return None, None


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
# 7. MULTI-PLATFORM PUBLISHERS (WITH FALLBACKS)
# ==========================================
def publish_facebook(caption, media_path=None, is_video=False, fallback_image_path=None):
    page_id = os.environ.get("FB_PAGE_ID")
    token = os.environ.get("FB_ACCESS_TOKEN")
    if not (page_id and token):
        return False

    # 1. Video attempt
    if is_video and media_path and os.path.exists(media_path):
        try:
            url = f"{HTTPS}graph-video.facebook.com/v20.0/{page_id}/videos"
            with open(media_path, "rb") as f:
                res = requests.post(
                    url,
                    data={"description": caption, "access_token": token},
                    files={"source": f},
                    timeout=120,
                )
            if not res.ok:
                raise RuntimeError(f"HTTP {res.status_code}: {res.text[:500]}")
            print("Facebook published (VIDEO).")
            return True
        except Exception as e:
            print(f"Facebook video error (falling back to IMAGE): {e}")

    # 2. Image attempt
    photo_path = fallback_image_path if is_video else (media_path or fallback_image_path)
    if photo_path and os.path.exists(photo_path):
        try:
            url = f"{HTTPS}graph.facebook.com/v20.0/{page_id}/photos"
            with open(photo_path, "rb") as f:
                res = requests.post(
                    url,
                    data={"caption": caption, "access_token": token},
                    files={"source": f},
                    timeout=60,
                )
            if not res.ok:
                raise RuntimeError(f"HTTP {res.status_code}: {res.text[:500]}")
            print("Facebook published (IMAGE).")
            return True
        except Exception as e:
            print(f"Facebook photo error (falling back to TEXT): {e}")

    # 3. Text-only fallback
    try:
        url = f"{HTTPS}graph.facebook.com/v20.0/{page_id}/feed"
        res = requests.post(
            url,
            data={"message": caption, "access_token": token},
            timeout=60,
        )
        if not res.ok:
            raise RuntimeError(f"HTTP {res.status_code}: {res.text[:500]}")
        print("Facebook published (TEXT-ONLY).")
        return True
    except Exception as e:
        print(f"Facebook text error: {e}")
        return False


def _ig_upload_and_publish(ig_id, token, caption, media_path, as_video=False):
    if not (media_path and os.path.exists(media_path)):
        return False

    resource_type = "video" if as_video else "image"
    public_url, public_id = upload_to_cloudinary(media_path, resource_type=resource_type)
    if not public_url:
        print(f"Instagram skipped ({resource_type}): Cloudinary upload failed or CLOUDINARY_URL missing.")
        return False

    try:
        create_url = f"{HTTPS}graph.facebook.com/v20.0/{ig_id}/media"
        payload = {"caption": caption, "access_token": token}
        if as_video:
            payload["media_type"] = "REELS"
            payload["video_url"] = public_url
        else:
            payload["image_url"] = public_url

        res = requests.post(create_url, data=payload, timeout=60).json()
        creation_id = res.get("id")
        if not creation_id:
            print(f"Instagram container error ({resource_type}): {res}")
            return False

        # Processing status polling (video: max 80s, image: max 40s)
        status_url = f"{HTTPS}graph.facebook.com/v20.0/{creation_id}"
        max_polls = 16 if as_video else 10
        wait_sec = 5 if as_video else 4
        code = None
        for _ in range(max_polls):
            time.sleep(wait_sec)
            status_res = requests.get(
                status_url,
                params={"fields": "status_code", "access_token": token},
                timeout=30,
            ).json()
            code = status_res.get("status_code")
            if code == "FINISHED":
                break
            if code == "ERROR":
                print(f"Instagram processing failed ({resource_type}): {status_res}")
                return False

        if code != "FINISHED":
            print(f"Instagram processing timeout ({resource_type}): last status={code}")
            return False

        pub_url = f"{HTTPS}graph.facebook.com/v20.0/{ig_id}/media_publish"
        pub_res = requests.post(pub_url, data={"creation_id": creation_id, "access_token": token}, timeout=60)
        if not pub_res.ok:
            raise RuntimeError(f"HTTP {pub_res.status_code}: {pub_res.text[:500]}")
        print(f"Instagram published ({'REEL' if as_video else 'IMAGE'}).")
        return True
    except Exception as e:
        print(f"Instagram error ({resource_type}): {e}")
        return False
    finally:
        # Publish attempt ke baad temporary Cloudinary file hamesha delete karein
        delete_from_cloudinary(public_id, resource_type=resource_type)


def publish_instagram(caption, media_path=None, is_video=False, fallback_image_path=None):
    ig_id = os.environ.get("IG_USER_ID")
    token = os.environ.get("FB_ACCESS_TOKEN")
    if not (ig_id and token):
        return False

    # 1. Video/Reel attempt
    if is_video and media_path:
        if _ig_upload_and_publish(ig_id, token, caption, media_path, as_video=True):
            return True
        print("Instagram Reel failed — falling back to IMAGE.")

    # 2. Image attempt (IG Graph API text-only support nahi karta)
    photo_path = fallback_image_path if is_video else (media_path or fallback_image_path)
    if photo_path:
        return _ig_upload_and_publish(ig_id, token, caption, photo_path, as_video=False)

    print("Instagram skipped: no valid image/video (text-only not supported by IG API).")
    return False


def _trim_threads_text(text, limit=490):
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rsplit(" ", 1)[0].strip()
    return cut if cut else clean[:limit]


def _threads_publish_attempt(threads_user_id, token, text, media_path=None, mode="TEXT"):
    public_url, public_id = None, None
    resource_type = "video" if mode == "VIDEO" else "image"

    if mode in ("VIDEO", "IMAGE"):
        if not (media_path and os.path.exists(media_path)):
            return False
        public_url, public_id = upload_to_cloudinary(media_path, resource_type=resource_type)
        if not public_url:
            print(f"Threads skipped ({mode}): Cloudinary upload failed or CLOUDINARY_URL missing.")
            return False

    try:
        create_url = f"{HTTPS}graph.threads.net/v1.0/{threads_user_id}/threads"
        payload = {
            "media_type": mode,
            "text": _trim_threads_text(text),
            "access_token": token,
        }
        if mode == "VIDEO":
            payload["video_url"] = public_url
        elif mode == "IMAGE":
            payload["image_url"] = public_url

        create_res = requests.post(create_url, data=payload, timeout=60)
        if not create_res.ok:
            print(f"Threads container error ({mode}): HTTP {create_res.status_code}: {create_res.text[:500]}")
            return False

        creation_id = create_res.json().get("id")
        if not creation_id:
            print(f"Threads container missing id ({mode}): {create_res.text[:500]}")
            return False

        # Media processing polling (video: max 80s, image: max 40s)
        status = None
        if mode in ("VIDEO", "IMAGE"):
            status_url = f"{HTTPS}graph.threads.net/v1.0/{creation_id}"
            max_polls = 16 if mode == "VIDEO" else 10
            wait_sec = 5 if mode == "VIDEO" else 4
            for _ in range(max_polls):
                time.sleep(wait_sec)
                s_res = requests.get(
                    status_url,
                    params={"fields": "status,error_message", "access_token": token},
                    timeout=30,
                )
                if not s_res.ok:
                    print(f"Threads status error ({mode}): HTTP {s_res.status_code}: {s_res.text[:500]}")
                    return False
                status_json = s_res.json()
                status = status_json.get("status")
                if status in ("FINISHED", "PUBLISHED"):
                    break
                if status in ("ERROR", "EXPIRED"):
                    print(f"Threads processing failed ({mode}): {status_json}")
                    return False

            if status not in ("FINISHED", "PUBLISHED"):
                print(f"Threads processing timeout ({mode}): last status={status}")
                return False
        else:
            time.sleep(2)

        if status == "PUBLISHED":
            print(f"Threads published ({mode}).")
            return True

        pub_url = f"{HTTPS}graph.threads.net/v1.0/{threads_user_id}/threads_publish"
        pub_res = requests.post(
            pub_url,
            data={"creation_id": creation_id, "access_token": token},
            timeout=60,
        )
        if not pub_res.ok:
            raise RuntimeError(f"HTTP {pub_res.status_code}: {pub_res.text[:500]}")
        print(f"Threads published ({mode}).")
        return True
    except Exception as e:
        print(f"Threads error ({mode}): {e}")
        return False
    finally:
        if public_id:
            delete_from_cloudinary(public_id, resource_type=resource_type)


def publish_threads(caption, media_path=None, is_video=False, fallback_image_path=None):
    threads_user_id = os.environ.get("THREADS_USER_ID", "").strip()
    token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    if not (threads_user_id and token):
        print("Threads skipped: THREADS_USER_ID or THREADS_ACCESS_TOKEN missing.")
        return False

    # 1. Video attempt
    if is_video and media_path:
        if _threads_publish_attempt(threads_user_id, token, caption, media_path, mode="VIDEO"):
            return True
        print("Threads video failed — falling back to IMAGE.")

    # 2. Image attempt
    photo_path = fallback_image_path if is_video else (media_path or fallback_image_path)
    if photo_path and os.path.exists(photo_path):
        if _threads_publish_attempt(threads_user_id, token, caption, photo_path, mode="IMAGE"):
            return True
        print("Threads image failed — falling back to TEXT.")

    # 3. Text-only fallback
    return _threads_publish_attempt(threads_user_id, token, caption, None, mode="TEXT")


def publish_youtube_short(video_path, title, description, tags=None):
    client_id = os.environ.get("YT_CLIENT_ID")
    client_secret = os.environ.get("YT_CLIENT_SECRET")
    refresh_token = os.environ.get("YT_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token and video_path and os.path.exists(video_path)):
        return False
    try:
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=f"{HTTPS}oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=[f"{HTTPS}www.googleapis.com/auth/youtube.upload"],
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
        return True
    except Exception as e:
        print(f"YouTube error: {e}")
        return False


def publish_linkedin(text):
    token = os.environ.get("LINKEDIN_ACCESS_TOKEN")
    urn = os.environ.get("LINKEDIN_AUTHOR_URN")
    if not (token and urn):
        return False
    try:
        url = f"{HTTPS}api.linkedin.com/v2/ugcPosts"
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
        return True
    except Exception as e:
        print(f"LinkedIn error: {e}")
        return False


def publish_x(text, image_path=None):
    api_key = os.environ.get("X_API_KEY")
    api_secret = os.environ.get("X_API_SECRET")
    access_token = os.environ.get("X_ACCESS_TOKEN")
    access_secret = os.environ.get("X_ACCESS_SECRET")
    if not (api_key and api_secret and access_token and access_secret):
        return False
    try:
        client = tweepy.Client(
            consumer_key=api_key,
            consumer_secret=api_secret,
            access_token=access_token,
            access_token_secret=access_secret,
        )
        media_ids = None
        if image_path and os.path.exists(image_path):
            try:
                auth = tweepy.OAuth1UserHandler(api_key, api_secret, access_token, access_secret)
                api_v1 = tweepy.API(auth)
                media = api_v1.media_upload(filename=image_path)
                media_ids = [media.media_id]
            except Exception as media_err:
                print(f"X media upload fallback to text-only: {media_err}")

        client.create_tweet(text=text[:275], media_ids=media_ids)
        print("X (Twitter) published.")
        return True
    except Exception as e:
        print(f"X error: {e}")
        return False


# ==========================================
# 8. MAIN AUTONOMOUS CLONE RUNNER
# ==========================================
async def run_clone():
    ist_now = get_ist_now()
    ist_hour = ist_now.hour
    ist_minute = ist_now.minute
    slot_index = get_slot_index(ist_hour, ist_minute)

    requested = os.environ.get("NEWS_CATEGORY", "auto")
    category = resolve_category(requested, slot_index)
    history = load_history()

    news = fetch_high_attention_news(category, history)
    if not news:
        print("No fresh news found across all categories.")
        return

    category = news["category"]
    print(f"Selected [{category}] news: {news['title']}")

    fallback_plan = build_fallback_plan(news)
    try:
        plan = ai_editor_plan(news)
        if not isinstance(plan, dict):
            raise ValueError("Gemini plan was not a dict")
    except Exception as e:
        print(f"Gemini editor fallback triggered: {e}")
        plan = fallback_plan

    bg_photo = fetch_background_photo(plan.get("photo_keyword", ""), orientation="portrait")
    use_video_for_social = plan.get("recommended_format") == "VIDEO"

    if category == "international":
        if BILINGUAL_INTERNATIONAL:
            languages_to_publish = ["en", "hi"]
        else:
            languages_to_publish = ["en"] if ((slot_index // len(CATEGORY_ROTATION)) % 2 == 0) else ["hi"]
    else:
        languages_to_publish = ["hi"]

    today_str = ist_now.strftime("%Y-%m-%d")
    yt_hour_key = f"yt_{today_str}_{ist_hour:02d}"
    x_hour_key = f"x_{today_str}_{ist_hour:02d}"

    allow_youtube = (ist_hour in YOUTUBE_PRIME_HOURS_IST) and (yt_hour_key not in history)
    allow_x = (ist_hour in X_PRIME_HOURS_IST) and (x_hour_key not in history)

    if not allow_youtube:
        yt_reason = "already posted this hour" if ist_hour in YOUTUBE_PRIME_HOURS_IST else "not a prime hour"
        print(f"YouTube skipped ({yt_reason}): IST={ist_hour:02d}:{ist_minute:02d}")

    any_published = False
    yt_published_any = False
    x_published_any = False

    for lang in languages_to_publish:
        pack = plan.get(lang)
        if not isinstance(pack, dict):
            pack = fallback_plan.get(lang)

        # Fixed brand hashtag pakka karna
        brand_tag = "#LumoraNews #HindiNews" if lang == "hi" else "#LumoraNews #WorldNews"
        caption = pack.get("social_caption") or fallback_plan[lang]["social_caption"]
        if "#LumoraNews" not in caption:
            caption = f"{caption}\n{brand_tag}".strip()

        linkedin_text = pack.get("linkedin_post") or fallback_plan[lang]["linkedin_post"]
        if "#LumoraNews" not in linkedin_text:
            linkedin_text = f"{linkedin_text}\n#LumoraNews".strip()

        badge = pack.get("badge") or fallback_plan[lang]["badge"]
        headline = pack.get("card_headline") or fallback_plan[lang]["card_headline"]
        subtext = pack.get("card_subtext") or fallback_plan[lang]["card_subtext"]
        ticker_text = pack.get("ticker_text") or headline
        voice_script = pack.get("voice_script") or fallback_plan[lang]["voice_script"]

        prefix = f"lumora_{category}_{lang}"
        card_path = f"{prefix}_card.png"

        # 1. Branded 4:5 poster card (fail hone par Text-only fallback chalega)
        try:
            await render_graphic(
                badge, headline, subtext,
                lang, card_path, vertical_video=False, bg_data_uri=bg_photo
            )
        except Exception as e:
            print(f"Card render error (will fall back to TEXT-ONLY on FB): {e}")
            card_path = None

        # 2. Video sirf tab render karein jab YouTube ya Social Video ki zaroorat ho
        video_path = None
        if allow_youtube or use_video_for_social:
            video_path = await create_short_video(
                badge, headline, subtext, ticker_text,
                voice_script, lang, prefix, bg_data_uri=bg_photo
            )

        is_social_video = bool(use_video_for_social and video_path)
        social_media = video_path if is_social_video else card_path

        # 3. Har run par publish hone wale platforms (Video -> Image -> Text fallback)
        fb_ok = publish_facebook(
            caption, social_media,
            is_video=is_social_video, fallback_image_path=card_path
        )
        ig_ok = publish_instagram(
            caption, social_media,
            is_video=is_social_video, fallback_image_path=card_path
        )
        th_ok = publish_threads(
            caption, social_media,
            is_video=is_social_video, fallback_image_path=card_path
        )
        li_ok = publish_linkedin(linkedin_text)

        # 4. Quota-guarded platforms (per hour max 1 baar via history key)
        yt_ok = False
        if allow_youtube and video_path and not yt_published_any:
            yt_ok = publish_youtube_short(
                video_path,
                pack.get("yt_title") or fallback_plan[lang]["yt_title"],
                caption,
                tags=pack.get("yt_tags") or fallback_plan[lang]["yt_tags"],
            )
            if yt_ok:
                yt_published_any = True

        x_ok = False
        if allow_x and not x_published_any:
            x_ok = publish_x(
                pack.get("x_post") or fallback_plan[lang]["x_post"],
                image_path=card_path,
            )
            if x_ok:
                x_published_any = True

        if fb_ok or ig_ok or th_ok or li_ok or yt_ok or x_ok:
            any_published = True

    if any_published:
        history.append(news["id"])
        if yt_published_any and yt_hour_key not in history:
            history.append(yt_hour_key)
        if x_published_any and x_hour_key not in history:
            history.append(x_hour_key)
        save_history(history)
    else:
        print("WARNING: No platform succeeded — history not updated so next run can retry.")

    print(
        f"Autonomous run complete | IST={ist_hour:02d}:{ist_minute:02d} "
        f"| Slot={slot_index} | Category={category} | Langs={languages_to_publish} "
        f"| PublishedAny={any_published}"
    )


if __name__ == "__main__":
    asyncio.run(run_clone())
