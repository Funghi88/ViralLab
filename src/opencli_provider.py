"""Tier 3 — Optional OpenCLI Backend for ViralLab (designed for ego-lite / Chrome).

Wraps `@jackwener/opencli` (`https://github.com/jackwener/opencli`) as an optional
local provider for login-walled and JS-heavy platforms (Xiaohongshu, Douyin,
Zhihu, Weibo, Bilibili, Xiaoyuzhou, X/Twitter, Reddit, YouTube).

Safety & anti-detection guardrails built in by default:
- On-demand only (never invoked from APScheduler background cron jobs).
- Strict per-query result cap (default 12, hard ceiling 25).
- Per-platform cooldown + randomized human-like jitter delay (2.0s–4.5s)
  for login-walled platforms (`xhs`, `douyin`, `weibo`, `x`, `zhihu`).
- Graceful fallback: returns empty/diagnostic error when OpenCLI or the
  ego-lite/Chrome Browser Bridge extension is unavailable.
"""
from __future__ import annotations

import glob
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.proxy_env import env_for_domestic, env_for_overseas
from tools.china_crawler.normalize import normalize_item

# Map ViralLab platform key -> OpenCLI adapter metadata.
# Primary command + optional fallback command shapes handle adapter CLI variations.
OPENCLI_PLATFORMS: dict[str, dict[str, Any]] = {
    "xhs": {
        "site": "xiaohongshu",
        "platform_id": "xiaohongshu",
        "content_type": "note",
        "overseas": False,
        "high_risk": True,
        "url_template": "https://www.xiaohongshu.com/explore/{id}",
        "commands": [
            ["xiaohongshu", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["xiaohongshu", "search", "--keyword", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["xhs", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "douyin": {
        "site": "douyin",
        "platform_id": "douyin",
        "content_type": "video",
        "overseas": False,
        "high_risk": True,
        "url_template": "https://www.douyin.com/video/{id}",
        "commands": [
            ["douyin", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["douyin", "search", "--keyword", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "zhihu": {
        "site": "zhihu",
        "platform_id": "zhihu",
        "content_type": "article",
        "overseas": False,
        "high_risk": True,
        "url_template": "https://www.zhihu.com/question/{id}",
        "commands": [
            ["zhihu", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["zhihu", "search", "--keyword", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "bilibili": {
        "site": "bilibili",
        "platform_id": "bilibili",
        "content_type": "video",
        "overseas": False,
        "high_risk": False,
        "url_template": "https://www.bilibili.com/video/{id}",
        "commands": [
            ["bilibili", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["bilibili", "search", "--keyword", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "weibo": {
        "site": "weibo",
        "platform_id": "weibo",
        "content_type": "post",
        "overseas": False,
        "high_risk": True,
        "url_template": "https://m.weibo.cn/detail/{id}",
        "commands": [
            ["weibo", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["weibo", "search", "--keyword", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "xiaoyuzhou": {
        "site": "xiaoyuzhou",
        "platform_id": "xiaoyuzhou",
        "content_type": "video",
        "overseas": False,
        "high_risk": False,
        "url_template": "https://www.xiaoyuzhoufm.com/episode/{id}",
        "commands": [
            ["xiaoyuzhou", "history", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "x": {
        "site": "twitter",
        "platform_id": "x",
        "content_type": "post",
        "overseas": True,
        "high_risk": True,
        "url_template": "https://x.com/i/web/status/{id}",
        "commands": [
            ["twitter", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["twitter", "search", "--query", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "reddit": {
        "site": "reddit",
        "platform_id": "reddit",
        "content_type": "post",
        "overseas": True,
        "high_risk": False,
        "url_template": "https://www.reddit.com/comments/{id}",
        "commands": [
            ["reddit", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["reddit", "search", "--query", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
    "youtube": {
        "site": "youtube",
        "platform_id": "youtube",
        "content_type": "video",
        "overseas": True,
        "high_risk": False,
        "url_template": "https://www.youtube.com/watch?v={id}",
        "commands": [
            ["youtube", "search", "{keyword}", "--limit", "{limit}", "-f", "json"],
            ["youtube", "search", "--query", "{keyword}", "--limit", "{limit}", "-f", "json"],
        ],
    },
}

_STATUS_CACHE_TTL_SEC = 15.0
_STATUS_CACHE: tuple[float, dict[str, Any]] = (0.0, {})
_LAST_CALL_LOCK = threading.Lock()
_LAST_PLATFORM_CALL: dict[str, float] = {}


def _safe_float_env(name: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float((os.environ.get(name) or str(default)).strip())
        return max(lo, min(hi, val))
    except Exception:
        return default


def _safe_int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int((os.environ.get(name) or str(default)).strip())
        return max(lo, min(hi, val))
    except Exception:
        return default


def get_safety_limits() -> dict[str, Any]:
    """Return active account-safety guardrails for OpenCLI runs."""
    max_results = _safe_int_env("OPENCLI_MAX_RESULTS", 12, 1, 25)
    delay_min = _safe_float_env("OPENCLI_DELAY_MIN_SEC", 2.0, 0.0, 15.0)
    delay_max = _safe_float_env("OPENCLI_DELAY_MAX_SEC", 4.5, delay_min, 20.0)
    cooldown = _safe_float_env("OPENCLI_COOLDOWN_SEC", 4.0, 0.0, 30.0)
    return {
        "max_results": max_results,
        "delay_min_sec": delay_min,
        "delay_max_sec": delay_max,
        "cooldown_sec": cooldown,
        "on_demand_only": True,
        "recommended_account": "Use a dedicated secondary account (小号) inside ego-lite.",
    }


def find_opencli_bin() -> str:
    """Locate the `opencli` executable across PATH, env override, and nvm/Homebrew."""
    override = (os.environ.get("OPENCLI_BIN") or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("opencli")
    if found:
        return found

    home = str(Path.home())
    candidates = [
        "/opt/homebrew/bin/opencli",
        "/usr/local/bin/opencli",
        f"{home}/.npm-global/bin/opencli",
        f"{home}/.local/bin/opencli",
    ]
    candidates.extend(sorted(glob.glob(f"{home}/.nvm/versions/node/*/bin/opencli"), reverse=True))
    for path in candidates:
        if Path(path).is_file() and os.access(path, os.X_OK):
            return path
    return ""


def _build_subprocess_env(*, overseas: bool) -> dict[str, str]:
    base = env_for_overseas(os.environ.copy()) if overseas else env_for_domestic(os.environ.copy())
    # Ensure node binary sibling to opencli is on PATH even when launched from launchd/cron/IDE.
    bin_path = find_opencli_bin()
    if bin_path:
        bin_dir = str(Path(bin_path).parent)
        cur_path = base.get("PATH") or ""
        if bin_dir not in cur_path.split(os.pathsep):
            base["PATH"] = f"{bin_dir}{os.pathsep}{cur_path}" if cur_path else bin_dir
    window_mode = (os.environ.get("OPENCLI_WINDOW") or "").strip()
    if window_mode:
        base["OPENCLI_WINDOW"] = window_mode
    return base


def _parse_doctor_output(returncode: int, stdout: str, stderr: str) -> tuple[bool, bool, bool, str]:
    """Interpret `opencli doctor` output (v2 JSON or legacy text) into (connected, daemon_ok, extension_ok, summary)."""
    # OpenCLI v2 returns structured JSON: {"ok": true, "data": {"daemonRunning": ..., "extensionConnected": ...}}
    parsed = parse_opencli_json_stdout(stdout or "")
    if isinstance(parsed, dict):
        if parsed.get("ok") is False and isinstance(parsed.get("error"), dict):
            msg = str(parsed["error"].get("message") or "opencli doctor failed")
            return False, False, False, msg[:200]
        data = parsed.get("data")
        if isinstance(data, dict) and ("daemonRunning" in data or "extensionConnected" in data):
            daemon_ok = bool(data.get("daemonRunning"))
            extension_ok = bool(data.get("extensionConnected"))
            conn_info = data.get("connectivity") if isinstance(data.get("connectivity"), dict) else {}
            conn_ok = bool(conn_info.get("ok")) if "ok" in conn_info else (daemon_ok and extension_ok)
            connected = daemon_ok and extension_ok and conn_ok
            cli_ver = str(data.get("cliVersion") or "").strip()
            if connected:
                ver_tag = f" v{cli_ver}" if cli_ver else ""
                return True, True, True, f"OpenCLI{ver_tag} daemon & ego-lite/Chrome bridge connected."
            issues = data.get("issues") if isinstance(data.get("issues"), list) else []
            first_issue = str(issues[0]).splitlines()[0] if issues else str(conn_info.get("error") or "")
            summary = first_issue or "Browser Bridge extension not connected."
            return False, daemon_ok, extension_ok, summary[:200]

    combined = f"{stdout}\n{stderr}".strip()
    low = combined.lower()

    fail_markers = (
        "not connected",
        "disconnected",
        "no extension",
        "extension not",
        "daemon not",
        "not running",
        "failed",
        "✗",
        "❌",
        "error:",
    )
    has_fail = any(m in low for m in fail_markers)
    extension_bad = any(
        m in low for m in ("extension not", "no extension", "bridge not connected", "extension disconnected")
    )
    daemon_bad = any(m in low for m in ("daemon not", "daemon failed", "daemon unreachable"))

    if returncode == 0 and not has_fail:
        return True, True, True, (combined.splitlines()[0] if combined else "OpenCLI daemon & browser bridge connected.")

    daemon_ok = not daemon_bad and ("daemon" in low and ("ok" in low or "running" in low or "✓" in combined))
    extension_ok = not extension_bad and ("extension" in low and ("ok" in low or "connected" in low or "✓" in combined))
    connected = returncode == 0 and daemon_ok and extension_ok
    first_line = combined.splitlines()[0] if combined else "OpenCLI browser bridge is not connected."
    return connected, daemon_ok, extension_ok, first_line[:200]


def get_opencli_status(*, force: bool = False) -> dict[str, Any]:
    """Check whether `@jackwener/opencli` is installed and connected to ego-lite/Chrome."""
    global _STATUS_CACHE
    now = time.monotonic()
    if not force and _STATUS_CACHE[1] and (now - _STATUS_CACHE[0]) < _STATUS_CACHE_TTL_SEC:
        return dict(_STATUS_CACHE[1])

    binary = find_opencli_bin()
    limits = get_safety_limits()
    if not binary:
        status = {
            "installed": False,
            "binary": "",
            "connected": False,
            "daemon_ok": False,
            "extension_ok": False,
            "supported_platforms": sorted(OPENCLI_PLATFORMS.keys()),
            "safety_limits": limits,
            "summary": "OpenCLI not installed.",
            "hint": "Install via: npm install -g @jackwener/opencli, then install the OpenCLI Browser Bridge extension in ego-lite (or Chrome).",
        }
        _STATUS_CACHE = (now, status)
        return dict(status)

    try:
        proc = subprocess.run(
            [binary, "doctor"],
            capture_output=True,
            text=True,
            env=_build_subprocess_env(overseas=False),
            timeout=14,
        )
        connected, daemon_ok, extension_ok, summary = _parse_doctor_output(
            proc.returncode, proc.stdout or "", proc.stderr or ""
        )
    except subprocess.TimeoutExpired:
        connected, daemon_ok, extension_ok, summary = False, False, False, "opencli doctor timed out."
    except Exception as e:
        connected, daemon_ok, extension_ok, summary = False, False, False, str(e)[:180]

    ext_dir = Path.home() / ".opencli" / "extension"
    disconnected_hint = (
        f"Load unpacked extension from {ext_dir} in ego lite (chrome://extensions/ -> Developer Mode), then retry."
        if ext_dir.is_dir()
        else "Open ego-lite (or Chrome) with the OpenCLI Browser Bridge extension enabled, then run `opencli doctor`."
    )
    hint = (
        "Connected. Keep secondary accounts (小号) logged in inside ego-lite for Xiaohongshu/Douyin/X."
        if connected
        else disconnected_hint
    )
    status = {
        "installed": True,
        "binary": binary,
        "connected": connected,
        "daemon_ok": daemon_ok,
        "extension_ok": extension_ok,
        "supported_platforms": sorted(OPENCLI_PLATFORMS.keys()),
        "safety_limits": limits,
        "summary": summary,
        "hint": hint,
    }
    _STATUS_CACHE = (now, status)
    return dict(status)


def clear_status_cache() -> None:
    """Clear cached doctor status and cooldown timestamps (for tests)."""
    global _STATUS_CACHE
    _STATUS_CACHE = (0.0, {})
    with _LAST_CALL_LOCK:
        _LAST_PLATFORM_CALL.clear()


def _apply_polite_delay(platform: str, *, high_risk: bool) -> float:
    """Enforce per-platform cooldown + randomized jitter to reduce anti-bot risk."""
    if (os.environ.get("OPENCLI_DISABLE_DELAY") or "").strip().lower() in ("1", "true", "yes"):
        return 0.0
    if not high_risk:
        return 0.0

    limits = get_safety_limits()
    now = time.monotonic()
    sleep_sec = 0.0
    with _LAST_CALL_LOCK:
        prev = _LAST_PLATFORM_CALL.get(platform)
        if prev is not None:
            elapsed = now - prev
            target = max(
                limits["cooldown_sec"],
                random.uniform(limits["delay_min_sec"], limits["delay_max_sec"]),
            )
            if elapsed < target:
                sleep_sec = target - elapsed
        _LAST_PLATFORM_CALL[platform] = now + sleep_sec
    if sleep_sec > 0:
        time.sleep(sleep_sec)
    return sleep_sec


def parse_opencli_json_stdout(stdout: str) -> Any:
    """Extract JSON payload from OpenCLI stdout (tolerates leading log lines)."""
    raw = (stdout or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Find first '[' or '{' and attempt decoding from there.
    for idx, ch in enumerate(raw):
        if ch in ("[", "{"):
            snippet = raw[idx:]
            try:
                return json.loads(snippet)
            except json.JSONDecodeError:
                continue
    return None


def _extract_raw_records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("items", "results", "data", "list", "notes", "videos", "posts", "feed", "entries"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                nested = _extract_raw_records(val)
                if nested:
                    return nested
    return []


def _parse_views_value(raw_val: Any) -> int | str:
    if isinstance(raw_val, int):
        return max(0, raw_val)
    if isinstance(raw_val, float):
        return max(0, int(raw_val))
    s = str(raw_val or "").strip()
    if not s:
        return "N/A"
    # Handle Chinese / shorthand counts like "1.2万", "3.4w", "12.5k", "1,234"
    clean = s.replace(",", "").lower()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([万wkm])?$", clean)
    if m:
        num = float(m.group(1))
        unit = m.group(2) or ""
        mult = {"万": 10_000, "w": 10_000, "k": 1_000, "m": 1_000_000}.get(unit, 1)
        return int(num * mult)
    digits = re.sub(r"[^\d]", "", s)
    return int(digits) if digits else "N/A"


def _normalize_opencli_record(rec: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any] | None:
    title = (
        rec.get("title")
        or rec.get("name")
        or rec.get("headline")
        or rec.get("text")
        or rec.get("content")
        or rec.get("desc")
        or rec.get("description")
        or ""
    )
    title = re.sub(r"\s+", " ", str(title)).strip()

    url = (
        rec.get("url")
        or rec.get("link")
        or rec.get("href")
        or rec.get("note_url")
        or rec.get("video_url")
        or rec.get("permalink")
        or ""
    )
    url = str(url).strip()
    if url.startswith("/"):
        # Relative permalink (e.g. Reddit `/r/...`)
        if spec["platform_id"] == "reddit":
            url = f"https://www.reddit.com{url}"
    if not url:
        item_id = rec.get("id") or rec.get("note_id") or rec.get("aweme_id") or rec.get("bvid") or rec.get("eid")
        if item_id:
            url = spec["url_template"].format(id=str(item_id).strip())

    if not url:
        return None
    if not title:
        title = url

    desc = (
        rec.get("description")
        or rec.get("desc")
        or rec.get("summary")
        or rec.get("excerpt")
        or rec.get("content")
        or rec.get("text")
        or ""
    )
    desc = re.sub(r"\s+", " ", str(desc)).strip()
    author = rec.get("author") or rec.get("nickname") or rec.get("user") or rec.get("username") or ""
    if isinstance(author, dict):
        author = author.get("name") or author.get("nickname") or author.get("username") or ""
    author_str = str(author).strip()
    if author_str and author_str not in desc:
        desc = f"[{author_str}] {desc}".strip() if desc else f"Author: {author_str}"

    views_raw = None
    for k in (
        "views",
        "view_count",
        "plays",
        "play",
        "play_count",
        "likes",
        "liked_count",
        "like_count",
        "votes",
        "voteup_count",
        "digg_count",
        "score",
        "ups",
        "engagement",
    ):
        if rec.get(k) not in (None, "", 0):
            views_raw = rec.get(k)
            break
    views = _parse_views_value(views_raw)

    item = normalize_item(
        title=title[:240],
        url=url,
        description=desc[:500],
        views=views,
        platform=spec["platform_id"],
        content_type=spec["content_type"],
    )
    item["source_engine"] = "opencli"
    return item


def fetch_platform_via_opencli(
    platform: str,
    keyword: str,
    *,
    max_results: int = 12,
    timeout: int = 25,
) -> tuple[list[dict[str, Any]], str]:
    """Run an OpenCLI platform search and return `(normalized_items, error_message)`.

    Never raises; returns `([], reason)` on unavailability or command failure so
    ViralLab can seamlessly fall back to Playwright or manual search links.
    """
    p = (platform or "").strip().lower()
    kw = (keyword or "").strip()
    if p not in OPENCLI_PLATFORMS:
        return [], f"OpenCLI has no mapped adapter for platform '{p}'."
    if not kw:
        return [], "Keyword is empty."

    binary = find_opencli_bin()
    if not binary:
        return [], "OpenCLI binary not found. Install with: npm install -g @jackwener/opencli"

    spec = OPENCLI_PLATFORMS[p]
    limits = get_safety_limits()
    capped_limit = max(1, min(int(max_results or limits["max_results"]), limits["max_results"]))

    _apply_polite_delay(p, high_risk=bool(spec.get("high_risk")))
    env = _build_subprocess_env(overseas=bool(spec.get("overseas")))

    last_err = ""
    for template in spec["commands"]:
        cmd = [binary] + [
            part.format(keyword=kw, limit=str(capped_limit)) for part in template
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return [], f"OpenCLI timed out after {timeout}s for {p}."
        except Exception as e:
            return [], f"OpenCLI execution failed for {p}: {str(e)[:140]}"

        payload = parse_opencli_json_stdout(proc.stdout or "")
        if proc.returncode == 0 and payload is not None:
            records = _extract_raw_records(payload)
            items: list[dict[str, Any]] = []
            seen: set[str] = set()
            for rec in records:
                norm = _normalize_opencli_record(rec, spec)
                if norm and norm["url"] not in seen:
                    seen.add(norm["url"])
                    items.append(norm)
                    if len(items) >= capped_limit:
                        break
            if items:
                return items, ""
            return [], f"OpenCLI returned 0 items for {p} ({kw}). Check login state in ego-lite."

        err_text = (proc.stderr or proc.stdout or "").strip()
        last_err = (err_text.splitlines()[0] if err_text else f"exit code {proc.returncode}")[:180]
        low_err = err_text.lower()
        # Only retry alternate argument shapes on CLI argument/flag mismatch.
        if any(tok in low_err for tok in ("unknown option", "unexpected argument", "unknown command", "usage:")):
            continue
        break

    return [], f"OpenCLI ({p}): {last_err}" if last_err else f"OpenCLI ({p}) returned no data."


def extract_url_via_opencli(url: str, *, timeout: int = 25) -> dict[str, Any]:
    """Fallback single-URL reader using `opencli browser` inside ego-lite / Chrome."""
    binary = find_opencli_bin()
    if not binary:
        return {"ok": False, "url": url, "extractor": "opencli_browser", "error": "OpenCLI not installed."}

    env = _build_subprocess_env(overseas=True)
    workspace = (os.environ.get("OPENCLI_BROWSER_WORKSPACE") or "virallab").strip() or "virallab"
    try:
        open_proc = subprocess.run(
            [binary, "browser", workspace, "open", url],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        if open_proc.returncode != 0:
            err = (open_proc.stderr or open_proc.stdout or "open failed").strip()[:180]
            return {"ok": False, "url": url, "extractor": "opencli_browser", "error": err}

        ext_proc = subprocess.run(
            [binary, "browser", workspace, "extract", "-f", "json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        if ext_proc.returncode != 0:
            err = (ext_proc.stderr or ext_proc.stdout or "extract failed").strip()[:180]
            return {"ok": False, "url": url, "extractor": "opencli_browser", "error": err}

        payload = parse_opencli_json_stdout(ext_proc.stdout or "")
        title = ""
        text = ""
        if isinstance(payload, dict):
            title = str(payload.get("title") or "").strip()
            text = str(payload.get("markdown") or payload.get("content") or payload.get("text") or "").strip()
        elif isinstance(ext_proc.stdout, str):
            text = ext_proc.stdout.strip()

        if len(text) < 60:
            return {"ok": False, "url": url, "extractor": "opencli_browser", "error": "Extracted content too short."}

        plain = re.sub(r"\s+", " ", text).strip()
        cjk_count = len(re.findall(r"[\u4e00-\u9fff]", plain[:2000]))
        return {
            "ok": True,
            "url": url,
            "canonical_url": url,
            "title": title or urlparse(url).hostname or "Untitled",
            "description": plain[:300],
            "author": "",
            "published": "",
            "site_name": urlparse(url).hostname or "",
            "content_markdown": text[:80_000],
            "content_text": plain[:80_000],
            "word_count": len(plain.split()),
            "char_count": len(plain),
            "lang_guess": "zh" if cjk_count >= 25 else "en",
            "extractor": "opencli_browser",
            "routing": "local_browser_bridge",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "url": url, "extractor": "opencli_browser", "error": "OpenCLI browser timed out."}
    except Exception as e:
        return {"ok": False, "url": url, "extractor": "opencli_browser", "error": str(e)[:180]}
