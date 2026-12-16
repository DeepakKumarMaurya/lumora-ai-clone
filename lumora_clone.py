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
HTTPS = "https" + "://"

HISTORY_FILE = "posted_history.json"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-3.1-flash-lite"

# Har international slot mein alternating 'en' / 'hi'.
# Dono ek saath post karni hon toh ise True kar dein.
BILINGUAL_INTERNATIONAL = False

# High-Share Priority Rotation:
# Har 6 news posts mein: 2 Sarkari Yojana/Jobs, 2 Local District Alerts, 1 Trending, 1 International
CATEGORY_ROTATION = [
    "yojana_jobs",
    "local_alerts",
    "trending",
    "yojana_jobs",
    "local_alerts",
    "international",
]

# Shaam ko (7:00 PM - 9:59 PM IST) roz 1 Philosophy + Human Psychology poster chalega
EVENING_PHILOSOPHY_HOURS_IST = {19, 20, 21}

# Har category ka alag visual colour theme
CATEGORY_THEMES = {
    "yojana_jobs": {
        "accent": "#16A34A",
        "accent_dark": "#15803D",
        "secondary": "#FACC15",
        "bg_tint": "rgba(5, 22, 14, 0.88)",
        "card_bg": "rgba(8, 34, 22, 0.84)",
        "gradient": "radial-gradient(circle at top right, #0B3B24, #020D08 72%)",
    },
    "local_alerts": {
        "accent": "#EA580C",
        "accent_dark": "#C2410C",
        "secondary": "#FDE047",
        "bg_tint": "rgba(24, 12, 5, 0.88)",
        "card_bg": "rgba(36, 18, 8, 0.84)",
        "gradient": "radial-gradient(circle at top right, #431D07, #0C0602 72%)",
    },
    "trending": {
        "accent": "#EF4444",
        "accent_dark": "#B91C1C",
        "secondary": "#FACC15",
        "bg_tint": "rgba(18, 6, 12, 0.88)",
        "card_bg": "rgba(24, 10, 16, 0.82)",
        "gradient": "radial-gradient(circle at top right, #3B0D18, #090306 72%)",
    },
    "international": {
        "accent": "#0EA5E9",
        "accent_dark": "#0369A1",
        "secondary": "#38BDF8",
        "bg_tint": "rgba(4, 14, 34, 0.88)",
        "card_bg": "rgba(8, 22, 48, 0.82)",
        "gradient": "radial-gradient(circle at top right, #0C2D57, #020817 72%)",
    },
    "shahar": {
        "accent": "#F59E0B",
        "accent_dark": "#B45309",
        "secondary": "#FDE68A",
        "bg_tint": "rgba(20, 15, 7, 0.88)",
        "card_bg": "rgba(30, 22, 10, 0.82)",
        "gradient": "radial-gradient(circle at top right, #3D2808, #0A0804 72%)",
    },
    "gaon": {
        "accent": "#10B981",
        "accent_dark": "#047857",
        "secondary": "#FBBF24",
        "bg_tint": "rgba(5, 22, 17, 0.88)",
        "card_bg": "rgba(8, 32, 25, 0.82)",
        "gradient": "radial-gradient(circle at top right, #0A3829, #020D0A 72%)",
    },
    "philosophy": {
        "accent": "#D4AF37",
        "accent_dark": "#927015",
        "secondary": "#E9D5FF",
        "bg_tint": "rgba(13, 9, 28, 0.88)",
        "card_bg": "rgba(22, 16, 46, 0.84)",
        "gradient": "radial-gradient(circle at top right, #26184D, #070412 75%)",
    },
}

# 4 alag poster layouts jo har post par rotate honge
NEWS_LAYOUT_STYLES = [
    "classic_breaking",
    "split_magazine",
    "glass_center",
    "headline_banner",
]

# Har caption ke end mein comments badhane wale rotating questions
COMMENT_TRIGGERS = {
    "yojana_jobs": [
        "👇 क्या आपको या आपके परिवार को इस योजना/भर्ती का लाभ मिला है? कमेंट में बताएं!",
        "👇 आप किस सरकारी योजना या परीक्षा की अगली अपडेट चाहते हैं? नीचे लिखें!",
        "👇 क्या यह फैसला छात्रों और आम परिवारों के हित में है? अपनी राय दें!",
    ],
    "local_alerts": [
        "👇 आपके जिले या इलाके में अभी क्या हाल है? कमेंट में शहर का नाम लिखें!",
        "👇 क्या आपके क्षेत्र में भी ऐसा असर या बदलाव दिख रहा है? नीचे बताएं!",
        "👇 इस ज़रूरी अपडेट को अपने इलाके के ग्रुप में शेयर करें — आपकी इस पर क्या राय है?",
    ],
    "gaon": [
        "👇 आपके गाँव या क्षेत्र में अभी क्या स्थिति है? कमेंट में ज़रूर लिखें!",
        "👇 क्या किसान और ग्रामीण परिवारों के लिए यह कदम सही है? अपनी राय दें!",
    ],
    "shahar": [
        "👇 आपके शहर में अभी क्या हालात हैं? कमेंट में शहर का नाम लिखें!",
        "👇 क्या आप इस बदलाव से सहमत हैं? अपनी राय कमेंट में बताएं!",
    ],
    "trending": [
        "👇 क्या आप इस बात से सहमत हैं — हाँ या नहीं? कमेंट में बताएं!",
        "👇 इस मुद्दे पर आपकी क्या राय है? नीचे कमेंट ज़रूर करें!",
        "👇 अगर आप इस जगह होते तो क्या फैसला लेते? कमेंट में लिखें!",
    ],
    "philosophy": [
        "👇 क्या आपने भी जीवन में कभी ऐसा महसूस किया है? 'हाँ' लिखकर बताएं!",
        "👇 आज की इस बात में सबसे ज़रूरी सीख आपको क्या लगी? कमेंट में साझा करें!",
        "👇 इस पोस्ट को उस एक दोस्त के साथ शेयर करें जिसे आज इसकी ज़रूरत है — आपकी क्या राय है?",
    ],
    "international_en": [
        "👇 Do you agree with this move? Share your thoughts in the comments!",
        "👇 How do you think this will impact India and the world? Comment below!",
    ],
}

