"""ScrapTok - fetch the profile and public videos of a TikTok account as JSON.

Usage:
    python main.py arnauv.fr
    python main.py https://www.tiktok.com/@arnauv.fr --max 50 -o out.json
    python main.py arnauv.fr --raw          # include the raw API object for each video
    python main.py -f accounts.txt --no-videos   # several accounts, separated by commas

How it works:
  1. Profile + stats: profile HTML page fetched with curl_cffi (no signature needed).
  2. Videos: the /api/post/item_list/ route requires signatures (X-Bogus, X-Gnarly,
     msToken) computed by TikTok's JS. So we open the profile in headless Chrome
     (Playwright), let the page sign its own calls and intercept the JSON responses
     while scrolling.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone

from curl_cffi import requests

PROFILE_URL = "https://www.tiktok.com/@{}"
ITEM_LIST_PATH = "/api/post/item_list/"
# TikTok's error page button; text depends on the browser locale.
RETRY_BUTTON = re.compile(r"^(Refresh|Actualiser)$")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def parse_username(arg: str) -> str:
    m = re.search(r"tiktok\.com/@([^/?#]+)", arg)
    return (m.group(1) if m else arg).lstrip("@")


def iso(ts) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- profile
def fetch_profile(username: str) -> dict:
    s = requests.Session(impersonate="chrome")
    r = s.get(PROFILE_URL.format(username), timeout=30)
    r.raise_for_status()
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        raise RuntimeError("Profile data not found in the page (layout changed or request blocked).")
    detail = json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {}).get("webapp.user-detail", {})
    if detail.get("statusCode") not in (0, None) or "userInfo" not in detail:
        raise RuntimeError(f"Profile not found or private (statusCode={detail.get('statusCode')}).")
    u = detail["userInfo"].get("user", {})
    st = detail["userInfo"].get("stats", {})
    return {
        "id": u.get("id"),
        "uniqueId": u.get("uniqueId"),
        "nickname": u.get("nickname"),
        "secUid": u.get("secUid"),
        "signature": u.get("signature"),
        "bioLink": (u.get("bioLink") or {}).get("link"),
        "avatar": u.get("avatarLarger"),
        "verified": u.get("verified"),
        "privateAccount": u.get("privateAccount"),
        "region": u.get("region"),
        "language": u.get("language"),
        "createTime": iso(u.get("createTime")),
        "stats": {
            "followers": st.get("followerCount"),
            "following": st.get("followingCount"),
            "likes": st.get("heartCount", st.get("heart")),
            "videos": st.get("videoCount"),
            "friends": st.get("friendCount"),
        },
    }


# --------------------------------------------------------------------------- videos
def normalize_item(it: dict, username: str) -> dict:
    st = it.get("stats") or {}
    v = it.get("video") or {}
    mu = it.get("music") or {}
    hashtags = [t.get("hashtagName") for t in it.get("textExtra") or [] if t.get("hashtagName")]
    mentions = [t.get("userUniqueId") for t in it.get("textExtra") or [] if t.get("userUniqueId")]
    return {
        "id": it.get("id"),
        "url": f"https://www.tiktok.com/@{username}/video/{it.get('id')}",
        "description": it.get("desc"),
        "createTime": iso(it.get("createTime")),
        "isPinned": bool(it.get("isPinnedItem")),
        "isAd": bool(it.get("isAd")),
        "isPhotoPost": "imagePost" in it,
        "images": [
            ((img.get("imageURL") or {}).get("urlList") or [None])[0]
            for img in (it.get("imagePost") or {}).get("images") or []
        ],
        "stats": {
            "views": st.get("playCount"),
            "likes": st.get("diggCount"),
            "comments": st.get("commentCount"),
            "shares": st.get("shareCount"),
            "saves": int(st["collectCount"]) if str(st.get("collectCount", "")).isdigit() else st.get("collectCount"),
        },
        "hashtags": hashtags,
        "mentions": mentions,
        "video": {
            "duration": v.get("duration"),
            "width": v.get("width"),
            "height": v.get("height"),
            "ratio": v.get("ratio"),
            "cover": v.get("cover"),
            "playAddr": v.get("playAddr"),
        },
        "music": {
            "id": mu.get("id"),
            "title": mu.get("title"),
            "author": mu.get("authorName"),
            "original": mu.get("original"),
            "copyrighted": mu.get("isCopyrighted"),
            "duration": mu.get("duration"),
        },
        "locationCreated": it.get("locationCreated"),
        "contentLanguage": it.get("textLanguage"),
    }


def fetch_videos(username: str, max_videos: int | None, expected: int | None,
                 timeout_s: int, attempts: int) -> list[dict]:
    """Load the profile in Chrome and intercept /api/post/item_list/.

    TikTok's anti-bot intermittently returns empty responses (HTTP 200, 0 bytes)
    and the page shows an error. We then click the retry button, and if that fails
    start a fresh session (new cookies / device_id), accumulating videos across attempts.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("Playwright is not installed: fetching videos needs it "
                           "(pip install playwright). Use --no-videos for profile only.") from None

    items: dict[str, dict] = {}
    target = min(x for x in (max_videos, expected) if x) if (max_videos or expected) else None

    def done(state) -> bool:
        return (not state["has_more"]) or (target is not None and len(items) >= target)

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True,
                                    args=["--disable-blink-features=AutomationControlled"])
        for attempt in range(1, attempts + 1):
            state = {"has_more": True, "pages": 0, "empty": 0, "last_change": time.time()}

            def on_response(resp, state=state):
                if ITEM_LIST_PATH not in resp.url:
                    return
                try:
                    data = resp.json()
                except Exception:
                    state["empty"] += 1  # empty response = anti-bot refusal
                    return
                if data.get("statusCode") not in (0, None):
                    state["empty"] += 1
                    return
                state["pages"] += 1
                before = len(items)
                for it in data.get("itemList") or []:
                    items[it["id"]] = it
                state["has_more"] = bool(data.get("hasMore"))
                state["last_change"] = time.time()
                log(f"[+] attempt {attempt} page {state['pages']}: +{len(items) - before} "
                    f"-> {len(items)} videos (hasMore={state['has_more']})")

            ctx = browser.new_context(locale="fr-FR", viewport={"width": 1400, "height": 1000})
            page = ctx.new_page()
            page.on("response", on_response)
            try:
                page.goto(PROFILE_URL.format(username), wait_until="domcontentloaded", timeout=60_000)
                refreshes = 0
                while not done(state) and time.time() - state["last_change"] <= timeout_s:
                    retry = page.get_by_text(RETRY_BUTTON)
                    if retry.count() and refreshes < 3:
                        refreshes += 1
                        log(f"[~] TikTok error page, clicking retry ({refreshes}/3)")
                        retry.first.click(timeout=3000)
                        page.wait_for_timeout(2500)
                        continue
                    page.mouse.wheel(0, 4000)
                    page.wait_for_timeout(1200)
            except Exception as e:  # noqa: BLE001
                log(f"[!] attempt {attempt}: {type(e).__name__}: {e}")
            finally:
                ctx.close()

            if done(state):
                break
            log(f"[!] attempt {attempt}/{attempts} incomplete ({len(items)} videos, "
                f"{state['empty']} empty/refused responses)")
            if attempt < attempts:
                time.sleep(3 * attempt)
        browser.close()

    ordered = sorted(items.values(), key=lambda it: int(it.get("createTime") or 0), reverse=True)
    return ordered[:max_videos] if max_videos else ordered


