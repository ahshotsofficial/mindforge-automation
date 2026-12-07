#!/usr/bin/env python3
"""
Mindforge - Phase 2 viral research tests.

Run:  python test_research.py

No test touches the network: every HTTP call goes through an injected fake.
Production state.json / content_map.json / uploads.json are never written.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import generate as g  # noqa: E402
import research as r  # noqa: E402
import youtube_uploader as yu  # noqa: E402

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
CHANNEL = {"name": "Test Channel", "channel_id": "UC_test_channel_00000000"}


def rss_xml(entries, feed_title="Test Channel"):
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns:media="http://search.yahoo.com/mrss/">',
        "<title>%s</title>" % escape(feed_title),
    ]
    for entry in entries:
        views = entry.get("views")
        stats = ('<media:statistics views="%s"/>' % views) if views is not None else ""
        parts.append(
            "<entry>"
            "<id>yt:video:%(id)s</id>"
            "<yt:videoId>%(id)s</yt:videoId>"
            "<yt:channelId>UC_test</yt:channelId>"
            "<title>%(title)s</title>"
            '<link rel="alternate" href="https://www.youtube.com/watch?v=%(id)s"/>'
            "<published>%(published)s</published>"
            "<media:group><media:community>%(stats)s</media:community></media:group>"
            "</entry>" % {
                "id": entry["id"],
                "title": escape(entry["title"]),
                "published": entry.get("published", "2026-11-20T00:00:00+00:00"),
                "stats": stats,
            })
    parts.append("</feed>")
    return "".join(parts)


class FakeHttp:
    """Minimal urlopen replacement keyed by URL substring."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def __call__(self, url, timeout=12, headers=None):
        self.calls.append(url)
        for key, value in self.responses.items():
            if key in url:
                if callable(value):
                    value = value()
                if isinstance(value, Exception):
                    raise value
                if isinstance(value, bytes):
                    return value
                return str(value).encode("utf-8")
        raise OSError("unexpected URL: %s" % url)


