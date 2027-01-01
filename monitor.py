#!/usr/bin/env python3
"""
DSSSB Website -> Telegram Channel Auto-Notifier
Monitors https://dsssb.delhi.gov.in/ for new notifications, results, notices,
vacancies, answer keys, orders, and news, and posts them automatically to a
Telegram channel (e.g. @DSSSBUpdates24x7).

Uses only Python 3 standard library — no pip dependencies required.
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import logging
import mimetypes
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional

BASE_URL = "https://dsssb.delhi.gov.in"
DEFAULT_CHANNEL = "@DSSSBUpdates24x7"
DEFAULT_STATE_FILE = "state.json"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
TELEGRAM_MAX_TEXT = 4096
TELEGRAM_MAX_CAPTION = 1024
TELEGRAM_MAX_PDF_BYTES = 45 * 1024 * 1024  # Safe margin below 50 MB Bot API limit
MAX_SEEN_ITEMS = 5000

LOGGER = logging.getLogger("dsssb_bot")


@dataclass(frozen=True)
class SourceConfig:
    key: str
    label: str
    emoji: str
    url: str
    kind: str  # "ticker", "card_listing", "table"
    max_items: int = 20
    resolve_detail_pdf: bool = False
    enabled_by_default: bool = True


SOURCES: tuple[SourceConfig, ...] = (
    SourceConfig(
        key="whats_new_ticker",
        label="What's New",
        emoji="⚡",
        url=f"{BASE_URL}/",
        kind="ticker",
        max_items=25,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="notifications",
        label="Notification",
        emoji="🔔",
        url=f"{BASE_URL}/notifications",
        kind="card_listing",
        max_items=20,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="results",
        label="Result",
        emoji="🏆",
        url=f"{BASE_URL}/results",
        kind="card_listing",
        max_items=20,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="latest_result_table",
        label="Latest Result",
        emoji="🏆",
        url=f"{BASE_URL}/doit/dsssb/latest-result",
        kind="table",
        max_items=20,
    ),
    SourceConfig(
        key="vacancies",
        label="Vacancy Notice",
        emoji="📢",
        url=f"{BASE_URL}/dsssb-vacancies",
        kind="card_listing",
        max_items=15,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="exam_notices",
        label="Exam Notice & Circular",
        emoji="📋",
        url=f"{BASE_URL}/notice-of-exam",
        kind="card_listing",
        max_items=20,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="answer_keys",
        label="Answer Key",
        emoji="🔑",
        url=f"{BASE_URL}/doit/tab-content/answer-keys",
        kind="table",
        max_items=15,
    ),
    SourceConfig(
        key="orders",
        label="Order",
        emoji="📜",
        url=f"{BASE_URL}/orders",
        kind="card_listing",
        max_items=15,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="news",
        label="News",
        emoji="📰",
        url=f"{BASE_URL}/circulars-orders-notifications/news",
        kind="card_listing",
        max_items=10,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="whats_new_page",
        label="What's New",
        emoji="🆕",
        url=f"{BASE_URL}/what-s-new",
        kind="card_listing",
        max_items=15,
        resolve_detail_pdf=True,
    ),
    SourceConfig(
        key="tenders",
        label="Tender",
        emoji="📑",
        url=f"{BASE_URL}/tenders",
        kind="card_listing",
        max_items=10,
        resolve_detail_pdf=True,
        enabled_by_default=False,
    ),
)


@dataclass
class NoticeItem:
    source_key: str
    category: str
    emoji: str
    title: str
    link: str
    date: str = ""
    file_size: str = ""
    pdf_link: str = ""
    dedupe_keys: list[str] = field(default_factory=list)

    @property
    def primary_url(self) -> str:
        return self.pdf_link or self.link

    def compute_dedupe_keys(self) -> list[str]:
        keys: list[str] = []
        norm_title = normalize_title(self.title)
        if norm_title:
            keys.append("title:" + sha256_short(norm_title))
        for raw_url in (self.link, self.pdf_link):
            norm_url = normalize_url(raw_url)
            if norm_url:
                keys.append("url:" + sha256_short(norm_url))
        self.dedupe_keys = keys
        return keys


def sha256_short(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def clean_text(text: str) -> str:
    text = html_lib.unescape(text or "")
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_title(title: str) -> str:
    t = clean_text(title).lower()
    # Strip trailing punctuation / whitespace and normalize separators so minor
    # typos or extra spaces across homepage vs subpage match the same item.
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return t


def normalize_url(url: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    path = urllib.parse.unquote(parsed.path).rstrip("/")
    query = parsed.query
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def abs_url(href: str, base: str = BASE_URL) -> str:
    href = clean_text(href)
    if not href or href.lower().startswith("javascript:"):
        return ""
    joined = urllib.parse.urljoin(base, href)
    parsed = urllib.parse.urlsplit(joined)
    # Properly encode spaces or unicode in PDF paths while preserving existing %20
    path = urllib.parse.quote(urllib.parse.unquote(parsed.path), safe="/:@!$&'()*+,;=-._~")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def parse_date_and_size(raw: str) -> tuple[str, str]:
    text = clean_text(raw)
    if not text:
        return "", ""
    date_match = re.search(r"(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2})", text)
    size_match = re.search(r"(\d+(?:\.\d+)?\s*(?:KB|MB|GB|bytes))", text, re.I)
    date_str = date_match.group(1) if date_match else ""
    size_str = size_match.group(1).upper() if size_match else ""
    return date_str, size_str


def is_pdf_url(url: str) -> bool:
    if not url:
        return False
    path = urllib.parse.urlsplit(url).path.lower()
    return path.endswith(".pdf")


def build_ssl_context(insecure: bool = False) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def fetch_bytes(
    url: str,
    timeout: int = 25,
    retries: int = 3,
    insecure_ssl: bool = False,
    max_bytes: Optional[int] = None,
) -> tuple[bytes, str]:
    """Fetch URL with retry/backoff and return (bytes, content_type)."""
    last_err: Optional[Exception] = None
    ctx = build_ssl_context(insecure=insecure_ssl)
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
        "Cache-Control": "no-cache",
    }

    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                content_type = resp.headers.get("Content-Type", "")
                if max_bytes is not None:
                    content_length = resp.headers.get("Content-Length")
                    if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                        raise ValueError(f"Content-Length {content_length} exceeds limit {max_bytes}")
                    data = resp.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        raise ValueError(f"Downloaded body exceeds limit {max_bytes}")
                else:
                    data = resp.read()
                return data, content_type
        except urllib.error.HTTPError as exc:
            last_err = exc
            if 400 <= exc.code < 500 and exc.code != 429:
                raise
        except Exception as exc:
            last_err = exc
        if attempt < retries:
            sleep_s = min(8.0, 1.5 * attempt)
            LOGGER.warning("Retry %d/%d for %s after error: %s", attempt, retries, url, last_err)
            time.sleep(sleep_s)

    assert last_err is not None
    raise last_err


def fetch_html(url: str, timeout: int = 25, retries: int = 3, insecure_ssl: bool = False) -> str:
    data, _ = fetch_bytes(url, timeout=timeout, retries=retries, insecure_ssl=insecure_ssl)
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# HTML Parsers tailored to DSSSB's Drupal markup
# ---------------------------------------------------------------------------


class _TickerParser(HTMLParser):
    """Parses the homepage `div.news-ticker ul li a` marquee."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str]] = []
        self._ticker_depth = 0
        self._div_stack: list[bool] = []
        self._in_a = False
        self._href = ""
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "div":
            classes = attr_map.get("class", "").split()
            is_ticker = "news-ticker" in classes or "bn-news" in classes
            if is_ticker:
                self._ticker_depth += 1
            self._div_stack.append(is_ticker)
        elif tag == "a" and self._ticker_depth > 0:
            self._in_a = True
            self._href = attr_map.get("href", "")
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_a:
            title = clean_text("".join(self._buf))
            if title and self._href:
                self.items.append((title, self._href))
            self._in_a = False
            self._href = ""
            self._buf = []
        elif tag == "div" and self._div_stack:
            was_ticker = self._div_stack.pop()
            if was_ticker and self._ticker_depth > 0:
                self._ticker_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._buf.append(data)


