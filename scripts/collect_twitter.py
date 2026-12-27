#!/usr/bin/env python3
"""
RECON Twitter/X collection. With RECON_X_BEARER_TOKEN set it uses the official X API (pay per post read, hard daily
cap); without it, twscrape (account-backed). The burner account behind twscrape was suspended in December 2026.

Reads config/twitter_seeds.yaml, pulls the latest tweets for each handle through X's
internal API using the burner account(s) stored in the twscrape database, and writes
data-sources/twitter/latest.md in the same layout v1 produced (category headers, one
"### @handle" block per account, one "- [time] (engagement) text url" line per tweet).

Setup (once, by a human, never by a script):
    1. Log in to x.com in a browser as the burner account.
    2. Copy the `auth_token` and `ct0` cookies.
    3. On the droplet:  $RECON_VENV/bin/twscrape --db $RECON_TWSCRAPE_DB add_cookie <name>
       and paste "auth_token=...; ct0=..." when prompted.

Environment:
    RECON_X_BEARER_TOKEN      official X API app token (console.x.com); turns the official route on
    RECON_X_DAILY_POSTS       most posts read, so paid for, per day (default 50 = $0.25 a day at $0.005 a post)
    RECON_HOME                repo root
    RECON_TWSCRAPE_DB         accounts db (default ~/.recon_twscrape.db)
    RECON_TWITTER_PER_CAT     handles per category (default 8)
    RECON_TWITTER_PER_USER    tweets per handle (default 8)
    RECON_TWITTER_MAX_MINUTES time budget; waits out X resets inside it (default 10)
    RECON_TWITTER_SEARCHES    "0" to skip topic searches (default 1)
    RECON_TWITTER_MAX_AGE_H   drop tweets older than this many hours (default 72)
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

RECON_HOME = Path(os.environ.get("RECON_HOME") or Path(__file__).resolve().parent.parent)
SEEDS_FILE = RECON_HOME / "config" / "twitter_seeds.yaml"
OUTPUT_FILE = RECON_HOME / "data-sources" / "twitter" / "latest.md"
USER_ID_CACHE = RECON_HOME / "config" / "twitter_user_ids.json"
DB_PATH = os.environ.get("RECON_TWSCRAPE_DB") or str(Path.home() / ".recon_twscrape.db")

PER_CATEGORY = int(os.environ.get("RECON_TWITTER_PER_CAT", "8"))
PER_USER = int(os.environ.get("RECON_TWITTER_PER_USER", "8"))
MAX_MINUTES = float(os.environ.get("RECON_TWITTER_MAX_MINUTES", "10"))  # decided 2026-10-04: 10 min, burner kept
DO_SEARCHES = os.environ.get("RECON_TWITTER_SEARCHES", "1") != "0"
MAX_AGE_H = int(os.environ.get("RECON_TWITTER_MAX_AGE_H", "72"))  # older tweets (pinned, quiet accounts) are dropped

# Kept from v1: a few topic searches on top of the account list.
TOPIC_SEARCHES = [
    "polymarket",
    "prediction market",
    "kalshi",
    "leveraged perpetuals",
]


def log(msg: str) -> None:
    print(f"  {msg}", flush=True)


def load_seeds() -> dict[str, list[str]]:
    import yaml  # PyYAML, present in the venv
    data = yaml.safe_load(SEEDS_FILE.read_text(encoding="utf-8")) or {}
    seeds: dict[str, list[str]] = {}
    seen: set[str] = set()
    for cat, handles in data.items():
        if not isinstance(handles, list):
            continue
        clean = []
        for h in handles:
            h = str(h).strip().lstrip("@")
            if h and h.lower() not in seen:
                seen.add(h.lower())
                clean.append(h)
        seeds[cat] = clean[:PER_CATEGORY]
    return seeds


def load_id_cache() -> dict[str, int]:
    try:
        return {k.lower(): int(v) for k, v in json.loads(USER_ID_CACHE.read_text()).items()}
    except Exception:
        return {}


def save_id_cache(cache: dict[str, int]) -> None:
    try:
        USER_ID_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
    except OSError:
        pass


def seconds_until_unlock() -> float | None:
    """Earliest rate-limit reset across all accounts, read from twscrape's sqlite locks."""
    import sqlite3
    try:
        con = sqlite3.connect(DB_PATH)
        rows = con.execute("select locks from accounts where active = 1").fetchall()
        con.close()
    except Exception:
        return None
    soonest = None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for (locks,) in rows:
        try:
            for _, until in (json.loads(locks or "{}") or {}).items():
                dt = datetime.strptime(str(until)[:19], "%Y-%m-%d %H:%M:%S")
                secs = (dt - now).total_seconds()
                if soonest is None or secs < soonest:
                    soonest = secs
        except Exception:
            continue
    return max(0.0, soonest) if soonest is not None else None


