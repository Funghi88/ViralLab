"""Tests for Tier 2 Universal Open-Web URL Reader (`src/web_reader.py`) and `/api/web-read`."""
import os
import unittest
from unittest.mock import MagicMock, patch

from src.web_reader import (
    extract_markdown_from_html,
    is_domestic_url,
    read_web_url,
    to_article_markdown,
    validate_public_http_url,
)


SAMPLE_HTML = """<!doctype html>
<html lang="en">
<head>
  <title>Site Wrapper Title</title>
  <meta property="og:title" content="How AI Workflows Reshaped Solo Studios" />
  <meta name="author" content="Jane Doe" />
  <meta property="article:published_time" content="2026-11-20" />
  <meta property="og:site_name" content="Studio Notes" />
  <link rel="canonical" href="https://example.com/posts/ai-studios" />
</head>
<body>
  <nav><a href="/">Home</a><a href="/pricing">Pricing</a></nav>
  <main>
    <article>
      <h1>How AI Workflows Reshaped Solo Studios</h1>
      <p>Independent creators now ship full research briefs in hours instead of weeks.</p>
      <h2>Three structural shifts</h2>
      <ul>
        <li><strong>Faster intake:</strong> turning raw web links into clean drafts.</li>
        <li>Better distribution across <a href="/channels">five channels</a>.</li>
      </ul>
      <blockquote>Taste and judgment remain the scarcest inputs.</blockquote>
      <div class="cookie-banner">Accept all cookies</div>
    </article>
  </main>
  <footer>Copyright 2026</footer>
</body>
</html>
"""

WECHAT_HTML = """<!doctype html>
<html>
<head>
  <meta property="og:title" content="深度观察：为什么内容工坊正在回归手艺" />
  <meta property="og:site_name" content="微信公众平台" />
</head>
<body>
  <div id="js_content">
    <p>过去三年，信息供给几乎免费，但真正能让人记住的表达越来越稀缺。</p>
    <p>创作者不再比拼发帖数量，而是比拼谁能把复杂行业规律讲成一句能转述的话。</p>
    <p>这背后其实是注意力结构与信任成本的双重迁移，需要一整套稳定的选题与改写工作流来承接。</p>
  </div>
</body>
</html>
"""