def parse_ticker(page_html: str, source: SourceConfig) -> list[NoticeItem]:
    parser = _TickerParser()
    parser.feed(page_html)
    items: list[NoticeItem] = []
    seen_local: set[str] = set()
    for title, href in parser.items:
        link = abs_url(href)
        if not link:
            continue
        key = normalize_title(title) + "|" + normalize_url(link)
        if key in seen_local:
            continue
        seen_local.add(key)
        item = NoticeItem(
            source_key=source.key,
            category=source.label,
            emoji=source.emoji,
            title=title,
            link=link,
            pdf_link=link if is_pdf_url(link) else "",
        )
        item.compute_dedupe_keys()
        items.append(item)
        if len(items) >= source.max_items:
            break
    return items


class _CardListingParser(HTMLParser):
    """Parses DSSSB `div.card-listing > ul > li` blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self._in_card_depth = 0
        self._div_stack: list[str] = []
        self._in_li = False
        self._li_depth = 0
        self._current: dict[str, str] = {}
        self._capture: Optional[str] = None
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        if tag == "div":
            role = ""
            if "card-listing" in classes:
                role = "card"
                self._in_card_depth += 1
            elif self._in_li and "tab-title" in classes:
                role = "title"
                self._capture = "title"
                self._buf = []
            elif self._in_li and "tab-date" in classes:
                role = "date"
                self._capture = "date"
                self._buf = []
            self._div_stack.append(role)
        elif tag == "li" and self._in_card_depth > 0:
            if not self._in_li:
                self._in_li = True
                self._li_depth = 1
                self._current = {"title": "", "date_raw": "", "href": ""}
            else:
                self._li_depth += 1
        elif tag == "a" and self._in_li:
            href = attr_map.get("href", "")
            if href and (not self._current["href"] or "tab-view" in classes):
                self._current["href"] = href
                if not self._current["title"] and attr_map.get("title"):
                    self._current["title"] = attr_map["title"]

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._div_stack:
            role = self._div_stack.pop()
            if role == "title" and self._capture == "title":
                self._current["title"] = clean_text("".join(self._buf))
                self._capture = None
                self._buf = []
            elif role == "date" and self._capture == "date":
                self._current["date_raw"] = clean_text("".join(self._buf))
                self._capture = None
                self._buf = []
            elif role == "card" and self._in_card_depth > 0:
                self._in_card_depth -= 1
        elif tag == "li" and self._in_li:
            self._li_depth -= 1
            if self._li_depth == 0:
                if self._current.get("title") and self._current.get("href"):
                    self.items.append(self._current)
                self._in_li = False
                self._current = {}
                self._capture = None
                self._buf = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._buf.append(data)


def parse_card_listing(page_html: str, source: SourceConfig) -> list[NoticeItem]:
    parser = _CardListingParser()
    parser.feed(page_html)
    items: list[NoticeItem] = []
    for raw in parser.items[: source.max_items]:
        title = clean_text(raw["title"])
        link = abs_url(raw["href"])
        if not title or not link:
            continue
        date_str, file_size = parse_date_and_size(raw.get("date_raw", ""))
        item = NoticeItem(
            source_key=source.key,
            category=source.label,
            emoji=source.emoji,
            title=title,
            link=link,
            date=date_str,
            file_size=file_size,
            pdf_link=link if is_pdf_url(link) else "",
        )
        item.compute_dedupe_keys()
        items.append(item)
    return items


class _ViewsTableParser(HTMLParser):
    """Parses DSSSB Drupal Views `<table><tbody><tr>...` pages (Latest Result, Answer Keys)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[dict[str, str]] = []
        self._in_tbody = False
        self._in_tr = False
        self._in_td = False
        self._td_class = ""
        self._current: dict[str, str] = {}
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "tbody":
            self._in_tbody = True
        elif tag == "tr" and self._in_tbody:
            self._in_tr = True
            self._current = {"title": "", "date_raw": "", "href": "", "fallback_text": ""}
        elif tag == "td" and self._in_tr:
            self._in_td = True
            self._td_class = attr_map.get("class", "")
            self._buf = []
        elif tag == "a" and self._in_td:
            href = attr_map.get("href", "")
            if href and not self._current["href"]:
                self._current["href"] = href

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._in_td:
            txt = clean_text("".join(self._buf))
            if "views-field-title" in self._td_class and txt:
                self._current["title"] = txt
            elif "date" in self._td_class and txt and not self._current["date_raw"]:
                self._current["date_raw"] = txt
            elif txt and not self._current["fallback_text"] and not txt.isdigit():
                self._current["fallback_text"] = txt
            self._in_td = False
            self._td_class = ""
            self._buf = []
        elif tag == "tr" and self._in_tr:
            title = self._current.get("title") or self._current.get("fallback_text", "")
            href = self._current.get("href", "")
            if title and href:
                self._current["title"] = title
                self.rows.append(self._current)
            self._in_tr = False
            self._current = {}
        elif tag == "tbody":
            self._in_tbody = False

    def handle_data(self, data: str) -> None:
        if self._in_td:
            self._buf.append(data)