# --------------------------------------------------------------------------- CLI
ACCOUNT_DELAY_S = 5  # pause between accounts to limit anti-bot flags


def read_accounts(path: str) -> list[str]:
    """Read a txt file of accounts separated by commas (newlines also accepted)."""
    with open(path, encoding="utf-8") as f:
        raw = f.read().replace("\n", ",").split(",")
    accounts = [parse_username(x.strip()) for x in raw if x.strip()]
    return list(dict.fromkeys(accounts))  # dedupe, keep order


def scrape_account(username: str, a: argparse.Namespace) -> dict:
    result: dict = {"scrapedAt": datetime.now(timezone.utc).isoformat(), "username": username}
    try:
        log(f"[*] profile @{username}")
        result["profile"] = fetch_profile(username)
        if not a.no_videos:
            if result["profile"].get("privateAccount"):
                log("[!] private account: videos not accessible")
                raw = []
            else:
                expected = result["profile"]["stats"].get("videos")
                raw = fetch_videos(username, a.max, expected, a.timeout, a.attempts)
                if expected and len(raw) < min(expected, a.max or expected):
                    result["incomplete"] = True
                    log(f"[!] {len(raw)}/{expected} videos fetched (TikTok anti-bot blocking)")
            vids = [normalize_item(it, username) for it in raw]
            if a.raw:
                for v, it in zip(vids, raw):
                    v["raw"] = it
            result["videoCount"] = len(vids)
            result["videos"] = vids
    except Exception as e:  # noqa: BLE001
        result["error"] = f"{type(e).__name__}: {e}"
        log(f"[x] {result['error']}")
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="Scrape public TikTok profiles and output JSON.")
    ap.add_argument("user", nargs="?", help="username (with or without @) or profile URL")
    ap.add_argument("-f", "--file", help="txt file with several accounts separated by commas")
    ap.add_argument("--max", type=int, default=None, help="max number of videos (default: all)")
    ap.add_argument("--no-videos", action="store_true", help="profile only (fast, no browser)")
    ap.add_argument("--raw", action="store_true", help="include the raw API object for each video")
    ap.add_argument("--timeout", type=int, default=15, help="seconds without a new page before stopping")
    ap.add_argument("--attempts", type=int, default=4, help="max browser sessions if TikTok refuses")
    ap.add_argument("-o", "--output", help="output file (default: stdout)")
    a = ap.parse_args()

    if bool(a.user) == bool(a.file):
        ap.error("give either a user or --file")
    if a.file:
        try:
            accounts = read_accounts(a.file)
        except OSError as e:
            ap.error(f"cannot read {a.file}: {e}")
        if not accounts:
            ap.error(f"no account found in {a.file}")
    else:
        accounts = [parse_username(a.user)]

    results = []
    for i, username in enumerate(accounts):
        if i:
            time.sleep(ACCOUNT_DELAY_S)
        results.append(scrape_account(username, a))

    # Single user: one object (unchanged format). --file: a list of objects.
    data = results if a.file else results[0]
    out = json.dumps(data, ensure_ascii=False, indent=2)
    if a.output:
        with open(a.output, "w", encoding="utf-8") as f:
            f.write(out)
        log(f"[*] written to {a.output}")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        print(out)
    return 1 if any("error" in r for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
