"""Tests for SQLite crawl history (`src/crawl_store.py`), AI Polish (`src/article_lab.py`), and OpenCLI v2 doctor parsing."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.article_lab import build_viral_article_markdown
from src.crawl_store import get_store_stats, query_crawled_items, save_crawled_items, toggle_star
from src.opencli_provider import _parse_doctor_output


class TestCrawlStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_virallab.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_upsert_dedup_merges_keywords_and_preserves_star(self):
        items = [
            {
                "url": "https://www.xiaohongshu.com/explore/abc1",
                "platform": "xiaohongshu",
                "title": "独立设计师的内容系统",
                "description": "第一版描述",
                "views": "1200",
                "views_int": 1200,
                "content_type": "note",
                "source_engine": "opencli",
            }
        ]
        n1 = save_crawled_items(items, keywords=["设计"], db_path=self.db_path)
        self.assertEqual(n1, 1)

        star_res = toggle_star("https://www.xiaohongshu.com/explore/abc1", db_path=self.db_path)
        self.assertTrue(star_res["ok"])
        self.assertTrue(star_res["starred"])

        # Re-crawl same URL with higher views & new keyword: star must stay True, keywords merge.
        items_v2 = [
            {
                "url": "https://www.xiaohongshu.com/explore/abc1",
                "platform": "xiaohongshu",
                "title": "独立设计师的内容系统",
                "description": "更完整的第二版描述内容，包含案例分析",
                "views": "3500",
                "views_int": 3500,
                "content_type": "note",
                "source_engine": "opencli",
            }
        ]
        save_crawled_items(items_v2, keywords=["AI工作流"], db_path=self.db_path)

        rows = query_crawled_items(platform="xhs", starred_only=True, db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["starred"])
        self.assertEqual(rows[0]["views_int"], 3500)
        self.assertEqual(set(rows[0]["keywords"]), {"设计", "AI工作流"})

        by_kw = query_crawled_items(query="AI工作流", db_path=self.db_path)
        self.assertEqual(len(by_kw), 1)

        stats = get_store_stats(db_path=self.db_path)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["starred"], 1)
        self.assertEqual(stats["by_platform"]["xiaohongshu"], 1)


class TestArticleLabAiPolish(unittest.TestCase):
    @patch("src.llm_client.call_llm")
    def test_ai_polish_uses_llm_when_enabled(self, mock_llm):
        mock_llm.return_value = "## Hook\nSharp LLM lead.\n\n## Article (Minto-first)\n### 1. Core Point\n- Concrete detail\n\n## CTA\nShare this."
        md, meta = build_viral_article_markdown("# Raw Title\n\nSome draft text about design systems.", lang="en", use_llm=True)
        self.assertTrue(meta["llm_used"])
        self.assertIn("Mode:** AI Polish (LLM)", md)
        self.assertIn("Sharp LLM lead.", md)

    @patch("src.llm_client.call_llm", side_effect=RuntimeError("No LLM API key"))
    def test_ai_polish_falls_back_gracefully_without_key(self, _mock_llm):
        md, meta = build_viral_article_markdown("# Raw Title\n\nSome draft text about design systems.", lang="en", use_llm=True)
        self.assertFalse(meta["llm_used"])
        self.assertIn("Mode:** Rule-based", md)
        self.assertIn("AI Polish fallback", md)


class TestOpenCliV2DoctorJson(unittest.TestCase):
    def test_v2_doctor_json_disconnected(self):
        raw = json.dumps({
            "ok": True,
            "data": {
                "cliVersion": "2.0.3",
                "daemonRunning": True,
                "extensionConnected": False,
                "connectivity": {"ok": False, "error": "Browser Bridge extension not connected"},
                "issues": ["Daemon is running but the Chrome/Chromium extension is not connected."],
            },
        })
        connected, daemon_ok, ext_ok, summary = _parse_doctor_output(0, raw, "")
        self.assertFalse(connected)
        self.assertTrue(daemon_ok)
        self.assertFalse(ext_ok)
        self.assertIn("extension", summary.lower())

    def test_v2_doctor_json_connected(self):
        raw = json.dumps({
            "ok": True,
            "data": {
                "cliVersion": "2.0.3",
                "daemonRunning": True,
                "extensionConnected": True,
                "connectivity": {"ok": True},
                "issues": [],
            },
        })
        connected, daemon_ok, ext_ok, summary = _parse_doctor_output(0, raw, "")
        self.assertTrue(connected)
        self.assertTrue(daemon_ok)
        self.assertTrue(ext_ok)
        self.assertIn("2.0.3", summary)


class TestCrawlHistoryFlaskApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["VIRALLAB_DISABLE_SCHEDULER"] = "1"
        cls._tmp = tempfile.TemporaryDirectory()
        os.environ["VIRALLAB_DB_PATH"] = str(Path(cls._tmp.name) / "flask_history.db")
        import server
        cls.client = server.app.test_client()

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("VIRALLAB_DB_PATH", None)
        cls._tmp.cleanup()

    def test_history_and_star_roundtrip(self):
        r1 = self.client.post(
            "/api/crawl-history/star",
            json={
                "url": "https://www.xiaohongshu.com/explore/star123",
                "item": {
                    "url": "https://www.xiaohongshu.com/explore/star123",
                    "platform": "xiaohongshu",
                    "title": "Saved XHS Note",
                    "description": "Great insight",
                    "views": "900",
                    "views_int": 900,
                    "content_type": "note",
                    "source_engine": "opencli",
                },
            },
        )
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.get_json()["starred"])

        r2 = self.client.get("/api/crawl-history?starred=1")
        self.assertEqual(r2.status_code, 200)
        data = r2.get_json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["items"][0]["title"], "Saved XHS Note")


if __name__ == "__main__":
    unittest.main()