def parse_table(page_html: str, source: SourceConfig) -> list[NoticeItem]:
    parser = _ViewsTableParser()
    parser.feed(page_html)
    items: list[NoticeItem] = []
    for raw in parser.rows[: source.max_items]:
        title = clean_text(raw["title"])
        link = abs_url(raw["href"])
        if not title or not link:
            continue
        date_str, file_size = parse_date_and_size(raw.get("date_raw", ""))
        item = NoticeItem(
            source_key=source.key,
            category=source.label,
            emoji=source.emoji,
            title=title,
            link=link,
            date=date_str,
            file_size=file_size,
            pdf_link=link if is_pdf_url(link) else "",
        )
        item.compute_dedupe_keys()
        items.append(item)
    return items


def parse_source(page_html: str, source: SourceConfig) -> list[NoticeItem]:
    if source.kind == "ticker":
        return parse_ticker(page_html, source)
    if source.kind == "card_listing":
        return parse_card_listing(page_html, source)
    if source.kind == "table":
        return parse_table(page_html, source)
    raise ValueError(f"Unsupported source kind: {source.kind}")


def extract_detail_pdf(detail_html: str, page_url: str) -> tuple[str, str]:
    """Extract the primary notice PDF URL and optional file size from a DSSSB detail page."""
    matches = re.findall(
        r'<a[^>]*href=["\']([^"\']*\.pdf(?:\?[^"\']*)?)["\'][^>]*>(.*?)</a>',
        detail_html,
        re.S | re.I,
    )
    for href, inner in matches:
        full = abs_url(href, base=page_url)
        if not full:
            continue
        # Ignore footer/generic documents if clearly unrelated to the notice itself
        path_lower = urllib.parse.urlsplit(full).path.lower()
        if re.search(r"(?:^|[/_-])(rti|citizen[-_]charter|accessibility)(?:[/_.-]|$)", path_lower):
            continue
        label = clean_text(re.sub(r"<[^>]+>", " ", inner))
        _, size = parse_date_and_size(label)
        return full, size
    return "", ""


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"initialized": False, "seen": [], "last_run": "", "stats": {}}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return {"initialized": False, "seen": [], "last_run": "", "stats": {}}
    data.setdefault("initialized", False)
    data.setdefault("seen", [])
    data.setdefault("last_run", "")
    data.setdefault("stats", {})
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    seen: list[str] = state.get("seen", [])
    if len(seen) > MAX_SEEN_ITEMS:
        state["seen"] = seen[-MAX_SEEN_ITEMS:]
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".state_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def mark_seen(seen_list: list[str], seen_set: set[str], keys: list[str]) -> None:
    for key in keys:
        if key not in seen_set:
            seen_set.add(key)
            seen_list.append(key)


