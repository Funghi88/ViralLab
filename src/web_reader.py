"""Tier 2 — Universal Open-Web URL Reader for ViralLab.

Fetches any public HTTP/HTTPS web page and extracts clean Markdown + metadata
ready for STEPPS scoring, Minto Pyramid rewriting (/article-lab), and publishing.

Extraction pipeline (fast -> thorough):
1. Direct HTTP via `requests` (with ViralLab domestic/overseas proxy hygiene) +
   smart BeautifulSoup/lxml HTML-to-Markdown extraction.
2. Automatic fallback to Jina Reader (`https://r.jina.ai/<url>`) when direct
   fetching hits 403/JS-only rendering or yields too little text (disable via
   `VIRALLAB_DISABLE_JINA_READER=1`).
3. Optional fallback to local OpenCLI (`ego-lite` / Chrome bridge) when enabled
   and connected, for JS-heavy or authenticated pages.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from src.proxy_env import requests_proxies_for

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

# China-domestic domains that should bypass overseas VPN proxies.
DOMESTIC_DOMAIN_SUFFIXES = (
    ".cn",
    "weixin.qq.com",
    "qq.com",
    "zhihu.com",
    "bilibili.com",
    "xiaohongshu.com",
    "xhslink.com",
    "douyin.com",
    "iesdouyin.com",
    "weibo.com",
    "weibo.cn",
    "36kr.com",
    "sspai.com",
    "ithome.com",
    "qbitai.com",
    "xiaoyuzhoufm.com",
    "jiqizhixin.com",
    "huxiu.com",
    "ifanr.com",
    "juejin.cn",
    "csdn.net",
    "baidu.com",
    "toutiao.com",
    "163.com",
    "sohu.com",
    "sina.com.cn",
    "cnblogs.com",
    "oschina.net",
    "woshipm.com",
    "cyzone.cn",
)

# Tags whose contents are pure chrome / noise rather than article prose.
_NOISE_TAGS = (
    "script",
    "style",
    "noscript",
    "iframe",
    "svg",
    "canvas",
    "form",
    "button",
    "input",
    "select",
    "textarea",
    "nav",
    "footer",
    "aside",
    "dialog",
    "template",
)

_NOISE_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(nav|navbar|header|footer|sidebar|aside|cookie|consent|"
    r"banner|advert|ads|promo|popup|modal|share|social|comment|comments|"
    r"related|recommend|breadcrumb|pagination|subscribe|newsletter)(?:$|[\s_-])",
    re.IGNORECASE,
)

# Ordered main-content selectors (most specific -> general).
_MAIN_CONTENT_SELECTORS = (
    "#js_content",                 # WeChat Official Account (公众号)
    "article .body.markup",        # Substack
    "article .available-content",  # Substack
    "[itemprop='articleBody']",
    "article",
    "main",
    "[role='main']",
    ".post-content",
    ".entry-content",
    ".article-content",
    ".article-body",
    ".story-body",
    ".markdown-body",
    "#article-content",
    "#content",
)

_MAX_CONTENT_CHARS = 80_000
_MIN_DIRECT_CHARS = 220


def is_domestic_url(url: str) -> bool:
    """Return True if URL host belongs to a China-domestic domain."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if not host:
        return False
    for suffix in DOMESTIC_DOMAIN_SUFFIXES:
        if suffix.startswith("."):
            if host.endswith(suffix):
                return True
        elif host == suffix or host.endswith("." + suffix):
            return True
    return False


def validate_public_http_url(url: str, *, resolve_dns: bool = True) -> tuple[bool, str]:
    """Validate URL is a public http/https URL (blocks file://, localhost, private IPs)."""
    raw = (url or "").strip()
    if not raw:
        return False, "URL is empty."
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"Unsupported URL scheme: {parsed.scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL is missing a hostname."
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        return False, "Local/loopback URLs are not allowed."

    def _is_non_public_ip(ip_str: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip_str)
            return (
                addr.is_private
                or addr.is_loopback
                or addr.is_link_local
                or addr.is_multicast
                or addr.is_reserved
                or addr.is_unspecified
            )
        except ValueError:
            return False

    if _is_non_public_ip(host):
        return False, "Private or reserved IP addresses are not allowed."

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                ip_str = info[4][0]
                if _is_non_public_ip(ip_str):
                    return False, "URL resolves to a private or reserved IP address."
        except OSError:
            # Allow requests/proxy layer to handle remote DNS (e.g., socks5h or VPN).
            pass

    return True, raw


