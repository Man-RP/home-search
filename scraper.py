#!/usr/bin/env python3
"""
Facebook Group Apartment Scraper
---------------------------------
מחפש מודעות דירה בקבוצות פייסבוק לפי מילות מפתח וטווח זמן.
הגדרות: config.json
פלט:     listings.txt
"""

import json
import time
import random
import re
from datetime import datetime, timedelta
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

# ── קבועים ────────────────────────────────────────────────────────────────────
CONFIG_FILE     = "config.json"
SEEN_POSTS_FILE = "seen_posts.json"
BROWSER_PROFILE = "browser_profile"


# ── עזרים כלליים ──────────────────────────────────────────────────────────────
def load_json(path, default):
    p = Path(path)
    if p.exists():
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def delay(min_s=1.5, max_s=3.5):
    time.sleep(random.uniform(min_s, max_s))


# ── פרסור זמן ─────────────────────────────────────────────────────────────────
# כל pattern מוחל על הטקסט, ומחזיר timedelta
TIME_PATTERNS = [
    # עברית
    (r'(?:לפני\s*)?(\d+)\s*שניות?',           'seconds'),
    (r'(?:לפני\s*)?(\d+)\s*דקות?',            'minutes'),
    (r'(?:לפני\s*)?(שעה|(\d+)\s*שעות?)',      'hours'),
    (r'(?:לפני\s*)?(\d+)\s*ימים?',            'days'),
    (r'(?:לפני\s*)?(\d+)\s*שבועות?',         'weeks'),
    (r'אתמול',                                 'yesterday'),
    (r'עכשיו|זה עתה|כרגע',                    'now'),
    # אנגלית
    (r'(\d+)\s*s(?:ec(?:ond)?s?)?(?:\s+ago)?', 'seconds'),
    (r'(\d+)\s*min(?:ute)?s?(?:\s+ago)?',      'minutes'),
    (r'(\d+)\s*h(?:ou?r)?s?(?:\s+ago)?',       'hours'),
    (r'(\d+)\s*days?(?:\s+ago)?',              'days'),
    (r'(\d+)\s*weeks?(?:\s+ago)?',             'weeks'),
    (r'yesterday',                              'yesterday'),
    (r'just\s+now',                             'now'),
]


def parse_time(text: str) -> datetime | None:
    if not text:
        return None
    t = text.strip().lower()
    now = datetime.now()

    for pattern, unit in TIME_PATTERNS:
        m = re.search(pattern, t)
        if not m:
            continue
        # מספר: קבוצה 1 (או קבוצה 2 לפטרן "שעה/שעות")
        if unit == 'now':
            return now
        if unit == 'yesterday':
            return now - timedelta(days=1)
        # נסה לשלוף מספר
        num = None
        for g in m.groups():
            if g and g.isdigit():
                num = int(g)
                break
        if num is None:
            num = 1
        if unit == 'seconds': return now - timedelta(seconds=num)
        if unit == 'minutes': return now - timedelta(minutes=num)
        if unit == 'hours':   return now - timedelta(hours=num)
        if unit == 'days':    return now - timedelta(days=num)
        if unit == 'weeks':   return now - timedelta(weeks=num)
    return None


# ── חילוץ מחירים ──────────────────────────────────────────────────────────────
# מילות הקשר שמצביעות שמספר ליד הוא מחיר
PRICE_CONTEXT = re.compile(
    r'₪|ש[״"]?ח|שח|שקל|שקלים|לחודש|בחודש|דמי\s*שכירות|שכ[״"]?ד|nis|ils',
    re.IGNORECASE
)

def extract_prices(text: str) -> list[int]:
    """
    מחלץ מספרים מהטקסט שנראים כמו מחיר שכירות.
    תומך ב: 4500 / 4,500 / 4.500 / 4.5K / 4K
    מחזיר רשימה של ints.
    """
    results = []

    # נרמל: הסר רווחים בתוך מספרים (לפעמים "4 500")
    normalized = re.sub(r'(\d)\s{1,2}(\d{3})(?!\d)', r'\1\2', text)

    # מחפש: מספר עם/בלי פסיק/נקודה כמפריד אלפים, ואופציונלית K/k בסוף
    pattern = re.compile(r'(\d{1,2}[,.]?\d{3}|\d{4,5})\s*([Kk])?')

    for m in pattern.finditer(normalized):
        raw     = m.group(1).replace(',', '').replace('.', '')
        suffix  = m.group(2)
        try:
            value = int(raw)
            if suffix and suffix.lower() == 'k':
                value *= 1000
        except ValueError:
            continue

        # טווח סביר לשכירות: 1500–25000 ₪
        if not (1500 <= value <= 25_000):
            continue

        # עדיפות לקונטקסט מחיר — אבל גם בלי קונטקסט נכלול (ספרות בטווח)
        results.append(value)

    return results