# ---------------------------------------------------------------------------
# Formatting & Telegram Bot API client
# ---------------------------------------------------------------------------


def extract_hashtags(item: NoticeItem) -> str:
    tags = ["#DSSSB"]
    t = (item.category + " " + item.title).lower()
    if "result" in t or "marks" in t or "e-dossier" in t or "e dossier" in t:
        tags.append("#DSSSBResult")
    if "vacancy" in t or "advertisement" in t or "advt" in t:
        tags.append("#DSSSBVacancy")
    if "answer key" in t or "objection" in t:
        tags.append("#AnswerKey")
    if "admit card" in t or "e-admit" in t:
        tags.append("#AdmitCard")
    if "rejection" in t:
        tags.append("#RejectionNotice")
    if "skill test" in t or "pet" in t or "examination" in t or "exam" in t:
        tags.append("#DSSSBExam")
    if "corrigendum" in t:
        tags.append("#Corrigendum")
    # Preserve order while deduplicating
    return " ".join(dict.fromkeys(tags))


def format_telegram_message(item: NoticeItem, channel: str = DEFAULT_CHANNEL, max_len: int = TELEGRAM_MAX_TEXT) -> str:
    esc = lambda s: html_lib.escape(s, quote=False)
    esc_attr = lambda s: html_lib.escape(s, quote=True)
    header = f"{item.emoji} <b>DSSSB {esc(item.category.upper())}</b>"
    title_block = f"<b>{esc(item.title)}</b>"

    meta_lines: list[str] = []
    if item.date:
        meta_lines.append(f"📅 <b>Date:</b> {esc(item.date)}")
    if item.file_size:
        meta_lines.append(f"📦 <b>Size:</b> {esc(item.file_size)}")

    post_codes = sorted(set(re.findall(r"\b\d{1,3}/\d{2}\b", item.title)))
    if post_codes:
        meta_lines.append(f"🏷 <b>Post Code:</b> <code>{esc(', '.join(post_codes[:8]))}</code>")

    link_lines: list[str] = []
    if item.pdf_link:
        link_lines.append(f'📄 <a href="{esc_attr(item.pdf_link)}">Download Official PDF</a>')
    if item.link and item.link != item.pdf_link:
        link_lines.append(f'🔗 <a href="{esc_attr(item.link)}">Open Official Link</a>')

    footer = f"{extract_hashtags(item)}\n📢 Join: {esc(channel)}"

    sections = [header, "", title_block]
    if meta_lines:
        sections.extend(["", "\n".join(meta_lines)])
    if link_lines:
        sections.extend(["", "\n".join(link_lines)])
    sections.extend(["", footer])

    message = "\n".join(sections)
    if len(message) <= max_len:
        return message

    # Truncate title carefully if message exceeds Telegram limit (e.g. 1024 caption)
    overflow = len(message) - max_len + 3
    short_title = item.title[: max(40, len(item.title) - overflow)].rstrip() + "…"
    sections[2] = f"<b>{esc(short_title)}</b>"
    message = "\n".join(sections)
    return message[:max_len]