def _guess_language(text: str) -> str:
    if not text:
        return "en"
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text[:2000]))
    return "zh" if cjk_count >= 25 else "en"


def _meta_content(soup: BeautifulSoup, *selectors: tuple[str, str]) -> str:
    for attr_name, attr_val in selectors:
        tag = soup.find("meta", attrs={attr_name: attr_val})
        if tag and tag.get("content"):
            val = str(tag["content"]).strip()
            if val:
                return val
    return ""


def _extract_json_ld_meta(soup: BeautifulSoup) -> dict[str, str]:
    out: dict[str, str] = {}
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            if "@graph" in obj and isinstance(obj["@graph"], list):
                candidates.extend(x for x in obj["@graph"] if isinstance(x, dict))
                continue
            if not out.get("title"):
                headline = obj.get("headline") or obj.get("name")
                if isinstance(headline, str) and headline.strip():
                    out["title"] = headline.strip()
            if not out.get("author"):
                author = obj.get("author")
                if isinstance(author, dict) and author.get("name"):
                    out["author"] = str(author["name"]).strip()
                elif isinstance(author, list) and author:
                    first = author[0]
                    if isinstance(first, dict) and first.get("name"):
                        out["author"] = str(first["name"]).strip()
                    elif isinstance(first, str):
                        out["author"] = first.strip()
                elif isinstance(author, str) and author.strip():
                    out["author"] = author.strip()
            if not out.get("published"):
                pub = obj.get("datePublished") or obj.get("dateCreated")
                if isinstance(pub, str) and pub.strip():
                    out["published"] = pub.strip()
            if not out.get("description"):
                desc = obj.get("description")
                if isinstance(desc, str) and desc.strip():
                    out["description"] = desc.strip()
    return out


def _pick_main_container(soup: BeautifulSoup) -> Tag:
    for sel in _MAIN_CONTENT_SELECTORS:
        found = soup.select_one(sel)
        if found and len(found.get_text(" ", strip=True)) >= 120:
            return found

    # Fallback: pick the <div>/<section> with the richest paragraph text density.
    best_node: Tag = soup.body or soup
    best_score = 0
    for candidate in (soup.body or soup).find_all(["div", "section"], recursive=True):
        if not isinstance(candidate, Tag):
            continue
        classes = " ".join(candidate.get("class") or [])
        ident = str(candidate.get("id") or "")
        if _NOISE_CLASS_RE.search(f"{classes} {ident}"):
            continue
        paragraphs = candidate.find_all("p", recursive=False)
        if not paragraphs:
            paragraphs = candidate.find_all("p", limit=12)
        score = sum(len(p.get_text(" ", strip=True)) for p in paragraphs)
        if score > best_score:
            best_score = score
            best_node = candidate
    return best_node


def _clean_tree(root: Tag) -> None:
    for tag_name in _NOISE_TAGS:
        for el in root.find_all(tag_name):
            el.decompose()
    for el in list(root.find_all(True)):
        if not isinstance(el, Tag) or el.attrs is None:
            continue
        if el.get("aria-hidden") == "true":
            el.decompose()
            continue
        style = (el.get("style") or "").replace(" ", "").lower()
        if "display:none" in style or "visibility:hidden" in style:
            el.decompose()
            continue
        # Only prune nested noise blocks, never the chosen root itself.
        if el is root:
            continue
        classes = " ".join(el.get("class") or [])
        ident = str(el.get("id") or "")
        if classes or ident:
            if _NOISE_CLASS_RE.search(f"{classes} {ident}"):
                text_len = len(el.get_text(" ", strip=True))
                # Don't accidentally remove the whole article if a wrapper has a broad class name.
                if text_len < 600:
                    el.decompose()