def price_in_range(text: str, price_range: dict | None) -> bool:
    """
    True אם אין price_range מוגדר, או אם לפחות מחיר אחד בטקסט נופל בטווח.
    """
    if not price_range:
        return True
    mn = price_range.get("min", 0)
    mx = price_range.get("max", float("inf"))
    prices = extract_prices(text)
    return any(mn <= p <= mx for p in prices)


# ── התאמת מילות מפתח ──────────────────────────────────────────────────────────
def matches(text: str, keyword_groups: list, require_all: bool) -> bool:
    """
    keyword_groups: רשימה של קבוצות. בתוך כל קבוצה — OR (מספיק אחת).
    require_all=True  → AND בין הקבוצות (כל קבוצה חייבת להיות מיוצגת)
    require_all=False → OR בין הקבוצות (מספיקה קבוצה אחת)
    """
    tl = text.lower()
    results = [any(kw.lower() in tl for kw in group) for group in keyword_groups]
    return all(results) if require_all else any(results)


# ── שמירת מודעה לקובץ ────────────────────────────────────────────────────────
def append_listing(listing: dict, output_file: str):
    sep = "=" * 60
    with open(output_file, "a", encoding="utf-8") as f:
        f.write(f"\n{sep}\n")
        f.write(f"נמצא:    {listing['found_at']}\n")
        f.write(f"פורסם:   {listing['post_time']}\n")
        f.write(f"קבוצה:   {listing['group_name']}\n")
        f.write(f"קישור:   {listing['url']}\n")
        f.write(f"{sep}\n")
        f.write(f"{listing['text']}\n")


# ── גלילה אנושית ─────────────────────────────────────────────────────────────
def human_scroll(page, passes=5):
    for _ in range(passes):
        page.mouse.wheel(0, random.randint(350, 650))
        time.sleep(random.uniform(0.3, 0.9))


# ── חיפוש זמן הפוסט ──────────────────────────────────────────────────────────
def get_post_time_text(article) -> str:
    """מנסה כמה סלקטורים כדי למצוא את הזמן של הפוסט."""
    candidates = [
        'a[href*="/posts/"] span',
        'a[href*="permalink"] span',
        'a[href*="/p/"] span',
        'abbr',
        '[data-utime]',
        'span[title]',
        'a[role="link"] span[dir]',
    ]
    for sel in candidates:
        el = article.query_selector(sel)
        if not el:
            continue
        for attr in ("aria-label", "title"):
            val = el.get_attribute(attr) or ""
            if val and re.search(r'\d|עכשיו|אתמול|yesterday|just now', val, re.I):
                return val
        text = el.inner_text()
        if text and re.search(r'\d|עכשיו|אתמול|yesterday|just now', text, re.I):
            return text
    return ""