def build_reply_markup(item: NoticeItem) -> Optional[dict[str, Any]]:
    buttons: list[dict[str, str]] = []
    if item.pdf_link:
        buttons.append({"text": "📄 Download PDF", "url": item.pdf_link})
    if item.link and item.link != item.pdf_link:
        buttons.append({"text": "🔗 View Notice", "url": item.link})
    if not buttons:
        return None
    return {"inline_keyboard": [buttons]}


def _telegram_api_post(
    token: str,
    method: str,
    body: bytes,
    content_type: str,
    retries: int = 3,
    timeout: int = 45,
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                if not payload.get("ok"):
                    raise RuntimeError(f"Telegram API error: {payload}")
                return payload
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429:
                retry_after = 5
                try:
                    data = json.loads(err_body)
                    retry_after = int(data.get("parameters", {}).get("retry_after", 5))
                except Exception:
                    pass
                LOGGER.warning("Telegram rate limit (429). Sleeping %ss...", retry_after)
                time.sleep(retry_after + 1)
                last_err = RuntimeError(err_body)
                continue
            last_err = RuntimeError(f"HTTP {exc.code}: {err_body}")
            if 400 <= exc.code < 500:
                raise last_err from exc
        except Exception as exc:
            last_err = exc
        if attempt < retries:
            time.sleep(1.5 * attempt)
    assert last_err is not None
    raise last_err


def _encode_multipart(fields: dict[str, str], file_field: str, filename: str, file_bytes: bytes) -> tuple[bytes, str]:
    boundary = f"----DSSSBForm{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    ctype = mimetypes.guess_type(filename)[0] or "application/pdf"
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode("utf-8")
    )
    chunks.append(f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"))
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def telegram_send_message(token: str, chat_id: str, item: NoticeItem) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": format_telegram_message(item, channel=chat_id),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    markup = build_reply_markup(item)
    if markup:
        payload["reply_markup"] = markup
    body = json.dumps(payload).encode("utf-8")
    return _telegram_api_post(token, "sendMessage", body, "application/json")


def telegram_send_pdf(
    token: str,
    chat_id: str,
    item: NoticeItem,
    insecure_ssl: bool = False,
) -> dict[str, Any]:
    pdf_bytes, ctype = fetch_bytes(
        item.pdf_link,
        timeout=45,
        retries=2,
        insecure_ssl=insecure_ssl,
        max_bytes=TELEGRAM_MAX_PDF_BYTES,
    )
    if not pdf_bytes.startswith(b"%PDF") and "pdf" not in ctype.lower():
        raise ValueError(f"URL did not return PDF content (Content-Type: {ctype})")

    raw_name = urllib.parse.unquote(os.path.basename(urllib.parse.urlsplit(item.pdf_link).path))
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name) or "dsssb_notice.pdf"
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"

    fields: dict[str, str] = {
        "chat_id": chat_id,
        "caption": format_telegram_message(item, channel=chat_id, max_len=TELEGRAM_MAX_CAPTION),
        "parse_mode": "HTML",
    }
    markup = build_reply_markup(item)
    if markup:
        fields["reply_markup"] = json.dumps(markup)

    body, content_type = _encode_multipart(fields, "document", safe_name, pdf_bytes)
    return _telegram_api_post(token, "sendDocument", body, content_type, timeout=90)