class FakeJson:
    """Minimal JSON-API replacement keyed by resource substring."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def __call__(self, url, timeout=12, headers=None):
        self.calls.append(url)
        for key, value in self.responses.items():
            if key in url:
                if callable(value):
                    value = value()
                if isinstance(value, Exception):
                    raise value
                return value
        raise OSError("unexpected URL: %s" % url)


def video(title, views=100, channel="Test Channel", channel_id="UC_test",
          published="2026-11-20T00:00:00Z", **extra):
    record = {
        "channel": channel,
        "channel_id": channel_id,
        "video_id": "vid_%d" % (abs(hash((title, views))) % 10 ** 8),
        "url": "https://www.youtube.com/watch?v=vid",
        "title": title,
        "published_at": published,
        "views": views,
        "views_source": "rss" if views is not None else None,
        "duration_seconds": None,
        "is_short": None,
        "source": "rss",
    }
    record.update(extra)
    return record


class TempResearch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mf_research_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.outdir = self.tmp / "research"
        self.history_path = self.tmp / "research_history.json"
        self.config_path = self.tmp / "research_config.json"
        self.manual_path = self.outdir / "manual_candidates.json"
        self.content_map_path = self.tmp / "content_map.json"
        self.state_path = self.tmp / "state.json"
        self.config = r.default_config()

    def write_config(self, **overrides):
        config = json.loads(json.dumps(self.config))
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key] = r._deep_merge(config[key], value)
            else:
                config[key] = value
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        return config

    def write_manual(self, candidates):
        self.manual_path.parent.mkdir(parents=True, exist_ok=True)
        self.manual_path.write_text(json.dumps({
            "version": 1, "candidates": candidates,
        }), encoding="utf-8")

    def write_repetition(self, blocked=(), statuses=None):
        statuses = statuses or {}
        self.content_map_path.write_text(json.dumps({
            "version": 1,
            "topics": {
                topic: {"status": statuses.get(topic, "made"),
                        "dates": ["2026-11-01"]}
                for topic in blocked
            },
            "date_index": {},
        }), encoding="utf-8")
        self.state_path.write_text(json.dumps({
            "used_topics": list(blocked),
            "history": [],
            "topics_by_date": {},
        }), encoding="utf-8")

    def run_research(self, offline=True, http_get=None, http_get_json=None,
                     env=None, persist=True, now=NOW):
        return r.run_research(
            offline=offline,
            config_path=self.config_path,
            outdir=self.outdir,
            history_path=self.history_path,
            manual_path=self.manual_path,
            persist=persist,
            http_get=http_get,
            http_get_json=http_get_json,
            content_map_path=self.content_map_path,
            state_path=self.state_path,
            now=now,
            env=env if env is not None else {},
        )


# ---------------------------------------------------------------------------
# RSS parsing
# ---------------------------------------------------------------------------
class TestRss(TempResearch):
    def test_parse_rss_views_urls_and_missing_duration(self):
        xml_text = rss_xml([
            {"id": "aaa", "title": "Why sleep matters", "views": 1000},
            {"id": "bbb", "title": "How habits form", "views": 2500},
            {"id": "ccc", "title": "No stats here", "views": None},
        ])
        videos, feed_title = r.parse_rss(xml_text, CHANNEL)
        self.assertEqual(feed_title, "Test Channel")
        self.assertEqual(len(videos), 3)
        self.assertEqual(videos[0]["views"], 1000)
        self.assertEqual(videos[0]["url"], "https://www.youtube.com/watch?v=aaa")
        self.assertEqual(videos[0]["views_source"], "rss")
        self.assertIsNone(videos[0]["duration_seconds"])
        self.assertIsNone(videos[0]["is_short"])
        self.assertIsNone(videos[2]["views"])
        self.assertIsNone(videos[2]["views_source"])

    def test_parse_rss_uses_channel_name_fallback(self):
        videos, _title = r.parse_rss(rss_xml([
            {"id": "aaa", "title": "Test", "views": 1},
        ]), {"channel_id": "UC_test"})
        self.assertEqual(videos[0]["channel"], "Test Channel")
        self.assertEqual(videos[0]["channel_id"], "UC_test")

    def test_parse_rss_malformed_xml_raises(self):
        with self.assertRaises(ET.ParseError):
            r.parse_rss("<feed><entry>", CHANNEL)

    def test_fetch_rss_network_failure_is_returned_not_raised(self):
        fake = FakeHttp({"UC_test": urllib.error.URLError("offline")})
        videos, error = r.fetch_rss(CHANNEL, self.config, http_get=fake)
        self.assertEqual(videos, [])
        self.assertIn("URLError", error)

    def test_fetch_rss_missing_channel_id(self):
        videos, error = r.fetch_rss({"name": "x"}, self.config,
                                    http_get=FakeHttp())
        self.assertEqual(videos, [])
        self.assertEqual(error, "missing_channel_id")


# ---------------------------------------------------------------------------
# Outlier maths
# ---------------------------------------------------------------------------
class TestOutliers(unittest.TestCase):
    def test_median(self):
        self.assertEqual(r._median([3, 1, 2]), 2.0)
        self.assertEqual(r._median([1, 2, 3, 4]), 2.5)
        self.assertIsNone(r._median([]))
        self.assertIsNone(r._median([None, None]))

    def test_score_landmarks(self):
        self.assertEqual(r.outlier_score(100, 100), 0.0)
        self.assertEqual(r.outlier_score(300, 100), 61.3)
        self.assertEqual(r.outlier_score(600, 100), 100.0)
        self.assertEqual(r.outlier_score(1200, 100), 100.0)
        self.assertEqual(r.outlier_score(50, 100), 0.0)

    def test_score_missing_or_invalid_is_none(self):
        self.assertIsNone(r.outlier_score(None, 100))
        self.assertIsNone(r.outlier_score(100, None))
        self.assertIsNone(r.outlier_score(100, 0))
        self.assertIsNone(r.outlier_score(-1, 100))

    def test_insufficient_sample_withholds_ratio(self):
        videos = [video("A", 100), video("B", 500)]
        analysed, channels, warnings = r.analyse_outliers(videos)
        self.assertEqual(channels[0]["sample_size"], 2)
        self.assertEqual(channels[0]["confidence"], "insufficient")
        for item in analysed:
            self.assertIsNone(item["outlier"]["ratio"])
            self.assertIsNone(item["outlier"]["score"])
            self.assertFalse(item["outlier"]["is_outlier"])
        self.assertTrue(any("need 3" in warning for warning in warnings))

    def test_missing_views_never_invented(self):
        videos = [video("A", 100), video("B", 100), video("C", 300),
                  video("D", None)]
        analysed, channels, _warnings = r.analyse_outliers(videos)
        missing = next(item for item in analysed if item["title"] == "D")
        self.assertIsNone(missing["views"])
        self.assertIsNone(missing["outlier"]["ratio"])
        self.assertIsNone(missing["outlier"]["score"])
        self.assertEqual(missing["outlier"]["confidence"], "none")
        self.assertEqual(channels[0]["views_available"], 3)

    def test_outlier_detection_and_ratio(self):
        videos = [video("A", 100), video("B", 100), video("C", 100),
                  video("D", 300), video("E", 600)]
        analysed, channels, _warnings = r.analyse_outliers(videos)
        by_title = {item["title"]: item for item in analysed}
        self.assertEqual(channels[0]["median_views"], 100.0)
        self.assertTrue(by_title["D"]["outlier"]["is_outlier"])
        self.assertEqual(by_title["D"]["outlier"]["ratio"], 3.0)
        self.assertTrue(by_title["E"]["outlier"]["is_outlier"])
        self.assertEqual(by_title["E"]["outlier"]["score"], 100.0)
        self.assertFalse(by_title["A"]["outlier"]["is_outlier"])

    def test_channels_use_their_own_median(self):
        videos = [
            video("A1", 100, channel="A", channel_id="UC_A"),
            video("A2", 100, channel="A", channel_id="UC_A"),
            video("A3", 100, channel="A", channel_id="UC_A"),
            video("B1", 1000, channel="B", channel_id="UC_B"),
            video("B2", 1000, channel="B", channel_id="UC_B"),
            video("B3", 5000, channel="B", channel_id="UC_B"),
        ]
        analysed, channels, _warnings = r.analyse_outliers(videos)
        by_title = {item["title"]: item for item in analysed}
        self.assertEqual(by_title["A2"]["outlier"]["ratio"], 1.0)
        self.assertEqual(by_title["B3"]["outlier"]["ratio"], 5.0)
        self.assertEqual(len(channels), 2)


# ---------------------------------------------------------------------------
# Hook analysis
# ---------------------------------------------------------------------------
class TestHooks(TempResearch):
    def test_patterns_are_extracted_from_titles(self):
        videos = [
            video("Why your brain craves novelty", 100),
            video("How habits actually form", 200),
            video("Stop trying harder", 300),
            video("5 signs you are burned out", 400),
            video("Your brain is lying to you", 500),
        ]
        videos, _channels, _warnings = r.analyse_outliers(videos, self.config)
        hooks = r.analyse_hooks(videos, self.config)
        rows = {row["id"]: row for row in hooks["patterns"]}
        self.assertEqual(rows["why"]["samples"], 1)
        self.assertEqual(rows["how"]["samples"], 1)
        self.assertEqual(rows["stop"]["samples"], 1)
        self.assertEqual(rows["number"]["samples"], 1)
        self.assertEqual(rows["you"]["samples"], 1)   # "Your brain is lying to you"
        self.assertEqual(hooks["analysed_videos"], 5)

    def test_no_ratio_without_views(self):
        videos = [video("Why this happens", None) for _ in range(4)]
        hooks = r.analyse_hooks(videos, self.config)
        why = next(row for row in hooks["patterns"] if row["id"] == "why")
        self.assertEqual(why["samples"], 4)
        self.assertIsNone(why["median_ratio"])
        self.assertIsNone(why["median_outlier_score"])

    def test_transcript_opening_is_used(self):
        videos = [video("Untitled", 100, transcript="Why do you procrastinate? Because...")]
        hooks = r.analyse_hooks(videos, self.config)
        self.assertEqual(hooks["fields"], "titles+transcript_openings")
        self.assertIn("transcript", hooks["fields"])
        why = next(row for row in hooks["patterns"] if row["id"] == "why")
        self.assertEqual(why["samples"], 1)

    def test_patterns_are_structures_not_copied_scripts(self):
        hooks = r.analyse_hooks([video("Why x", 1)], self.config)
        for row in hooks["patterns"]:
            self.assertIn("structure", row)
            self.assertNotIn("script", row["structure"].lower())
            self.assertLessEqual(len(row.get("examples") or []), 3)


class TestTopics(TempResearch):
    def _rank(self, videos, blocked=(), bank_topics=None, statuses=None):
        repetition = {
            "blocked_topics": sorted(blocked),
            "statuses": statuses or {},
            "last_dates": {},
        }
        return r.rank_topics(
            videos, config=self.config, repetition=repetition,
            bank_topics=bank_topics if bank_topics is not None else g_bank_topics(),
            now=NOW)

    def test_guess_topic_and_tokens(self):
        self.assertEqual(r.guess_topic("Why Your Brain Craves Novelty"),
                         "Why Your Brain Craves Novelty")
        self.assertEqual(r.guess_topic("   "), "Untitled topic")
        self.assertEqual(r.topic_tokens("The Zeigarnik Effect"), ["zeigarnik", "effect"])

    def test_strong_bank_topic_ranks_first_and_explains_why(self):
        videos = [
            video("Filler One", 100), video("Filler Two", 100),
            video("Filler Three", 100),
            video("Negativity Bias Explained", 600),
            video("Negativity Bias Explained Again", 600),
            video("Random Cooking Tips", 100),
        ]
        rows = self._rank(videos)
        top = rows[0]
        self.assertEqual(top["bank_topic"], "Negativity Bias")
        self.assertTrue(top["in_bank"])
        self.assertFalse(top["blocked"])
        self.assertEqual(top["scores"]["outlier"], 100.0)
        self.assertIsNotNone(top["scores"]["final"])
        self.assertTrue(top["reasons"])
        self.assertIn("Maps to bank topic", " ".join(top["reasons"]))
        self.assertEqual(rows[0]["rank"], 1)
        # every row carries a transparent score block
        for row in rows:
            self.assertEqual(
                set(row["scores"]),
                {"audience_interest", "recency", "outlier", "niche_relevance",
                 "repetition_penalty", "repetition_freedom", "final"})

    def test_repetition_penalty_lowers_score_and_marks_blocked(self):
        videos = [
            video("Filler One", 100), video("Filler Two", 100),
            video("Filler Three", 100),
            video("Negativity Bias Explained", 600),
        ]
        free = self._rank(videos)
        blocked = self._rank(videos, blocked={"Negativity Bias"},
                            statuses={"Negativity Bias": "made"})
        free_row = next(row for row in free if row["bank_topic"] == "Negativity Bias")
        blocked_row = next(row for row in blocked if row["bank_topic"] == "Negativity Bias")
        self.assertFalse(free_row["blocked"])
        self.assertTrue(blocked_row["blocked"])
        self.assertEqual(blocked_row["scores"]["repetition_penalty"], 100.0)
        self.assertLess(blocked_row["scores"]["final"], free_row["scores"]["final"])
        self.assertIn("Repetition risk", " ".join(blocked_row["reasons"]))

    def test_same_topic_cluster_is_one_row(self):
        videos = [
            video("Brain Craves Novelty Daily", 100),
            video("Brain Craves Novelty Daily Now", 500),
            video("Brain Craves Novelty Daily Again", 200),
        ]
        rows = self._rank(videos)
        matching = [row for row in rows if "brain craves novelty" in row["topic"].lower()]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["evidence"]["videos"], 3)

    def test_no_views_means_low_confidence_and_null_components(self):
        videos = [video("Negativity Bias Explained", None) for _ in range(3)]
        rows = self._rank(videos)
        row = rows[0]
        self.assertEqual(row["confidence"], "low")
        self.assertIsNone(row["scores"]["audience_interest"])
        self.assertIsNone(row["scores"]["outlier"])
        self.assertIsNone(row["evidence"]["median_views"])
        self.assertTrue(any("No public view counts" in reason for reason in row["reasons"]))

    def test_bank_match(self):
        bank = g_bank_topics()
        match, score = r._match_bank_topic("Negativity Bias Explained", bank)
        self.assertEqual(match, "Negativity Bias")
        self.assertGreaterEqual(score, 0.5)
        self.assertEqual(r._match_bank_topic("Underwater Basket Weaving", bank), (None, 0.0))

    def test_offline_bank_fallback_skips_blocked_and_invents_nothing(self):
        bank = ["Negativity Bias", "Anchoring", "The Zeigarnik Effect"]
        repetition = {"blocked_topics": ["Negativity Bias"], "statuses": {},
                      "last_dates": {}}
        rows = r.rank_bank_fallback(bank, self.config, repetition, NOW)
        topics = {row["topic"] for row in rows}
        self.assertNotIn("Negativity Bias", topics)
        self.assertIn("Anchoring", topics)
        for row in rows:
            self.assertTrue(row["in_bank"])
            self.assertEqual(row["confidence"], "low")
            self.assertIsNone(row["scores"]["audience_interest"])
            self.assertIsNone(row["scores"]["outlier"])
            self.assertEqual(row["evidence"]["videos"], 0)
            self.assertEqual(row["source"], "offline_bank_fallback")


class TestNicheFiltering(TempResearch):
    def _detailed(self, videos, blocked=(), bank_topics=None, statuses=None):
        repetition = {
            "blocked_topics": sorted(blocked),
            "statuses": statuses or {},
            "last_dates": {},
        }
        return r.rank_topics_detailed(
            videos, config=self.config, repetition=repetition,
            bank_topics=bank_topics if bank_topics is not None else g_bank_topics(),
            now=NOW)

    def test_relevant_psychology_video_is_accepted(self):
        videos = [
            video("Filler One", 100), video("Filler Two", 100),
            video("Filler Three", 100),
            video("How Habits Rewire Your Brain", 400),
        ]
        accepted, _rejected = self._detailed(videos)
        row = next(row for row in accepted
                   if "habit" in row["topic"].lower())
        self.assertTrue(row["accepted"])
        self.assertIsNone(row["rejection_reason"])
        self.assertTrue(row["niche_signals"]["priority"])
        self.assertGreaterEqual(row["scores"]["niche_relevance"], 25.0)
        self.assertIn("Accepted", " ".join(row["reasons"]))

    def test_gta_gaming_video_is_rejected(self):
        videos = [
            video("Filler One", 100), video("Filler Two", 100),
            video("Filler Three", 100),
            video("GTA 6 Thoughts", 100000),
        ]
        accepted, rejected = self._detailed(videos)
        self.assertFalse(any("gta" in row["topic"].lower() for row in accepted))
        row = next(row for row in rejected if "gta" in row["topic"].lower())
        self.assertFalse(row["accepted"])
        self.assertIn("gta", row["rejection_reason"].lower())
        self.assertIn("gta", row["niche_signals"]["excluded"])

    def test_unrelated_entertainment_video_is_rejected(self):
        videos = [
            video("Taylor Swift Drama Explained", 100000),
            video("Kardashian Gossip Update", 80000),
        ]
        accepted, rejected = self._detailed(videos)
        self.assertEqual(accepted, [])
        self.assertEqual(len(rejected), 2)
        for row in rejected:
            self.assertFalse(row["accepted"])
            self.assertIn("excluded signal", row["rejection_reason"].lower())
            self.assertTrue(row["niche_signals"]["excluded"])

    def test_psychology_angle_survives_soft_entertainment_penalty(self):
        accepted, rejected = self._detailed([
            video("The Psychology of Movies and Anxiety", 500),
        ])
        self.assertEqual(rejected, [])
        self.assertEqual(len(accepted), 1)
        row = accepted[0]
        self.assertTrue(row["accepted"])
        self.assertIn("psychology", row["niche_signals"]["priority"])
        self.assertIn("psychology", row["niche_signals"]["broad"])
        # "anxiety" is a genuinely specific concept, so the broad framing word
        # plus the soft entertainment penalty still passes.
        self.assertIn("anxiety", row["niche_signals"]["specific"])
        # "movie" is only a soft penalty, not a hard exclusion.
        self.assertIn("movie", row["niche_signals"]["negative"])

    def test_relevant_low_view_outlier_is_retained(self):
        videos = [
            video("Filler One", 100), video("Filler Two", 100),
            video("Filler Three", 100),
            video("GTA 6 Viral Moment", 50000),
            video("How Anxiety Shapes Memory", 400),
        ]
        accepted, rejected = self._detailed(videos)
        row = next(row for row in accepted
                   if "anxiety" in row["topic"].lower())
        self.assertTrue(row["accepted"])
        self.assertGreater(row["scores"]["outlier"], 0)
        self.assertEqual(row["evidence"]["outliers"], 1)
        self.assertFalse(any("gta" in item["topic"].lower() for item in accepted))
        self.assertTrue(any("gta" in item["topic"].lower() for item in rejected))

    def test_used_bank_topic_is_blocked_from_generation(self):
        videos = [
            video("Filler One", 100), video("Filler Two", 100),
            video("Filler Three", 100),
            video("Negativity Bias Explained", 600),
        ]
        accepted, _rejected = self._detailed(
            videos, blocked={"Negativity Bias"},
            statuses={"Negativity Bias": "made"})
        row = next(row for row in accepted
                   if row["bank_topic"] == "Negativity Bias")
        self.assertTrue(row["blocked"])
        self.assertEqual(row["scores"]["repetition_penalty"], 100.0)
        self.assertIn("Repetition risk", " ".join(row["reasons"]))
        self.assertNotIn(row, [item for item in accepted if not item["blocked"]])

    def test_no_valid_recommendations_leaves_phase1_in_charge(self):
        self.write_config()
        self.write_manual([
            {"title": "GTA 6 Thoughts", "views": 100000,
             "channel": "Manual", "video_id": "m1"},
            {"title": "Taylor Swift Drama Explained", "views": 50000,
             "channel": "Manual", "video_id": "m2"},
        ])
        report = self.run_research(offline=False, http_get=FakeHttp({}))
        self.assertEqual(report["mode"], "manual")
        self.assertEqual(report["stats"]["videos_relevant"], 0)
        self.assertEqual(report["stats"]["videos_irrelevant"], 2)
        self.assertGreater(report["stats"]["topics_rejected"], 0)
        self.assertEqual(report["topics"], [])
        self.assertEqual(report["recommendations"], [])
        self.assertTrue(any("Phase 1" in note for note in report["notes"]))

    def test_offline_fallback_is_still_labelled_and_accepted(self):
        self.write_config()
        report = self.run_research(offline=True, persist=False)
        self.assertGreater(len(report["topics"]), 0)
        self.assertGreater(len(report["recommendations"]), 0)
        for row in report["topics"]:
            self.assertTrue(row["accepted"])
            self.assertEqual(row["source"], "offline_bank_fallback")

    def test_no_bank_match_for_generic_effect_tokens(self):
        videos = [
            video("Filler One", 100), video("Filler Two", 100),
            video("Filler Three", 100),
            video("The Effect Explained", 600),
        ]
        accepted, rejected = self._detailed(videos)
        self.assertEqual(accepted, [])
        self.assertTrue(any("effect" in row["topic"].lower() for row in rejected))
        for row in rejected:
            self.assertFalse(row["in_bank"])

    # -- Phase 5: strict acceptance rules ----------------------------------
    def test_single_broad_keyword_is_never_enough(self):
        for title in ("Brain", "Mental", "Dating", "Relationship Advice",
                      "Health Update"):
            accepted, rejected = self._detailed([video(title, 100)])
            self.assertEqual(accepted, [], title)
            self.assertTrue(rejected, title)
            self.assertFalse(rejected[0]["accepted"], title)
            self.assertIn("two distinct",
                          rejected[0]["rejection_reason"].lower(), title)

    def test_broad_keyword_with_supporting_context_is_accepted(self):
        accepted, rejected = self._detailed([
            video("How Anxiety Shapes Memory", 400),
        ])
        self.assertEqual(rejected, [])
        self.assertEqual(len(accepted), 1)
        row = accepted[0]
        self.assertTrue(row["accepted"])
        # The broad positive word "memory" may strengthen the score, but it is
        # not specific. "anxiety" is the genuinely specific concept.
        self.assertIn("memory", row["niche_signals"]["broad"])
        self.assertIn("anxiety", row["niche_signals"]["specific"])
        self.assertNotIn("memory", row["niche_signals"]["specific"])

    def test_broad_word_pairs_are_never_specific(self):
        for title in ("Memory and Focus", "Confidence and Motivation",
                      "Stress and Sleep", "Love and Fear", "Brain and Memory"):
            accepted, rejected = self._detailed([video(title, 100)])
            self.assertEqual(accepted, [], title)
            self.assertEqual(len(rejected), 1, title)
            row = rejected[0]
            self.assertFalse(row["accepted"], title)
            self.assertEqual(row["niche_signals"]["specific"], [], title)
            self.assertTrue(row["niche_signals"]["broad"], title)
            self.assertIn("no specific psychology concept",
                          row["rejection_reason"].lower(), title)

    def test_two_specific_psychology_signals_are_accepted(self):
        accepted, _rejected = self._detailed([
            video("How Anxiety Rewires Your Habits", 400),
        ])
        self.assertEqual(len(accepted), 1)
        self.assertTrue(accepted[0]["accepted"])
        self.assertTrue(accepted[0]["niche_signals"]["specific"])

    def test_one_strong_specific_concept_is_enough(self):
        # Phase 6A: a curated, specific concept no longer needs a second
        # unrelated signal. "Dysregulation" is the minimal case.
        for title in ("Dysregulation", "Why Maslow's Hierarchy Of Needs Matters"):
            accepted, rejected = self._detailed([video(title, 400)])
            self.assertEqual(rejected, [], title)
            self.assertEqual(len(accepted), 1, title)
            self.assertTrue(accepted[0]["accepted"], title)
            self.assertTrue(accepted[0]["niche_signals"]["specific"], title)

    def test_phase6_false_negatives_are_accepted(self):
        titles = [
            "Why Maslow's Hierarchy Of Needs Matters",
            "How gaslighting actually works",
            "What love bombing really is",
            "The signs of a narcissistic relationship",
            "Why narcissistic abuse is hard to see",
            "How narcissistic are you?",
            "Why codependent may be the wrong label",
            "What is borderline personality disorder?",
            "How Emotional Maturity Changes Who You Can Actually Love",
            "Being Betrayed In Love",
            "The Importance of a Breakdown",
            "How to Make Friends (and Keep Them)",
            "Why does romance feel so dead?",
            "The Problem with Over-Friendly People",
            "How To Know Yourself",
            "The most teachable moments might happen when parents aren't there",
        ]
        for title in titles:
            accepted, rejected = self._detailed([video(title, 400)])
            self.assertEqual(rejected, [], title)
            self.assertEqual(len(accepted), 1, title)
            self.assertTrue(accepted[0]["accepted"], title)
            self.assertTrue(accepted[0]["niche_signals"]["specific"], title)

    def test_phase6_semantic_bank_false_positive_is_rejected(self):
        title = "Why We Don't Have Much Choice in Dating (Despite the Apps)"
        bank = g_bank_topics()
        match, score = r._match_bank_topic(
            title, bank,
            broad_keywords=self.config["niche_rules"]["broad_keywords"])
        self.assertIsNone(match, (match, score))
        accepted, rejected = self._detailed([video(title, 600)])
        self.assertEqual(accepted, [])
        self.assertEqual(len(rejected), 1)
        self.assertFalse(rejected[0]["in_bank"])
        self.assertEqual(rejected[0]["niche_signals"]["specific"], [])
        self.assertIn("dating", rejected[0]["niche_signals"]["broad"])

    def test_single_ambiguous_token_never_maps_a_bank_concept(self):
        bank = g_bank_topics()
        broad = self.config["niche_rules"]["broad_keywords"]
        for title, concept in (
            ("Choice", "The Paradox of Choice"),
            ("Much Choice in Dating", "The Paradox of Choice"),
            ("Spotlight", "Spotlight Effect"),
            ("Flow", "Flow State"),
            ("IKEA Haul", "The IKEA Effect"),
        ):
            match, _score = r._match_bank_topic(
                title, bank, broad_keywords=broad)
            self.assertNotEqual(match, concept, title)

    def test_negation_and_opposite_thesis_do_not_map_by_token(self):
        bank = g_bank_topics()
        broad = self.config["niche_rules"]["broad_keywords"]
        for title, concept in (
            ("Why negativity is not the problem", "Negativity Bias"),
            ("Why we don't have much choice in dating", "The Paradox of Choice"),
        ):
            match, _score = r._match_bank_topic(
                title, bank, broad_keywords=broad)
            self.assertNotEqual(match, concept, title)

    # -- Phase 6A.1: natural BANK phrasing + context-sensitive relevance ----
    def test_all_240_synthetic_bank_forms_map_to_the_same_topic(self):
        bank = g_bank_topics()
        broad = self.config["niche_rules"]["broad_keywords"]
        forms = ["{t}", "How {t} works", "The truth about {t}",
                 "{t} explained", "What is {t}?"]
        misses = []
        for topic in bank:
            for form in forms:
                title = form.format(t=topic)
                match, score = r._match_bank_topic(
                    title, bank, extra_texts=[title],
                    broad_keywords=broad)
                if match != topic:
                    misses.append((title, topic, match, score))
        self.assertEqual(len(bank) * len(forms), 240)
        self.assertEqual(misses, [])

    def test_natural_bank_phrasings_are_accepted_without_cross_mapping(self):
        cases = [
            ("How the paradox of choice works", "The Paradox of Choice"),
            ("How the flow state works", "Flow State"),
            ("How the takeaway effect works", "The Takeaway Effect"),
            ("Understanding the anchor effect", "Anchoring"),
            ("What causes the illusion of transparency?",
             "Illusion of Transparency"),
            ("How attention residue affects focus", "Attention Residue"),
        ]
        for title, expected in cases:
            accepted, rejected = self._detailed([video(title, 400)])
            self.assertEqual(rejected, [], title)
            self.assertEqual(len(accepted), 1, title)
            row = accepted[0]
            self.assertTrue(row["accepted"], title)
            self.assertEqual(row["bank_topic"], expected, title)
            self.assertNotEqual(row["bank_topic"], None, title)

    def test_context_sensitive_false_positives_are_rejected(self):
        titles = [
            "Engine breakdown causes flight delays",
            "Market breakdown wipes out savings",
            "Server breakdown at the data center",
            "Breakdown cover for your car",
            "Romance scam warning issued by police",
            "Romantic dinner recipes",
            "Romance novel review",
            "Parenting a puppy",
            "Teachable machine tutorial",
            "How to use Teachable to sell courses",
            "Gaslighting in Among Us",
        ]
        for title in titles:
            accepted, rejected = self._detailed([video(title, 600)])
            self.assertEqual(accepted, [], title)
            self.assertEqual(len(rejected), 1, title)
            self.assertFalse(rejected[0]["accepted"], title)
            self.assertTrue(rejected[0]["rejection_reason"], title)

    def test_genuine_contextual_psychology_titles_are_accepted(self):
        titles = [
            "Emotional breakdown explained",
            "The Importance of a Breakdown",
            "Nervous breakdown recovery story",
            "Why does romance feel so dead?",
            "Parenting styles compared",
            "The most teachable moments might happen when parents aren't there",
            "How gaslighting actually works",
        ]
        for title in titles:
            accepted, rejected = self._detailed([video(title, 400)])
            self.assertEqual(rejected, [], title)
            self.assertEqual(len(accepted), 1, title)
            self.assertTrue(accepted[0]["accepted"], title)
            self.assertTrue(accepted[0]["niche_signals"]["specific"], title)

    def test_context_rules_are_not_blanket_accept_or_reject(self):
        # The same word must flip only on context, not on the word itself.
        cases = [
            ("Engine breakdown causes flight delays", False),
            ("Emotional breakdown explained", True),
            ("Romance scam warning issued by police", False),
            ("Why does romance feel so dead?", True),
            ("Parenting a puppy", False),
            ("Parenting styles compared", True),
            ("Teachable machine tutorial", False),
            ("The most teachable moments happen with parents", True),
        ]
        for title, expected in cases:
            accepted, _rejected = self._detailed([video(title, 400)])
            self.assertEqual(bool(accepted), expected, title)

    def test_anchor_and_contagion_stay_ambiguous_alone(self):
        bank = g_bank_topics()
        broad = self.config["niche_rules"]["broad_keywords"]
        for title in ("Anchor", "Contagion"):
            match, _score = r._match_bank_topic(
                title, bank, broad_keywords=broad)
            self.assertIsNone(match, title)

    def test_substring_words_never_trigger_keywords(self):
        self.assertFalse(r._keyword_present("dangerous", "anger"))
        self.assertFalse(r._keyword_present("5 dangerous discoveries", "anger"))
        self.assertTrue(r._keyword_present("anger", "anger"))
        accepted, rejected = self._detailed([
            video("5 of the most dangerous scientific discoveries", 400)])
        self.assertEqual(accepted, [])
        self.assertTrue(rejected)
        self.assertNotIn("anger", rejected[0]["niche_signals"]["specific"])
        self.assertNotIn("anger", rejected[0]["niche_signals"]["positive"])

    def test_new_terms_do_not_bypass_hard_exclusions(self):
        for title in (
            "Kardashian gaslighting update",
            "Minecraft narcissistic abuse explained",
            "Taylor Swift love bombing rumor",
        ):
            accepted, rejected = self._detailed([video(title, 400)])
            self.assertEqual(accepted, [], title)
            self.assertTrue(rejected, title)
            self.assertTrue(rejected[0]["niche_signals"]["excluded"], title)

    def test_accepted_reason_names_the_bank_concept(self):
        accepted, _rejected = self._detailed([video("Spotlight Effect", 500)])
        self.assertEqual(len(accepted), 1)
        reason = accepted[0]["rejection_reason"] or " ".join(
            accepted[0]["reasons"])
        self.assertTrue(reason.strip(), "accepted reason must not be empty")
        self.assertNotIn("signals:  (", reason)
        self.assertIn("spotlight", reason.lower())

    def test_unicode_apostrophe_label_is_readable(self):
        label = r.extract_topic(
            "Why We Don\u2019t Have Much Choice in Dating (Despite the Apps)")
        self.assertIn("Don't", label)
        self.assertNotIn("Don t", label)
        self.assertNotIn("Despite", label)
        self.assertEqual(r.extract_topic(None), "Untitled topic")

    def test_plural_and_possessive_keyword_matching(self):
        self.assertTrue(r._keyword_present("how memories shape decisions", "memory"))
        self.assertTrue(r._keyword_present("the biases we carry", "bias"))
        self.assertTrue(r._keyword_present("brain's reward system", "reward"))
        self.assertFalse(r._keyword_present("biologically unrelated", "bias"))

    def test_bank_match_uses_source_title_not_only_the_label(self):
        accepted, _rejected = self._detailed([
            video("Why Unfinished Tasks Haunt Your Memory | "
                  "The Zeigarnik Effect", 500),
        ])
        self.assertEqual(len(accepted), 1)
        row = accepted[0]
        self.assertNotIn("zeigarnik", row["topic"].lower())
        self.assertEqual(row["bank_topic"], "The Zeigarnik Effect")
        self.assertTrue(row["in_bank"])

    def test_manual_bank_topic_cannot_bypass_hard_exclusion(self):
        self.write_manual([{
            "title": "Kardashian Gossip Update",
            "views": 1000,
            "bank_topic": "Negativity Bias",
            "video_id": "m1",
        }])
        videos, _warnings = r.load_manual_candidates(
            self.manual_path, self.config)
        accepted, rejected = r.rank_topics_detailed(
            videos, self.config,
            repetition={"blocked_topics": [], "statuses": {}, "last_dates": {}},
            bank_topics=g_bank_topics(), now=NOW)
        self.assertEqual(accepted, [])
        self.assertTrue(rejected)
        self.assertIn("excluded", rejected[0]["rejection_reason"].lower())
        self.assertFalse(rejected[0]["accepted"])

    def test_excluded_word_only_in_secondary_title_keeps_cluster(self):
        videos = [
            video("Dopamine Habits Loop Prank", 100),
            video("Dopamine Habits Loop Reward", 500),
        ]
        accepted, rejected = self._detailed(videos)
        self.assertEqual(len(accepted), 1)
        row = accepted[0]
        self.assertTrue(row["accepted"])
        self.assertIn("prank", row["niche_signals"]["secondary_contextual"])
        self.assertEqual(rejected, [])

    def test_researched_secondary_hard_exclusion_keeps_cluster(self):
        videos = [
            video("Dopamine Habits Loop GTA", 100),
            video("Dopamine Habits Loop Reward", 500),
        ]
        accepted, rejected = self._detailed(videos)
        self.assertEqual(len(accepted), 1)
        row = accepted[0]
        self.assertTrue(row["accepted"])
        self.assertIn("gta", row["niche_signals"]["secondary_excluded"])
        self.assertEqual(rejected, [])

    def test_manual_excluded_title_cannot_hide_behind_representative(self):
        videos = [
            video("Dopamine Habits Loop Kardashian", 100, source="manual"),
            video("Dopamine Habits Loop Reward", 500),
        ]
        accepted, rejected = self._detailed(videos)
        self.assertEqual(accepted, [])
        self.assertEqual(len(rejected), 1)
        row = rejected[0]
        self.assertFalse(row["accepted"])
        self.assertIn("kardashian", row["niche_signals"]["manual_excluded"])
        self.assertIn("manual candidate title",
                      row["rejection_reason"].lower())

    def test_manual_contextual_exclusion_cannot_hide_behind_representative(self):
        videos = [
            video("Celebrity Gossip Update", 100, source="manual"),
            video("Celebrity Gossip Update Anxiety", 500),
        ]
        accepted, rejected = self._detailed(videos)
        self.assertEqual(accepted, [])
        self.assertEqual(len(rejected), 1)
        row = rejected[0]
        self.assertFalse(row["accepted"])
        self.assertIn("celebrity", row["niche_signals"]["manual_excluded"])
        self.assertIn("gossip", row["niche_signals"]["manual_excluded"])

    def test_broad_token_cannot_match_multiword_bank_concept(self):
        bank = g_bank_topics()
        broad = self.config["niche_rules"]["broad_keywords"]
        for title in ("Self", "Social", "Growth", "Motivation", "Attention",
                      "Memory", "Sleep"):
            match, score = r._match_bank_topic(
                title, bank, broad_keywords=broad)
            self.assertIsNone(match, title)
            self.assertLess(score, 0.5, title)

    def test_exact_and_strong_bank_concepts_still_match(self):
        bank = g_bank_topics()
        broad = self.config["niche_rules"]["broad_keywords"]
        for title in ("Negativity Bias", "Spotlight Effect",
                      "The Zeigarnik Effect", "Sleep & Memory Consolidation"):
            match, score = r._match_bank_topic(
                title, bank, broad_keywords=broad)
            self.assertEqual(match, title)
            self.assertEqual(score, 1.0)
        match, score = r._match_bank_topic(
            "Why Unfinished Tasks Haunt Your Memory | The Zeigarnik Effect",
            bank, broad_keywords=broad)
        self.assertEqual(match, "The Zeigarnik Effect")
        self.assertGreaterEqual(score, 0.9)

    def test_exact_bank_concept_can_supply_specific_evidence(self):
        accepted, rejected = self._detailed([video("Spotlight Effect", 500)])
        self.assertEqual(rejected, [])
        self.assertEqual(len(accepted), 1)
        row = accepted[0]
        self.assertTrue(row["accepted"])
        self.assertEqual(row["bank_topic"], "Spotlight Effect")
        self.assertTrue(row["in_bank"])
        self.assertIn("Maps to bank topic", " ".join(row["reasons"]))

    def test_contextual_exclusions_allow_psychology_framing(self):
        for title in ("The Psychology of Gossip", "Why We Gossip"):
            accepted, rejected = self._detailed([video(title, 400)])
            self.assertEqual(rejected, [], title)
            self.assertEqual(len(accepted), 1, title)
            row = accepted[0]
            self.assertTrue(row["accepted"], title)
            self.assertIn("gossip",
                          row["niche_signals"]["contextual_excluded"], title)
            self.assertTrue(row["niche_signals"]["specific"], title)

    def test_unframed_gossip_celebrity_and_prank_are_rejected(self):
        cases = {
            "Celebrity Gossip Update": {"celebrity", "gossip"},
            "Why You Should Care About Celebrity Gossip":
                {"celebrity", "gossip"},
            "Prank Video Compilation": {"prank"},
            "Kardashian Gossip Update": {"kardashian"},
            "Taylor Swift Drama": {"taylor swift"},
        }
        for title, expected in cases.items():
            accepted, rejected = self._detailed([video(title, 500)])
            self.assertEqual(accepted, [], title)
            self.assertEqual(len(rejected), 1, title)
            row = rejected[0]
            self.assertFalse(row["accepted"], title)
            signals = row["niche_signals"]
            seen = set(signals["excluded"]) | set(
                signals["contextual_excluded"])
            self.assertTrue(expected & seen, title)
            self.assertIn("excluded", row["rejection_reason"].lower(), title)

    def test_malformed_text_is_handled_safely(self):
        result = r._assess_niche(None, None, self.config)
        self.assertFalse(result["accepted"])
        self.assertIsInstance(result["reason"], str)
        self.assertEqual(r.topic_tokens(None), [])
        self.assertEqual(r.extract_topic("   "), "Untitled topic")

    def test_manual_candidate_exclusion_blocks_recommendation(self):
        self.write_config()
        self.write_manual([{
            "title": "GTA 6 Thoughts",
            "views": 1000,
            "bank_topic": "Negativity Bias",
            "video_id": "m1",
        }])
        report = self.run_research(offline=False, http_get=FakeHttp({}))
        self.assertEqual(report["topics"], [])
        self.assertEqual(report["recommendations"], [])
        self.assertEqual(report["stats"]["videos_relevant"], 0)
        self.assertEqual(report["stats"]["videos_irrelevant"], 1)

    def test_max_recommendations_caps_all_lists_and_keeps_order(self):
        self.write_config(limits={"max_recommendations": 2})
        report = self.run_research(offline=True, persist=False)
        self.assertLessEqual(len(report["topics"]), 2)
        self.assertLessEqual(len(report["recommendations"]), 2)
        self.assertLessEqual(len(report["rejected_topics"]), 2)
        self.assertGreater(report["stats"]["topics_total"], 2)
        expected = [row["topic"] for row in report["topics"]
                    if row["in_bank"] and not row["blocked"]][:2]
        self.assertEqual([row["topic"] for row in report["recommendations"]],
                         expected)

    def test_recommendations_are_selected_before_topic_cap(self):
        self.write_config(limits={"max_recommendations": 1})
        self.write_manual([
            {"title": "Anxiety Rewires Habits", "views": 1000000,
             "channel": "Manual", "video_id": "m1"},
            {"title": "Negativity Bias Explained", "views": 100,
             "channel": "Manual", "video_id": "m2"},
            {"title": "Spotlight Effect Explained", "views": 100,
             "channel": "Manual", "video_id": "m3"},
            {"title": "Filler One", "views": 100,
             "channel": "Manual", "video_id": "m4"},
        ])
        report = self.run_research(offline=False, http_get=FakeHttp({}))
        self.assertEqual(len(report["topics"]), 1)
        top = report["topics"][0]
        self.assertFalse(top["in_bank"])
        self.assertEqual(len(report["recommendations"]), 1)
        rec = report["recommendations"][0]
        self.assertTrue(rec["in_bank"])
        self.assertTrue(rec["accepted"])
        # The recommendation came from the full ranked list, not from the
        # already-capped non-bank `topics` slice.
        self.assertNotEqual(rec["topic"], top["topic"])

    def test_rejected_topics_cap_uses_actual_rejected_rows(self):
        self.write_config(limits={"max_recommendations": 2})
        self.write_manual([
            {"title": "Negativity Bias Explained", "views": 500,
             "channel": "Manual", "video_id": "m1"},
            {"title": "GTA 6 Thoughts", "views": 100000,
             "channel": "Manual", "video_id": "m2"},
            {"title": "Taylor Swift Drama", "views": 90000,
             "channel": "Manual", "video_id": "m3"},
            {"title": "Kardashian Gossip Update", "views": 80000,
             "channel": "Manual", "video_id": "m4"},
            {"title": "Prank Video Compilation", "views": 70000,
             "channel": "Manual", "video_id": "m5"},
        ])
        report = self.run_research(offline=False, http_get=FakeHttp({}))
        self.assertEqual(len(report["rejected_topics"]), 2)
        self.assertGreater(report["stats"]["topics_rejected_total"], 2)
        for row in report["rejected_topics"]:
            self.assertFalse(row["accepted"])

    def test_legacy_config_affects_runtime_relevance(self):
        # A legacy config has no `niche_rules`; its niche_keywords are promoted
        # to live priority signals at runtime, not merely in load_config().
        self.config_path.write_text(json.dumps({
            "niche_keywords": ["customsignal"],
            "limits": {"max_recommendations": 10},
        }), encoding="utf-8")
        self.write_manual([{
            "title": "Customsignal and Anxiety", "views": 500,
            "channel": "Manual", "video_id": "m1",
        }])
        report = self.run_research(offline=False, http_get=FakeHttp({}))
        row = next(row for row in report["topics"]
                   if "customsignal" in row["topic"].lower())
        self.assertTrue(row["accepted"])
        self.assertIn("customsignal", row["niche_signals"]["priority"])
        self.assertIn("customsignal",
                      report["config"]["niche_rules"]["priority_keywords"])


def g_bank_topics():
    return [entry["topic"] for entry in g.BANK]


class TestConfigAndManual(TempResearch):
    def test_defaults_deep_merge_and_competitor_filter(self):
        self.config_path.write_text(json.dumps({
            "limits": {"last_n": 7},
            "competitors": [
                {"channel_id": "UC_ok", "name": "Okay"},
                {"name": "Missing id"},
                "not a dict",
            ],
            "discovery": {"enabled": True},
        }), encoding="utf-8")
        config = r.load_config(self.config_path)
        self.assertEqual(config["limits"]["last_n"], 7)
        self.assertEqual(config["limits"]["min_samples_for_outlier"], 3)
        self.assertTrue(config["discovery"]["enabled"])
        self.assertEqual(len(config["competitors"]), 1)
        self.assertEqual(config["competitors"][0]["channel_id"], "UC_ok")

    def test_invalid_config_falls_back_to_defaults(self):
        self.config_path.write_text("{ not json", encoding="utf-8")
        config = r.load_config(self.config_path)
        self.assertEqual(config["thresholds"]["outlier_multiple"], 3.0)
        self.assertEqual(config["competitors"], [])

    def test_legacy_niche_keywords_are_promoted_when_rules_absent(self):
        self.config_path.write_text(json.dumps({
            "niche_keywords": ["customsignal"],
            "limits": {"last_n": 5},
        }), encoding="utf-8")
        config = r.load_config(self.config_path)
        self.assertIn("customsignal", config["niche_keywords"])
        self.assertIn("customsignal", config["niche_rules"]["priority_keywords"])

    def test_explicit_niche_rules_disable_legacy_promotion(self):
        self.config_path.write_text(json.dumps({
            "niche_keywords": ["customsignal"],
            "niche_rules": {"priority_keywords": ["anxiety"]},
        }), encoding="utf-8")
        config = r.load_config(self.config_path)
        self.assertEqual(config["niche_rules"]["priority_keywords"], ["anxiety"])
        self.assertEqual(config["niche_keywords"], ["customsignal"])

    def test_broad_keywords_are_configurable_and_defaulted(self):
        self.config_path.write_text(json.dumps({
            "niche_rules": {"broad_keywords": ["brain"]},
        }), encoding="utf-8")
        config = r.load_config(self.config_path)
        self.assertEqual(config["niche_rules"]["broad_keywords"], ["brain"])
        default = r.default_config()["niche_rules"]
        self.assertIn("dating", default["broad_keywords"])

    def test_string_false_values_are_treated_as_false(self):
        self.assertTrue(r._is_false_value(False))
        self.assertTrue(r._is_false_value("false"))
        self.assertTrue(r._is_false_value(" OFF "))
        self.assertTrue(r._is_false_value(0))
        self.assertTrue(r._is_false_value(0.0))
        self.assertTrue(r._is_false_value(""))
        self.assertFalse(r._is_false_value(True))
        self.assertFalse(r._is_false_value("true"))
        self.assertFalse(r._is_false_value(None))

    def test_missing_manual_file_is_not_an_error(self):
        videos, warnings = r.load_manual_candidates(self.manual_path)
        self.assertEqual(videos, [])
        self.assertEqual(warnings, [])

    def test_manual_invalid_entries_skipped_and_missing_views_null(self):
        self.write_manual([
            {"title": "Negativity Bias Explained"},
            {"url": "https://example.com/no-title"},
            "not a dict",
            {"title": "Anchoring In Real Life", "views": 1234,
             "transcript": "Why do anchors work? Because..."},
        ])
        videos, warnings = r.load_manual_candidates(self.manual_path)
        self.assertEqual(len(videos), 2)
        self.assertEqual(len(warnings), 2)
        first = videos[0]
        self.assertIsNone(first["views"])
        self.assertIsNone(first["views_source"])
        second = videos[1]
        self.assertEqual(second["views"], 1234)
        self.assertEqual(second["views_source"], "manual")
        self.assertTrue(second["transcript"].startswith("Why do anchors"))

    def test_manual_candidate_duration_short_flag(self):
        self.write_manual([
            {"title": "Short one", "duration_seconds": 59},
            {"title": "Long one", "duration_seconds": 900},
        ])
        videos, _warnings = r.load_manual_candidates(self.manual_path, self.config)
        self.assertTrue(videos[0]["is_short"])
        self.assertFalse(videos[1]["is_short"])

    def test_manual_bank_topic_maps_explicitly(self):
        self.write_manual([{
            "title": "Negativity Bias Explained",
            "views": 100,
            "bank_topic": "Negativity Bias",
        }])
        videos, _warnings = r.load_manual_candidates(self.manual_path, self.config)
        rows = r.rank_topics(
            videos, self.config,
            repetition={"blocked_topics": [], "statuses": {}, "last_dates": {}},
            bank_topics=g_bank_topics(), now=NOW)
        self.assertEqual(rows[0]["bank_topic"], "Negativity Bias")
        self.assertTrue(rows[0]["in_bank"])
        self.assertTrue(rows[0]["accepted"])
        self.assertIn("negativity", rows[0]["niche_signals"]["specific"])
        self.assertIn("explicit manual bank mapping",
                      " ".join(rows[0]["reasons"]).lower())

    def test_manual_bank_topic_does_not_approve_unrelated_title(self):
        self.write_manual([{
            "title": "A title that does not mention the bank topic",
            "views": 100,
            "bank_topic": "Negativity Bias",
        }])
        videos, _warnings = r.load_manual_candidates(self.manual_path, self.config)
        accepted, rejected = r.rank_topics_detailed(
            videos, self.config,
            repetition={"blocked_topics": [], "statuses": {}, "last_dates": {}},
            bank_topics=g_bank_topics(), now=NOW)
        self.assertEqual(accepted, [])
        self.assertEqual(len(rejected), 1)
        row = rejected[0]
        self.assertFalse(row["accepted"])
        self.assertTrue(row["in_bank"])
        self.assertIn("no specific psychology concept",
                      row["rejection_reason"].lower())


# ---------------------------------------------------------------------------
# Optional API (all mocked)
# ---------------------------------------------------------------------------
class TestApi(TempResearch):
    def test_missing_key_returns_reason_without_calling(self):
        fake = FakeJson({})
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="", http_get_json=fake)
        self.assertEqual(videos, [])
        self.assertEqual(error, "no_api_key")
        self.assertEqual(fake.calls, [])

    def test_api_success_parses_views_duration_and_short_flag(self):
        fake = FakeJson({
            "playlistItems": {"items": [
                {"contentDetails": {"videoId": "v1"}},
                {"contentDetails": {"videoId": "v2"}},
            ]},
            "videos": {"items": [
                {"id": "v1",
                 "snippet": {"title": "Why habits stick", "channelTitle": "Test",
                             "channelId": "UC_x",
                             "publishedAt": "2026-11-01T00:00:00Z"},
                 "statistics": {"viewCount": "1200"},
                 "contentDetails": {"duration": "PT59S"}},
                {"id": "v2",
                 "snippet": {"title": "Long explainer", "channelTitle": "Test",
                             "channelId": "UC_x",
                             "publishedAt": "2026-10-01T00:00:00Z"},
                 "statistics": {"viewCount": "9000"},
                 "contentDetails": {"duration": "PT12M30S"}},
            ]},
        })
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertIsNone(error)
        self.assertEqual(len(videos), 2)
        self.assertEqual(videos[0]["views"], 1200)
        self.assertEqual(videos[0]["duration_seconds"], 59)
        self.assertTrue(videos[0]["is_short"])
        self.assertEqual(videos[1]["duration_seconds"], 750)
        self.assertFalse(videos[1]["is_short"])
        self.assertEqual(videos[0]["views_source"], "youtube_api")

    def test_api_http_error_is_returned_not_raised(self):
        fake = FakeJson({"playlistItems": urllib.error.HTTPError(
            "u", 403, "quota", {}, None)})
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertEqual(videos, [])
        self.assertIn("HTTPError", error)

    def test_api_invalid_response(self):
        fake = FakeJson({"playlistItems": ["not", "a", "dict"]})
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertEqual(videos, [])
        self.assertEqual(error, "invalid_response")

    def test_iso_duration_parser(self):
        self.assertEqual(r.parse_iso_duration("PT59S"), 59)
        self.assertEqual(r.parse_iso_duration("PT1M2S"), 62)
        self.assertEqual(r.parse_iso_duration("PT1H2M3S"), 3723)
        self.assertEqual(r.parse_iso_duration("P1DT1S"), 86401)
        self.assertIsNone(r.parse_iso_duration(""))
        self.assertIsNone(r.parse_iso_duration("nonsense"))

    def test_discovery_disabled_by_default(self):
        fake = FakeJson({})
        videos, errors, used = r.discover_via_api(self.config, "FAKE", fake)
        self.assertEqual(videos, [])
        self.assertEqual(errors, [])
        self.assertEqual(used, 0)
        self.assertEqual(fake.calls, [])

    def test_discovery_enabled_uses_one_query_and_parses_videos(self):
        config = json.loads(json.dumps(self.config))
        config["discovery"]["enabled"] = True
        fake = FakeJson({
            "search": {"items": [{"id": {"videoId": "s1"}}]},
            "videos": {"items": [{
                "id": "s1",
                "snippet": {"title": "Why we procrastinate", "channelTitle": "Test",
                            "channelId": "UC_s",
                            "publishedAt": "2026-11-01T00:00:00Z"},
                "statistics": {"viewCount": "5000"},
                "contentDetails": {"duration": "PT45S"},
            }]},
        })
        videos, errors, used = r.discover_via_api(config, "FAKE", fake)
        self.assertEqual(errors, [])
        self.assertEqual(used, 1)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["video_id"], "s1")
        self.assertEqual(videos[0]["views"], 5000)

    # --- malformed-but-valid JSON responses (C1) --------------------------
    def test_playlist_item_string_is_a_warning_not_a_crash(self):
        fake = FakeJson({"playlistItems": {"items": ["not a dict"]}})
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertEqual(videos, [])
        self.assertIn("malformed_items", error)

    def test_playlist_items_mapping_instead_of_list(self):
        fake = FakeJson({"playlistItems": {"items": {"a": 1}}})
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertEqual(videos, [])
        self.assertIn("invalid_response", error)

    def test_playlist_malformed_nested_details_are_skipped(self):
        fake = FakeJson({
            "playlistItems": {"items": [
                {"contentDetails": "not-a-dict"},
                {"contentDetails": {"videoId": "v1"}},
            ]},
            "videos": {"items": [{
                "id": "v1",
                "snippet": {"title": "Valid title", "channelTitle": "Test"},
                "statistics": {"viewCount": "10"},
                "contentDetails": {"duration": "PT30S"},
            }]},
        })
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["video_id"], "v1")
        # Valid data is preserved while the malformed item is reported.
        self.assertIn("malformed_items", error)

    def test_videos_item_with_malformed_nested_objects_is_skipped(self):
        fake = FakeJson({
            "playlistItems": {"items": [
                {"contentDetails": {"videoId": "v1"}},
                {"contentDetails": {"videoId": "v2"}},
            ]},
            "videos": {"items": [
                {"id": "v1", "snippet": "not-a-dict", "statistics": [],
                 "contentDetails": 5},
                {"id": "v2", "snippet": {"title": "Good title",
                                         "channelTitle": ["bad"], "channelId": 7},
                 "statistics": "oops", "contentDetails": None},
            ]},
        })
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["video_id"], "v2")
        self.assertEqual(videos[0]["channel"], "unknown")
        self.assertIsNone(videos[0]["views"])
        self.assertIsNone(videos[0]["duration_seconds"])
        self.assertIn("videos:malformed_items", error)

    def test_videos_payload_items_not_a_list_is_a_warning(self):
        fake = FakeJson({
            "playlistItems": {"items": [{"contentDetails": {"videoId": "v1"}}]},
            "videos": {"items": {"not": "a list"}},
        })
        videos, error = r.fetch_api_channel(CHANNEL, self.config,
                                            api_key="FAKE", http_get_json=fake)
        self.assertEqual(videos, [])
        self.assertIn("videos:invalid_response: items", error)

    def test_search_string_id_is_a_warning_not_a_crash(self):
        config = json.loads(json.dumps(self.config))
        config["discovery"]["enabled"] = True
        fake = FakeJson({
            "search": {"items": [{"id": "not-a-dict"},
                                 {"id": {"videoId": "s1"}}]},
            "videos": {"items": [{
                "id": "s1",
                "snippet": {"title": "Why we procrastinate", "channelTitle": "Test"},
                "statistics": {"viewCount": "5000"},
                "contentDetails": {"duration": "PT45S"},
            }]},
        })
        videos, errors, used = r.discover_via_api(config, "FAKE", fake)
        self.assertEqual(used, 1)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["video_id"], "s1")
        self.assertTrue(any("search:malformed_items" in e for e in errors))

    def test_search_items_not_a_list_is_a_warning(self):
        config = json.loads(json.dumps(self.config))
        config["discovery"]["enabled"] = True
        fake = FakeJson({"search": {"items": {"id": "x"}}})
        videos, errors, used = r.discover_via_api(config, "FAKE", fake)
        self.assertEqual(videos, [])
        self.assertEqual(used, 1)
        self.assertIn("search:invalid_response: items", errors)


# ---------------------------------------------------------------------------
# Full pipeline + storage
# ---------------------------------------------------------------------------
class TestRun(TempResearch):
    def test_offline_makes_no_network_call_and_uses_bank_fallback(self):
        self.write_config()
        fake = FakeHttp({})
        report = self.run_research(offline=True, http_get=fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(report["mode"], "offline")
        self.assertEqual(report["data_quality"], "none")
        self.assertEqual(report["schema_version"], 1)
        self.assertGreater(len(report["topics"]), 0)
        self.assertGreater(len(report["recommendations"]), 0)
        self.assertTrue(all(row["in_bank"] for row in report["recommendations"]))
        self.assertTrue(all(row["scores"]["audience_interest"] is None
                            for row in report["recommendations"]))
        self.assertTrue((self.outdir / "latest.json").exists())
        history = json.loads(self.history_path.read_text(encoding="utf-8"))
        self.assertEqual(len(history["runs"]), 1)

    def test_online_rss_end_to_end(self):
        self.write_config(competitors=[CHANNEL])
        entries = [
            {"id": "f1", "title": "Filler One", "views": 100},
            {"id": "f2", "title": "Filler Two", "views": 100},
            {"id": "f3", "title": "Filler Three", "views": 100},
            {"id": "o1", "title": "Negativity Bias Explained", "views": 600},
            {"id": "o2", "title": "Negativity Bias Explained Again", "views": 600},
        ]
        fake = FakeHttp({CHANNEL["channel_id"]: rss_xml(entries)})
        report = self.run_research(offline=False, http_get=fake)
        self.assertEqual(report["mode"], "online")
        self.assertEqual(report["stats"]["videos_total"], 5)
        self.assertEqual(report["stats"]["videos_with_views"], 5)
        self.assertEqual(report["stats"]["outliers"], 2)
        self.assertEqual(report["channels"][0]["median_views"], 100.0)
        self.assertTrue(report["sources"]["rss"]["used"])
        self.assertEqual(report["sources"]["youtube_api"]["reason"], "no_api_key")
        self.assertGreaterEqual(len(report["recommendations"]), 1)
        top_bank = {row["bank_topic"] for row in report["topics"]}
        self.assertIn("Negativity Bias", top_bank)
        self.assertEqual(report["hooks"]["analysed_videos"], 5)

    def test_manual_only_mode(self):
        self.write_config()
        self.write_manual([
            {"title": "Negativity Bias Explained", "views": 600,
             "channel": "Manual", "video_id": "m1"},
            {"title": "Filler One", "views": 100, "channel": "Manual", "video_id": "m2"},
            {"title": "Filler Two", "views": 100, "channel": "Manual", "video_id": "m3"},
            {"title": "Filler Three", "views": 100, "channel": "Manual", "video_id": "m4"},
        ])
        fake = FakeHttp({})
        report = self.run_research(offline=False, http_get=fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(report["mode"], "manual")
        self.assertEqual(report["stats"]["manual_candidates"], 4)
        self.assertGreaterEqual(len(report["recommendations"]), 1)

    def test_api_failure_does_not_crash_or_block_fallback(self):
        self.write_config(competitors=[CHANNEL])
        http_get = FakeHttp({CHANNEL["channel_id"]: urllib.error.URLError("down")})
        http_json = FakeJson({"playlistItems": urllib.error.URLError("quota")})
        report = self.run_research(
            offline=False, http_get=http_get, http_get_json=http_json,
            env={"YOUTUBE_DATA_API_KEY": "FAKE"})
        self.assertFalse(report["sources"]["rss"]["ok"])
        self.assertFalse(report["sources"]["youtube_api"]["ok"])
        self.assertTrue(report["sources"]["youtube_api"]["errors"])
        self.assertEqual(report["mode"], "offline")
        self.assertGreater(len(report["topics"]), 0)
        self.assertTrue(report["warnings"])

    def test_malformed_api_payload_still_falls_back_to_rss(self):
        self.write_config(competitors=[CHANNEL])
        entries = [
            {"id": "f1", "title": "Filler One", "views": 100},
            {"id": "f2", "title": "Filler Two", "views": 100},
            {"id": "f3", "title": "Filler Three", "views": 100},
            {"id": "o1", "title": "Negativity Bias Explained", "views": 600},
        ]
        http_get = FakeHttp({CHANNEL["channel_id"]: rss_xml(entries)})
        http_json = FakeJson({"playlistItems": {"items": ["not a dict"]}})
        report = self.run_research(
            offline=False, http_get=http_get, http_get_json=http_json,
            env={"YOUTUBE_DATA_API_KEY": "FAKE"})
        self.assertTrue(report["sources"]["rss"]["used"])
        self.assertEqual(report["stats"]["videos_total"], 4)
        self.assertFalse(report["sources"]["youtube_api"]["ok"])
        self.assertTrue(report["sources"]["youtube_api"]["errors"])
        self.assertIn("malformed_items",
                      " ".join(report["sources"]["youtube_api"]["errors"]))
        self.assertEqual(report["mode"], "online")

    def test_malformed_api_payload_still_falls_back_to_manual(self):
        self.write_config(competitors=[CHANNEL])
        self.write_manual([
            {"title": "Negativity Bias Explained", "views": 600,
             "channel": "Manual", "video_id": "m1"},
            {"title": "Filler One", "views": 100, "channel": "Manual", "video_id": "m2"},
            {"title": "Filler Two", "views": 100, "channel": "Manual", "video_id": "m3"},
            {"title": "Filler Three", "views": 100, "channel": "Manual", "video_id": "m4"},
        ])
        http_get = FakeHttp({})
        http_json = FakeJson({"playlistItems": {"items": {"bad": "shape"}}})
        report = self.run_research(
            offline=False, http_get=http_get, http_get_json=http_json,
            env={"YOUTUBE_DATA_API_KEY": "FAKE"})
        self.assertEqual(report["mode"], "manual")
        self.assertEqual(report["stats"]["manual_candidates"], 4)
        self.assertFalse(report["sources"]["youtube_api"]["ok"])
        self.assertTrue(report["sources"]["youtube_api"]["errors"])
        self.assertGreaterEqual(len(report["recommendations"]), 1)

    def test_malformed_api_payload_still_allows_bank_fallback(self):
        self.write_config(competitors=[CHANNEL])
        http_get = FakeHttp({CHANNEL["channel_id"]: urllib.error.URLError("down")})
        http_json = FakeJson({"playlistItems": {"items": ["not a dict"]}})
        report = self.run_research(
            offline=False, http_get=http_get, http_get_json=http_json,
            env={"YOUTUBE_DATA_API_KEY": "FAKE"})
        self.assertFalse(report["sources"]["youtube_api"]["ok"])
        self.assertEqual(report["mode"], "offline")
        self.assertGreater(len(report["topics"]), 0)
        self.assertGreater(len(report["recommendations"]), 0)
        self.assertTrue(report["warnings"])

    def test_partial_malformed_api_payload_keeps_valid_videos(self):
        self.write_config(competitors=[CHANNEL])
        http_get = FakeHttp({CHANNEL["channel_id"]: urllib.error.URLError("down")})
        http_json = FakeJson({
            "playlistItems": {"items": [
                {"contentDetails": {"videoId": "v1"}},
                {"contentDetails": "not-a-dict"},
            ]},
            "videos": {"items": [{
                "id": "v1",
                "snippet": {"title": "Valid API video", "channelTitle": "Test",
                            "channelId": "UC_x"},
                "statistics": {"viewCount": "1200"},
                "contentDetails": {"duration": "PT45S"},
            }]},
        })
        report = self.run_research(
            offline=False, http_get=http_get, http_get_json=http_json,
            env={"YOUTUBE_DATA_API_KEY": "FAKE"})
        self.assertEqual(report["stats"]["videos_total"], 1)
        self.assertEqual(report["videos"][0]["video_id"], "v1")
        self.assertTrue(report["sources"]["youtube_api"]["used"])
        self.assertFalse(report["sources"]["youtube_api"]["ok"])
        self.assertTrue(report["sources"]["youtube_api"]["errors"])

    def test_dedupe_same_video_from_rss_and_manual(self):
        self.write_config(competitors=[CHANNEL])
        self.write_manual([
            {"title": "Why habits stick", "video_id": "dup1", "channel": "Manual"},
        ])
        fake = FakeHttp({CHANNEL["channel_id"]: rss_xml([
            {"id": "dup1", "title": "Why habits stick", "views": 500},
        ])})
        report = self.run_research(offline=False, http_get=fake)
        self.assertEqual(report["stats"]["videos_total"], 1)
        self.assertEqual(report["videos"][0]["views"], 500)
        self.assertEqual(sorted(report["videos"][0]["sources"]), ["manual", "rss"])

    def test_report_schema_and_estimate_notice(self):
        self.write_config()
        report = self.run_research(offline=True)
        for key in ("schema_version", "generated_at", "mode", "data_quality",
                    "estimate_notice", "sources", "config", "stats", "channels",
                    "videos", "outliers", "hooks", "topics", "recommendations",
                    "warnings", "notes"):
            self.assertIn(key, report)
        self.assertEqual(report["schema_version"], 1)
        self.assertIn("never", report["estimate_notice"].lower())
        self.assertEqual(set(report["sources"]), {"rss", "youtube_api", "manual"})

    def test_history_appends_and_trims(self):
        self.write_config(limits={"history_limit": 2})
        self.run_research(offline=True, now=NOW)
        self.run_research(offline=True, now=NOW + timedelta(days=1))
        self.run_research(offline=True, now=NOW + timedelta(days=2))
        history = json.loads(self.history_path.read_text(encoding="utf-8"))
        self.assertEqual(len(history["runs"]), 2)
        self.assertEqual(history["updated_at"], "2026-12-03T12:00:00Z")
        self.assertEqual(len(history["runs"][-1]["top_topics"]), 5)

    def test_corrupt_latest_and_history_are_backed_up(self):
        self.outdir.mkdir(parents=True, exist_ok=True)
        (self.outdir / "latest.json").write_text("{bad", encoding="utf-8")
        self.history_path.write_text("{bad", encoding="utf-8")
        self.write_config()
        report = self.run_research(offline=True)
        self.assertTrue((self.outdir / "latest.json.corrupt").exists())
        self.assertTrue((self.history_path.parent / (self.history_path.name + ".corrupt")).exists())
        saved = json.loads((self.outdir / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], 1)
        history = json.loads(self.history_path.read_text(encoding="utf-8"))
        self.assertEqual(len(history["runs"]), 1)
        self.assertEqual(report["schema_version"], 1)

    def test_no_tmp_files_left_and_no_protected_writes(self):
        self.content_map_path.write_text('{"topics": {}}', encoding="utf-8")
        self.state_path.write_text('{"used_topics": []}', encoding="utf-8")
        before_map = self.content_map_path.read_bytes()
        before_state = self.state_path.read_bytes()
        self.write_config()
        self.run_research(offline=True)
        self.assertEqual(list(self.outdir.glob("*.tmp")), [])
        self.assertEqual(self.content_map_path.read_bytes(), before_map)
        self.assertEqual(self.state_path.read_bytes(), before_state)

    def test_persist_false_writes_nothing(self):
        self.write_config()
        self.run_research(offline=True, persist=False)
        self.assertFalse((self.outdir / "latest.json").exists())
        self.assertFalse(self.history_path.exists())

    def test_history_summary_fields(self):
        self.write_config()
        self.run_research(offline=True)
        history = json.loads(self.history_path.read_text(encoding="utf-8"))
        run = history["runs"][0]
        for key in ("generated_at", "mode", "data_quality", "videos_total",
                    "views_available", "outliers", "channels", "top_topics",
                    "warnings"):
            self.assertIn(key, run)


# ---------------------------------------------------------------------------
# Phase 1 integration (generate.py reads latest.json)
# ---------------------------------------------------------------------------
def fresh_iso(days=0):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def recommendation(topic, blocked=False, in_bank=True):
    return {
        "topic": topic,
        "bank_topic": topic,
        "in_bank": in_bank,
        "blocked": blocked,
        "accepted": True,
        "confidence": "low",
        "scores": {"final": 90.0},
        "reasons": ["test"],
    }


class GenerateSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mf_gen_research_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._orig = (
            g.CONTENT_DIR, g.STATE_FILE, g.HOOK_BANK_FILE,
            g.CONTENT_MAP_FILE, g.PROMPTS_DIR, g.RESEARCH_LATEST_FILE,
        )
        self.addCleanup(self._restore_paths)

        g.CONTENT_DIR = self.tmp
        g.STATE_FILE = self.tmp / "state.json"
        g.HOOK_BANK_FILE = self.tmp / "hook_bank.json"
        g.CONTENT_MAP_FILE = self.tmp / "content_map.json"
        g.PROMPTS_DIR = ROOT / "prompts"
        g.RESEARCH_LATEST_FILE = self.tmp / "research" / "latest.json"

        for name in ("state.json", "hook_bank.json", "content_map.json"):
            shutil.copy(ROOT / "content" / name, self.tmp / name)

        self._env_patch = mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._saved_mf = os.environ.pop("MF_RESEARCH", None)
        self.addCleanup(self._restore_mf)

    def _restore_paths(self):
        (g.CONTENT_DIR, g.STATE_FILE, g.HOOK_BANK_FILE,
         g.CONTENT_MAP_FILE, g.PROMPTS_DIR,
         g.RESEARCH_LATEST_FILE) = self._orig

    def _restore_mf(self):
        os.environ.pop("MF_RESEARCH", None)
        if self._saved_mf is not None:
            os.environ["MF_RESEARCH"] = self._saved_mf

    def read_json(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def write_latest(self, topics, generated_at=None, schema=1,
                     mode="offline", recommendations=None):
        path = Path(g.RESEARCH_LATEST_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": schema,
            "generated_at": generated_at or fresh_iso(),
            "mode": mode,
            "topics": topics,
        }
        if recommendations is not None:
            payload["recommendations"] = recommendations
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def block_topic(self, topic):
        cmap = self.read_json(g.CONTENT_MAP_FILE)
        cmap.setdefault("topics", {})[topic] = {
            "status": "made",
            "dates": ["2026-11-01"],
            "video_ids": [],
            "hook_ids": [],
            "scores": {"views": None, "median_ratio": None,
                       "retention": None, "score": None},
            "last_generated": "2026-11-01",
        }
        g.CONTENT_MAP_FILE.write_text(json.dumps(cmap), encoding="utf-8")

    def unblocked_bank_topic(self, exclude=()):
        """Pick a bank topic the current copied fixture still allows."""
        state = self.read_json(g.STATE_FILE)
        cmap = self.read_json(g.CONTENT_MAP_FILE)
        blocked = g._blocked_topics(state, cmap)
        for item in g.BANK:
            topic = item["topic"]
            if topic not in blocked and topic not in exclude:
                return topic
        self.fail("test fixture has no unblocked bank topic")


class TestGenerateIntegration(GenerateSandbox):
    def test_fresh_recommendation_is_used_and_schema_is_unchanged(self):
        self.write_latest([recommendation("Negativity Bias")])
        pkg, meta = g.generate_package("2027-07-01")
        self.assertEqual(pkg["topic"], "Negativity Bias")
        self.assertTrue(meta["source"].startswith("research:"))
        # 15 legacy fields + duration_seconds + timing (Phase 6A.1).
        self.assertEqual(len(pkg), 17)
        self.assertIn("duration_seconds", pkg)
        self.assertIn("timing", pkg)
        self.assertEqual(len(pkg["scenes"]), 5)
        self.assertEqual(len(pkg["titles"]), 3)

    def test_stale_research_is_ignored(self):
        self.write_latest([recommendation("Negativity Bias")],
                          generated_at=fresh_iso(-10))
        _pkg, meta = g.generate_package("2027-07-02")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_future_timestamp_is_ignored(self):
        self.write_latest([recommendation("Negativity Bias")],
                          generated_at=fresh_iso(5))
        _pkg, meta = g.generate_package("2027-07-03")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_corrupt_research_is_ignored(self):
        path = Path(g.RESEARCH_LATEST_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        _pkg, meta = g.generate_package("2027-07-04")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_schema_mismatch_is_ignored(self):
        self.write_latest([recommendation("Negativity Bias")], schema=2)
        _pkg, meta = g.generate_package("2027-07-05")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_empty_topics_are_ignored(self):
        self.write_latest([])
        _pkg, meta = g.generate_package("2027-07-06")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_kill_switch_values(self):
        self.write_latest([recommendation("Negativity Bias")])
        for value in ("0", "false", "off", "no", "disabled"):
            with mock.patch.dict(os.environ, {"MF_RESEARCH": value}):
                _pkg, meta = g.generate_package("2027-07-07")
                self.assertFalse(meta["source"].startswith("research:"), value)

    def test_blocked_recommendation_is_skipped(self):
        self.block_topic("Negativity Bias")
        # Production state changes as daily videos are committed, so pick a
        # topic the copied fixture still marks available instead of assuming
        # any particular bank topic is unblocked.
        available = self.unblocked_bank_topic(exclude={"Negativity Bias"})
        self.write_latest([
            recommendation("Negativity Bias"),
            recommendation(available),
        ])
        pkg, meta = g.generate_package("2027-07-08")
        self.assertEqual(pkg["topic"], available)
        self.assertTrue(meta["source"].startswith("research:"))

    def test_non_bank_recommendation_is_ignored(self):
        self.write_latest([recommendation("Underwater Basket Weaving")])
        _pkg, meta = g.generate_package("2027-07-09")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_separate_recommendations_list_is_used_when_topics_are_capped(self):
        # `topics` can be capped to non-bank rows; the independent
        # `recommendations` list must still drive Phase 1 selection.
        self.write_latest(
            [recommendation("Underwater Basket Weaving", in_bank=False)],
            recommendations=[recommendation("Negativity Bias")])
        pkg, meta = g.generate_package("2027-07-09")
        self.assertEqual(pkg["topic"], "Negativity Bias")
        self.assertTrue(meta["source"].startswith("research:"))

    def test_in_bank_false_is_ignored(self):
        self.write_latest([recommendation("Negativity Bias", in_bank=False)])
        _pkg, meta = g.generate_package("2027-07-10")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_niche_rejected_row_is_ignored(self):
        row = recommendation("Negativity Bias")
        row["accepted"] = False
        self.write_latest([row])
        _pkg, meta = g.generate_package("2027-07-13")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_string_false_accepted_row_is_ignored(self):
        row = recommendation("Negativity Bias")
        row["accepted"] = "false"
        self.write_latest([row])
        _pkg, meta = g.generate_package("2027-07-14")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_missing_accepted_row_is_ignored(self):
        row = recommendation("Negativity Bias")
        row.pop("accepted")
        self.write_latest([row])
        _pkg, meta = g.generate_package("2027-07-14")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_numeric_zero_accepted_row_is_ignored(self):
        row = recommendation("Negativity Bias")
        row["accepted"] = 0
        self.write_latest([row])
        _pkg, meta = g.generate_package("2027-07-14")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_empty_string_accepted_row_is_ignored(self):
        row = recommendation("Negativity Bias")
        row["accepted"] = ""
        self.write_latest([row])
        _pkg, meta = g.generate_package("2027-07-14")
        self.assertFalse(meta["source"].startswith("research:"))

    def test_research_does_not_create_or_modify_latest_on_generate(self):
        path = self.write_latest([recommendation("Negativity Bias")])
        before = path.read_bytes()
        g.build_package("2027-07-11")
        self.assertEqual(path.read_bytes(), before)

    def test_uploader_metadata_still_private_and_same_shape(self):
        self.write_latest([recommendation("Negativity Bias")])
        pkg, _meta = g.generate_package("2027-07-12")
        metadata = yu.metadata_from_pkg(pkg)
        self.assertEqual(set(metadata), {"snippet", "status"})
        self.assertEqual(metadata["status"]["privacyStatus"], "private")
        self.assertFalse(metadata["status"]["selfDeclaredMadeForKids"])
        self.assertLessEqual(len(metadata["snippet"]["title"]), 100)

    def test_pick_topic_still_returns_three_tuple(self):
        result = g.pick_topic(g.load_state(), "2027-07-13")
        self.assertEqual(len(result), 3)

    def test_no_research_file_keeps_phase1_source(self):
        _pkg, meta = g.generate_package("2027-07-14")
        self.assertEqual(meta["source"], "phase1")

    def test_force_regen_keeps_research_topic_and_source(self):
        self.write_latest([recommendation("Negativity Bias")])
        date = "2027-07-15"
        g.run_for_date(date)
        first = self.read_json(self.tmp / ("%s.json" % date))
        first_map = self.read_json(g.CONTENT_MAP_FILE)
        first_source = first_map["date_index"][date]["source"]
        self.assertTrue(first_source.startswith("research:"))

        # The research report changes, but a recorded date must stay stable.
        self.write_latest([recommendation("Anxiety's Useful Secret")])
        g.run_for_date(date, force=True)
        second = self.read_json(self.tmp / ("%s.json" % date))
        second_map = self.read_json(g.CONTENT_MAP_FILE)
        self.assertEqual(first["topic"], second["topic"])
        self.assertEqual(second_map["date_index"][date]["source"], first_source)
        self.assertEqual(len(second_map["topics"][second["topic"]]["dates"]), 1)

    def test_date_index_records_research_source(self):
        self.write_latest([recommendation("Negativity Bias")])
        date = "2027-07-16"
        g.run_for_date(date)
        cmap = self.read_json(g.CONTENT_MAP_FILE)
        self.assertEqual(cmap["date_index"][date]["topic"], "Negativity Bias")
        self.assertTrue(cmap["date_index"][date]["source"].startswith("research:"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