# ── סריקת קבוצה ──────────────────────────────────────────────────────────────
def scrape_group(page, group_url: str, config: dict, seen_posts: set) -> list:
    max_age_h      = config.get("max_age_hours", 48)
    keyword_groups = config.get("keyword_groups", [])
    require_all    = config.get("require_all_groups", True)
    price_range    = config.get("price_range")
    scroll_passes  = config.get("scroll_passes", 10)
    output_file    = config.get("output_file", "listings.txt")

    print(f"\n→ פותח קבוצה: {group_url}")
    try:
        page.goto(group_url, wait_until="domcontentloaded", timeout=30_000)
    except PlaywrightTimeout:
        print("  [!] timeout בטעינה, ממשיך...")
    delay(2, 4)
    page.keyboard.press("Escape")   # סוגר popup אם יש
    delay(1, 2)

    group_name     = group_url.rstrip("/").split("/")[-1]
    found_listings = []
    seen_this_run  = set()
    stop_scrolling = False

    for scroll_i in range(scroll_passes):
        if stop_scrolling:
            break

        articles = page.query_selector_all('div[role="article"]')
        print(f"  גלילה {scroll_i + 1}/{scroll_passes} — {len(articles)} פוסטים נטענו")

        for article in articles:
            try:
                # ── מזהה ייחודי ──────────────────────────────────────────────
                link_el = (
                    article.query_selector('a[href*="/posts/"]') or
                    article.query_selector('a[href*="permalink"]') or
                    article.query_selector('a[href*="/p/"]')
                )
                raw_href = link_el.get_attribute("href") if link_el else None
                post_url = raw_href.split("?")[0] if raw_href else None
                post_id  = post_url or article.inner_text()[:100]

                if post_id in seen_posts or post_id in seen_this_run:
                    continue
                seen_this_run.add(post_id)

                # ── זמן ──────────────────────────────────────────────────────
                time_text = get_post_time_text(article)
                post_time = parse_time(time_text)

                if post_time:
                    age = datetime.now() - post_time
                    if age > timedelta(hours=max_age_h):
                        # פוסט ישן מדי — אין טעם להמשיך לגלול
                        stop_scrolling = True
                        continue

                # ── טקסט ──────────────────────────────────────────────────────
                text = article.inner_text().strip()
                if len(text) < 30:
                    continue

                # ── מסנן מילות מפתח ──────────────────────────────────────────
                if keyword_groups and not matches(text, keyword_groups, require_all):
                    continue

                # ── מסנן מחיר ────────────────────────────────────────────────
                if not price_in_range(text, price_range):
                    continue

                # ── שמירה ────────────────────────────────────────────────────
                seen_posts.add(post_id)
                listing = {
                    "group_name": group_name,
                    "url":        post_url or group_url,
                    "text":       text[:3000],
                    "post_time":  time_text or "לא ידוע",
                    "found_at":   datetime.now().strftime("%Y-%m-%d %H:%M"),
                }
                append_listing(listing, output_file)
                found_listings.append(listing)
                print(f"  ✓ מודעה רלוונטית! [{time_text}]")

            except Exception:
                continue

        if not stop_scrolling:
            human_scroll(page, random.randint(4, 7))
            delay(2, 4)

    print(f"  סיום קבוצה — נמצאו {len(found_listings)} מודעות")
    return found_listings


# ── ראשי ─────────────────────────────────────────────────────────────────────
def main():
    config = load_json(CONFIG_FILE, {})
    if not config:
        print(f"[!] קובץ {CONFIG_FILE} חסר או ריק. בדוק שהוא קיים.")
        return

    groups = config.get("groups", [])
    if not groups:
        print("[!] אין קבוצות מוגדרות ב-config.json")
        return

    seen_posts = set(load_json(SEEN_POSTS_FILE, []))
    all_new    = []

    Path(BROWSER_PROFILE).mkdir(exist_ok=True)

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=BROWSER_PROFILE,
            headless=False,                             # חייב להיות visible
            args=["--disable-blink-features=AutomationControlled"],
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
            locale="he-IL",
            timezone_id="Asia/Jerusalem",
        )

        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # ── בדיקת כניסה ──────────────────────────────────────────────────────
        print("בודק חיבור לפייסבוק...")
        page.goto("https://www.facebook.com", wait_until="domcontentloaded")
        delay(2, 3)

        if page.query_selector('input[name="email"]'):
            print("\n[!] יש להתחבר לפייסבוק בחלון שנפתח.")
            print("[!] לאחר ההתחברות המלאה, חזור לחלון זה ולחץ Enter...")
            input()
            delay(2, 3)
        else:
            print("✓ כבר מחובר לפייסבוק")

        # ── סריקת קבוצות ──────────────────────────────────────────────────────
        for group_url in groups:
            listings = scrape_group(page, group_url, config, seen_posts)
            all_new.extend(listings)
            delay(4, 8)     # הפסקה בין קבוצות

        ctx.close()

    save_json(SEEN_POSTS_FILE, list(seen_posts))

    print(f"\n{'=' * 40}")
    print(f"סיום! נמצאו {len(all_new)} מודעות חדשות.")
    if all_new:
        print(f"נשמרו ב: {config.get('output_file', 'listings.txt')}")
    else:
        print("לא נמצאו מודעות חדשות שמתאימות לתנאים.")


if __name__ == "__main__":
    main()