def _inline_to_md(node: Tag | NavigableString, base_url: str) -> str:
    if isinstance(node, NavigableString):
        return re.sub(r"\s+", " ", str(node))
    if not isinstance(node, Tag):
        return ""
    name = (node.name or "").lower()
    if name == "br":
        return "\n"
    if name == "code" and (not node.parent or node.parent.name != "pre"):
        txt = node.get_text("", strip=True)
        return f"`{txt}`" if txt else ""
    if name in ("strong", "b"):
        inner = "".join(_inline_to_md(c, base_url) for c in node.children).strip()
        return f"**{inner}**" if inner else ""
    if name in ("em", "i"):
        inner = "".join(_inline_to_md(c, base_url) for c in node.children).strip()
        return f"*{inner}*" if inner else ""
    if name == "a":
        inner = "".join(_inline_to_md(c, base_url) for c in node.children).strip()
        href = (node.get("href") or "").strip()
        if not inner:
            return ""
        if href and not href.startswith(("#", "javascript:", "mailto:")):
            full_href = urljoin(base_url, href)
            if full_href != inner:
                return f"[{inner}]({full_href})"
        return inner
    if name == "img":
        alt = (node.get("alt") or "").strip()
        return f"[Image: {alt}]" if alt else ""
    return "".join(_inline_to_md(c, base_url) for c in node.children)


def _node_to_markdown_blocks(node: Tag, base_url: str, blocks: list[str]) -> None:
    for child in node.children:
        if isinstance(child, NavigableString):
            txt = re.sub(r"\s+", " ", str(child)).strip()
            if len(txt) >= 2:
                blocks.append(txt)
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(name[1])
            txt = re.sub(r"\s+", " ", child.get_text(" ", strip=True)).strip()
            if txt:
                blocks.append(f"{'#' * min(level + 1, 6)} {txt}")
        elif name == "p":
            txt = _inline_to_md(child, base_url).strip()
            txt = re.sub(r"[ \t]+\n", "\n", txt)
            txt = re.sub(r"\n{3,}", "\n\n", txt)
            if txt:
                blocks.append(txt)
        elif name == "blockquote":
            txt = re.sub(r"\s+", " ", child.get_text(" ", strip=True)).strip()
            if txt:
                blocks.append(f"> {txt}")
        elif name == "pre":
            code_txt = child.get_text("", strip=False).strip("\n")
            if code_txt.strip():
                blocks.append(f"```\n{code_txt}\n```")
        elif name in ("ul", "ol"):
            lines = []
            for idx, li in enumerate(child.find_all("li", recursive=False), 1):
                item_txt = _inline_to_md(li, base_url).strip()
                item_txt = re.sub(r"\s+", " ", item_txt)
                if item_txt:
                    prefix = f"{idx}." if name == "ol" else "-"
                    lines.append(f"{prefix} {item_txt}")
            if lines:
                blocks.append("\n".join(lines))
        elif name == "table":
            rows = []
            for tr in child.find_all("tr"):
                cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                if any(cells):
                    rows.append("| " + " | ".join(cells) + " |")
            if rows:
                blocks.append("\n".join(rows))
        elif name in ("div", "section", "article", "main", "figure", "figcaption", "span", "dd", "dt", "dl"):
            _node_to_markdown_blocks(child, base_url, blocks)