def fmt_tweet(t, include_user: bool = False) -> str:
    when = t.date.astimezone(timezone.utc).strftime("%b %d, %Y %H:%M") if t.date else ""
    eng = []
    if t.likeCount:
        eng.append(f"{t.likeCount}♥")
    if t.retweetCount:
        eng.append(f"{t.retweetCount}\U0001F501")
    if t.replyCount:
        eng.append(f"{t.replyCount}\U0001F4AC")
    rt = "RT " if getattr(t, "retweetedTweet", None) else ""
    who = f"@{t.user.username}: " if include_user and t.user else ""
    text = " ".join((t.rawContent or "").split())[:280]
    url = t.url or ""
    return f"- [{when}] ({' '.join(eng)}) {rt}{who}{text} {url}".rstrip()


async def account_problem(api) -> str:
    """Why X refuses us, in one line, read from twscrape's own account record ("" when it has none)."""
    try:
        for a in await api.pool.get_all():
            if a.error_msg:
                return f"X refused the account {a.username}: {a.error_msg}"
            if not a.active:
                return f"the X account {a.username} is no longer active"
    except Exception:
        pass
    return ""


def write_not_configured(reason: str) -> None:
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    OUTPUT_FILE.write_text(
        "# Twitter/X Intelligence\n"
        f"## {now}\n"
        "## SOURCE UNAVAILABLE TODAY\n"
        f"{reason}\n"
        "Setup: put an official X API token in the env file as RECON_X_BEARER_TOKEN.\n",
        encoding="utf-8",
    )


def official_queries(handles: list[str]) -> list[str]:
    """`from:` searches covering the handles, each within the 512 characters recent search allows."""
    tail, out, cur = ") -is:retweet -is:reply", [], ""
    for h in handles:
        more = f"{cur} OR from:{h}" if cur else f"(from:{h}"
        if len(more + tail) > 512:
            out.append(cur + tail)
            more = f"(from:{h}"
        cur = more
    return out + [cur + tail] if cur else out


def x_get(token: str, params: dict) -> dict:
    import urllib.parse
    import urllib.request
    req = urllib.request.Request("https://api.x.com/2/tweets/search/recent?" + urllib.parse.urlencode(params),
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": "recon-brief/2.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read())