def send_item_to_telegram(
    token: str,
    chat_id: str,
    item: NoticeItem,
    send_pdf: bool = True,
    insecure_ssl: bool = False,
) -> None:
    if send_pdf and item.pdf_link:
        try:
            telegram_send_pdf(token, chat_id, item, insecure_ssl=insecure_ssl)
            LOGGER.info("Sent PDF + caption: %s", item.title[:90])
            return
        except Exception as exc:
            LOGGER.warning("PDF upload failed (%s), falling back to text message.", exc)
    telegram_send_message(token, chat_id, item)
    LOGGER.info("Sent message: %s", item.title[:90])


# ---------------------------------------------------------------------------
# Main monitoring workflow
# ---------------------------------------------------------------------------


def collect_items(
    sources: list[SourceConfig],
    timeout: int = 25,
    insecure_ssl: bool = False,
) -> tuple[list[NoticeItem], dict[str, int]]:
    collected: list[NoticeItem] = []
    counts: dict[str, int] = {}
    for source in sources:
        try:
            page_html = fetch_html(source.url, timeout=timeout, insecure_ssl=insecure_ssl)
            parsed = parse_source(page_html, source)
            counts[source.key] = len(parsed)
            LOGGER.info("Fetched %-22s -> %2d items", source.key, len(parsed))
            collected.extend(parsed)
        except Exception as exc:
            counts[source.key] = -1
            LOGGER.error("Failed to fetch source %s (%s): %s", source.key, source.url, exc)
    return collected, counts