class TestWebReader(unittest.TestCase):
    def test_validate_public_http_url_blocks_private_and_non_http(self):
        ok, err = validate_public_http_url("file:///etc/passwd", resolve_dns=False)
        self.assertFalse(ok)
        self.assertIn("scheme", err.lower())

        ok, err = validate_public_http_url("http://127.0.0.1:5001/api/health", resolve_dns=False)
        self.assertFalse(ok)

        ok, err = validate_public_http_url("http://192.168.1.10/admin", resolve_dns=False)
        self.assertFalse(ok)

        ok, err = validate_public_http_url("http://localhost:8000", resolve_dns=False)
        self.assertFalse(ok)

        ok, normalized = validate_public_http_url("example.com/essay", resolve_dns=False)
        self.assertTrue(ok)
        self.assertEqual(normalized, "https://example.com/essay")

    def test_domestic_domain_detection(self):
        self.assertTrue(is_domestic_url("https://mp.weixin.qq.com/s/abcdef"))
        self.assertTrue(is_domestic_url("https://www.zhihu.com/question/123"))
        self.assertTrue(is_domestic_url("https://www.36kr.com/p/999"))
        self.assertTrue(is_domestic_url("https://juejin.cn/post/123"))
        self.assertFalse(is_domestic_url("https://www.theatlantic.com/ideas/"))
        self.assertFalse(is_domestic_url("https://stratechery.com/2026/ai/"))

    def test_extract_markdown_from_html_strips_chrome_and_keeps_structure(self):
        parsed = extract_markdown_from_html(SAMPLE_HTML, "https://example.com/posts/ai-studios")
        self.assertEqual(parsed["title"], "How AI Workflows Reshaped Solo Studios")
        self.assertEqual(parsed["author"], "Jane Doe")
        self.assertEqual(parsed["published"], "2026-11-20")
        self.assertEqual(parsed["site_name"], "Studio Notes")
        self.assertEqual(parsed["lang_guess"], "en")
        md = parsed["content_markdown"]
        self.assertIn("### Three structural shifts", md)
        self.assertIn("**Faster intake:**", md)
        self.assertIn("[five channels](https://example.com/channels)", md)
        self.assertIn("> Taste and judgment remain the scarcest inputs.", md)
        self.assertNotIn("Accept all cookies", md)
        self.assertNotIn("Copyright 2026", md)

    def test_extract_wechat_article_zh(self):
        parsed = extract_markdown_from_html(WECHAT_HTML, "https://mp.weixin.qq.com/s/test123")
        self.assertEqual(parsed["lang_guess"], "zh")
        self.assertIn("信息供给几乎免费", parsed["content_markdown"])

    @patch("src.web_reader.validate_public_http_url", return_value=(True, "https://example.com/posts/ai-studios"))
    @patch("src.web_reader.requests_proxies_for", return_value={})
    @patch("src.web_reader.requests.get")
    def test_read_web_url_direct_http(self, mock_get, _mock_proxy, _mock_val):
        resp = MagicMock()
        resp.status_code = 200
        resp.url = "https://example.com/posts/ai-studios"
        resp.headers = {"Content-Type": "text/html; charset=utf-8"}
        resp.encoding = "utf-8"
        resp.text = SAMPLE_HTML
        resp.raise_for_status.return_value = None
        mock_get.return_value = resp

        res = read_web_url("https://example.com/posts/ai-studios", allow_jina_fallback=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["extractor"], "direct_http")
        article_md = to_article_markdown(res)
        self.assertTrue(article_md.startswith("# How AI Workflows Reshaped Solo Studios"))
        self.assertIn("**Link:** https://example.com/posts/ai-studios", article_md)

    @patch("src.web_reader.validate_public_http_url", return_value=(True, "https://spa.example.com/post"))
    @patch("src.web_reader.requests_proxies_for", return_value={})
    @patch("src.web_reader.requests.get")
    def test_read_web_url_falls_back_to_jina_on_thin_spa(self, mock_get, _mock_proxy, _mock_val):
        thin_resp = MagicMock()
        thin_resp.status_code = 200
        thin_resp.url = "https://spa.example.com/post"
        thin_resp.headers = {"Content-Type": "text/html"}
        thin_resp.encoding = "utf-8"
        thin_resp.text = "<html><body><div id='root'></div></body></html>"
        thin_resp.raise_for_status.return_value = None

        jina_resp = MagicMock()
        jina_resp.status_code = 200
        jina_resp.text = (
            "Title: SPA Rendered Essay\n"
            "URL Source: https://spa.example.com/post\n"
            "Markdown Content:\n"
            + ("This is a long JS-rendered article paragraph with rich analysis. " * 10)
        )
        mock_get.side_effect = [thin_resp, jina_resp]

        res = read_web_url("https://spa.example.com/post", allow_jina_fallback=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["extractor"], "jina_reader")
        self.assertEqual(res["title"], "SPA Rendered Essay")


class TestWebReaderFlaskRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["VIRALLAB_DISABLE_SCHEDULER"] = "1"
        import server
        cls.client = server.app.test_client()

    def test_api_web_read_rejects_empty_url(self):
        r = self.client.post("/api/web-read", json={})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])

    @patch("src.web_reader.read_web_url")
    def test_api_web_read_returns_article_markdown(self, mock_read):
        mock_read.return_value = {
            "ok": True,
            "url": "https://example.com/essay",
            "canonical_url": "https://example.com/essay",
            "title": "Sample Essay",
            "site_name": "example.com",
            "author": "Alice",
            "published": "2026-11-30",
            "description": "Short desc",
            "content_markdown": "Paragraph one with real content.",
            "content_text": "Paragraph one with real content.",
            "word_count": 5,
            "char_count": 32,
            "lang_guess": "en",
            "extractor": "direct_http",
        }
        r = self.client.post("/api/web-read", json={"url": "https://example.com/essay"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertIn("# Sample Essay", data["article_markdown"])


if __name__ == "__main__":
    unittest.main()