def extract_markdown_from_html(html: str, url: str) -> dict[str, Any]:
    """Parse raw HTML into structured metadata + clean Markdown."""
    parser = "lxml"
    try:
        soup = BeautifulSoup(html or "", parser)
    except Exception:
        soup = BeautifulSoup(html or "", "html.parser")

    ld = _extract_json_ld_meta(soup)
    title = (
        _meta_content(soup, ("property", "og:title"), ("name", "twitter:title"))
        or ld.get("title", "")
        or (soup.find("h1").get_text(" ", strip=True) if soup.find("h1") else "")
        or (soup.title.get_text(" ", strip=True) if soup.title else "")
    ).strip()

    description = (
        _meta_content(soup, ("property", "og:description"), ("name", "description"), ("name", "twitter:description"))
        or ld.get("description", "")
    ).strip()

    author = (
        _meta_content(soup, ("name", "author"), ("property", "article:author"))
        or ld.get("author", "")
    ).strip()

    published = (
        _meta_content(soup, ("property", "article:published_time"), ("name", "pubdate"), ("name", "date"))
        or ld.get("published", "")
    ).strip()
    if not published:
        time_tag = soup.find("time")
        if time_tag:
            published = (time_tag.get("datetime") or time_tag.get_text(" ", strip=True) or "").strip()

    site_name = _meta_content(soup, ("property", "og:site_name")) or (urlparse(url).hostname or "")
    canonical_tag = soup.find("link", attrs={"rel": "canonical"})
    canonical_url = (canonical_tag.get("href") if canonical_tag and canonical_tag.get("href") else url) or url
    canonical_url = urljoin(url, str(canonical_url).strip())

    container = _pick_main_container(soup)
    _clean_tree(container)

    blocks: list[str] = []
    _node_to_markdown_blocks(container, url, blocks)

    # Deduplicate consecutive identical blocks and normalize spacing.
    deduped: list[str] = []
    for blk in blocks:
        cleaned = blk.strip()
        if not cleaned:
            continue
        if deduped and deduped[-1] == cleaned:
            continue
        deduped.append(cleaned)

    content_md = "\n\n".join(deduped).strip()
    if len(content_md) < 80:
        # Plain text fallback if page lacked semantic block tags.
        fallback_text = re.sub(r"\n{3,}", "\n\n", container.get_text("\n", strip=True))
        if len(fallback_text) > len(content_md):
            content_md = fallback_text.strip()

    content_md = content_md[:_MAX_CONTENT_CHARS]
    content_text = re.sub(r"[#*_`>\[\]]+", " ", content_md)
    content_text = re.sub(r"\s+", " ", content_text).strip()

    return {
        "title": title or urlparse(url).hostname or "Untitled",
        "description": description[:500],
        "author": author[:120],
        "published": published[:64],
        "site_name": site_name[:120],
        "canonical_url": canonical_url,
        "content_markdown": content_md,
        "content_text": content_text,
        "word_count": len(content_text.split()),
        "char_count": len(content_text),
        "lang_guess": _guess_language(f"{title} {content_text}"),
    }


