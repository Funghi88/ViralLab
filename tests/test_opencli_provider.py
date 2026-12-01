"""Tests for Tier 3 Optional OpenCLI Backend (`src/opencli_provider.py`) and Flask integration."""
import json
import os
import unittest
from unittest.mock import MagicMock, patch

from src.opencli_provider import (
    _parse_doctor_output,
    _parse_views_value,
    clear_status_cache,
    fetch_platform_via_opencli,
    get_opencli_status,
    get_safety_limits,
    parse_opencli_json_stdout,
)


class TestOpenCliProvider(unittest.TestCase):
    def setUp(self):
        clear_status_cache()
        os.environ["OPENCLI_DISABLE_DELAY"] = "1"

    def tearDown(self):
        clear_status_cache()
        os.environ.pop("OPENCLI_DISABLE_DELAY", None)
        os.environ.pop("OPENCLI_MAX_RESULTS", None)

    def test_parse_doctor_output(self):
        ok, daemon, ext, _ = _parse_doctor_output(0, "✓ Daemon running\n✓ Browser Bridge Extension connected", "")
        self.assertTrue(ok)
        self.assertTrue(daemon)
        self.assertTrue(ext)

        ok, daemon, ext, _ = _parse_doctor_output(1, "✓ Daemon running\n✗ Browser Bridge Extension not connected", "")
        self.assertFalse(ok)
        self.assertTrue(daemon)
        self.assertFalse(ext)

    def test_parse_opencli_json_stdout_with_log_prefix(self):
        raw = '[opencli] connecting to daemon...\n[{"title": "Note A", "url": "https://www.xiaohongshu.com/explore/1"}]'
        parsed = parse_opencli_json_stdout(raw)
        self.assertIsInstance(parsed, list)
        self.assertEqual(parsed[0]["title"], "Note A")

    def test_parse_views_value_chinese_and_shorthand(self):
        self.assertEqual(_parse_views_value("1.2万"), 12000)
        self.assertEqual(_parse_views_value("3.5w"), 35000)
        self.assertEqual(_parse_views_value("2.5k"), 2500)
        self.assertEqual(_parse_views_value("1,234"), 1234)
        self.assertEqual(_parse_views_value(""), "N/A")

    def test_safety_limits_hard_ceiling(self):
        os.environ["OPENCLI_MAX_RESULTS"] = "999"
        limits = get_safety_limits()
        self.assertEqual(limits["max_results"], 25)
        self.assertTrue(limits["on_demand_only"])

    @patch("src.opencli_provider.find_opencli_bin", return_value="")
    def test_status_when_not_installed(self, _mock_bin):
        st = get_opencli_status(force=True)
        self.assertFalse(st["installed"])
        self.assertFalse(st["connected"])
        self.assertIn("xhs", st["supported_platforms"])
        self.assertIn("npm install -g @jackwener/opencli", st["hint"])

    @patch("src.opencli_provider.find_opencli_bin", return_value="/usr/local/bin/opencli")
    @patch("src.opencli_provider.subprocess.run")
    def test_fetch_platform_normalizes_xhs_items_and_caps_limit(self, mock_run, _mock_bin):
        os.environ["OPENCLI_MAX_RESULTS"] = "2"
        payload = {
            "items": [
                {
                    "id": "66aabb01",
                    "title": "小红书独立设计师工作流分享",
                    "desc": "实测内容创作闭环",
                    "author": "林安",
                    "liked_count": "1.5万",
                },
                {
                    "id": "66aabb02",
                    "title": "第二篇高赞笔记",
                    "url": "https://www.xiaohongshu.com/explore/66aabb02",
                    "likes": 820,
                },
                {
                    "id": "66aabb03",
                    "title": "超出安全上限的第三篇",
                    "likes": 500,
                },
            ]
        }
        proc = MagicMock(returncode=0, stdout=json.dumps(payload, ensure_ascii=False), stderr="")
        mock_run.return_value = proc

        items, err = fetch_platform_via_opencli("xhs", "AI工作流", max_results=50)
        self.assertEqual(err, "")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["platform"], "xiaohongshu")
        self.assertEqual(items[0]["content_type"], "note")
        self.assertEqual(items[0]["url"], "https://www.xiaohongshu.com/explore/66aabb01")
        self.assertEqual(items[0]["views_int"], 15000)
        self.assertEqual(items[0]["source_engine"], "opencli")
        self.assertIn("[林安]", items[0]["description"])

    @patch("src.opencli_provider.find_opencli_bin", return_value="/usr/local/bin/opencli")
    @patch("src.opencli_provider.subprocess.run")
    def test_fetch_platform_retries_alternate_flag_on_unknown_option(self, mock_run, _mock_bin):
        bad = MagicMock(returncode=2, stdout="", stderr="error: unknown option '--limit'")
        good = MagicMock(
            returncode=0,
            stdout=json.dumps([{"title": "Reddit AI Thread", "permalink": "/r/LocalLLaMA/comments/abc", "ups": 420}]),
            stderr="",
        )
        mock_run.side_effect = [bad, good]

        items, err = fetch_platform_via_opencli("reddit", "AI agents", max_results=5)
        self.assertEqual(err, "")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://www.reddit.com/r/LocalLLaMA/comments/abc")
        self.assertEqual(items[0]["platform"], "reddit")
        self.assertEqual(mock_run.call_count, 2)


class TestCrawlerStatusAndApiCrawl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["VIRALLAB_DISABLE_SCHEDULER"] = "1"
        import server
        cls.client = server.app.test_client()

    @patch("src.opencli_provider.find_opencli_bin", return_value="")
    def test_api_crawler_status_endpoint(self, _mock_bin):
        clear_status_cache()
        r = self.client.get("/api/crawler/status?force=1")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["tier1_apis"]["ready"])
        self.assertTrue(data["tier2_web_reader"]["ready"])
        self.assertIn("safety_limits", data["tier3_opencli"])

    @patch("src.opencli_provider.get_opencli_status", return_value={"installed": True, "connected": True})
    @patch("src.opencli_provider.fetch_platform_via_opencli")
    def test_api_china_crawl_uses_opencli_when_connected(self, mock_fetch, _mock_status):
        from pathlib import Path
        out_file = Path(__file__).resolve().parent.parent / "output" / "china_crawler_xhs.json"
        prior_text = out_file.read_text(encoding="utf-8") if out_file.exists() else None
        mock_fetch.return_value = (
            [
                {
                    "title": "XHS Note via ego-lite",
                    "url": "https://www.xiaohongshu.com/explore/test999",
                    "description": "Clean intercepted note",
                    "views": "3200",
                    "views_int": 3200,
                    "platform": "xiaohongshu",
                    "content_type": "note",
                    "source_engine": "opencli",
                }
            ],
            "",
        )
        try:
            r = self.client.post(
                "/api/china-crawl",
                json={"platforms": ["xhs"], "keywords": ["AI"], "engine": "auto"},
            )
            self.assertEqual(r.status_code, 200)
            data = r.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["engine"], "auto")
            self.assertTrue(data["opencli_connected"])
            self.assertEqual(data["platform_status"]["xhs"]["source"], "opencli")
            self.assertEqual(len(data["items"]), 1)
            self.assertTrue(out_file.exists())
        finally:
            if prior_text is None:
                out_file.unlink(missing_ok=True)
            else:
                out_file.write_text(prior_text, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