def run_official(token: str, get=x_get) -> int:
    """The most relevant posts of the last day from the seed accounts. Every post returned is billed, so posts asked
    for never exceed the daily cap, across re-runs on the same day too, and nothing is retried."""
    from types import SimpleNamespace
    import urllib.error
    now = datetime.now(timezone.utc)
    cap = int(os.environ.get("RECON_X_DAILY_POSTS", "50"))
    spent_file = OUTPUT_FILE.parent / "x_api_posts.json"
    try:
        spent = json.loads(spent_file.read_text())
    except (OSError, ValueError):
        spent = {}
    today = now.strftime("%Y-%m-%d")
    used = int(spent.get(today, 0))
    if used + 10 > cap and OUTPUT_FILE.exists():
        log(f"Twitter: daily cap reached ({used}/{cap} posts); kept today's pull on disk")
        return 0
    seeds, names = load_seeds(), {v: k for k, v in load_id_cache().items()}
    case = {h.lower(): h for hs in seeds.values() for h in hs}
    queries = official_queries([h for hs in seeds.values() for h in hs])
    k = now.toordinal() % len(queries) if queries else 0  # the cap can leave a query out; a different one each day
    posts: dict[str, list] = {}
    n, error = 0, ""
    for q in queries[k:] + queries[:k]:
        if used + 10 > cap:
            break
        used += 10  # reserved before the call: a lost answer may still be billed
        OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
        spent_file.write_text(json.dumps({today: used}))
        try:
            data = get(token, {"query": q, "max_results": 10, "sort_order": "relevancy",
                               "start_time": (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                               "tweet.fields": "created_at,public_metrics,author_id"}).get("data") or []
        except urllib.error.HTTPError as e:
            error = {401: "the token is wrong or expired", 402: "no credits left on the X account",
                     403: "the X app has no access to search", 429: "rate limit"}.get(e.code, f"HTTP {e.code}")
            break
        except Exception as e:
            error = type(e).__name__
            continue
        for t in data:
            handle = names.get(int(t.get("author_id") or 0), "")
            handle = case.get(handle, handle) or "i"  # x.com/i/status/<id> opens any post
            m = t.get("public_metrics") or {}
            posts.setdefault(handle, []).append(SimpleNamespace(
                date=datetime.fromisoformat(t["created_at"].replace("Z", "+00:00")), likeCount=m.get("like_count"),
                retweetCount=m.get("retweet_count"), replyCount=m.get("reply_count"), user=None,
                rawContent=t.get("text", ""), url=f"https://x.com/{handle}/status/{t['id']}"))
            n += 1
    if not n:
        write_not_configured(f"The official X API returned no posts ({error or 'no error given'}).")
        log(f"Twitter: SOURCE UNAVAILABLE, official X API: {error or 'no posts'}")
        return 0
    lines = ["# Twitter/X Intelligence", f"## {now.strftime('%Y-%m-%d %H:%M UTC')}", "## Source: official X API", ""]
    for cat, handles in list(seeds.items()) + [("other", ["i"])]:
        if any(h in posts for h in handles):
            lines.append(f"\n---\n## {cat.upper().replace('_', ' ')}\n")
        for h in handles:
            if h in posts:
                lines += [f"### @{h} ({len(posts[h])} tweets in 24 h)", *map(fmt_tweet, posts[h]), ""]
    OUTPUT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"Twitter: {n} posts from {len(posts)} accounts, official X API ({used}/{cap} of today's cap"
        f"{', stopped: ' + error if error else ''})")
    return 0