def _fetch_via_jina_reader(url: str, *, timeout: int = 20) -> dict[str, Any] | None:
    """Fallback extractor using Jina Reader (`r.jina.ai`), zero API key required."""
    if (os.environ.get("VIRALLAB_DISABLE_JINA_READER") or "").strip().lower() in ("1", "true", "yes"):
        return None
    jina_url = f"https://r.jina.ai/{url}"
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/plain, text/markdown;q=0.9, */*;q=0.5",
        "X-Return-Format": "markdown",
    }
    proxies = requests_proxies_for(overseas=True)
    resp = requests.get(jina_url, headers=headers, proxies=proxies, timeout=timeout)
    if resp.status_code != 200 or not resp.text.strip():
        return None

    raw = resp.text.strip()
    title = ""
    body_lines: list[str] = []
    in_body = False
    for line in raw.splitlines():
        if not in_body and line.startswith("Title:"):
            title = line.split(":", 1)[1].strip()
        elif not in_body and line.startswith("Markdown Content:"):
            in_body = True
        elif in_body:
            body_lines.append(line)

    content_md = ("\n".join(body_lines).strip() if in_body else raw)[:_MAX_CONTENT_CHARS]
    content_text = re.sub(r"\s+", " ", re.sub(r"[#*_`>\[\]]+", " ", content_md)).strip()
    if len(content_text) < 80:
        return None

    return {
        "title": title or urlparse(url).hostname or "Untitled",
        "description": content_text[:300],
        "author": "",
        "published": "",
        "site_name": urlparse(url).hostname or "",
        "canonical_url": url,
        "content_markdown": content_md,
        "content_text": content_text,
        "word_count": len(content_text.split()),
        "char_count": len(content_text),
        "lang_guess": _guess_language(f"{title} {content_text}"),
    }


def read_web_url(
    url: str,
    *,
    timeout: int = 15,
    allow_jina_fallback: bool = True,
    allow_opencli_fallback: bool = False,
) -> dict[str, Any]:
    """Fetch any public URL and return structured Markdown + metadata.

    Always returns a dict with `ok: bool`, `extractor: str`, and article fields.
    """
    valid, normalized_or_err = validate_public_http_url(url)
    if not valid:
        return {
            "ok": False,
            "url": url,
            "error": normalized_or_err,
            "extractor": "none",
        }

    target_url = normalized_or_err
    domestic = is_domestic_url(target_url)
    proxies = requests_proxies_for(overseas=not domestic)
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8" if domestic else "en-US,en;q=0.9,zh-CN;q=0.7",
    }

    direct_err = ""
    direct_parsed: dict[str, Any] | None = None

    try:
        resp = requests.get(
            target_url,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            allow_redirects=True,
        )
        resp.raise_for_status()
        content_type = (resp.headers.get("Content-Type") or "").lower()
        final_url = resp.url or target_url
        if "text/plain" in content_type or "text/markdown" in content_type:
            raw_md = (resp.text or "").strip()[:_MAX_CONTENT_CHARS]
            plain = re.sub(r"\s+", " ", raw_md).strip()
            direct_parsed = {
                "title": urlparse(final_url).path.rsplit("/", 1)[-1] or urlparse(final_url).hostname or "Untitled",
                "description": plain[:300],
                "author": "",
                "published": "",
                "site_name": urlparse(final_url).hostname or "",
                "canonical_url": final_url,
                "content_markdown": raw_md,
                "content_text": plain,
                "word_count": len(plain.split()),
                "char_count": len(plain),
                "lang_guess": _guess_language(plain),
            }
        else:
            # Ensure UTF-8/apparent encoding works cleanly on Chinese pages.
            if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "latin-1"):
                resp.encoding = resp.apparent_encoding or "utf-8"
            direct_parsed = extract_markdown_from_html(resp.text, final_url)
    except Exception as e:
        direct_err = str(e)[:200]

    if direct_parsed and direct_parsed.get("char_count", 0) >= _MIN_DIRECT_CHARS:
        return {
            "ok": True,
            "url": target_url,
            "extractor": "direct_http",
            "routing": "domestic_direct" if domestic else "overseas",
            **direct_parsed,
        }

    # Fallback 1: Jina Reader for JS-rendered / 403 / thin pages.
    if allow_jina_fallback:
        try:
            jina_parsed = _fetch_via_jina_reader(target_url, timeout=max(timeout, 20))
            if jina_parsed and jina_parsed.get("char_count", 0) >= _MIN_DIRECT_CHARS:
                return {
                    "ok": True,
                    "url": target_url,
                    "extractor": "jina_reader",
                    "routing": "overseas_jina",
                    **jina_parsed,
                }
        except Exception as e:
            if not direct_err:
                direct_err = f"jina_reader: {str(e)[:160]}"

    # Fallback 2: Local OpenCLI browser extraction (ego-lite / Chrome bridge).
    if allow_opencli_fallback:
        try:
            from src.opencli_provider import extract_url_via_opencli

            oc_res = extract_url_via_opencli(target_url, timeout=max(timeout, 25))
            if oc_res and oc_res.get("ok"):
                return oc_res
        except Exception as e:
            if not direct_err:
                direct_err = f"opencli: {str(e)[:160]}"

    # Return thin direct extraction if we got *something* readable rather than failing completely.
    if direct_parsed and direct_parsed.get("char_count", 0) >= 40:
        return {
            "ok": True,
            "url": target_url,
            "extractor": "direct_http_partial",
            "routing": "domestic_direct" if domestic else "overseas",
            "warning": "Extracted content is short; page may require login or JS rendering.",
            **direct_parsed,
        }

    return {
        "ok": False,
        "url": target_url,
        "extractor": "none",
        "error": direct_err or "Could not extract readable content from this URL.",
    }


def to_article_markdown(result: dict[str, Any]) -> str:
    """Format a `read_web_url()` result into clean Markdown for /article-lab."""
    title = (result.get("title") or "Untitled").strip()
    url = (result.get("canonical_url") or result.get("url") or "").strip()
    site = (result.get("site_name") or "").strip()
    author = (result.get("author") or "").strip()
    published = (result.get("published") or "").strip()
    body = (result.get("content_markdown") or "").strip()

    lines = [f"# {title}", ""]
    meta_parts = []
    if site:
        meta_parts.append(f"**Source:** {site}")
    if author:
        meta_parts.append(f"**Author:** {author}")
    if published:
        meta_parts.append(f"**Published:** {published}")
    if url:
        meta_parts.append(f"**Link:** {url}")
    if meta_parts:
        lines.append(" · ".join(meta_parts))
        lines.append("")
    if body:
        lines.append(body)
    return "\n".join(lines).strip() + "\n"
