# coding=utf-8
"""
RSS 抓取器

负责从配置的 RSS 源抓取数据并转换为标准格式
"""

import time
import random
from dataclasses import dataclass
from typing import Any, List, Dict, Optional, Tuple

import requests

from .parser import RSSParser
from trendradar.storage.base import RSSItem, RSSData
from trendradar.utils.time import get_configured_time, is_within_days, DEFAULT_TIMEZONE


@dataclass
class RSSFeedConfig:
    """RSS 源配置"""
    id: str                     # 源 ID
    name: str                   # 显示名称
    url: str                    # RSS URL
    max_items: int = 0          # 最大条目数（0=不限制）
    enabled: bool = True        # 是否启用
    max_age_days: Optional[int] = None  # 文章最大年龄（天），覆盖全局设置；None=使用全局，0=禁用过滤


class RSSFetcher:
    """RSS 抓取器"""

    def __init__(
        self,
        feeds: List[RSSFeedConfig],
        request_interval: int = 2000,
        timeout: int = 15,
        use_proxy: bool = False,
        proxy_url: str = "",
        timezone: str = DEFAULT_TIMEZONE,
        freshness_enabled: bool = True,
        default_max_age_days: int = 3,
        quality_config: Optional[Dict[str, Any]] = None,
        decision_client: Any = None,
    ):
        """
        初始化抓取器

        Args:
            feeds: RSS 源配置列表
            request_interval: 请求间隔（毫秒）
            timeout: 请求超时（秒）
            use_proxy: 是否使用代理
            proxy_url: 代理 URL
            timezone: 时区配置（如 'Asia/Shanghai'）
            freshness_enabled: 是否启用新鲜度过滤
            default_max_age_days: 默认最大文章年龄（天）
            quality_config: 源质量诊断配置（rss.quality）；默认关闭，关闭时抓取行为完全不变
            decision_client: 可选的决策客户端，仅在 editorial_classification 开启时使用
        """
        self.feeds = [f for f in feeds if f.enabled]
        self.request_interval = request_interval
        self.timeout = timeout
        self.use_proxy = use_proxy
        self.proxy_url = proxy_url
        self.timezone = timezone
        self.freshness_enabled = freshness_enabled
        self.default_max_age_days = default_max_age_days

        self.parser = RSSParser()
        self.session = self._create_session()

        # 源质量诊断（只读、可选）。关闭时不收集、不写文件。
        from .quality import QualityConfig
        self.quality = QualityConfig.from_dict(quality_config)
        self.decision_client = decision_client
        self.last_quality_report: Optional[Dict[str, Any]] = None
        self._quality_stats: Dict[str, Dict[str, Any]] = {}

    def _create_session(self) -> requests.Session:
        """创建请求会话"""
        session = requests.Session()
        session.headers.update({
            "User-Agent": "TrendRadar/2.0 RSS Reader (https://github.com/trendradar)",
            "Accept": "application/feed+json, application/json, application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })

        if self.use_proxy and self.proxy_url:
            session.proxies = {
                "http": self.proxy_url,
                "https": self.proxy_url,
            }

        return session

    def fetch_feed(self, feed: RSSFeedConfig) -> Tuple[List[RSSItem], Optional[str]]:
        """
        抓取单个 RSS 源

        Args:
            feed: RSS 源配置

        Returns:
            (条目列表, 错误信息) 元组
        """
        try:
            # 瞬时请求故障只额外尝试一次，不增加等待。
            for attempt in range(2):
                try:
                    response = self.session.get(feed.url, timeout=self.timeout)
                    response.raise_for_status()
                    break
                except requests.RequestException as e:
                    error_response = e.response
                    retryable = isinstance(e, (requests.Timeout, requests.ConnectionError)) and not isinstance(
                        e, requests.exceptions.SSLError
                    )
                    if isinstance(e, requests.HTTPError):
                        retryable = error_response is not None and error_response.status_code in {
                            408, 500, 502, 503, 504
                        }
                    # 不提前重试带服务端等待指令的失败响应。
                    if (
                        not retryable
                        or attempt == 1
                        or (error_response is not None and "Retry-After" in error_response.headers)
                    ):
                        raise

            parsed_items = self.parser.parse(response.text, feed.url)
            parse_stats = dict(self.parser.last_stats)

            # 限制条目数量（0=不限制）
            if feed.max_items > 0:
                parsed_items = parsed_items[:feed.max_items]

            if self.quality.enabled:
                # 仅记录出处信息，不修改条目（原始链接与归属保持不变）
                parse_stats["provenance"] = [
                    (p.source_url or "", p.source_title or "") for p in parsed_items
                ]
                self._quality_stats[feed.id] = parse_stats

            # 转换为 RSSItem（使用配置的时区）
            now = get_configured_time(self.timezone)
            crawl_time = now.strftime("%H:%M")
            items = []

            for parsed in parsed_items:
                item = RSSItem(
                    title=parsed.title,
                    feed_id=feed.id,
                    feed_name=feed.name,
                    url=parsed.url,
                    guid=parsed.guid or "",
                    published_at=parsed.published_at or "",
                    summary=parsed.summary or "",
                    author=parsed.author or "",
                    crawl_time=crawl_time,
                    first_time=crawl_time,
                    last_time=crawl_time,
                    count=1,
                )
                items.append(item)

            # 注意：新鲜度过滤已移至推送阶段（_convert_rss_items_to_list）
            # 这样所有文章都会存入数据库，但旧文章不会推送
            print(f"[RSS] {feed.name}: Fetched {len(items)} items")
            return items, None

        except requests.Timeout:
            error = f"Request timed out ({self.timeout}s)"
            print(f"[RSS] {feed.name}: {error}")
            return [], error

        except requests.RequestException as e:
            error = f"Request failed: {e}"
            print(f"[RSS] {feed.name}: {error}")
            return [], error

        except ValueError as e:
            error = f"Parsing failed: {e}"
            print(f"[RSS] {feed.name}: {error}")
            return [], error

        except Exception as e:
            error = f"Unknown error: {e}"
            print(f"[RSS] {feed.name}: {error}")
            return [], error

    def fetch_all(self) -> RSSData:
        """
        抓取所有 RSS 源

        Returns:
            RSSData 对象
        """
        all_items: Dict[str, List[RSSItem]] = {}
        id_to_name: Dict[str, str] = {}
        failed_ids: List[str] = []
        errors: Dict[str, str] = {}
        self._quality_stats = {}

        # 使用配置的时区
        now = get_configured_time(self.timezone)
        crawl_time = now.strftime("%H:%M")
        crawl_date = now.strftime("%Y-%m-%d")

        print(f"[RSS] Fetching {len(self.feeds)} RSS feeds...")

        for i, feed in enumerate(self.feeds):
            # 请求间隔（带随机波动）
            if i > 0:
                interval = self.request_interval / 1000
                jitter = random.uniform(-0.2, 0.2) * interval
                time.sleep(interval + jitter)

            items, error = self.fetch_feed(feed)

            id_to_name[feed.id] = feed.name

            if error:
                failed_ids.append(feed.id)
                errors[feed.id] = error
            else:
                all_items[feed.id] = items

        total_items = sum(len(items) for items in all_items.values())
        print(f"[RSS] Crawl completed: {len(all_items)} feeds succeeded, {len(failed_ids)} failed; total: {total_items} items")

        rss_data = RSSData(
            date=crawl_date,
            crawl_time=crawl_time,
            items=all_items,
            id_to_name=id_to_name,
            failed_ids=failed_ids,
        )

        if self.quality.enabled:
            self._run_quality(rss_data, errors, now)

        return rss_data

    def _run_quality(self, rss_data: RSSData, errors: Dict[str, str], now) -> None:
        """计算源质量诊断；任何异常都不会影响抓取结果。"""
        try:
            from .quality import (
                FeedObservation, FeedQualityEvaluator, attach_editorial, format_report, item_view,
            )

            observations = []
            for feed in self.feeds:
                stats = self._quality_stats.get(feed.id, {})
                provenance = stats.get("provenance", [])
                items = rss_data.items.get(feed.id, [])
                views = []
                for idx, item in enumerate(items):
                    src_url, src_title = provenance[idx] if idx < len(provenance) else ("", "")
                    views.append(item_view(item, src_url, src_title))
                observations.append(FeedObservation(
                    feed_id=feed.id,
                    feed_name=feed.name,
                    error=errors.get(feed.id),
                    raw_entries=stats.get("raw_entries"),
                    parsed_entries=stats.get("parsed_entries"),
                    parse_warning=bool(stats.get("bozo", False)),
                    items=tuple(views),
                ))
            report = FeedQualityEvaluator(self.quality).evaluate(observations, as_of=now)
            if self.quality.editorial_classification and self.decision_client is not None:
                # 编辑分类仅为建议信息，附加在报告副本上，不改变健康指标
                report = attach_editorial(report, observations, self.decision_client)
            self.last_quality_report = report
            print(format_report(report))
        except Exception as e:
            print(f"[RSS quality] Diagnostics skipped: {e}")

    @classmethod
    def from_config(cls, config: Dict) -> "RSSFetcher":
        """
        从配置字典创建抓取器

        Args:
            config: 配置字典，格式如下：
                {
                    "enabled": true,
                    "request_interval": 2000,
                    "freshness_filter": {
                        "enabled": true,
                        "max_age_days": 3
                    },
                    "feeds": [
                        {"id": "hacker-news", "name": "Hacker News", "url": "...", "max_age_days": 1}
                    ]
                }

        Returns:
            RSSFetcher 实例
        """
        # 读取新鲜度过滤配置
        freshness_config = config.get("freshness_filter", {})
        freshness_enabled = freshness_config.get("enabled", True)  # 默认启用
        default_max_age_days = freshness_config.get("max_age_days", 3)  # 默认3天

        feeds = []
        for feed_config in config.get("feeds", []):
            # 读取并验证单个 feed 的 max_age_days（可选）
            max_age_days_raw = feed_config.get("max_age_days")
            max_age_days = None
            if max_age_days_raw is not None:
                try:
                    max_age_days = int(max_age_days_raw)
                    if max_age_days < 0:
                        feed_id = feed_config.get("id", "unknown")
                        print(f"[Warning] RSS feed '{feed_id}' has a negative max_age_days; using the global default")
                        max_age_days = None
                except (ValueError, TypeError):
                    feed_id = feed_config.get("id", "unknown")
                    print(f"[Warning] RSS feed '{feed_id}' has an invalid max_age_days value: {max_age_days_raw}")
                    max_age_days = None

            feed = RSSFeedConfig(
                id=feed_config.get("id", ""),
                name=feed_config.get("name", ""),
                url=feed_config.get("url", ""),
                max_items=feed_config.get("max_items", 0),  # 0=不限制
                enabled=feed_config.get("enabled", True),
                max_age_days=max_age_days,  # None=使用全局，0=禁用，>0=覆盖
            )
            if feed.id and feed.url:
                feeds.append(feed)

        return cls(
            feeds=feeds,
            request_interval=config.get("request_interval", 2000),
            timeout=config.get("timeout", 15),
            use_proxy=config.get("use_proxy", False),
            proxy_url=config.get("proxy_url", ""),
            timezone=config.get("timezone", DEFAULT_TIMEZONE),
            freshness_enabled=freshness_enabled,
            default_max_age_days=default_max_age_days,
            quality_config=config.get("quality"),
        )
