#!/usr/bin/env python3
"""
Mindforge - Phase 1 generator tests.

Run:  python test_generate.py

Every test runs against a throwaway copy of content/state.json,
content/hook_bank.json and content/content_map.json inside a temp directory.
Production state is never read for writes and never modified.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import generate as g  # noqa: E402

LEGACY_PKG = ROOT / "content" / "2026-11-27.json"
LEGACY_STATE = ROOT / "content" / "state.json"
HOOK_BANK = ROOT / "content" / "hook_bank.json"
CONTENT_MAP = ROOT / "content" / "content_map.json"
PROMPTS = ROOT / "prompts"

EXPECTED_PKG_KEYS = {
    "date", "channel", "format", "topic", "truth", "mechanism", "titles",
    "title", "hook", "description", "tags", "hashtags", "scenes",
    "capcut_notes", "narration",
}

PROMPT_FILES = [
    "research.md", "hooks.md", "script.md",
    "factcheck.md", "seo.md", "lesson.md",
]


class TempContentDir(unittest.TestCase):
    """Redirect every generator path into a fresh temp directory."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mf_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._orig = (
            g.CONTENT_DIR, g.STATE_FILE, g.HOOK_BANK_FILE,
            g.CONTENT_MAP_FILE, g.PROMPTS_DIR, g.RESEARCH_LATEST_FILE,
        )
        self.addCleanup(self._restore)

        g.CONTENT_DIR = self.tmp
        g.STATE_FILE = self.tmp / "state.json"
        g.HOOK_BANK_FILE = self.tmp / "hook_bank.json"
        g.CONTENT_MAP_FILE = self.tmp / "content_map.json"
        g.PROMPTS_DIR = PROMPTS
        g.RESEARCH_LATEST_FILE = self.tmp / "research" / "latest.json"

        shutil.copy(LEGACY_STATE, g.STATE_FILE)
        shutil.copy(HOOK_BANK, g.HOOK_BANK_FILE)
        shutil.copy(CONTENT_MAP, g.CONTENT_MAP_FILE)

    def _restore(self):
        (g.CONTENT_DIR, g.STATE_FILE, g.HOOK_BANK_FILE,
         g.CONTENT_MAP_FILE, g.PROMPTS_DIR,
         g.RESEARCH_LATEST_FILE) = self._orig

    def read_json(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def legacy_state(self):
        return self.read_json(LEGACY_STATE)

    def legacy_topics(self):
        return set(self.legacy_state()["topics_by_date"].values())


class TestBackwardCompatibility(TempContentDir):
    def test_legacy_state_loads_with_same_keys(self):
        state = g.load_state()
        fixture = self.legacy_state()
        self.assertEqual(set(state), {"used_topics", "history", "topics_by_date"})
        # Derive the baseline from the fixture instead of hardcoding a count
        # that changes every time a daily video is committed.
        self.assertEqual(len(state["used_topics"]), len(fixture["used_topics"]))
        self.assertEqual(len(state["history"]), len(fixture["history"]))
        self.assertEqual(state["used_topics"], fixture["used_topics"])
        self.assertEqual(state["history"], fixture["history"])
        self.assertEqual(state["topics_by_date"], fixture["topics_by_date"])
        self.assertEqual(state["topics_by_date"]["2026-11-27"], "The Zeigarnik Effect")

    def test_content_map_merges_legacy_state(self):
        cmap = g.load_content_map(g.load_state())
        self.assertGreaterEqual(len(cmap["topics"]), 17)
        self.assertEqual(cmap["topics"]["Dopamine Detox"]["status"], "made")
        self.assertEqual(cmap["topics"]["Dopamine Detox"]["dates"], ["2026-11-12"])
        self.assertEqual(cmap["date_index"]["2026-11-27"]["topic"], "The Zeigarnik Effect")

    def test_package_schema_matches_legacy_package(self):
        pkg = g.build_package("2027-02-01")
        self.assertEqual(set(pkg), EXPECTED_PKG_KEYS)
        self.assertEqual(set(pkg), set(self.read_json(LEGACY_PKG)))
        self.assertEqual(len(pkg["scenes"]), 5)
        self.assertEqual(len(pkg["titles"]), 3)
        self.assertIsInstance(pkg["narration"], list)
        self.assertEqual(len(pkg["narration"]), 5)
        for scene in pkg["scenes"]:
            self.assertEqual(
                set(scene),
                {"role", "time", "duration", "visual", "overlay", "overlay_style"},
            )

    def test_titles_never_double_the_article(self):
        for entry in g.BANK:
            for pattern in g.TITLE_PATTERNS:
                title = g._format_title(pattern, entry["topic"])
                self.assertNotIn("the the", title.lower(), title)
                self.assertNotIn("{topic}", title)

    def test_uploader_metadata_shape_unchanged(self):
        import youtube_uploader as yu

        new_pkg = g.build_package("2027-02-02")
        old_pkg = self.read_json(LEGACY_PKG)
        new_meta = yu.metadata_from_pkg(new_pkg)
        old_meta = yu.metadata_from_pkg(old_pkg)

        self.assertEqual(set(new_meta), set(old_meta))
        self.assertEqual(set(new_meta["snippet"]), set(old_meta["snippet"]))
        self.assertEqual(set(new_meta["status"]), set(old_meta["status"]))
        self.assertEqual(new_meta["status"]["privacyStatus"], "private")
        self.assertFalse(new_meta["status"]["selfDeclaredMadeForKids"])
        self.assertLessEqual(len(new_meta["snippet"]["title"]), 100)
        self.assertIsInstance(new_meta["snippet"]["tags"], list)
        self.assertEqual(new_meta["snippet"]["categoryId"],
                         old_meta["snippet"]["categoryId"])


class TestDuplicatePrevention(TempContentDir):
    def test_three_generations_are_unique_and_do_not_touch_legacy_topics(self):
        dates = ["2027-01-01", "2027-01-02", "2027-01-03"]
        topics = []
        for d in dates:
            g.run_for_date(d)
            self.assertTrue((self.tmp / f"{d}.md").exists())
            self.assertTrue((self.tmp / f"{d}.json").exists())
            topics.append(self.read_json(self.tmp / f"{d}.json")["topic"])

        self.assertEqual(len(set(topics)), 3, topics)
        self.assertFalse(set(topics) & self.legacy_topics())

        legacy = self.legacy_state()
        state = self.read_json(g.STATE_FILE)
        self.assertEqual(set(state), {"used_topics", "history", "topics_by_date"})
        self.assertEqual(len(state["used_topics"]),
                         len(legacy["used_topics"]) + 3)
        self.assertEqual(len(state["history"]), len(legacy["history"]) + 3)
        self.assertTrue(set(legacy["used_topics"]) <= set(state["used_topics"]))
        for date, topic in legacy["topics_by_date"].items():
            self.assertEqual(state["topics_by_date"][date], topic)
        self.assertEqual(state["topics_by_date"][dates[0]], topics[0])

        cmap = self.read_json(g.CONTENT_MAP_FILE)
        for d, topic in zip(dates, topics):
            entry = cmap["topics"][topic]
            self.assertEqual(entry["status"], "made")
            self.assertIn(d, entry["dates"])
            self.assertEqual(cmap["date_index"][d]["topic"], topic)
            self.assertIsNotNone(cmap["date_index"][d]["hook_id"])
        # hand-written metadata survives the save round-trip
        self.assertIn("notes", cmap)
        self.assertEqual(cmap.get("channel"), "Mindforge")

    def test_force_regeneration_is_idempotent(self):
        date = "2027-01-05"
        g.run_for_date(date)
        first_pkg = self.read_json(self.tmp / f"{date}.json")
        first_map = self.read_json(g.CONTENT_MAP_FILE)
        first_bank = self.read_json(g.HOOK_BANK_FILE)
        hook_id = first_map["date_index"][date]["hook_id"]

        g.run_for_date(date, force=True)
        second_pkg = self.read_json(self.tmp / f"{date}.json")
        second_map = self.read_json(g.CONTENT_MAP_FILE)
        second_bank = self.read_json(g.HOOK_BANK_FILE)

        self.assertEqual(first_pkg["topic"], second_pkg["topic"])
        self.assertEqual(first_pkg["hook"], second_pkg["hook"])
        self.assertEqual(first_map["date_index"][date],
                         second_map["date_index"][date])
        self.assertEqual(len(second_map["topics"][first_pkg["topic"]]["dates"]), 1)

        hook = next(h for h in second_bank["hooks"] if h["id"] == hook_id)
        self.assertEqual(hook["used_count"], 1)
        self.assertEqual(hook["used_dates"], [date])
        # the same hook count before and after the rerun
        before = next(h for h in first_bank["hooks"] if h["id"] == hook_id)
        self.assertEqual(before["used_count"], hook["used_count"])

    def test_bank_exhaustion_recycles_as_remix(self):
        state = {
            "used_topics": [entry["topic"] for entry in g.BANK],
            "history": [],
            "topics_by_date": {},
        }
        idx, _used, mode = g.pick_topic(state, "2027-03-01")
        self.assertEqual(mode, "remix")
        self.assertIn(g.BANK[idx]["topic"], state["used_topics"])

        g.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        g.run_for_date("2027-03-01")
        pkg = self.read_json(self.tmp / "2027-03-01.json")
        cmap = self.read_json(g.CONTENT_MAP_FILE)
        self.assertEqual(cmap["topics"][pkg["topic"]]["status"], "remix")
        # no blind reset: every topic is still remembered
        self.assertGreaterEqual(len(g.load_state()["used_topics"]), len(g.BANK) - 1)


class TestHookBank(TempContentDir):
    def test_hook_bank_file_is_well_formed(self):
        bank = g.load_hook_bank()
        hooks = bank["hooks"]
        self.assertEqual(len(hooks), 16)
        self.assertEqual(len({h["id"] for h in hooks}), 16)
        self.assertGreaterEqual(len({h["category"] for h in hooks}), 5)
        for hook in hooks:
            self.assertTrue(hook["text"])
            self.assertLessEqual(len(hook["text"].split()), 12)
            self.assertEqual(
                set(hook["performance"]),
                {"views", "median_ratio", "retention", "score", "samples"},
            )

    def test_selection_prefers_least_used_and_is_deterministic(self):
        bank = g.load_hook_bank()
        first = g.select_hook(bank, "2027-04-01", "Anchoring")
        second = g.select_hook(bank, "2027-04-01", "Anchoring")
        self.assertEqual(first["id"], second["id"])

        for hook in bank["hooks"]:
            hook["used_count"] = 5
        bank["hooks"][0]["used_count"] = 0
        self.assertEqual(g.select_hook(bank, "2027-04-01", "Anchoring")["id"],
                         bank["hooks"][0]["id"])

    def test_corrupt_data_files_fall_back_safely(self):
        g.HOOK_BANK_FILE.write_text("{ not json", encoding="utf-8")
        g.CONTENT_MAP_FILE.write_text("{ not json", encoding="utf-8")

        bank = g.load_hook_bank()
        self.assertEqual(len(bank["hooks"]), len(g.HOOKS))
        self.assertTrue(bank["hooks"][0]["id"].startswith("hk_legacy_"))

        g.run_for_date("2027-05-01")
        pkg = self.read_json(self.tmp / "2027-05-01.json")
        self.assertIn(pkg["hook"], g.HOOKS)
        self.assertEqual(set(pkg), EXPECTED_PKG_KEYS)

        # the corrupt content map falls back to state.json's 17 topics
        cmap = self.read_json(g.CONTENT_MAP_FILE)
        for topic in self.legacy_topics():
            self.assertIn(topic, cmap["topics"])

        # the unreadable originals were preserved before the fallback save
        self.assertTrue((self.tmp / "hook_bank.json.corrupt").exists())
        self.assertTrue((self.tmp / "content_map.json.corrupt").exists())


class TestPromptFiles(unittest.TestCase):
    def test_all_phase1_prompts_exist(self):
        for name in PROMPT_FILES:
            path = PROMPTS / name
            self.assertTrue(path.exists(), f"missing prompts/{name}")
            text = path.read_text(encoding="utf-8")
            self.assertGreater(len(text), 200, name)
            self.assertIn("{{", text, name)

    def test_script_prompt_contains_output_contract(self):
        text = (PROMPTS / "script.md").read_text(encoding="utf-8")
        self.assertIn("{{draft}}", text)
        for key in ("titles", "scenes", "capcut_notes", "overlay_style"):
            self.assertIn(key, text)

    def test_fill_prompt_replaces_known_and_clears_unknown(self):
        out = g.fill_prompt("A {{one}} B {{missing}}", one="x")
        self.assertEqual(out, "A x B ")


if __name__ == "__main__":
    unittest.main(verbosity=2)
