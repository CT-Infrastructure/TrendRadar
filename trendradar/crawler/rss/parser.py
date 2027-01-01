# coding=utf-8
"""
RSS 解析器

支持 RSS 2.0、Atom 和 JSON Feed 1.1 格式的解析
"""

import re
import html
import io
import json
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Dict, Any
from email.utils import parsedate_to_datetime

try:
    import feedparser
    HAS_FEEDPARSER = True
except ImportError:
    HAS_FEEDPARSER = False
    feedparser = None


@dataclass
class ParsedRSSItem:
    """解析后的 RSS 条目"""
    title: str
    url: str
    published_at: Optional[str] = None
    summary: Optional[str] = None
    author: Optional[str] = None
    guid: Optional[str] = None
    # 条目声明的原始来源（RSS <source>、feedburner:origLink、JSON Feed external_url）。
    # 仅作出处信息记录，不会替换 url。
    source_url: Optional[str] = None
    source_title: Optional[str] = None


class RSSParser:
    """RSS 解析器"""

    def __init__(self, max_summary_length: int = 500):
        """
        初始化解析器

        Args:
            max_summary_length: 摘要最大长度
        """
        if not HAS_FEEDPARSER:
            raise ImportError("RSS parsing requires feedparser: pip install feedparser")

        self.max_summary_length = max_summary_length
        # 最近一次 parse() 的原始统计，供源质量诊断使用；不影响解析结果。
        self.last_stats: Dict[str, Any] = {}

    def parse(self, content: str, feed_url: str = "") -> List[ParsedRSSItem]:
        """
        解析 RSS/Atom/JSON Feed 内容

        Args:
            content: Feed 内容（XML 或 JSON）
            feed_url: Feed URL（用于错误提示）

        Returns:
            解析后的条目列表
        """
        self.last_stats = {}

        # 先尝试检测 JSON Feed
        if self._is_json_feed(content):
            return self._parse_json_feed(content, feed_url)

        # Only supply a stream. A string argument can be treated as a filename or a URL.
        feed = feedparser.parse(
            io.BytesIO(content.encode("utf-8")),
            response_headers={"content-type": "application/xml; charset=utf-8"},
        )

        if feed.bozo and not feed.entries:
            raise ValueError("RSS parsing failed")

        items = []
        for entry in feed.entries:
            item = self._parse_entry(entry)
            if item:
                items.append(item)

        self.last_stats = {
            "format": "rss",
            "raw_entries": len(feed.entries),
            "parsed_entries": len(items),
            "bozo": bool(feed.bozo),
        }
        return items

    def _is_json_feed(self, content: str) -> bool:
        """
        检测内容是否为 JSON Feed 格式

        JSON Feed 必须包含 version 字段，值为 https://jsonfeed.org/version/1 或 1.1
        """
        content = content.strip()
        if not content.startswith("{"):
            return False

        try:
            data = json.loads(content)
            version = data.get("version", "")
            return "jsonfeed.org" in version
        except (json.JSONDecodeError, TypeError):
            return False

    def _parse_json_feed(self, content: str, feed_url: str = "") -> List[ParsedRSSItem]:
        """
        解析 JSON Feed 1.1 格式

        JSON Feed 规范: https://www.jsonfeed.org/version/1.1/

        Args:
            content: JSON Feed 内容
            feed_url: Feed URL（用于错误提示）

        Returns:
            解析后的条目列表
        """
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            raise ValueError("JSON Feed parsing failed") from None

        items_data = data.get("items", [])
        if not isinstance(items_data, list):
            raise ValueError("Invalid JSON Feed items")
        if not items_data:
            self.last_stats = {"format": "json", "raw_entries": 0, "parsed_entries": 0, "bozo": False}
            return []

        items = []
        for item_data in items_data:
            item = self._parse_json_feed_item(item_data)
            if item:
                items.append(item)

        self.last_stats = {
            "format": "json",
            "raw_entries": len(items_data),
            "parsed_entries": len(items),
            "bozo": False,
        }
        return items

    def _parse_json_feed_item(self, item_data: Dict[str, Any]) -> Optional[ParsedRSSItem]:
        """解析单个 JSON Feed 条目"""
        if not isinstance(item_data, dict):
            return None
        for key in ("title", "url", "external_url", "content_text", "content_html", "summary",
                    "date_published", "date_modified", "id"):
            if item_data.get(key) is not None and not isinstance(item_data[key], str):
                return None
        url = item_data.get("url", "") or item_data.get("external_url", "")

        title = item_data.get("title", "")
        if not title:
            content_text = item_data.get("content_text", "")
            if content_text:
                title = content_text[:20] + ("..." if len(content_text) > 20 else "")

        title = self._clean_text(title)
        if not title and url:
            title = url
        if not title:
            return None

        # 发布时间（ISO 8601 格式）
        published_at = None
        date_str = item_data.get("date_published") or item_data.get("date_modified")
        if date_str:
            published_at = self._parse_iso_date(date_str)

        # 摘要：优先 summary，否则使用 content_text
        summary = item_data.get("summary", "")
        if not summary:
            content_text = item_data.get("content_text", "")
            content_html = item_data.get("content_html", "")
            summary = content_text or self._clean_text(content_html)

        if summary:
            summary = self._clean_text(summary)
            if len(summary) > self.max_summary_length:
                summary = summary[:self.max_summary_length] + "..."

        # 作者
        author = None
        authors = item_data.get("authors", [])
        if isinstance(authors, list):
            names = [a["name"] for a in authors if isinstance(a, dict) and isinstance(a.get("name"), str)]
            if names:
                author = ", ".join(names)

        # GUID
        guid = item_data.get("id", "") or url

        # external_url 指向原始出处；当 url 已存在且不同时记录为来源
        external_url = item_data.get("external_url", "")
        source_url = external_url if external_url and external_url != url else None

        return ParsedRSSItem(
            title=title,
            url=url,
            published_at=published_at,
            summary=summary or None,
            author=author,
            guid=guid,
            source_url=source_url,
        )

    def _parse_iso_date(self, date_str: str) -> Optional[str]:
        """解析 ISO 8601 日期格式"""
        if not date_str:
            return None

        try:
            # 处理常见的 ISO 8601 格式
            # 替换 Z 为 +00:00
            date_str = date_str.replace("Z", "+00:00")
            dt = datetime.fromisoformat(date_str)
            return dt.isoformat()
        except (ValueError, TypeError):
            pass

        return None

    def parse_url(self, url: str, timeout: int = 10) -> List[ParsedRSSItem]:
        """
        从 URL 解析 RSS

        Args:
            url: RSS URL
            timeout: 超时时间（秒）

        Returns:
            解析后的条目列表
        """
        from trendradar.crawler.public_http import FEED_LIMIT, FEED_TYPES, PublicNewsReader, environment_proxy

        response = PublicNewsReader(proxy=environment_proxy(url)).fetch(
            url, media_types=FEED_TYPES, limit=FEED_LIMIT, timeout=timeout,
            headers={"User-Agent": "TrendRadar/2.0 RSS Reader"},
        )
        return self.parse(response.text(), url)

    def _parse_entry(self, entry: Any) -> Optional[ParsedRSSItem]:
        """解析单个条目"""
        title = self._clean_text(entry.get("title", ""))

        url = entry.get("link", "")
        if not url:
            links = entry.get("links", [])
            for link in links:
                if link.get("rel") == "alternate" or link.get("type", "").startswith("text/html"):
                    url = link.get("href", "")
                    break
            if not url and links:
                url = links[0].get("href", "")

        if not title:
            raw_summary = entry.get("summary") or entry.get("description", "")
            if not raw_summary:
                content = entry.get("content", [])
                if content and isinstance(content, list):
                    raw_summary = content[0].get("value", "")
            if raw_summary:
                title = self._clean_text(raw_summary)
                if len(title) > 20:
                    title = title[:20] + "..."
            if not title and url:
                title = url

        if not title:
            return None

        published_at = self._parse_date(entry)
        summary = self._parse_summary(entry)
        author = self._parse_author(entry)
        raw_guid = entry.get("guid")
        guid_value = (
            raw_guid.get("value")
            if isinstance(raw_guid, dict)
            else (raw_guid if isinstance(raw_guid, str) else None)
        )
        guid = entry.get("id") or guid_value or url
        source_url, source_title = self._parse_source(entry)

        return ParsedRSSItem(
            title=title,
            url=url,
            published_at=published_at,
            summary=summary,
            author=author,
            guid=guid,
            source_url=source_url,
            source_title=source_title,
        )

    def _parse_source(self, entry: Any):
        """解析条目声明的原始出处（不覆盖条目链接）"""
        source_url = entry.get("feedburner_origlink") or None
        source_title = None
        source = entry.get("source")
        if isinstance(source, dict):
            source_title = self._clean_text(source.get("title", "")) or None
            if not source_url:
                source_url = source.get("href") or source.get("url") or source.get("link") or None
                if not source_url:
                    for link in source.get("links") or ():
                        if isinstance(link, dict) and link.get("href"):
                            source_url = link["href"]
                            break
        return source_url, source_title

    def _clean_text(self, text: str) -> str:
        """清理文本"""
        if not text:
            return ""

        # 解码 HTML 实体
        text = html.unescape(text)

        # 移除 HTML 标签
        text = re.sub(r'<[^>]+>', '', text)

        # 移除多余空白
        text = re.sub(r'\s+', ' ', text)

        return text.strip()

    def _parse_date(self, entry: Any) -> Optional[str]:
        """解析发布日期"""
        # feedparser 会自动解析日期到 published_parsed
        date_struct = entry.get("published_parsed") or entry.get("updated_parsed")

        if date_struct:
            try:
                dt = datetime(*date_struct[:6])
                return dt.isoformat()
            except (ValueError, TypeError):
                pass

        # 尝试手动解析
        date_str = entry.get("published") or entry.get("updated")
        if date_str:
            try:
                dt = parsedate_to_datetime(date_str)
                return dt.isoformat()
            except (ValueError, TypeError):
                pass

            # 尝试 ISO 格式
            try:
                dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                return dt.isoformat()
            except (ValueError, TypeError):
                pass

        return None

    def _parse_summary(self, entry: Any) -> Optional[str]:
        """解析摘要"""
        summary = entry.get("summary") or entry.get("description", "")

        if not summary:
            # 尝试从 content 获取
            content = entry.get("content", [])
            if content and isinstance(content, list):
                summary = content[0].get("value", "")

        if not summary:
            return None

        summary = self._clean_text(summary)

        # 截断过长的摘要
        if len(summary) > self.max_summary_length:
            summary = summary[:self.max_summary_length] + "..."

        return summary

    def _parse_author(self, entry: Any) -> Optional[str]:
        """解析作者"""
        author = entry.get("author")
        if author:
            return self._clean_text(author)

        # 尝试从 dc:creator 获取
        author = entry.get("dc_creator")
        if author:
            return self._clean_text(author)

        # 尝试从 authors 列表获取
        authors = entry.get("authors", [])
        if authors:
            names = [a.get("name", "") for a in authors if a.get("name")]
            if names:
                return ", ".join(names)

        return None
