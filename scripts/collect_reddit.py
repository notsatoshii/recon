#!/usr/bin/env python3
"""
RECON Reddit collection through a public feed service.

Reddit closed its own RSS feeds on 2026-11-17 (every address answers 404) and the .json pages need a login, so
this no longer contacts reddit.com. It reads Open RSS (openrss.org, a nonprofit, no key), which serves some
subreddits at once and answers 503 "check back soon" while it prepares others. So: one slow pass over all
subreddits, then further passes over the ones that were not ready, inside a time budget; a subreddit that
stays unavailable reuses its last good pull if it is under 48 h old (labelled).

Environment:
    RECON_HOME                 repo root
    RECON_REDDIT_FEED_URL      feed address with {sub} in it (another service, or one that needs a free key)
    RECON_REDDIT_SPACING       seconds between requests (default 6)
    RECON_REDDIT_MAX_SECONDS   time budget (default 420)
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

RECON_HOME = Path(os.environ.get("RECON_HOME") or Path(__file__).resolve().parent.parent)
OUT_DIR = RECON_HOME / "data-sources" / "reddit"
FEED_URL = os.environ.get("RECON_REDDIT_FEED_URL") or "https://openrss.org/feed/www.reddit.com/r/{sub}/hot/"
SPACING = float(os.environ.get("RECON_REDDIT_SPACING", "6"))
BUDGET = float(os.environ.get("RECON_REDDIT_MAX_SECONDS", "420"))
CACHE_H = 48
MAX_AGE_H = 96  # a feed can hold old posts; these are dropped
PER_SUB = 5
HEADERS = {"User-Agent": "recon-brief/2.0 (personal feed reader)", "Accept": "application/atom+xml,application/xml"}
A = "{http://www.w3.org/2005/Atom}"

SUBS = {
    "crypto_core": ["CryptoCurrency", "Bitcoin", "ethereum", "CryptoMarkets", "defi", "ethfinance"],
    "prediction_markets": ["Polymarket", "PredictionMarkets"],
    "trading": ["wallstreetbets"],
    "chains": ["solana", "BASEchain"],
    "ai": ["MachineLearning", "LocalLLaMA", "ChatGPT", "ClaudeAI"],
    "politics": ["geopolitics", "worldnews", "NeutralPolitics"],
    "economics": ["Economics", "finance", "stocks"],
}


def fetch(url: str) -> str:
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def clean(html: str) -> str:
    import html as h
    return re.sub(r"\s+", " ", h.unescape(re.sub(r"<[^>]+>", " ", html or ""))).strip()


def post_url(entry) -> str:
    """The Reddit address of a post, in the www.reddit.com form the package builder expects."""
    cands = [entry.findtext(A + "id") or ""] + [li.get("href", "") for li in entry.findall(A + "link")]
    for c in cands:
        m = re.match(r"https?://(?:www\.|old\.)?reddit\.com(/r/[^/]+/comments/[^\s?#]+)", c)
        if m:
            return "https://www.reddit.com" + m.group(1)
    return ""


def parse(body: str, now: datetime) -> list[str]:
    out: list[str] = []
    kept = 0
    for e in ET.fromstring(body).findall(A + "entry"):
        title, url = clean(e.findtext(A + "title") or "")[:180], post_url(e)
        if not title or not url:
            continue
        stamp = e.findtext(A + "published") or e.findtext(A + "updated") or ""
        try:
            at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if (now - at).total_seconds() > MAX_AGE_H * 3600:
                continue
        except (ValueError, TypeError):
            pass
        out.append(f"- {title} {url}")
        text = re.sub(r"\s*-?\s*\(/u/[^)]*\).*$", "", clean(e.findtext(A + "content") or e.findtext(A + "summary") or ""))[:150]
        if text and text != title:
            out.append(f"  {text}")
        kept += 1
        if kept == PER_SUB:
            break
    return out


def collect(now: datetime, cache: dict, get=fetch, clock=time.monotonic, sleep=time.sleep) -> tuple[dict, dict]:
    start = clock()
    names = [s for subs in SUBS.values() for s in subs]
    k = now.toordinal() % len(names)
    todo = names[k:] + names[:k]
    got: dict[str, list[str]] = {}
    errs: dict[str, str] = {}
    for n_pass in range(3):
        again = []
        for sub in todo:
            if clock() - start > BUDGET:
                errs.setdefault(sub, "time budget")
                continue
            try:
                items = parse(get(FEED_URL.format(sub=sub)), now)
                if items:
                    got[sub] = items
                    errs.pop(sub, None)
                    cache[sub] = {"at": now.isoformat(timespec="minutes"), "items": items}
                else:
                    errs[sub] = "no recent posts"
            except urllib.error.HTTPError as e:
                errs[sub] = "feed not ready (503)" if e.code == 503 else f"HTTP {e.code}"
                if e.code in (429, 502, 503, 504):
                    again.append(sub)
            except Exception as e:
                errs[sub] = f"{type(e).__name__}: {e}"[:60]
            sleep(SPACING)
        todo = again
        if not todo or clock() - start + 45 > BUDGET:
            break
        sleep(45)
    return got, errs


def render(now: datetime, got: dict, errs: dict, cache: dict) -> tuple[str, int, int]:
    body, cached, missing = [], 0, 0
    for cat, subs in SUBS.items():
        body.append(f"\n---\n## {cat.upper()}\n")
        for s in subs:
            c = cache.get(s)
            if s in got:
                body += [f"### r/{s}", *got[s], ""]
            elif c and (now - datetime.fromisoformat(c["at"])).total_seconds() <= CACHE_H * 3600:
                body += [f"### r/{s} (cached from {c['at'][:16].replace('T', ' ')} UTC)", *c["items"], ""]
                cached += 1
            else:
                body += [f"### r/{s} -- ERROR: {errs.get(s, 'not reached')}", ""]
                missing += 1
    head = ["# Reddit Intelligence", f"## {now.strftime('%Y-%m-%d %H:%M UTC')}", ""]
    if not got and not cached:
        reasons = sorted(set(errs.values()))[:3]
        head += ["## SOURCE UNAVAILABLE TODAY", f"The Reddit feed service returned nothing ({'; '.join(reasons)}).", ""]
    return "\n".join(head + body) + "\n", cached, missing


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now, start = datetime.now(timezone.utc), time.monotonic()
    try:
        cache = json.loads((OUT_DIR / "cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    got, errs = collect(now, cache)
    text, cached, missing = render(now, got, errs, cache)
    (OUT_DIR / "latest.md").write_text(text, encoding="utf-8")
    try:
        (OUT_DIR / "cache.json").write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        pass
    total = sum(len(v) for v in SUBS.values())
    print(f"Reddit: {len(got)}/{total} subreddits fetched, {cached} from cache (<{CACHE_H} h), "
          f"{missing} missing in {int(time.monotonic() - start)}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