def enrich_pdf_link(item: NoticeItem, timeout: int = 20, insecure_ssl: bool = False) -> NoticeItem:
    if item.pdf_link or not item.link:
        return item
    parsed = urllib.parse.urlsplit(item.link)
    if parsed.netloc.lower() != urllib.parse.urlsplit(BASE_URL).netloc.lower():
        return item
    if parsed.path in ("", "/"):
        return item
    try:
        detail_html = fetch_html(item.link, timeout=timeout, retries=2, insecure_ssl=insecure_ssl)
        pdf_url, size = extract_detail_pdf(detail_html, item.link)
        if pdf_url:
            item.pdf_link = pdf_url
            if size and not item.file_size:
                item.file_size = size
            item.compute_dedupe_keys()
    except Exception as exc:
        LOGGER.debug("Could not resolve PDF on detail page %s: %s", item.link, exc)
    return item


def get_enabled_sources(include_tenders: bool = False) -> list[SourceConfig]:
    env_filter = os.getenv("ENABLED_SOURCES", "").strip()
    if env_filter:
        wanted = {s.strip() for s in env_filter.split(",") if s.strip()}
        return [s for s in SOURCES if s.key in wanted]
    return [s for s in SOURCES if s.enabled_by_default or (include_tenders and s.key == "tenders")]


def run_once(args: argparse.Namespace) -> int:
    state_path = Path(args.state_file)
    state = load_state(state_path)
    seen_list: list[str] = list(state.get("seen", []))
    seen_set: set[str] = set(seen_list)

    sources = get_enabled_sources(include_tenders=args.include_tenders)
    items, counts = collect_items(sources, timeout=args.timeout, insecure_ssl=args.insecure_ssl)
    state["stats"] = counts

    if args.init or (not state.get("initialized") and not args.send_existing):
        for item in items:
            mark_seen(seen_list, seen_set, item.dedupe_keys)
        state["seen"] = seen_list
        state["initialized"] = True
        if not args.dry_run:
            save_state(state_path, state)
        LOGGER.info(
            "Initialized state with %d items (%d unique keys). Future new updates will be posted.",
            len(items),
            len(seen_list),
        )
        if args.dry_run:
            print(f"[DRY RUN] Would initialize {state_path} with {len(items)} items ({len(seen_list)} keys).")
            for key, count in counts.items():
                print(f"  - {key}: {count}")
        return 0

    # Find unseen items and deduplicate within this batch
    batch_seen: set[str] = set()
    new_items: list[NoticeItem] = []
    for item in items:
        if any(k in seen_set or k in batch_seen for k in item.dedupe_keys):
            continue
        new_items.append(item)
        batch_seen.update(item.dedupe_keys)

    if not new_items:
        LOGGER.info("No new DSSSB updates found.")
        if not args.dry_run:
            save_state(state_path, state)
        return 0

    # Post oldest-first within the new batch so the channel timeline reads naturally
    new_items.reverse()
    max_send = args.max_posts
    if max_send > 0 and len(new_items) > max_send:
        LOGGER.warning("Found %d new items; capping batch to %d.", len(new_items), max_send)
        new_items = new_items[-max_send:]

    # Resolve direct PDF URLs for detail-page notices before deduplicating again against seen
    filtered_items: list[NoticeItem] = []
    for item in new_items:
        if item.source_key in {s.key for s in sources if s.resolve_detail_pdf}:
            enrich_pdf_link(item, timeout=args.timeout, insecure_ssl=args.insecure_ssl)
        if any(k in seen_set for k in item.dedupe_keys):
            continue
        filtered_items.append(item)

    if not filtered_items:
        LOGGER.info("All candidate items matched already-seen PDFs/URLs after detail resolution.")
        if not args.dry_run:
            save_state(state_path, state)
        return 0

    token = args.token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    channel = args.channel or os.getenv("TELEGRAM_CHANNEL_ID", DEFAULT_CHANNEL).strip()

    if args.dry_run:
        print(f"[DRY RUN] Would post {len(filtered_items)} new item(s) to {channel}:")
        for idx, item in enumerate(filtered_items, start=1):
            print(f"\n--- Item {idx} ({item.source_key}) ---")
            print(format_telegram_message(item, channel=channel))
        return 0

    if not token:
        LOGGER.error("TELEGRAM_BOT_TOKEN is missing. Set it as an env var or pass --token.")
        return 2

    sent_count = 0
    failed_count = 0
    for item in filtered_items:
        try:
            send_item_to_telegram(
                token=token,
                chat_id=channel,
                item=item,
                send_pdf=not args.no_pdf,
                insecure_ssl=args.insecure_ssl,
            )
            mark_seen(seen_list, seen_set, item.dedupe_keys)
            sent_count += 1
            if sent_count < len(filtered_items):
                time.sleep(2.0)  # Gentle spacing for Telegram channel rate limits
        except Exception as exc:
            failed_count += 1
            LOGGER.error("Failed to send '%s': %s", item.title[:80], exc)

    state["seen"] = seen_list
    save_state(state_path, state)
    LOGGER.info("Run complete: %d sent, %d failed.", sent_count, failed_count)
    return 1 if failed_count and sent_count == 0 else 0