FEED_POOLS = {
    "yojana_jobs": [
        f"{HTTPS}news.google.com/rss/search?q=Sarkari+Yojana+OR+PM+Kisan+OR+Awas+Yojana+OR+Ration+Card+update&hl=hi&gl=IN&ceid=IN:hi",
        f"{HTTPS}news.google.com/rss/search?q=Sarkari+Naukri+OR+Vacancy+OR+Admit+Card+OR+Board+Result+India&hl=hi&gl=IN&ceid=IN:hi",
    ],
    "local_alerts": [
        f"{HTTPS}news.google.com/rss/search?q=Mirzapur+OR+Sonbhadra+OR+Varanasi+OR+Prayagraj+OR+Bhilwara+news&hl=hi&gl=IN&ceid=IN:hi",
        f"{HTTPS}news.google.com/rss/search?q=UP+news+OR+Rajasthan+news+OR+Mausam+alert+OR+Kisan+samachar&hl=hi&gl=IN&ceid=IN:hi",
    ],
    "gaon": [
        f"{HTTPS}news.google.com/rss/search?q=Gram+Panchayat+OR+Kisan+OR+Gaon+OR+Tehsil+news+India&hl=hi&gl=IN&ceid=IN:hi",
    ],
    "shahar": [
        f"{HTTPS}news.google.com/rss/search?q=Uttar+Pradesh+OR+Rajasthan+OR+Delhi+OR+Mumbai+city+news&hl=hi&gl=IN&ceid=IN:hi",
    ],
    "trending": [
        f"{HTTPS}trends.google.com/trending/rss?geo=IN",
        f"{HTTPS}news.google.com/rss?hl=hi&gl=IN&ceid=IN:hi",
        f"{HTTPS}news.google.com/rss/headlines/section/topic/NATION?hl=hi&gl=IN&ceid=IN:hi",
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
    return ist_hour * 2 + (1 if ist_minute >= 30 else 0)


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


def resolve_category(requested_category, ist_now, history):
    if requested_category and requested_category != "auto":
        return requested_category.strip().lower(), None

    # Shaam ko (7 PM - 9:59 PM IST) roz 1 baar Philosophy + Human Psychology poster
    today_str = ist_now.strftime("%Y-%m-%d")
    phil_key = f"phil_{today_str}"
    if ist_now.hour in EVENING_PHILOSOPHY_HOURS_IST and phil_key not in history:
        return "philosophy", None

    # Index-based round-robin rotation taaki duplicate category weights sahi sequence mein chalen
    last_rot_idx = None
    for item in reversed(history):
        if isinstance(item, str) and item.startswith("rot_"):
            try:
                last_rot_idx = int(item[4:])
                break
            except ValueError:
                pass

    if last_rot_idx is not None:
        next_idx = (last_rot_idx + 1) % len(CATEGORY_ROTATION)
        return CATEGORY_ROTATION[next_idx], next_idx

    slot_index = get_slot_index(ist_now.hour, ist_now.minute)
    next_idx = slot_index % len(CATEGORY_ROTATION)
    return CATEGORY_ROTATION[next_idx], next_idx


def ensure_comment_trigger(caption, category, lang, variant_index=0):
    text = (caption or "").strip()
    parts = text.split("\n#")
    body = parts[0].strip()
    tags = ("\n#" + "\n#".join(parts[1:])) if len(parts) > 1 else ""

    # Agar caption mein pehle se koi sawaal (?) maujood hai toh dobara mat jodein
    if "?" in body or "؟" in body:
        return text

    pool_key = category if lang == "hi" else "international_en"
    pool = COMMENT_TRIGGERS.get(pool_key, COMMENT_TRIGGERS["trending"])
    question = pool[variant_index % len(pool)]
    return f"{body}\n\n{question}{tags}".strip()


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
    unique_order = list(dict.fromkeys([category] + CATEGORY_ROTATION))
    candidates = []
    chosen_category = category

    for cat in unique_order:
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

    focus_hint = ""
    if chosen_category == "yojana_jobs":
        focus_hint = "Prioritize actionable Sarkari Yojana benefits, PM Kisan/Awas/Ration updates, Sarkari Naukri vacancies, Admit Cards, or Exam Results that people immediately share on WhatsApp."
    elif chosen_category == "local_alerts":
        focus_hint = "Prioritize urgent local district alerts, weather warnings, electricity/road/administration notices, or farmer alerts affecting everyday families."

    numbered_list = "\n".join(f"{i}. {c['title']}" for i, c in enumerate(candidates))
    prompt = f"""
    You are the chief news editor of Lumora News. Current slot category: {chosen_category}.
    {focus_hint}
    From the list below, select the SINGLE news headline that has the highest public utility, shareability on WhatsApp, mass impact, or curiosity for Indian audiences.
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


def fetch_background_photo(keyword, orientation="portrait", pick_index=0):
    api_key = os.environ.get("PEXELS_API_KEY")
    if not (api_key and keyword):
        return None
    try:
        res = requests.get(
            f"{HTTPS}api.pexels.com/v1/search",
            headers={"Authorization": api_key},
            params={"query": keyword, "orientation": orientation, "per_page": 5},
            timeout=15,
        )
        res.raise_for_status()
        photos = res.json().get("photos", [])
        if not photos:
            return None
        chosen = photos[pick_index % len(photos)]
        img_url = chosen["src"].get("large2x") or chosen["src"].get("original")
        img_res = requests.get(img_url, timeout=20)
        img_res.raise_for_status()
        encoded = base64.b64encode(img_res.content).decode("utf-8")
        return f"data:image/jpeg;base64,{encoded}"
    except Exception as e:
        print(f"Pexels photo fallback: {e}")
        return None


# ==========================================
# 4. PHILOSOPHY + AI EDITOR & FALLBACK PLAN
# ==========================================
PHILOSOPHY_TOPICS = [
    "Overthinking aur man ki shanti (Stoicism & Indian wisdom)",
    "Logon ki expectations aur self-worth ki human psychology",
    "Chhoti daily habits jo insaan ka future badalti hain",
    "Gusse aur react karne ke bajay respond karne ki psychology",
    "Comparison trap aur khud ki raah par chalne ka sahas",
    "Silence, solitude aur mental clarity ki taqat",
    "Dar (fear of failure) aur action lene ki human psychology",
]


def build_philosophy_fallback(ist_now):
    quote = "जो चीज़ें आपके नियंत्रण में नहीं हैं, उन पर ऊर्जा खर्च करना ही मानसिक थकान की सबसे बड़ी वजह है।"
    psych = "मनोविज्ञान कहता है कि हमारा दिमाग अनिश्चितता को खतरे की तरह देखता है, इसलिए वह भविष्य की कल्पना करके खुद को व्यस्त रखता है — जबकि शांति सिर्फ वर्तमान के एक छोटे कदम से आती है।"
    caption = (
        f"✨ संध्या चिंतन\n\n“{quote}”\n\n"
        f"🧠 मानव मनोविज्ञान: {psych}\n\n"
        f"👇 क्या आपने भी जीवन में कभी ऐसा महसूस किया है? कमेंट में बताएं!\n"
        f"#LumoraNews #HindiQuotes #HumanPsychology #LifePhilosophy #Mindset"
    )
    return {
        "recommended_format": "IMAGE",
        "photo_keyword": "calm evening sunset solitary mountain",
        "hi": {
            "badge": "संध्या चिंतन  •  दर्शन",
            "card_headline": quote,
            "card_subtext": psych,
            "psychology_note": psych,
            "ticker_text": f"संध्या चिंतन: {quote}",
            "social_caption": caption,
            "linkedin_post": f"{quote}\n\n{psych}\n\n#LumoraNews #Leadership #Psychology #Mindset",
            "x_post": f"“{quote[:160]}” #LumoraNews #Philosophy",
            "yt_title": "मन को शांत रखने का गहरा मनोविज्ञान #shorts",
            "yt_tags": ["LumoraNews", "HumanPsychology", "HindiMotivation", "Philosophy", "Shorts"],
            "voice_script": f"नमस्कार, ल्युमोरा संध्या चिंतन में आपका स्वागत है। {quote} {psych}",
        },
        "en": None,
    }


def generate_philosophy_plan(ist_now):
    topic = PHILOSOPHY_TOPICS[ist_now.toordinal() % len(PHILOSOPHY_TOPICS)]
    prompt = f"""
    You are the thoughtful evening editor of 'Lumora News'.
    Create a deep, relatable Evening Philosophy & Human Psychology post in natural, modern Hindi (Devanagari script).
    Today's reflection theme: {topic}

    Rules:
    - Avoid cliché WhatsApp forwards; write something genuinely insightful, grounded, and memorable that people save and share on WhatsApp.
    - 'card_headline': 12-18 words poetic yet crystal-clear philosophical truth in Hindi.
    - 'psychology_note' and 'card_subtext': 20-28 words crisp Human Psychology explanation (1-2 lines) explaining why the human mind behaves this way and how to handle it.
    - End 'social_caption' with a warm 1-line question asking viewers to share their experience in comments, followed by 5 hashtags including #LumoraNews #HumanPsychology.

    Return ONLY valid JSON:
    {{
      "recommended_format": "IMAGE",
      "photo_keyword": "2-3 simple English words for a calm, moody, aesthetic Pexels background (e.g., moody sunset ocean, solitary person library, misty forest sunrise, starry night silhouette)",
      "hi": {{
        "badge": "संध्या चिंतन  •  दर्शन",
        "card_headline": "12-18 words deep philosophical line in Devanagari Hindi",
        "card_subtext": "20-28 words human psychology insight (1-2 lines) in Devanagari Hindi",
        "psychology_note": "Same 20-28 words human psychology insight in Devanagari Hindi",
        "ticker_text": "15-20 words calm evening thought in Devanagari Hindi",
        "social_caption": "Warm Hindi caption with the quote, 1-2 line psychology takeaway, 1 comment-trigger question, and 5 hashtags including #LumoraNews #HumanPsychology",
        "linkedin_post": "Thoughtful Hindi reflection for professionals with 3 hashtags including #LumoraNews",
        "x_post": "Crisp Hindi philosophical quote under 230 characters with #LumoraNews",
        "yt_title": "Catchy Hindi psychology/philosophy Shorts title under 65 chars ending with #shorts",
        "yt_tags": ["LumoraNews", "HumanPsychology", "HindiPhilosophy", "Mindset", "Shorts"],
        "voice_script": "25-32 seconds calm, warm Hindi voiceover script (no emojis, no hashtags)"
      }},
      "en": null
    }}
    """
    return call_gemini_json(prompt, timeout=40)


def build_fallback_plan(news, include_psych=False):
    title = strip_html(news.get("title", "ताज़ा अपडेट"))[:120]
    summary = strip_html(news.get("summary", title))[:180] or title
    psych_hi = (
        "बड़ी खबरों के समय इंसान का दिमाग तुरंत निष्कर्ष पर पहुंचना चाहता है, इसलिए तथ्यों की पुष्टि के बाद ही राय बनाना समझदारी है।"
        if include_psych else ""
    )
    psych_en = (
        "During fast-moving news, the human brain seeks instant certainty—pausing to verify facts prevents emotional bias."
        if include_psych else ""
    )

    badge_map = {
        "yojana_jobs": "सरकारी योजना / जॉब्स",
        "local_alerts": "ज़िला अलर्ट",
        "international": "अंतरराष्ट्रीय",
    }
    badge_hi = badge_map.get(news["category"], "बड़ी खबर")

    caption_hi = f"{title}\n\n{summary}"
    if psych_hi:
        caption_hi += f"\n\n🧠 मानव मनोविज्ञान: {psych_hi}"
    caption_hi += "\n\n#LumoraNews #HindiNews #BreakingNews #IndiaNews"

    caption_en = f"{title}\n\n{summary}"
    if psych_en:
        caption_en += f"\n\n🧠 Mind Note: {psych_en}"
    caption_en += "\n\n#LumoraNews #WorldNews #BreakingNews #GlobalUpdates"

    return {
        "recommended_format": "IMAGE",
        "photo_keyword": "breaking news india",
        "hi": {
            "badge": badge_hi,
            "card_headline": title,
            "card_subtext": summary,
            "psychology_note": psych_hi,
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
            "psychology_note": psych_en,
            "ticker_text": title,
            "social_caption": caption_en,
            "linkedin_post": f"{title}\n\n{summary}\n#LumoraNews #WorldNews",
            "x_post": f"{title[:200]} #LumoraNews #WorldNews",
            "yt_title": f"{title[:60]} #shorts",
            "yt_tags": ["LumoraNews", "WorldNews", "Shorts"],
            "voice_script": f"Hello, this is Lumora News. Top update: {title}",
        },
    }


def ai_editor_plan(news, include_psych=False):
    if news["category"] == "international":
        lang_rule = (
            "This is International news. Generate complete content in BOTH "
            "'en' (clear global news English) and 'hi' (natural Hindi in Devanagari script)."
        )
    else:
        lang_rule = (
            "This is Indian Utility / Local Alert / National news. Generate complete content ONLY in "
            "'hi' (natural Hindi in Devanagari script). Set 'en' strictly to null."
        )

    if include_psych:
        psych_rule = (
            "IMPORTANT: Also include 'psychology_note' — a crisp 1-2 line (15-22 words) "
            "Human Psychology insight connected to how people react to or think about this topic. "
            "Include that 1-2 line insight naturally inside 'social_caption' as well."
        )
    else:
        psych_rule = "Set 'psychology_note' to empty string \"\"."

    prompt = f"""
    You are the autonomous Chief Editor and Social Media Manager of 'Lumora News'.
    News Category: {news['category']}
    Headline: {news['title']}
    Details: {news['summary']}

    Language Rule: {lang_rule}
    Psychology Rule: {psych_rule}
    Comment Engagement Rule: In 'social_caption', ALWAYS include a short, natural 1-line question asking viewers for their opinion or local update (e.g., "आपके इलाके में क्या हाल है?" or "क्या आप इस फैसले से सहमत हैं?") right before the hashtags.
    Format Decision: Decide whether social feeds (FB/IG) should get a 'VIDEO' (major breaking, high-utility scheme/alert, or explainer news) or 'IMAGE' (quick news update).

    Return ONLY valid JSON with this exact schema:
    {{
      "recommended_format": "VIDEO" or "IMAGE",
      "photo_keyword": "2-3 simple English words to find a relevant stock photo on Pexels (e.g., indian farmer field, government office india, students exam india, city weather rain)",
      "hi": {{
        "badge": "सरकारी योजना" or "जॉब्स / रिजल्ट" or "ज़रूरी अलर्ट" or "ब्रेकिंग न्यूज़" or "अंतरराष्ट्रीय",
        "card_headline": "8-12 words punchy headline in Devanagari Hindi",
        "card_subtext": "20-25 words crisp summary in Devanagari Hindi",
        "psychology_note": "1-2 line human psychology insight in Devanagari Hindi or empty string",
        "ticker_text": "15-20 words single-line breaking ticker in Devanagari Hindi",
        "social_caption": "Engaging Hindi caption for Instagram & Facebook ending with a 1-line comment-trigger question and 5 relevant hashtags including #LumoraNews",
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
# 5. MEDIA STUDIO (5 POSTER STYLES + MOTION VIDEO)
# ==========================================
async def render_graphic(
    badge,
    headline,
    subtext,
    lang,
    output_path,
    vertical_video=False,
    bg_data_uri=None,
    category="trending",
    layout_style="classic_breaking",
    psychology_note="",
):
    width = 1080
    height = 1920 if vertical_video else 1350
    theme = CATEGORY_THEMES.get(category, CATEGORY_THEMES["trending"])
    accent = theme["accent"]
    secondary = theme["secondary"]
    card_bg = theme["card_bg"]

    if category == "philosophy":
        footer_text = "ल्युमोरा संध्या चिंतन  •  दर्शन और मनोविज्ञान"
        brand_sub = "CHINTAN"
    elif lang == "hi":
        footer_text = "ल्युमोरा न्यूज़  •  तेज़ और सटीक खबरें"
        brand_sub = "NEWS"
    else:
        footer_text = "LUMORA NEWS  •  VERIFIED GLOBAL UPDATES"
        brand_sub = "NEWS"

    font_family = "'Noto Sans Devanagari', sans-serif" if lang == "hi" else "'DejaVu Sans', sans-serif"

    safe_badge = html_lib.escape(str(badge or ""))
    safe_headline = html_lib.escape(str(headline or ""))
    safe_subtext = html_lib.escape(str(subtext or ""))
    safe_psych = html_lib.escape(str(psychology_note or "").strip())

    psych_label = "मानव मनोविज्ञान:" if lang == "hi" else "MIND NOTE:"
    psych_html = (
        f'<div class="psych-box"><strong>{psych_label}</strong> {safe_psych}</div>'
        if safe_psych and category != "philosophy"
        else ""
    )

    ticker_bar_html = (
        f'<div class="ticker-bar" style="background:{accent}; border-top:4px solid {secondary}; border-bottom:4px solid {secondary};"></div>'
        if vertical_video
        else ""
    )
    bottom_padding = "240px" if vertical_video else "64px"
    footer_pos = f"position: {'absolute' if vertical_video else 'static'}; bottom: 28px; left: 68px; right: 68px;"

    # 1. DEDICATED PHILOSOPHY + HUMAN PSYCHOLOGY POSTER
    if category == "philosophy" or layout_style == "philosophy_card":
        bg_css = (
            f"linear-gradient(180deg, rgba(8,5,20,0.80) 0%, rgba(12,8,30,0.72) 45%, rgba(6,4,16,0.95) 100%), "
            f"url('{bg_data_uri}') center/cover no-repeat"
            if bg_data_uri
            else theme["gradient"]
        )
        html_content = f"""
        <html><head><meta charset="utf-8" />
        <style>
          html, body, div, span {{ box-sizing: border-box; margin: 0; padding: 0; }}
          body {{
            position: relative; width: {width}px; height: {height}px;
            background: {bg_css}; color: #F8FAFC; font-family: {font_family};
            display: flex; flex-direction: column; justify-content: space-between;
            padding: 68px 68px {bottom_padding} 68px;
          }}
          .topbar {{
            display: flex; justify-content: space-between; align-items: center;
            border-bottom: 2px solid rgba(212, 175, 55, 0.45); padding-bottom: 24px;
          }}
          .brand {{ font-size: 42px; font-weight: 900; letter-spacing: 2px; }}
          .brand span {{ color: {accent}; }}
          .badge {{
            background: rgba(212, 175, 55, 0.16); border: 2px solid {accent};
            color: {secondary}; padding: 12px 26px; border-radius: 999px;
            font-size: 28px; font-weight: 700;
          }}
          .center-wrap {{
            margin: auto 0; text-align: center; padding: 36px 24px;
          }}
          .quote-mark {{
            font-size: 110px; line-height: 0.7; color: {accent}; opacity: 0.85; margin-bottom: 18px;
          }}
          .quote-text {{
            font-size: {'64px' if vertical_video else '56px'};
            font-weight: 800; line-height: 1.38; color: #FFFFFF;
            text-shadow: 0 4px 20px rgba(0,0,0,0.75); margin-bottom: 42px;
          }}
          .divider {{
            width: 140px; height: 4px; background: {accent}; margin: 0 auto 38px auto; border-radius: 4px;
          }}
          .psych-card {{
            background: rgba(22, 16, 46, 0.84); border: 2px solid rgba(212, 175, 55, 0.45);
            border-radius: 20px; padding: 28px 34px; text-align: left;
          }}
          .psych-title {{
            color: {accent}; font-size: 26px; font-weight: 800; letter-spacing: 1px; margin-bottom: 10px;
          }}
          .psych-body {{
            font-size: {'36px' if vertical_video else '32px'}; line-height: 1.5; color: #E2E8F0;
          }}
          .footer {{
            {footer_pos}
            border-top: 2px solid rgba(212, 175, 55, 0.3); padding-top: 20px;
            font-size: 28px; color: #CBD5E1; display: flex; justify-content: space-between;
          }}
        </style></head>
        <body>
          <div class="topbar">
            <div class="brand">LUMORA <span>{brand_sub}</span></div>
            <div class="badge">{safe_badge}</div>
          </div>
          <div class="center-wrap">
            <div class="quote-mark">“</div>
            <div class="quote-text">{safe_headline}</div>
            <div class="divider"></div>
            <div class="psych-card">
              <div class="psych-title">मानव मनोविज्ञान  •  HUMAN PSYCHOLOGY</div>
              <div class="psych-body">{safe_subtext}</div>
            </div>
          </div>
          {ticker_bar_html}
          <div class="footer"><div>{footer_text}</div><div>@LumoraNews</div></div>
        </body></html>
        """

    # 2. SPLIT MAGAZINE LAYOUT (Top clean photo + Bottom editorial card)
    elif layout_style == "split_magazine":
        photo_height = 760 if vertical_video else 540
        top_bg = (
            f"url('{bg_data_uri}') center/cover no-repeat"
            if bg_data_uri
            else theme["gradient"]
        )
        html_content = f"""
        <html><head><meta charset="utf-8" />
        <style>
          html, body, div, span {{ box-sizing: border-box; margin: 0; padding: 0; }}
          body {{
            position: relative; width: {width}px; height: {height}px;
            background: #070B14; color: #F8FAFC; font-family: {font_family};
            display: flex; flex-direction: column;
          }}
          .hero-photo {{
            position: relative; width: 1080px; height: {photo_height}px;
            background: {top_bg}; border-bottom: 8px solid {accent};
            padding: 48px 64px; display: flex; flex-direction: column; justify-content: space-between;
          }}
          .hero-shade {{
            position: absolute; inset: 0;
            background: linear-gradient(180deg, rgba(2,6,23,0.68) 0%, rgba(2,6,23,0.10) 55%, rgba(2,6,23,0.75) 100%);
          }}
          .topbar {{
            position: relative; z-index: 2; display: flex; justify-content: space-between; align-items: center;
          }}
          .brand {{ font-size: 42px; font-weight: 900; letter-spacing: 2px; text-shadow: 0 2px 10px rgba(0,0,0,0.8); }}
          .brand span {{ color: {accent}; }}
          .badge {{
            position: relative; z-index: 2; align-self: flex-start;
            background: {accent}; color: #FFFFFF; padding: 12px 26px;
            border-radius: 8px; font-size: 30px; font-weight: 800;
          }}
          .panel {{
            flex: 1; background: {theme['gradient']};
            padding: 44px 68px {bottom_padding} 68px;
            display: flex; flex-direction: column; justify-content: space-between;
          }}
          .headline {{
            font-size: {'64px' if vertical_video else '56px'};
            font-weight: 900; line-height: 1.28; color: #FFFFFF; margin-bottom: 24px;
          }}
          .subtext {{
            font-size: {'36px' if vertical_video else '32px'};
            line-height: 1.46; color: #E2E8F0;
            border-left: 6px solid {secondary}; padding-left: 22px;
          }}
          .psych-box {{
            margin-top: 20px; background: rgba(255,255,255,0.08);
            border-radius: 12px; padding: 16px 22px; font-size: 28px; color: {secondary}; line-height: 1.4;
          }}
          .footer {{
            {footer_pos}
            border-top: 2px solid rgba(148,163,184,0.28); padding-top: 18px;
            font-size: 28px; color: #CBD5E1; display: flex; justify-content: space-between;
          }}
        </style></head>
        <body>
          <div class="hero-photo">
            <div class="hero-shade"></div>
            <div class="topbar"><div class="brand">LUMORA <span>{brand_sub}</span></div></div>
            <div class="badge">{safe_badge}</div>
          </div>
          <div class="panel">
            <div>
              <div class="headline">{safe_headline}</div>
              <div class="subtext">{safe_subtext}</div>
              {psych_html}
            </div>
            <div class="footer"><div>{footer_text}</div><div>@LumoraNews</div></div>
          </div>
          {ticker_bar_html}
        </body></html>
        """

    # 3. FROSTED GLASS CENTER CARD LAYOUT
    elif layout_style == "glass_center":
        bg_css = (
            f"linear-gradient(180deg, rgba(2,6,23,0.62) 0%, rgba(2,6,23,0.78) 100%), "
            f"url('{bg_data_uri}') center/cover no-repeat"
            if bg_data_uri
            else theme["gradient"]
        )
        html_content = f"""
        <html><head><meta charset="utf-8" />
        <style>
          html, body, div, span {{ box-sizing: border-box; margin: 0; padding: 0; }}
          body {{
            position: relative; width: {width}px; height: {height}px;
            background: {bg_css}; color: #F8FAFC; font-family: {font_family};
            display: flex; flex-direction: column; justify-content: space-between;
            padding: 64px 64px {bottom_padding} 64px;
          }}
          .topbar {{ display: flex; justify-content: space-between; align-items: center; }}
          .brand {{ font-size: 44px; font-weight: 900; letter-spacing: 2px; }}
          .brand span {{ color: {accent}; }}
          .glass-card {{
            margin: auto 0; background: {card_bg};
            border: 2px solid rgba(255,255,255,0.18);
            border-top: 12px solid {accent};
            border-radius: 28px; padding: 48px 46px;
            box-shadow: 0 24px 60px rgba(0,0,0,0.65);
          }}
          .badge {{
            display: inline-block; background: {accent}; color: #FFFFFF;
            padding: 10px 24px; border-radius: 8px; font-size: 28px; font-weight: 800; margin-bottom: 26px;
          }}
          .headline {{
            font-size: {'66px' if vertical_video else '58px'};
            font-weight: 900; line-height: 1.28; color: #FFFFFF; margin-bottom: 28px;
          }}
          .subtext {{
            font-size: {'37px' if vertical_video else '33px'};
            line-height: 1.48; color: #E2E8F0;
          }}
          .psych-box {{
            margin-top: 24px; border-top: 1px solid rgba(255,255,255,0.2);
            padding-top: 18px; font-size: 28px; color: {secondary}; line-height: 1.42;
          }}
          .footer {{
            {footer_pos}
            border-top: 2px solid rgba(148,163,184,0.35); padding-top: 20px;
            font-size: 28px; color: #CBD5E1; display: flex; justify-content: space-between;
          }}
        </style></head>
        <body>
          <div class="topbar">
            <div class="brand">LUMORA <span>{brand_sub}</span></div>
            <div style="color:{secondary}; font-weight:800; font-size:28px;">LIVE UPDATE</div>
          </div>
          <div class="glass-card">
            <div class="badge">{safe_badge}</div>
            <div class="headline">{safe_headline}</div>
            <div class="subtext">{safe_subtext}</div>
            {psych_html}
          </div>
          {ticker_bar_html}
          <div class="footer"><div>{footer_text}</div><div>@LumoraNews</div></div>
        </body></html>
        """

    # 4. BOLD HEADLINE BANNER LAYOUT
    elif layout_style == "headline_banner":
        bg_css = (
            f"linear-gradient(180deg, rgba(2,6,23,0.85) 0%, rgba(2,6,23,0.40) 35%, rgba(2,6,23,0.95) 74%, rgba(2,6,23,0.99) 100%), "
            f"url('{bg_data_uri}') center/cover no-repeat"
            if bg_data_uri
            else theme["gradient"]
        )
        html_content = f"""
        <html><head><meta charset="utf-8" />
        <style>
          html, body, div, span {{ box-sizing: border-box; margin: 0; padding: 0; }}
          body {{
            position: relative; width: {width}px; height: {height}px;
            background: {bg_css}; color: #F8FAFC; font-family: {font_family};
            display: flex; flex-direction: column; justify-content: space-between;
            padding: 64px 68px {bottom_padding} 68px;
          }}
          .topbar {{
            display: flex; justify-content: space-between; align-items: center;
            background: rgba(15,23,42,0.80); padding: 18px 28px; border-radius: 14px;
            border-left: 10px solid {accent};
          }}
          .brand {{ font-size: 42px; font-weight: 900; letter-spacing: 2px; }}
          .brand span {{ color: {accent}; }}
          .badge {{
            background: {secondary}; color: #090D16; padding: 10px 22px;
            border-radius: 8px; font-size: 28px; font-weight: 900;
          }}
          .content {{ margin-top: auto; margin-bottom: 24px; }}
          .accent-pill {{
            width: 110px; height: 10px; background: {accent}; border-radius: 6px; margin-bottom: 22px;
          }}
          .headline {{
            font-size: {'70px' if vertical_video else '62px'};
            font-weight: 900; line-height: 1.26; color: #FFFFFF;
            text-shadow: 0 4px 18px rgba(0,0,0,0.9); margin-bottom: 28px;
          }}
          .subtext {{
            font-size: {'38px' if vertical_video else '34px'};
            line-height: 1.46; color: #F1F5F9;
            background: {card_bg}; border-top: 4px solid {accent};
            padding: 24px 28px; border-radius: 14px;
          }}
          .psych-box {{
            margin-top: 18px; background: rgba(15,23,42,0.88);
            border-left: 6px solid {secondary}; padding: 16px 22px;
            font-size: 28px; color: {secondary}; line-height: 1.4; border-radius: 0 10px 10px 0;
          }}
          .footer {{
            {footer_pos}
            border-top: 2px solid rgba(148,163,184,0.35); padding-top: 20px;
            font-size: 28px; color: #CBD5E1; display: flex; justify-content: space-between;
          }}
        </style></head>
        <body>
          <div class="topbar">
            <div class="brand">LUMORA <span>{brand_sub}</span></div>
            <div class="badge">{safe_badge}</div>
          </div>
          <div class="content">
            <div class="accent-pill"></div>
            <div class="headline">{safe_headline}</div>
            <div class="subtext">{safe_subtext}</div>
            {psych_html}
          </div>
          {ticker_bar_html}
          <div class="footer"><div>{footer_text}</div><div>@LumoraNews</div></div>
        </body></html>
        """

    # 5. CLASSIC TV BREAKING OVERLAY (Default)
    else:
        bg_css = (
            f"linear-gradient(180deg, rgba(2,6,23,0.78) 0%, rgba(2,6,23,0.46) 38%, "
            f"rgba(2,6,23,0.92) 78%, rgba(2,6,23,0.98) 100%), "
            f"url('{bg_data_uri}') center/cover no-repeat"
            if bg_data_uri
            else theme["gradient"]
        )
        html_content = f"""
        <html><head><meta charset="utf-8" />
        <style>
          html, body, div, span {{ box-sizing: border-box; margin: 0; padding: 0; }}
          body {{
            position: relative; width: {width}px; height: {height}px;
            background: {bg_css}; color: #F8FAFC; font-family: {font_family};
            display: flex; flex-direction: column; justify-content: space-between;
            padding: 68px 68px {bottom_padding} 68px;
          }}
          .topbar {{
            display: flex; justify-content: space-between; align-items: center;
            border-bottom: 4px solid {accent}; padding-bottom: 24px;
          }}
          .brand {{ font-size: 46px; font-weight: 900; letter-spacing: 2px; color: #FFFFFF; }}
          .brand span {{ color: {accent}; }}
          .badge {{
            background: {accent}; color: #FFFFFF; padding: 14px 28px;
            border-radius: 10px; font-size: 32px; font-weight: 800;
          }}
          .content {{ margin-top: auto; margin-bottom: 32px; }}
          .headline {{
            font-size: {'72px' if vertical_video else '64px'};
            font-weight: 900; line-height: 1.28; margin-bottom: 30px;
            color: #FFFFFF; text-shadow: 0 4px 18px rgba(0,0,0,0.85);
          }}
          .subtext {{
            font-size: {'40px' if vertical_video else '36px'};
            line-height: 1.48; color: #E2E8F0;
            background: {card_bg};
            border-left: 8px solid {accent}; padding: 24px 28px; border-radius: 0 12px 12px 0;
          }}
          .psych-box {{
            margin-top: 18px; background: rgba(15,23,42,0.85);
            border-left: 6px solid {secondary}; padding: 16px 24px;
            font-size: 28px; color: {secondary}; line-height: 1.42; border-radius: 0 10px 10px 0;
          }}
          .footer {{
            {footer_pos}
            border-top: 2px solid rgba(148, 163, 184, 0.35); padding-top: 22px;
            font-size: 30px; color: #CBD5E1; display: flex; justify-content: space-between;
          }}
        </style></head>
        <body>
          <div class="topbar">
            <div class="brand">LUMORA <span>{brand_sub}</span></div>
            <div class="badge">{safe_badge}</div>
          </div>
          <div class="content">
            <div class="headline">{safe_headline}</div>
            <div class="subtext">{safe_subtext}</div>
            {psych_html}
          </div>
          {ticker_bar_html}
          <div class="footer"><div>{footer_text}</div><div>@LumoraNews</div></div>
        </body></html>
        """

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": width, "height": height})
        await page.set_content(html_content)
        await page.screenshot(path=output_path)
        await browser.close()


async def render_ticker_strip(ticker_text, lang, output_path, category="trending"):
    font_family = "'Noto Sans Devanagari', sans-serif" if lang == "hi" else "'DejaVu Sans', sans-serif"
    if category == "philosophy":
        prefix = "संध्या चिंतन  •  "
    elif lang == "hi":
        prefix = "ब्रेकिंग न्यूज़  •  "
    else:
        prefix = "BREAKING NEWS  •  "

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


async def generate_voice_safe(script, audio_path, lang="hi", voice_variant=0, calm_mode=False):
    clean_script = (script or "").strip()
    if not clean_script:
        return False

    if lang == "hi":
        pair = [("hi-IN-MadhurNeural", 2), ("hi-IN-SwaraNeural", 2)]
        voices = pair if voice_variant % 2 == 0 else list(reversed(pair))
    else:
        pair = [("en-IN-PrabhatNeural", 2), ("en-IN-NeerjaNeural", 2)]
        voices = pair if voice_variant % 2 == 0 else list(reversed(pair))

    rate = "-4%" if calm_mode else "+5%"

    for voice_name, attempts in voices:
        for attempt in range(1, attempts + 1):
            try:
                communicate = edge_tts.Communicate(clean_script, voice=voice_name, rate=rate)
                await communicate.save(audio_path)
                if os.path.exists(audio_path) and os.path.getsize(audio_path) > 500:
                    return True
            except Exception as e:
                print(f"edge_tts failed ({voice_name}, try {attempt}): {e}")
                await asyncio.sleep(3)

    try:
        from gtts import gTTS
        gTTS(text=clean_script, lang=lang).save(audio_path)
        if os.path.exists(audio_path) and os.path.getsize(audio_path) > 500:
            print("Voice generated via gTTS fallback.")
            return True
    except Exception as e:
        print(f"gTTS fallback failed: {e}")

    return False


async def create_short_video(
    badge,
    headline,
    subtext,
    ticker_text,
    script,
    lang,
    prefix,
    bg_data_uri=None,
    category="trending",
    layout_style="classic_breaking",
    psychology_note="",
    variant_index=0,
):
    frame_path = f"{prefix}_frame.png"
    ticker_path = f"{prefix}_ticker.png"
    audio_path = f"{prefix}_voice.mp3"
    video_path = f"{prefix}_short.mp4"

    try:
        await render_graphic(
            badge,
            headline,
            subtext,
            lang,
            frame_path,
            vertical_video=True,
            bg_data_uri=bg_data_uri,
            category=category,
            layout_style=layout_style,
            psychology_note=psychology_note,
        )
        await render_ticker_strip(ticker_text or headline, lang, ticker_path, category=category)

        voice_ok = await generate_voice_safe(
            script,
            audio_path,
            lang=lang,
            voice_variant=variant_index,
            calm_mode=(category == "philosophy"),
        )
        if not voice_ok:
            print("Video skipped: voiceover could not be generated (falling back to Image/Text).")
            return None

        if variant_index % 2 == 0:
            zoom_expr = "zoompan=z='min(zoom+0.00009,1.08)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1200:s=1080x1920:fps=30"
        else:
            zoom_expr = "zoompan=z='if(lte(zoom,1.0),1.08,max(1.001,zoom-0.00009))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1200:s=1080x1920:fps=30"

        ambient_src = (
            "sine=f=220:sample_rate=44100"
            if category == "philosophy"
            else "anoisesrc=color=pink:sample_rate=44100"
        )

        cmd_with_ambient = [
            "ffmpeg", "-y",
            "-i", frame_path,
            "-framerate", "30", "-loop", "1", "-i", ticker_path,
            "-i", audio_path,
            "-f", "lavfi", "-i", ambient_src,
            "-filter_complex",
            (
                f"[0:v]{zoom_expr}[bg];"
                f"[bg][1:v]overlay=x='W-mod(t*220,W+w)':y=1710[v];"
                f"[3:a]lowpass=f=320,volume=0.025[amb];"
                f"[2:a][amb]amix=inputs=2:duration=first:dropout_transition=2[a]"
            ),
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "veryfast",
            "-c:a", "aac", "-b:a", "64k",
            "-pix_fmt", "yuv420p", "-shortest",
            video_path,
        ]

        try:
            subprocess.run(cmd_with_ambient, check=True)
        except Exception as amb_err:
            print(f"Ambient mix fallback to voice-only video: {amb_err}")
            cmd_plain = [
                "ffmpeg", "-y",
                "-i", frame_path,
                "-framerate", "30", "-loop", "1", "-i", ticker_path,
                "-i", audio_path,
                "-filter_complex",
                f"[0:v]{zoom_expr}[bg];[bg][1:v]overlay=x='W-mod(t*220,W+w)':y=1710[v]",
                "-map", "[v]", "-map", "2:a",
                "-c:v", "libx264", "-preset", "veryfast",
                "-c:a", "aac", "-b:a", "64k",
                "-pix_fmt", "yuv420p", "-shortest",
                video_path,
            ]
            subprocess.run(cmd_plain, check=True)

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
        delete_from_cloudinary(public_id, resource_type=resource_type)


def publish_instagram(caption, media_path=None, is_video=False, fallback_image_path=None):
    ig_id = os.environ.get("IG_USER_ID")
    token = os.environ.get("FB_ACCESS_TOKEN")
    if not (ig_id and token):
        return False

    if is_video and media_path:
        if _ig_upload_and_publish(ig_id, token, caption, media_path, as_video=True):
            return True
        print("Instagram Reel failed — falling back to IMAGE.")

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

    if is_video and media_path:
        if _threads_publish_attempt(threads_user_id, token, caption, media_path, mode="VIDEO"):
            return True
        print("Threads video failed — falling back to IMAGE.")

    photo_path = fallback_image_path if is_video else (media_path or fallback_image_path)
    if photo_path and os.path.exists(photo_path):
        if _threads_publish_attempt(threads_user_id, token, caption, photo_path, mode="IMAGE"):
            return True
        print("Threads image failed — falling back to TEXT.")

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
                "categoryId": "25",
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
    today_str = ist_now.strftime("%Y-%m-%d")

    history = load_history()
    variant_index = len(history)

    requested = os.environ.get("NEWS_CATEGORY", "auto")
    category, rot_idx = resolve_category(requested, ist_now, history)

    news = None
    include_psych = False

    if category == "philosophy":
        print(f"Selected [philosophy] Evening Reflection | IST={ist_hour:02d}:{ist_minute:02d}")
        fallback_plan = build_philosophy_fallback(ist_now)
        try:
            plan = generate_philosophy_plan(ist_now)
            if not isinstance(plan, dict):
                raise ValueError("Philosophy plan was not a dict")
        except Exception as e:
            print(f"Philosophy generator fallback triggered: {e}")
            plan = fallback_plan
        layout_style = "philosophy_card"
    else:
        news = fetch_high_attention_news(category, history)
        if not news:
            print("No fresh news found across all categories.")
            return

        category = news["category"]
        # Har teesri news post par 1-2 line ki Human Psychology insight bhi judegi
        include_psych = (variant_index % 3 == 0)
        layout_style = NEWS_LAYOUT_STYLES[variant_index % len(NEWS_LAYOUT_STYLES)]
        print(
            f"Selected [{category}] news (layout={layout_style}, psych={include_psych}): {news['title']}"
        )

        fallback_plan = build_fallback_plan(news, include_psych=include_psych)
        try:
            plan = ai_editor_plan(news, include_psych=include_psych)
            if not isinstance(plan, dict):
                raise ValueError("Gemini plan was not a dict")
        except Exception as e:
            print(f"Gemini editor fallback triggered: {e}")
            plan = fallback_plan

    bg_photo = fetch_background_photo(
        plan.get("photo_keyword", ""),
        orientation="portrait",
        pick_index=variant_index,
    )
    use_video_for_social = plan.get("recommended_format") == "VIDEO"

    if category == "international":
        if BILINGUAL_INTERNATIONAL:
            languages_to_publish = ["en", "hi"]
        else:
            languages_to_publish = ["en"] if (variant_index % 2 == 0) else ["hi"]
    else:
        languages_to_publish = ["hi"]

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

        brand_tag = "#LumoraNews #HindiNews" if lang == "hi" else "#LumoraNews #WorldNews"
        caption = pack.get("social_caption") or fallback_plan[lang]["social_caption"]
        psych_note = (pack.get("psychology_note") or fallback_plan[lang].get("psychology_note") or "").strip()

        if psych_note and category != "philosophy" and psych_note[:25] not in caption:
            label = "🧠 मानव मनोविज्ञान:" if lang == "hi" else "🧠 Mind Note:"
            caption = f"{caption}\n\n{label} {psych_note}"

        if "#LumoraNews" not in caption:
            caption = f"{caption}\n{brand_tag}".strip()

        # Har caption mein comment-trigger sawaal pakka karna
        caption = ensure_comment_trigger(caption, category, lang, variant_index=variant_index)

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

        try:
            await render_graphic(
                badge,
                headline,
                subtext,
                lang,
                card_path,
                vertical_video=False,
                bg_data_uri=bg_photo,
                category=category,
                layout_style=layout_style,
                psychology_note=psych_note,
            )
        except Exception as e:
            print(f"Card render error (will fall back to TEXT-ONLY on FB): {e}")
            card_path = None

        video_path = None
        if allow_youtube or use_video_for_social:
            video_path = await create_short_video(
                badge,
                headline,
                subtext,
                ticker_text,
                voice_script,
                lang,
                prefix,
                bg_data_uri=bg_photo,
                category=category,
                layout_style=layout_style,
                psychology_note=psych_note,
                variant_index=variant_index,
            )

        is_social_video = bool(use_video_for_social and video_path)
        social_media = video_path if is_social_video else card_path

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
        if category == "philosophy":
            phil_key = f"phil_{today_str}"
            if phil_key not in history:
                history.append(phil_key)
        else:
            if news:
                history.append(news["id"])
            if rot_idx is not None:
                history.append(f"rot_{rot_idx}")

        if yt_published_any and yt_hour_key not in history:
            history.append(yt_hour_key)
        if x_published_any and x_hour_key not in history:
            history.append(x_hour_key)
        save_history(history)
    else:
        print("WARNING: No platform succeeded — history not updated so next run can retry.")

    print(
        f"Autonomous run complete | IST={ist_hour:02d}:{ist_minute:02d} "
        f"| Slot={slot_index} | Category={category} | Layout={layout_style} "
        f"| Langs={languages_to_publish} | PublishedAny={any_published}"
    )


if __name__ == "__main__":
    asyncio.run(run_clone())