async def run() -> int:
    try:
        from twscrape import API, gather
        from twscrape.logger import set_log_level
    except ImportError as e:
        write_not_configured(f"twscrape not installed in this Python ({e}).")
        log("twscrape not installed; wrote SOURCE UNAVAILABLE")
        return 0
    set_log_level("ERROR")

    api = API(DB_PATH, raise_when_no_account=True)
    accounts = await api.pool.accounts_info()
    active = [a for a in accounts if a.get("active")]
    if not active:
        why = await account_problem(api)
        write_not_configured(why or f"No active X account in {DB_PATH} ({len(accounts)} stored, 0 active).")
        log(f"no active accounts in {DB_PATH}; wrote SOURCE UNAVAILABLE")
        return 0
    log(f"twscrape: {len(active)} active account(s), db={DB_PATH}")

    seeds = load_seeds()
    total = sum(len(v) for v in seeds.values())
    log(f"seeds: {total} handles across {len(seeds)} categories (cap {PER_CATEGORY}/category)")
    ids = load_id_cache()
    deadline = time.monotonic() + MAX_MINUTES * 60

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=MAX_AGE_H)
    lines = [
        "# Twitter/X Intelligence",
        f"## {now.strftime('%Y-%m-%d %H:%M UTC')}",
        f"## Source: twscrape via X internal API ({len(active)} account(s))",
        "",
    ]
    fetched = failed = skipped = n_tweets = 0
    stopped_early = False

    def out_of_time() -> bool:
        return time.monotonic() > deadline

    retried: set[str] = set()
    # A 10-minute budget does not reach every category; start at a different one each day so
    # each category leads about once a week instead of the first ones taking the budget daily.
    cats = list(seeds.items())
    if cats:
        k = datetime.now(timezone.utc).toordinal() % len(cats)
        cats = cats[k:] + cats[:k]
        log(f"category order starts at {cats[0][0]} today")
    for cat, handles in cats:
        if not handles:
            continue
        lines.append(f"\n---\n## {cat.upper().replace('_', ' ')}\n")
        queue = list(handles)
        while queue:
            handle = queue.pop(0)
            if out_of_time():
                stopped_early = True
                skipped += 1
                continue
            try:
                uid = ids.get(handle.lower())
                if uid is None:
                    user = await api.user_by_login(handle)
                    if user is None:
                        failed += 1
                        lines.append(f"### @{handle} (not found)")
                        continue
                    uid = user.id
                    ids[handle.lower()] = uid
                tweets = await gather(api.user_tweets(uid, limit=PER_USER + 4))
                # newest first, and only the last MAX_AGE_H hours: pinned tweets come back first and can be years old
                tweets = sorted((t for t in tweets if t is not None and t.date and t.date >= cutoff),
                                key=lambda t: t.date, reverse=True)[:PER_USER]
                lines.append(f"### @{handle} ({len(tweets)} tweets in {MAX_AGE_H} h)")
                for t in tweets:
                    lines.append(fmt_tweet(t))
                lines.append("")
                fetched += 1
                n_tweets += len(tweets)
            except Exception as e:  # NoAccountError, network, parsing changes
                name = type(e).__name__
                if name == "NoAccountError":
                    # Every account is locked on this endpoint. Sleep until the earliest
                    # reset if that still fits the budget, then retry this handle once.
                    wait = seconds_until_unlock()
                    if wait is not None and handle not in retried and time.monotonic() + wait + 10 < deadline:
                        retried.add(handle)
                        log(f"rate-limited; waiting {int(wait) + 10}s for X's reset before @{handle}")
                        await asyncio.sleep(wait + 10)
                        queue.insert(0, handle)
                        continue
                    log("all accounts rate-limited beyond the time budget; stopping early")
                    stopped_early = True
                    deadline = 0  # force skip of the rest
                failed += 1
                lines.append(f"### @{handle} (error: {name})")
        save_id_cache(ids)

    if DO_SEARCHES and not out_of_time():
        lines.append("\n---\n## TOPIC SEARCHES\n")
        for q in TOPIC_SEARCHES:
            if out_of_time():
                break
            try:
                results = [t for t in await gather(api.search(q, limit=10)) if t is not None and t.date and t.date >= cutoff]
                lines.append(f'### "{q}" ({len(results)} results in {MAX_AGE_H} h)')
                for t in results[:10]:
                    lines.append(fmt_tweet(t, include_user=True))
                lines.append("")
            except Exception as e:
                lines.append(f'### "{q}" (error: {type(e).__name__})')

    lines.append("")
    lines.append(f"<!-- twitter: {fetched} accounts fetched, {failed} failed, {skipped} skipped"
                 f"{', stopped early (time/limit)' if stopped_early else ''} -->")
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    # twscrape returns an empty list, not an error, when X refuses a request. A whole run without one tweet is a
    # broken source (2026-12-02..06: "104/112 fetched", 0 tweets), so say so instead of listing empty accounts.
    problem = await account_problem(api)
    if n_tweets == 0 and (fetched > 0 or problem):
        why = problem or f"X answered for {fetched} accounts but returned no tweets (reader out of date or account blocked)"
        write_not_configured(why)
        log(f"Twitter: SOURCE UNAVAILABLE, 0 tweets; {why}")
        return 0
    if fetched == 0 and OUTPUT_FILE.exists() and OUTPUT_FILE.stat().st_size > 2000 and "SOURCE UNAVAILABLE" not in OUTPUT_FILE.read_text(encoding="utf-8", errors="ignore")[:400]:
        # Nothing fetched (rate limit) but a real pull exists on disk: keep it, mark it stale.
        prev = OUTPUT_FILE.read_text(encoding="utf-8", errors="ignore")
        note = f"## NOTE: refresh at {now.strftime('%Y-%m-%d %H:%M UTC')} fetched nothing (rate limit); showing the previous pull\n"
        if "## NOTE: refresh" not in prev[:600]:
            prev = prev.replace("\n", "\n" + note, 1)
        OUTPUT_FILE.write_text(prev, encoding="utf-8")
        log("Twitter: 0 fetched; kept the previous pull on disk")
        return 0
    OUTPUT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"Twitter: {fetched}/{total} accounts fetched ({failed} failed, {skipped} skipped"
        f", {n_tweets} tweets{', stopped early' if stopped_early else ''})")
    return 0


def main() -> int:
    if not SEEDS_FILE.exists():
        write_not_configured(f"seeds file missing: {SEEDS_FILE}")
        return 0
    token = os.environ.get("RECON_X_BEARER_TOKEN", "").strip()
    return run_official(token) if token else asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