def run_test_telegram(args: argparse.Namespace) -> int:
    token = args.token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    channel = args.channel or os.getenv("TELEGRAM_CHANNEL_ID", DEFAULT_CHANNEL).strip()
    if not token:
        LOGGER.error("TELEGRAM_BOT_TOKEN is missing.")
        return 2
    sample = NoticeItem(
        source_key="test",
        category="Test Alert",
        emoji="✅",
        title="DSSSB Telegram auto-updater is connected and ready!",
        link=f"{BASE_URL}/",
        date=datetime.now().strftime("%d-%m-%Y"),
    )
    telegram_send_message(token, channel, sample)
    LOGGER.info("Test message sent to %s!", channel)
    return 0


def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitor dsssb.delhi.gov.in and auto-post updates to a Telegram channel."
    )
    parser.add_argument("--token", default="", help="Telegram bot token (or TELEGRAM_BOT_TOKEN env)")
    parser.add_argument(
        "--channel",
        default="",
        help=f"Target Telegram channel username/ID (default: {DEFAULT_CHANNEL})",
    )
    parser.add_argument(
        "--state-file",
        default=os.getenv("STATE_FILE", DEFAULT_STATE_FILE),
        help="Path to JSON state file for deduplication",
    )
    parser.add_argument("--init", action="store_true", help="Seed state file without posting existing items")
    parser.add_argument("--dry-run", action="store_true", help="Print what would happen without sending or saving")
    parser.add_argument("--test-telegram", action="store_true", help="Send a test confirmation message to Telegram")
    parser.add_argument("--send-existing", action="store_true", help="Post even if state file is uninitialized")
    parser.add_argument(
        "--include-tenders",
        action="store_true",
        default=env_bool("INCLUDE_TENDERS", False),
        help="Also monitor Tenders tab",
    )
    parser.add_argument(
        "--no-pdf",
        action="store_true",
        default=not env_bool("SEND_PDF", True),
        help="Send text+link only instead of uploading PDF documents",
    )
    parser.add_argument(
        "--insecure-ssl",
        action="store_true",
        default=env_bool("ALLOW_INSECURE_SSL", False),
        help="Disable TLS certificate verification if the .gov.in cert chain fails",
    )
    parser.add_argument(
        "--max-posts",
        type=int,
        default=int(os.getenv("MAX_POSTS_PER_RUN", "10")),
        help="Maximum items to post per run (default: 10)",
    )
    parser.add_argument("--timeout", type=int, default=25, help="HTTP timeout in seconds")
    parser.add_argument("--loop", action="store_true", help="Run continuously instead of once")
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.getenv("CHECK_INTERVAL_SECONDS", "600")),
        help="Polling interval in seconds when --loop is enabled (default: 600)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser


def load_dotenv(path: Path = Path(".env")) -> None:
    if not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError as exc:
        LOGGER.debug("Could not read %s: %s", path, exc)


def main(argv: Optional[list[str]] = None) -> int:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if args.test_telegram:
        return run_test_telegram(args)

    if not args.loop:
        return run_once(args)

    LOGGER.info("Starting continuous monitor every %d seconds...", args.interval)
    while True:
        try:
            run_once(args)
        except Exception as exc:
            LOGGER.exception("Unexpected error in monitor cycle: %s", exc)
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    sys.exit(main())
