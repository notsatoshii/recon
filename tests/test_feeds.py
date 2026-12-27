"""Reddit through the feed service (2026-12-27) and the X collector's "nothing came back" rule."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import collect_reddit as cr  # noqa: E402
import collect_twitter as ct  # noqa: E402

NOW = datetime(2026, 12, 27, 8, 0, tzinfo=timezone.utc)


def feed(title="A post", at="2026-12-27T01:00:00.000Z", n=1):
    e = "".join(f'<entry><id>https://www.reddit.com/r/x/comments/{i}/a/</id><title><![CDATA[{title} {i}]]></title>'
                f'<published>{at}</published><content type="html">&lt;p&gt;Body &amp;amp; text&lt;/p&gt;&lt;p&gt;- (/u/me) '
                f'&lt;a href="x"&gt;December 26, 2026&lt;/a&gt;&lt;/p&gt;</content></entry>' for i in range(n))
    return f'<feed xmlns="http://www.w3.org/2005/Atom">{e}</feed>'


class Reddit(unittest.TestCase):
    def go(self, get, cache=None):
        t = [0.0]
        cache = {} if cache is None else cache
        got, errs = cr.collect(NOW, cache, get=get, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
        return got, errs, cache, t[0]

    def test_parse_matches_the_package_builder_layout(self):
        items = cr.parse(feed(n=9), NOW)
        self.assertEqual(items[0], "- A post 0 https://www.reddit.com/r/x/comments/0/a/")
        self.assertEqual(items[1], "  Body & text")
        self.assertEqual(len(items), 10)

    def test_old_posts_are_dropped(self):
        self.assertEqual(cr.parse(feed(at="2026-12-01T00:00:00Z"), NOW), [])

    def test_not_ready_feed_is_asked_again(self):
        seen = {}

        def get(url):
            seen[url] = seen.get(url, 0) + 1
            if "Polymarket" in url and seen[url] == 1:
                raise urllib.error.HTTPError(url, 503, "x", {}, None)
            return feed()
        got, errs, _, _ = self.go(get)
        self.assertIn("Polymarket", got)
        self.assertEqual(errs, {})
        self.assertEqual(sum(seen.values()), 22)

    def test_all_down_says_unavailable_and_stays_in_budget(self):
        def get(url):
            raise urllib.error.HTTPError(url, 503, "x", {}, None)
        got, errs, cache, spent = self.go(get)
        text, cached, missing = cr.render(NOW, got, errs, cache)
        self.assertIn("SOURCE UNAVAILABLE", text[:600])
        self.assertEqual((cached, missing), (0, 21))
        self.assertLessEqual(spent, cr.BUDGET + 60)

    def test_cache_only_under_48_h(self):
        cache = {"defi": {"at": (NOW - timedelta(hours=20)).isoformat(), "items": ["- a u"]},
                 "solana": {"at": (NOW - timedelta(hours=60)).isoformat(), "items": ["- b u"]}}
        text, cached, _ = cr.render(NOW, {}, {}, cache)
        self.assertEqual(cached, 1)
        self.assertIn("r/defi (cached from", text)
        self.assertNotIn("SOURCE UNAVAILABLE", text)


class Twitter(unittest.TestCase):
    def go(self, tweets, error_msg=None):
        acc = types.SimpleNamespace(username="burner", active=True, error_msg=error_msg)

        class API:
            def __init__(self, *a, **k):
                async def info(): return [{"active": True}]
                async def get_all(): return [acc]
                self.pool = types.SimpleNamespace(accounts_info=info, get_all=get_all)
            def user_tweets(self, uid, limit): return tweets
            def search(self, q, limit): return []

        async def gather(x): return x
        logger = types.ModuleType("twscrape.logger"); logger.set_log_level = lambda _: None
        mod = types.ModuleType("twscrape"); mod.API, mod.gather = API, gather
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(sys.modules, {"twscrape": mod, "twscrape.logger": logger}), \
                mock.patch.object(ct, "OUTPUT_FILE", Path(d) / "latest.md"), \
                mock.patch.object(ct, "load_seeds", lambda: {"vc": ["a"]}), \
                mock.patch.object(ct, "load_id_cache", lambda: {"a": 1}), mock.patch.object(ct, "save_id_cache", lambda c: None):
            asyncio.run(ct.run())
            return (Path(d) / "latest.md").read_text(encoding="utf-8")

    def test_zero_tweets_is_unavailable_not_empty_accounts(self):
        self.assertIn("SOURCE UNAVAILABLE", self.go([])[:300])

    def test_suspension_is_named(self):
        self.assertIn("suspended", self.go([], "(64) Your account is suspended"))

    def test_tweets_are_written(self):
        t = types.SimpleNamespace(date=datetime.now(timezone.utc), likeCount=1, retweetCount=0, replyCount=0,
                                  user=None, rawContent="hello", url="https://x.com/a/status/1")
        out = self.go([t])
        self.assertIn("hello", out)
        self.assertNotIn("SOURCE UNAVAILABLE", out)


class OfficialX(unittest.TestCase):
    def go(self, get, runs=1, handles=120):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ct, "OUTPUT_FILE", Path(d) / "latest.md"), \
                mock.patch.object(ct, "load_seeds", lambda: {"vc": [f"Handle{i:07d}" for i in range(handles)]}), \
                mock.patch.object(ct, "load_id_cache", lambda: {"handle0000001": 7}):
            for _ in range(runs):
                ct.run_official("tok", get=get)
            return (Path(d) / "latest.md").read_text(encoding="utf-8")

    def test_queries_fit_and_cover_every_handle(self):
        hs = [f"Handle{i:07d}" for i in range(112)]
        qs = ct.official_queries(hs)
        self.assertTrue(all(len(q) <= 512 and q.count("(") == q.count(")") == 1 for q in qs))
        self.assertTrue(all(sum(f"from:{h}" in q for q in qs) == 1 for h in hs))

    def test_posts_and_daily_cap_hold_across_reruns(self):
        asked = []

        def get(tok, p):
            asked.append(p["max_results"])
            return {"data": [{"id": "9", "author_id": "7", "text": "big news", "created_at": "2026-12-27T01:00:00.000Z",
                              "public_metrics": {"like_count": 5}}]}
        out = self.go(get, runs=3)
        self.assertEqual(sum(asked), 50)
        self.assertIn("### @Handle0000001", out)
        self.assertIn("https://x.com/Handle0000001/status/9", out)

    def test_no_credit_is_named_and_stops(self):
        calls = []

        def get(tok, p):
            calls.append(1)
            raise urllib.error.HTTPError("u", 402, "x", {}, None)
        self.assertIn("no credits left", self.go(get)[:400])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
