# coding=utf-8
"""
TrendRadar 主程序

热点新闻聚合与分析工具
支持: python -m trendradar
"""

import argparse
import os
import webbrowser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from trendradar.context import AppContext
from trendradar import __version__
from trendradar.core import load_config
from trendradar.core.analyzer import convert_keyword_stats_to_platform_stats
from trendradar.crawler import DataFetcher
from trendradar.storage import convert_crawl_results_to_news_data
from trendradar.utils.time import DEFAULT_TIMEZONE, is_within_days, calculate_days_old, format_iso_time_friendly
from trendradar.ai import AIAnalyzer, AIAnalysisResult
from trendradar.ai.routing import high_significance_from
from trendradar.ai.editorial_evidence import (
    EditorialReview, gate_analysis, review_analysis, significance_index, source_trust_isolation,
    sources_from_report,
)
from trendradar.core.editorial_evidence_config import EditorialEvidenceSettings
from trendradar.core.scheduler import ResolvedSchedule
from trendradar.notification.policy import NotificationPolicy, dispatch_filtered_digest, translated_title_index
from trendradar.commands import check_all_versions, run_doctor, run_test_notification, handle_status_commands
from trendradar.commands.version import _fetch_remote_version, _parse_version



# === 主分析器 ===
class NewsAnalyzer:
    """新闻分析器"""

    # 模式策略定义
    MODE_STRATEGIES = {
        "incremental": {
            "mode_name": "Incremental mode",
            "description": "Incremental mode (new matching news only; no notification when nothing is new)",
            "report_type": "Incremental Update",
            "should_send_notification": True,
        },
        "current": {
            "mode_name": "Current ranking mode",
            "description": "Current ranking mode (matching ranked news, new items, and scheduled notifications)",
            "report_type": "Current Ranking",
            "should_send_notification": True,
        },
        "daily": {
            "mode_name": "Daily summary mode",
            "description": "Daily summary mode (all matching news, new items, and scheduled notifications)",
            "report_type": "Daily Summary",
            "should_send_notification": True,
        },
    }

    def __init__(self, config: Optional[Dict] = None):
        # 使用传入的配置或加载新配置
        if config is None:
            print("Loading configuration...")
            config = load_config()
        print(f"TrendRadar v{__version__} configuration loaded")
        print(f"Monitored platforms: {len(config['PLATFORMS'])}")
        print(f"Time zone: {config.get('TIMEZONE', DEFAULT_TIMEZONE)}")

        # 创建应用上下文
        self.ctx = AppContext(config)

        self.request_interval = self.ctx.config["REQUEST_INTERVAL"]
        self.report_mode = self.ctx.config["REPORT_MODE"]
        self.frequency_file = None
        self.filter_method = None  # None=使用全局配置 ctx.filter_method
        self.interests_file = None  # None=使用全局配置 ai_filter.interests_file
        self.search_file = None     # None=使用全局配置 web_search.queries_file
        self.rank_threshold = self.ctx.rank_threshold
        self.is_github_actions = os.environ.get("GITHUB_ACTIONS") == "true"
        self.is_docker_container = self._detect_docker_environment()
        self.update_info = None
        self.proxy_url = None
        self._setup_proxy()
        self.data_fetcher = DataFetcher(
            self.proxy_url,
            api_url=self.ctx.config.get("PLATFORMS_API_URL") or None,
        )

        # RSS/平台/联网搜索元数据（用于报告头部展示）
        self._rss_source_total = 0
        self._rss_source_failed = 0
        self._rss_total_count = 0
        self._rss_matched_count = 0
        self._hotlist_total_count = 0
        self._search_topic_total = 0
        self._search_topic_failed = 0
        self._search_total_count = 0
        self._search_matched_count = 0
        self._search_new_count = 0
        self.significance_report = None  # observe-only; see docs/jev-significance.md

        # 初始化存储管理器（使用 AppContext）
        self._init_storage_manager()
        # 注意：update_info 由 main() 函数设置，避免重复请求远程版本

    def _init_storage_manager(self) -> None:
        """初始化存储管理器（使用 AppContext）"""
        # 获取数据保留天数（支持环境变量覆盖）
        env_retention = os.environ.get("STORAGE_RETENTION_DAYS", "").strip()
        if env_retention:
            # 环境变量覆盖配置
            self.ctx.config["STORAGE"]["RETENTION_DAYS"] = int(env_retention)

        self.storage_manager = self.ctx.get_storage_manager()
        print(f"Storage backend: {self.storage_manager.backend_name}")

        retention_days = self.ctx.config.get("STORAGE", {}).get("RETENTION_DAYS", 0)
        if retention_days > 0:
            print(f"Data retention: {retention_days} days")

    def _detect_docker_environment(self) -> bool:
        """检测是否运行在 Docker 容器中"""
        try:
            if os.environ.get("DOCKER_CONTAINER") == "true":
                return True

            if os.path.exists("/.dockerenv"):
                return True

            return False
        except Exception:
            return False

    def _should_open_browser(self) -> bool:
        """判断是否应该打开浏览器"""
        return not self.is_github_actions and not self.is_docker_container

    def _setup_proxy(self) -> None:
        """设置代理配置"""
        if not self.is_github_actions and self.ctx.config["USE_PROXY"]:
            self.proxy_url = self.ctx.config["DEFAULT_PROXY"]
            print("Local environment: using a proxy")
        elif not self.is_github_actions and not self.ctx.config["USE_PROXY"]:
            print("Local environment: proxy disabled")
        else:
            print("GitHub Actions environment: proxy disabled")

    def _set_update_info_from_config(self) -> None:
        """从已缓存的远程版本设置更新信息（不再重复请求）"""
        try:
            version_url = self.ctx.config.get("VERSION_CHECK_URL", "")
            if not version_url:
                return

            remote_version = _fetch_remote_version(version_url, self.proxy_url)
            if remote_version:
                need_update = _parse_version(__version__) < _parse_version(remote_version)
                if need_update:
                    self.update_info = {
                        "current_version": __version__,
                        "remote_version": remote_version,
                    }
        except Exception as e:
            print(f"Version check failed: {e}")

    def _get_mode_strategy(self) -> Dict:
        """获取当前模式的策略配置"""
        return self.MODE_STRATEGIES.get(self.report_mode, self.MODE_STRATEGIES["daily"])

    def _has_notification_configured(self) -> bool:
        """检查是否配置了任何通知渠道"""
        cfg = self.ctx.config
        return any(
            [
                cfg["FEISHU_WEBHOOK_URL"],
                cfg["DINGTALK_WEBHOOK_URL"],
                cfg["WEWORK_WEBHOOK_URL"],
                (cfg["TELEGRAM_BOT_TOKEN"] and cfg["TELEGRAM_CHAT_ID"]),
                (
                    cfg["EMAIL_FROM"]
                    and cfg["EMAIL_PASSWORD"]
                    and cfg["EMAIL_TO"]
                ),
                (cfg["NTFY_SERVER_URL"] and cfg["NTFY_TOPIC"]),
                cfg["BARK_URL"],
                cfg["SLACK_WEBHOOK_URL"],
                cfg["GENERIC_WEBHOOK_URL"],
            ]
        )

    def _has_valid_content(
        self, stats: List[Dict], new_titles: Optional[Dict] = None
    ) -> bool:
        """检查是否有有效的新闻内容"""
        if self.report_mode == "incremental":
            # 增量模式：只要有匹配的新闻就推送
            # count_word_frequency 已经确保只处理新增的新闻（包括当天第一次爬取的情况）
            has_matched_news = any(stat["count"] > 0 for stat in stats)
            return has_matched_news
        elif self.report_mode == "current":
            # current模式：只要stats有内容就说明有匹配的新闻
            return any(stat["count"] > 0 for stat in stats)
        else:
            # 当日汇总模式下，检查是否有匹配的频率词新闻或新增新闻
            has_matched_news = any(stat["count"] > 0 for stat in stats)
            has_new_news = bool(
                new_titles and any(len(titles) > 0 for titles in new_titles.values())
            )
            return has_matched_news or has_new_news

    def _prepare_ai_analysis_data(
        self,
        ai_mode: str,
        current_results: Optional[Dict] = None,
        current_id_to_name: Optional[Dict] = None,
    ) -> Tuple[List[Dict], Optional[Dict]]:
        """
        为 AI 分析准备指定模式的数据

        Args:
            ai_mode: AI 分析模式 (daily/current/incremental)
            current_results: 当前抓取的结果（用于 incremental 模式）
            current_id_to_name: 当前的平台映射（用于 incremental 模式）

        Returns:
            Tuple[stats, id_to_name]: 统计数据和平台映射
        """
        try:
            word_groups, filter_words, global_filters = self.ctx.load_frequency_words(self.frequency_file)

            if ai_mode == "incremental":
                # incremental 模式：使用当前抓取的数据
                if not current_results or not current_id_to_name:
                    print("[AI] Incremental mode requires current crawl data, but none was provided")
                    return [], None

                # 准备当前时间信息
                time_info = self.ctx.format_time()
                title_info = self._prepare_current_title_info(current_results, time_info)

                # 检测新增标题
                new_titles = self.ctx.detect_new_titles(list(current_results.keys()))

                # 统计计算
                stats, _ = self.ctx.count_frequency(
                    current_results,
                    word_groups,
                    filter_words,
                    current_id_to_name,
                    title_info,
                    new_titles,
                    mode="incremental",
                    global_filters=global_filters,
                    quiet=True,
                )

                # 如果是 platform 模式，转换数据结构
                if self.ctx.display_mode == "platform" and stats:
                    stats = convert_keyword_stats_to_platform_stats(
                        stats,
                        self.ctx.weight_config,
                        self.ctx.rank_threshold,
                    )

                return stats, current_id_to_name

            elif ai_mode in ["daily", "current"]:
                # 加载历史数据
                analysis_data = self._load_analysis_data(quiet=True)
                if not analysis_data:
                    print(f"[AI] Could not load historical data for {ai_mode} analysis")
                    return [], None

                (
                    all_results,
                    id_to_name,
                    title_info,
                    new_titles,
                    _,
                    _,
                    _,
                ) = analysis_data

                # 统计计算
                stats, _ = self.ctx.count_frequency(
                    all_results,
                    word_groups,
                    filter_words,
                    id_to_name,
                    title_info,
                    new_titles,
                    mode=ai_mode,
                    global_filters=global_filters,
                    quiet=True,
                )

                # 如果是 platform 模式，转换数据结构
                if self.ctx.display_mode == "platform" and stats:
                    stats = convert_keyword_stats_to_platform_stats(
                        stats,
                        self.ctx.weight_config,
                        self.ctx.rank_threshold,
                    )

                return stats, id_to_name
            else:
                print(f"[AI] Unknown AI mode: {ai_mode}")
                return [], None

        except Exception as e:
            print(f"[AI] Preparing {ai_mode} data failed: {e}")
            if self.ctx.config.get("DEBUG", False):
                import traceback
                traceback.print_exc()
            return [], None

    def _run_ai_analysis(
        self,
        stats: List[Dict],
        rss_items: Optional[List[Dict]],
        mode: str,
        report_type: str,
        id_to_name: Optional[Dict],
        current_results: Optional[Dict] = None,
        schedule: ResolvedSchedule = None,
        standalone_data: Optional[Dict] = None,
        search_items: Optional[List[Dict]] = None,
    ) -> Optional[AIAnalysisResult]:
        """执行 AI 分析"""
        analysis_config = self.ctx.config.get("AI_ANALYSIS", {})
        if not analysis_config.get("ENABLED", False):
            return None

        # 调度系统决策
        if not schedule.analyze:
            print("[AI] Scheduler: AI analysis is disabled for the current period")
            return None

        if schedule.once_analyze and schedule.period_key:
            scheduler = self.ctx.create_scheduler()
            date_str = self.ctx.format_date()
            if scheduler.already_executed(schedule.period_key, "analyze", date_str):
                print(f"[AI] Scheduler: period {schedule.period_name or schedule.period_key} was already analyzed today; skipping")
                return None
            else:
                print(f"[AI] Scheduler: period {schedule.period_name or schedule.period_key} is being analyzed for the first time today")

        print("[AI] Running AI analysis...")
        try:
            ai_config = self.ctx.config.get("AI", {})
            debug_mode = self.ctx.config.get("DEBUG", False)
            # Optional ai_routing: one router per run so every routed call shares the run budget.
            # Disabled (the default) returns None and the existing single-model path runs unchanged.
            router = self.ctx.get_ai_router()
            # Shadow assessments cannot change the model used for an analysis.
            jev = self.ctx.config.get("JEV") or {}
            significance = (jev.get("enabled") is True and jev.get("mode") == "hybrid"
                            and high_significance_from(getattr(self, "significance_report", None)))
            analyzer = AIAnalyzer(ai_config, analysis_config, self.ctx.get_time, debug=debug_mode,
                                  router=router, high_significance=significance)
            analyzer.trust_client = getattr(self.ctx, "trust_client", None)

            # 确定 AI 分析使用的模式
            ai_mode_config = analysis_config.get("MODE", "follow_report")
            if ai_mode_config == "follow_report":
                # 跟随推送报告模式
                ai_mode = mode
                ai_stats = stats
                ai_id_to_name = id_to_name
            elif ai_mode_config in ["daily", "current", "incremental"]:
                # 使用独立配置的模式，需要重新准备数据
                ai_mode = ai_mode_config
                if ai_mode != mode:
                    print(f"[AI] Using independent analysis mode: {ai_mode} (notification mode: {mode})")
                    print(f"[AI] Preparing {ai_mode} data...")

                    # 根据 AI 模式重新准备数据
                    ai_stats, ai_id_to_name = self._prepare_ai_analysis_data(
                        ai_mode, current_results, id_to_name
                    )
                    if not ai_stats:
                        print(f"[AI] Warning: could not prepare {ai_mode} data; falling back to notification-mode data")
                        ai_stats = stats
                        ai_id_to_name = id_to_name
                        ai_mode = mode
                else:
                    ai_stats = stats
                    ai_id_to_name = id_to_name
            else:
                # 配置错误，回退到跟随模式
                print(f"[AI] Warning: invalid ai_analysis.mode setting '{ai_mode_config}'; using notification mode '{mode}'")
                ai_mode = mode
                ai_stats = stats
                ai_id_to_name = id_to_name

            # 提取平台列表
            platforms = list(ai_id_to_name.values()) if ai_id_to_name else []

            # 提取关键词列表
            keywords = [s.get("word", "") for s in ai_stats if s.get("word")] if ai_stats else []

            # 确定报告类型
            if ai_mode != mode:
                # 根据 AI 模式确定报告类型
                ai_report_type = {
                    "daily": "Daily Summary",
                    "current": "Current Ranking",
                    "incremental": "Incremental Update"
                }.get(ai_mode, report_type)
            else:
                ai_report_type = report_type

            # 独立 AI 模式（ai_mode != 推送 mode）下，rss_items/standalone_data/search_items 仍是推送 mode 的数据，
            # 与 ai_mode 的热榜 ai_stats 不同源。为避免时间窗错配的数据误导分析，独立模式下不向 AI
            # 传入 RSS/独立展示区/联网搜索，使其专注于 ai_mode 的热榜分析（同 mode 时正常传入）。
            ai_rss_stats = rss_items if ai_mode == mode else None
            ai_standalone = standalone_data if ai_mode == mode else None
            ai_search_stats = search_items if ai_mode == mode else None
            if ai_mode != mode and (rss_items or standalone_data or search_items):
                print(f"[AI] Independent analysis mode ({ai_mode}): RSS, standalone, and web search data use a different mode from notifications ({mode}). Analyzing trending lists only")

            result = analyzer.analyze(
                stats=ai_stats,
                rss_stats=ai_rss_stats,
                search_stats=ai_search_stats,
                report_mode=ai_mode,
                report_type=ai_report_type,
                platforms=platforms,
                keywords=keywords,
                standalone_data=ai_standalone,
            )

            # 设置 AI 分析使用的模式
            if result.success:
                result.ai_mode = ai_mode
                if result.error:
                    # 成功但有警告（如 JSON 解析问题但使用了原始文本）
                    print(f"[AI] Analysis completed (warnings: {result.error})")
                else:
                    print("[AI] Analysis completed")

                # 记录 AI 分析
                if schedule.once_analyze and schedule.period_key:
                    scheduler = self.ctx.create_scheduler()
                    date_str = self.ctx.format_date()
                    scheduler.record_execution(schedule.period_key, "analyze", date_str)
            elif result.skipped:
                print(f"[AI] {result.error}")
            else:
                print(f"[AI] Analysis failed: {result.error}")

            if result.success:
                result.editorial_review = self._review_editorial_evidence(result, ai_stats, ai_rss_stats, ai_search_stats)
            return result
        except Exception as e:
            import traceback
            error_type = type(e).__name__
            error_msg = str(e)
            # 截断过长的错误消息
            if len(error_msg) > 200:
                error_msg = error_msg[:200] + "..."
            print(f"[AI] Analysis error ({error_type}): {error_msg}")
            # 详细错误日志到 stderr
            import sys
            print(f"[AI] Error traceback:", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return AIAnalysisResult(success=False, error=f"{error_type}: {error_msg}")

    def _review_editorial_evidence(self, result, stats, rss_stats, search_stats=None):
        """Review the analysis and gate its public text. Returns None, changing nothing, when off.

        Every report and notification renders the sections of this result, so gating here
        applies before any of them can present an unsupported claim as fact.
        """
        settings = EditorialEvidenceSettings.from_mapping(self.ctx.config.get("EDITORIAL_EVIDENCE"))
        if not settings.enabled:
            return None
        try:
            jev = self.ctx.config.get("JEV") or {}
            apply_significance = jev.get("enabled") is True and jev.get("mode") == "hybrid"
            sources, quarantined = sources_from_report(
                stats, rss_stats, settings, search_stats=search_stats, isolate=source_trust_isolation(settings),
                significance=significance_index(getattr(self, "significance_report", None)) if apply_significance else None,
            )
            review = review_analysis(result, sources, settings, client=self.ctx.jev_client,
                                     quarantined=quarantined)
            print(f"[AI] Editorial evidence: {review.disposition} ({len(review.claims)} claims, {len(sources)} sources)")
        except Exception as e:  # The report still renders; every claim is labelled unreviewed.
            print(f"[AI] Editorial evidence check failed ({type(e).__name__}); claims need human review")
            review = EditorialReview.failed("evidence_check_error")
        gate_analysis(result, review, settings, self.ctx.config.get("AI_ANALYSIS", {}).get("LANGUAGE"))
        return review

    def _load_analysis_data(
        self,
        quiet: bool = False,
    ) -> Optional[Tuple[Dict, Dict, Dict, Dict, List, List]]:
        """统一的数据加载和预处理，使用当前监控平台列表过滤历史数据"""
        try:
            # 获取当前配置的监控平台ID列表
            current_platform_ids = self.ctx.platform_ids
            if not quiet:
                print(f"Currently monitored platforms: {current_platform_ids}")

            all_results, id_to_name, title_info = self.ctx.read_today_titles(
                current_platform_ids, quiet=quiet
            )

            if not all_results:
                print("No data found for today")
                return None

            total_titles = sum(len(titles) for titles in all_results.values())
            if not quiet:
                print(f"Loaded {total_titles} titles (filtered to currently monitored platforms)")

            new_titles = self.ctx.detect_new_titles(current_platform_ids, quiet=quiet)
            word_groups, filter_words, global_filters = self.ctx.load_frequency_words(self.frequency_file)

            return (
                all_results,
                id_to_name,
                title_info,
                new_titles,
                word_groups,
                filter_words,
                global_filters,
            )
        except Exception as e:
            print(f"Data loading failed: {e}")
            return None

    def _prepare_current_title_info(self, results: Dict, time_info: str) -> Dict:
        """从当前抓取结果构建标题信息"""
        title_info = {}
        for source_id, titles_data in results.items():
            title_info[source_id] = {}
            for title, title_data in titles_data.items():
                ranks = title_data.get("ranks", [])
                url = title_data.get("url", "")
                mobile_url = title_data.get("mobileUrl", "")

                title_info[source_id][title] = {
                    "first_time": time_info,
                    "last_time": time_info,
                    "count": 1,
                    "ranks": ranks,
                    "url": url,
                    "mobileUrl": mobile_url,
                }
        return title_info

    def _prepare_standalone_data(
        self,
        results: Dict,
        id_to_name: Dict,
        title_info: Optional[Dict] = None,
        rss_items: Optional[List[Dict]] = None,
    ) -> Optional[Dict]:
        """
        从原始数据中提取独立展示区数据

        纯数据准备方法，不检查 display.regions.standalone 开关。
        各消费者自行决定是否使用：
        - AI 分析：由 ai.include_standalone 控制（在 _run_ai_analysis 层门控）
        - HTML 报告 / 邮件：由 display.regions.standalone 控制（在 HTML 生成前过滤）
        - Webhook 推送：由 display.regions.standalone 控制（在 dispatcher 层门控）

        Args:
            results: 原始爬取结果 {platform_id: {title: title_data}}
            id_to_name: 平台 ID 到名称的映射
            title_info: 标题元信息（含排名历史、时间等）
            rss_items: RSS 条目列表

        Returns:
            独立展示数据字典，如果未配置数据源返回 None
        """
        display_config = self.ctx.config.get("DISPLAY", {})
        standalone_config = display_config.get("STANDALONE", {})

        platform_ids = standalone_config.get("PLATFORMS", [])
        rss_feed_ids = standalone_config.get("RSS_FEEDS", [])
        max_items = standalone_config.get("MAX_ITEMS", 20)

        if not platform_ids and not rss_feed_ids:
            return None

        standalone_data = {
            "platforms": [],
            "rss_feeds": [],
        }

        # 找出最新批次时间（类似 current 模式的过滤逻辑）
        latest_time = None
        if title_info:
            for source_titles in title_info.values():
                for title_data in source_titles.values():
                    last_time = title_data.get("last_time", "")
                    if last_time:
                        if latest_time is None or last_time > latest_time:
                            latest_time = last_time

        # 提取热榜平台数据
        for platform_id in platform_ids:
            if platform_id not in results:
                continue

            platform_name = id_to_name.get(platform_id, platform_id)
            platform_titles = results[platform_id]

            items = []
            for title, title_data in platform_titles.items():
                # 获取元信息（如果有 title_info）
                meta = {}
                if title_info and platform_id in title_info and title in title_info[platform_id]:
                    meta = title_info[platform_id][title]

                # 只保留当前在榜的话题（last_time 等于最新时间）
                if latest_time and meta:
                    if meta.get("last_time") != latest_time:
                        continue

                # 使用当前热榜的排名数据（title_data）进行排序
                # title_data 包含的是爬虫返回的当前排名，用于保证独立展示区的顺序与热榜一致
                current_ranks = title_data.get("ranks", [])
                current_rank = current_ranks[-1] if current_ranks else 0

                # 用于显示的排名范围：合并历史排名和当前排名
                historical_ranks = meta.get("ranks", []) if meta else []
                # 合并去重，保持顺序
                all_ranks = historical_ranks.copy()
                for rank in current_ranks:
                    if rank not in all_ranks:
                        all_ranks.append(rank)
                display_ranks = all_ranks if all_ranks else current_ranks

                item = {
                    "title": title,
                    "url": title_data.get("url", ""),
                    "mobileUrl": title_data.get("mobileUrl", ""),
                    "rank": current_rank,  # 用于排序的当前排名
                    "ranks": display_ranks,  # 用于显示的排名范围（历史+当前）
                    "first_time": meta.get("first_time", ""),
                    "last_time": meta.get("last_time", ""),
                    "count": meta.get("count", 1),
                    "rank_timeline": meta.get("rank_timeline", []),
                }
                items.append(item)

            # 按当前排名排序
            items.sort(key=lambda x: x["rank"] if x["rank"] > 0 else 9999)

            # 限制条数
            if max_items > 0:
                items = items[:max_items]

            if items:
                standalone_data["platforms"].append({
                    "id": platform_id,
                    "name": platform_name,
                    "items": items,
                })

        # 提取 RSS 数据
        if rss_items and rss_feed_ids:
            # 按 feed_id 分组
            feed_items_map = {}
            for item in rss_items:
                feed_id = item.get("feed_id", "")
                if feed_id in rss_feed_ids:
                    if feed_id not in feed_items_map:
                        feed_items_map[feed_id] = {
                            "name": item.get("feed_name", feed_id),
                            "items": [],
                        }
                    feed_items_map[feed_id]["items"].append({
                        "title": item.get("title", ""),
                        "url": item.get("url", ""),
                        "published_at": item.get("published_at", ""),
                        "author": item.get("author", ""),
                    })

            # 限制条数并添加到结果
            for feed_id in rss_feed_ids:
                if feed_id in feed_items_map:
                    feed_data = feed_items_map[feed_id]
                    items = feed_data["items"]
                    if max_items > 0:
                        items = items[:max_items]
                    if items:
                        standalone_data["rss_feeds"].append({
                            "id": feed_id,
                            "name": feed_data["name"],
                            "items": items,
                        })

        # 如果没有任何数据，返回 None
        if not standalone_data["platforms"] and not standalone_data["rss_feeds"]:
            return None

        return standalone_data

    def _run_analysis_pipeline(
        self,
        data_source: Dict,
        mode: str,
        title_info: Dict,
        new_titles: Dict,
        word_groups: List[Dict],
        filter_words: List[str],
        id_to_name: Dict,
        failed_ids: Optional[List] = None,
        global_filters: Optional[List[str]] = None,
        quiet: bool = False,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        search_items: Optional[List[Dict]] = None,
        search_new_items: Optional[List[Dict]] = None,
        standalone_data: Optional[Dict] = None,
        schedule: ResolvedSchedule = None,
        rss_new_urls: Optional[set] = None,
    ) -> Tuple[List[Dict], Optional[str], Optional[AIAnalysisResult], Optional[List[Dict]], Optional[Dict], Optional[List[Dict]], Optional[List[Dict]], Optional[List[Dict]]]:
        """统一的分析流水线：数据处理 → 统计计算（关键词/AI筛选）→ AI分析 → HTML生成"""

        # 根据筛选策略选择数据处理方式
        if self.filter_method == "ai" and (data_source or rss_items):
            # === AI 筛选策略 ===
            print("[Filter] Using AI filtering")
            ai_filter_result = self.ctx.run_ai_filter(interests_file=self.interests_file)

            if ai_filter_result and ai_filter_result.success:
                print(f"[Filter] AI filtering completed: {ai_filter_result.total_matched} matches, {len(ai_filter_result.tags)} tags")
                # 转换为与关键词匹配相同的数据结构
                stats, ai_rss_stats, ai_rss_new_stats = self.ctx.convert_ai_filter_to_report_data(
                    ai_filter_result, mode=mode,
                    new_titles=new_titles, rss_new_urls=rss_new_urls,
                )
                total_titles = sum(len(titles) for titles in data_source.values())

                # AI 筛选成功：无条件用 AI 结果替换 RSS 主区与新增区（与热榜 stats 一致，
                # 不因 AI 命中为空而回退到关键词结果）
                rss_items = ai_rss_stats
                rss_new_items = ai_rss_new_stats
            else:
                # AI 筛选失败，回退到关键词匹配
                error_msg = ai_filter_result.error if ai_filter_result else "Unknown error"
                print(f"[Filter] AI filtering failed: {error_msg}; falling back to keyword matching")
                stats, total_titles = self.ctx.count_frequency(
                    data_source, word_groups, filter_words,
                    id_to_name, title_info, new_titles,
                    mode=mode, global_filters=global_filters, quiet=quiet,
                )
        elif data_source:
            # === 关键词匹配策略（默认）===
            stats, total_titles = self.ctx.count_frequency(
                data_source, word_groups, filter_words,
                id_to_name, title_info, new_titles,
                mode=mode, global_filters=global_filters, quiet=quiet,
            )
        else:
            stats, total_titles = [], 0

        self._hotlist_total_count = total_titles

        # Observe-only significance scoring (off by default). Works on copies; never changes output.
        self.significance_report = self._observe_significance(stats, rss_items)

        # 如果是 platform 模式，转换数据结构
        if self.ctx.display_mode == "platform" and stats:
            stats = convert_keyword_stats_to_platform_stats(
                stats,
                self.ctx.weight_config,
                self.ctx.rank_threshold,
            )

        # AI 分析（如果启用，用于 HTML 报告；支持纯 RSS/纯联网搜索模式）
        ai_result = None
        ai_config = self.ctx.config.get("AI_ANALYSIS", {})
        has_ai_input = bool(
            stats
            or (ai_config.get("INCLUDE_RSS", True) and rss_items)
            or (ai_config.get("INCLUDE_WEB_SEARCH", True) and search_items)
            or (ai_config.get("INCLUDE_STANDALONE", False) and standalone_data)
        )
        if ai_config.get("ENABLED", False) and has_ai_input:
            # 获取模式策略来确定报告类型
            mode_strategy = self._get_mode_strategy()
            report_type = mode_strategy["report_type"]
            ai_result = self._run_ai_analysis(
                stats, rss_items, mode, report_type, id_to_name,
                current_results=data_source, schedule=schedule,
                standalone_data=standalone_data,
                search_items=search_items,
            )

        # 翻译 RSS、独立展示区与联网搜索内容（如果启用）— 在 HTML 生成前执行，确保网页版也能展示翻译内容
        trans_config = self.ctx.config.get("AI_TRANSLATION", {})
        translate_report_func = None  # 供 HTML 翻译热榜 report_data（在过滤之后翻译）
        self._original_notification_titles = {}
        if trans_config.get("ENABLED", False):
            dispatcher = self.ctx.create_notification_dispatcher()
            display_regions = self.ctx.config.get("DISPLAY", {}).get("REGIONS", {})
            original = (rss_items, rss_new_items, standalone_data)
            _, rss_items, rss_new_items, standalone_data = \
                dispatcher.translate_content(
                    report_data={"stats": [], "new_titles": []},
                    rss_items=rss_items,
                    rss_new_items=rss_new_items,
                    standalone_data=standalone_data,
                    display_regions=display_regions,
                )
            if NotificationPolicy.for_config(self.ctx.config).enabled:
                self._original_notification_titles = translated_title_index(
                    original, (rss_items, rss_new_items, standalone_data)
                )
            if search_items or search_new_items:
                search_items, search_new_items = dispatcher.translate_search_items(
                    search_items=search_items,
                    search_new_items=search_new_items,
                    display_regions=display_regions,
                )

            # 热榜 report_data 翻译回调：HTML 在 prepare_report_data 过滤之后调用，
            # 仅翻译热榜（skip_rss/skip_standalone 跳过已在上游翻译的 RSS/独立区），网页版热榜展示译文
            def translate_report_func(rd, _d=dispatcher, _r=display_regions):
                translated_rd, _, _, _ = _d.translate_content(
                    report_data=rd, display_regions=_r,
                    skip_rss=True, skip_standalone=True,
                )
                return translated_rd

        # 计算 RSS / 联网搜索匹配条数（供 HTML 和推送共用）
        self._rss_matched_count = sum(stat.get("count", 0) for stat in rss_items) if rss_items else 0
        self._search_matched_count = sum(stat.get("count", 0) for stat in search_items) if search_items else 0
        self._search_new_count = sum(stat.get("count", 0) for stat in search_new_items) if search_new_items else 0

        # HTML生成（如果启用）— 使用翻译后的数据
        html_file = None
        if self.ctx.config["STORAGE"]["FORMATS"]["HTML"]:
            display_regions = self.ctx.config.get("DISPLAY", {}).get("REGIONS", {})
            html_standalone = standalone_data if display_regions.get("STANDALONE", False) else None
            html_ai = ai_result if display_regions.get("AI_ANALYSIS", True) else None
            html_search = search_items if display_regions.get("WEB_SEARCH", True) else None
            html_search_new = search_new_items if (display_regions.get("WEB_SEARCH", True) and display_regions.get("NEW_ITEMS", True)) else None
            html_file = self.ctx.generate_html(
                stats,
                total_titles,
                failed_ids=failed_ids,
                new_titles=new_titles,
                id_to_name=id_to_name,
                mode=mode,
                update_info=self.update_info if self.ctx.config["SHOW_VERSION_UPDATE"] else None,
                rss_items=rss_items,
                rss_new_items=rss_new_items,
                search_items=html_search,
                search_new_items=html_search_new,
                ai_analysis=html_ai,
                standalone_data=html_standalone,
                frequency_file=self.frequency_file,
                report_metadata={
                    "hotlist_total": total_titles,
                    "platform_total": len(self.ctx.platform_ids) if self.ctx.config["ENABLE_CRAWLER"] else 0,
                    "rss_matched_count": self._rss_matched_count,
                    "rss_total_count": self._rss_total_count,
                    "rss_source_total": self._rss_source_total,
                    "rss_source_failed": self._rss_source_failed,
                    "search_matched_count": self._search_matched_count,
                    "search_total_count": self._search_total_count,
                    "search_topic_total": self._search_topic_total,
                    "search_topic_failed": self._search_topic_failed,
                    "search_new_count": self._search_new_count,
                },
                translate_report_func=translate_report_func,
            )

        return stats, html_file, ai_result, rss_items, standalone_data, rss_new_items, search_items, search_new_items

    def _observe_significance(self, stats, rss_items):
        """Record Jev significance levels for review. Returns None when disabled; never raises."""
        significance = self.ctx.config.get("SIGNIFICANCE") or {}
        if significance.get("enabled") is not True:
            return None
        try:
            from trendradar.ai.jev_significance import observe_for_context

            return observe_for_context(self.ctx, stats, rss_items)
        except Exception:
            print("[Significance] Observation failed; report and notifications are unchanged")
            return None

    def _apply_notification_policy(
        self,
        policy: NotificationPolicy,
        stats: List[Dict],
        rss_items: Optional[List[Dict]],
        rss_new_items: Optional[List[Dict]],
        new_titles: Optional[Dict],
        id_to_name: Optional[Dict],
        standalone_data: Optional[Dict],
        mode: str,
        schedule: Optional[ResolvedSchedule],
    ) -> Tuple[List[Dict], Optional[List[Dict]], Optional[List[Dict]], Optional[Dict], Optional[Dict], bool]:
        """
        Route scored items (opt-in), send urgent alerts, and prune no_push items from the digest.

        Pruning covers every pushed digest section (hotlist stats, hotlist new titles, RSS stats,
        RSS new items, standalone). The HTML report and storage are produced earlier and keep
        every item.

        The final return value indicates whether the digest needs its own filtered HTML.
        """
        from trendradar.notification.policy import (
            InMemoryDedupStore,
            JsonFileDedupStore,
            Route,
            build_dispatcher_urgent_senders,
            candidates_from_significance_report,
            configured_channel_names,
            deliver_urgent,
            index_report_titles,
            prune_new_titles,
            prune_report_groups,
            prune_standalone,
            summarize_for_log,
        )

        original_titles = getattr(self, "_original_notification_titles", {})
        try:
            cfg = policy.config
            now = self.ctx.get_time()
            title_index = index_report_titles(stats, rss_items, original_titles)
            report = getattr(self, "significance_report", None)
            if report is None:
                print("[NotificationPolicy] No significance scores; every item routes to the digest")
            candidates = candidates_from_significance_report(report, now, title_index)
            store = (
                JsonFileDedupStore(cfg.dedup_state_file)
                if cfg.dedup_state_file
                else InMemoryDedupStore()
            )
            configured = [c for c in configured_channel_names(self.ctx.config) if c != "email"]
            result = policy.evaluate(
                candidates,
                now=now,
                push_allowed=bool(getattr(schedule, "push", True)),
                configured_channels=configured,
                dedup_store=store,
            )
        except Exception as exc:
            print(f"[NotificationPolicy] Policy failed ({type(exc).__name__}); sending the digest unchanged")
            return stats, rss_items, rss_new_items, new_titles, standalone_data, False

        self.notification_policy_result = result
        self.notification_policy_deliveries = []
        try:
            dispatcher = self.ctx.create_notification_dispatcher()
            senders = build_dispatcher_urgent_senders(
                dispatcher, title_index, proxy_url=self.proxy_url, mode=mode
            )
            attempts = deliver_urgent(
                result, senders, now=now, max_attempts=cfg.max_delivery_attempts, dedup_store=store
            )
            self.notification_policy_deliveries = attempts
            print(f"[NotificationPolicy] {summarize_for_log(result, attempts)}")
        except Exception as exc:
            print(f"[NotificationPolicy] Urgent delivery failed ({type(exc).__name__}); retaining digest exclusions")

        muted = [d.article_key for d in result.by_route(Route.NO_PUSH)] if cfg.digest_excludes_no_push else []
        if muted:
            stats = prune_report_groups(stats, "hotlist", muted) or []
            rss_items = prune_report_groups(rss_items, "rss", muted, original_titles)
            rss_new_items = prune_report_groups(rss_new_items, "rss", muted, original_titles)
            new_titles = prune_new_titles(new_titles, id_to_name, muted)
            standalone_data = prune_standalone(standalone_data, muted, original_titles)
        return stats, rss_items, rss_new_items, new_titles, standalone_data, bool(muted)

    def _send_notification_if_needed(
        self,
        stats: List[Dict],
        report_type: str,
        mode: str,
        failed_ids: Optional[List] = None,
        new_titles: Optional[Dict] = None,
        id_to_name: Optional[Dict] = None,
        html_file_path: Optional[str] = None,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        search_items: Optional[List[Dict]] = None,
        search_new_items: Optional[List[Dict]] = None,
        standalone_data: Optional[Dict] = None,
        ai_result: Optional[AIAnalysisResult] = None,
        current_results: Optional[Dict] = None,
        schedule: ResolvedSchedule = None,
    ) -> bool:
        """统一的通知发送逻辑，包含所有判断条件，支持热榜+RSS+联网搜索合并推送+AI分析+独立展示区"""
        has_notification = self._has_notification_configured()
        cfg = self.ctx.config

        # 检查是否有有效内容（热榜、RSS 或联网搜索）
        has_news_content = self._has_valid_content(stats, new_titles)
        has_rss_content = bool(rss_items and len(rss_items) > 0)
        has_search_content = bool(search_items and len(search_items) > 0)
        has_any_content = has_news_content or has_rss_content or has_search_content

        # 计算各数据源匹配条数
        news_count = sum(len(stat.get("titles", [])) for stat in stats) if stats else 0
        rss_count = sum(stat.get("count", 0) for stat in rss_items) if rss_items else 0
        search_count = sum(stat.get("count", 0) for stat in search_items) if search_items else 0

        if (
            cfg["ENABLE_NOTIFICATION"]
            and has_notification
            and has_any_content
        ):
            # A once-only window applies to both urgent sends and the regular digest.
            if schedule.once_push and schedule.period_key:
                scheduler = self.ctx.create_scheduler()
                date_str = self.ctx.format_date()
                if scheduler.already_executed(schedule.period_key, "push", date_str):
                    print(f"[Notification] Scheduler: period {schedule.period_name or schedule.period_key} was already sent today; skipping")
                    return False
                print(f"[Notification] Scheduler: period {schedule.period_name or schedule.period_key} is being sent for the first time today")

            filtered = False
            policy = NotificationPolicy.for_config(cfg)
            if policy.enabled:
                (
                    stats, rss_items, rss_new_items, new_titles, standalone_data, filtered
                ) = self._apply_notification_policy(
                    policy, stats, rss_items, rss_new_items, new_titles, id_to_name,
                    standalone_data, mode, schedule,
                )
                news_count = sum(len(stat.get("titles", [])) for stat in stats) if stats else 0
                rss_count = sum(stat.get("count", 0) for stat in rss_items) if rss_items else 0
                if not (self._has_valid_content(stats, new_titles) or rss_items or has_search_content):
                    print("[NotificationPolicy] Nothing left for the digest after routing; skipping digest")
                    return False

            # 输出推送内容统计
            content_parts = []
            if news_count > 0:
                content_parts.append(f"Trending: {news_count} items")
            if rss_count > 0:
                content_parts.append(f"RSS {rss_count} items")
            if search_count > 0:
                content_parts.append(f"web search {search_count} items")
            total_count = news_count + rss_count + search_count
            print(f"[Notification] Preparing to send: {' + '.join(content_parts)}; total: {total_count} items")

            # 调度系统决策
            if not schedule.push:
                print("[Notification] Scheduler: notifications are disabled for the current period")
                return False

            # AI 分析：优先使用传入的结果，避免重复分析
            if filtered:
                # The aggregate analysis was written from the unfiltered archive.
                ai_result = None
            elif ai_result is None:
                ai_config = cfg.get("AI_ANALYSIS", {})
                if ai_config.get("ENABLED", False):
                    ai_result = self._run_ai_analysis(
                        stats, rss_items, mode, report_type, id_to_name,
                        current_results=current_results, schedule=schedule,
                        standalone_data=standalone_data,
                        search_items=search_items,
                    )

            # 准备报告数据
            report_data = self.ctx.prepare_report(stats, failed_ids, new_titles, id_to_name, mode, frequency_file=self.frequency_file)

            # 注入元数据（用于推送头部展示）
            report_data["hotlist_total"] = self._hotlist_total_count
            report_data["platform_total"] = len(self.ctx.platform_ids) if self.ctx.config["ENABLE_CRAWLER"] else 0
            report_data["rss_matched_count"] = rss_count if filtered else self._rss_matched_count
            report_data["rss_total_count"] = self._rss_total_count
            report_data["rss_source_total"] = self._rss_source_total
            report_data["rss_source_failed"] = self._rss_source_failed
            report_data["search_matched_count"] = self._search_matched_count
            report_data["search_total_count"] = self._search_total_count
            report_data["search_topic_total"] = self._search_topic_total
            report_data["search_topic_failed"] = self._search_topic_failed
            report_data["search_new_count"] = self._search_new_count

            # 是否发送版本更新信息
            update_info_to_send = self.update_info if cfg["SHOW_VERSION_UPDATE"] else None

            # 使用 NotificationDispatcher 发送到所有渠道
            # RSS/独立展示区/联网搜索数据已在分析流水线中翻译过，跳过重复翻译（仅翻译热榜 report_data）
            dispatcher = self.ctx.create_notification_dispatcher()
            digest = dict(
                report_data=report_data,
                report_type=report_type,
                update_info=update_info_to_send,
                proxy_url=self.proxy_url,
                mode=mode,
                html_file_path=html_file_path,
                rss_items=rss_items,
                rss_new_items=rss_new_items,
                search_items=search_items,
                search_new_items=search_new_items,
                ai_analysis=ai_result,
                standalone_data=standalone_data,
                skip_translation=True,
            )
            results = (
                dispatch_filtered_digest(self.ctx, dispatcher, digest)
                if filtered else dispatcher.dispatch_all(**digest)
            )

            if not results:
                print("No notification channels configured; skipping notifications")
                return False

            # 记录推送成功
            if any(results.values()):
                if schedule.once_push and schedule.period_key:
                    scheduler = self.ctx.create_scheduler()
                    date_str = self.ctx.format_date()
                    scheduler.record_execution(schedule.period_key, "push", date_str)

            return True

        elif cfg["ENABLE_NOTIFICATION"] and not has_notification:
            print("⚠️ Warning: notifications are enabled but no channels are configured; skipping")
        elif not cfg["ENABLE_NOTIFICATION"]:
            print(f"Skipping{report_type} notification: notifications are disabled")
        elif (
            cfg["ENABLE_NOTIFICATION"]
            and has_notification
            and not has_any_content
        ):
            mode_strategy = self._get_mode_strategy()
            if self.report_mode == "incremental":
                if not has_rss_content and not has_search_content:
                    print("Skipping notification: no matching news, RSS, or web search items in incremental mode")
                else:
                    print("Skipping notification: no keyword matches in incremental mode")
            else:
                print(
                    f"Skipping notification: {mode_strategy['mode_name']}: no matching news, RSS, or web search items"
                )

        return False

    def _initialize_and_check_config(self) -> bool:
        """通用初始化和配置检查。返回 True 表示可以继续执行。"""
        now = self.ctx.get_time()
        print(f"Current configured time: {now.strftime('%Y-%m-%d %H:%M:%S')}")

        has_any_source = (
            self.ctx.config["ENABLE_CRAWLER"]
            or self.ctx.rss_enabled
            or self.ctx.web_search_enabled
        )
        if not has_any_source:
            print("Trending lists, RSS, and web search are disabled; exiting")
            return False

        has_notification = self._has_notification_configured()
        if not self.ctx.config["ENABLE_NOTIFICATION"]:
            print("Notifications disabled (ENABLE_NOTIFICATION=False); crawling only")
        elif not has_notification:
            print("No notification channels configured; crawling only")
        else:
            print("Notifications enabled")

        mode_strategy = self._get_mode_strategy()
        print(f"Report mode: {self.report_mode}")
        print(f"Run mode: {mode_strategy['description']}")
        return True

    def _crawl_data(self) -> Tuple[Dict, Dict, List]:
        """执行数据爬取"""
        if not self.ctx.config["ENABLE_CRAWLER"]:
            print("[Trending lists] Collection disabled")
            return {}, {}, []
        ids = []
        domain_rules = {}
        for platform in self.ctx.platforms:
            if "name" in platform:
                ids.append((platform["id"], platform["name"]))
            else:
                ids.append(platform["id"])
            expected_domain = platform.get("expected_domain", "")
            if expected_domain:
                domain_rules[platform["id"]] = expected_domain

        print(
            f"Configured platforms: {[p.get('name', p['id']) for p in self.ctx.platforms]}"
        )
        print(f"Starting crawl; request interval: {self.request_interval} ms")
        Path("output").mkdir(parents=True, exist_ok=True)

        results, id_to_name, failed_ids = self.data_fetcher.crawl_websites(
            ids, self.request_interval, domain_rules=domain_rules
        )

        # 转换为 NewsData 格式并保存到存储后端
        crawl_time = self.ctx.format_time()
        crawl_date = self.ctx.format_date()
        news_data = convert_crawl_results_to_news_data(
            results, id_to_name, failed_ids, crawl_time, crawl_date
        )

        # 保存到存储后端（SQLite）
        if self.storage_manager.save_news_data(news_data):
            print(f"Data saved to storage backend: {self.storage_manager.backend_name}")

        # 保存 TXT 快照（如果启用）
        txt_file = self.storage_manager.save_txt_snapshot(news_data)
        if txt_file:
            print(f"TXT snapshot saved: {txt_file}")

        return results, id_to_name, failed_ids

    def _crawl_rss_data(self) -> Tuple[Optional[List[Dict]], Optional[List[Dict]], Optional[List[Dict]], set]:
        """
        执行 RSS 数据抓取

        Returns:
            (rss_items, rss_new_items, raw_rss_items, rss_new_urls) 元组：
            - rss_items: 统计条目列表（按模式处理，用于统计区块）
            - rss_new_items: 新增条目列表（用于新增区块）
            - raw_rss_items: 原始 RSS 条目列表（用于独立展示区）
            - rss_new_urls: 原始新增 RSS 条目的 URL 集合（用于 AI 模式 is_new 检测）
            如果未启用或失败返回 (None, None, None, set())
        """
        if not self.ctx.rss_enabled:
            return None, None, None, set()

        rss_feeds = self.ctx.rss_feeds
        if not rss_feeds:
            print("[RSS] No RSS feeds configured")
            return None, None, None, set()

        try:
            from trendradar.crawler.rss import RSSFetcher, RSSFeedConfig

            # 构建 RSS 源配置
            feeds = []
            for feed_config in rss_feeds:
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
                    max_items=feed_config.get("max_items", 50),
                    enabled=feed_config.get("enabled", True),
                    max_age_days=max_age_days,  # None=使用全局，0=禁用，>0=覆盖
                )
                if feed.id and feed.url and feed.enabled:
                    feeds.append(feed)

            if not feeds:
                print("[RSS] No RSS feeds enabled")
                return None, None, None, set()

            # 创建抓取器
            rss_config = self.ctx.rss_config
            # RSS 代理：优先使用 RSS 专属代理，否则使用爬虫默认代理
            rss_proxy_url = rss_config.get("PROXY_URL", "") or self.proxy_url or ""
            # 获取配置的时区
            timezone = self.ctx.config.get("TIMEZONE", DEFAULT_TIMEZONE)
            # 获取新鲜度过滤配置
            freshness_config = rss_config.get("FRESHNESS_FILTER", {})
            freshness_enabled = freshness_config.get("ENABLED", True)
            default_max_age_days = freshness_config.get("MAX_AGE_DAYS", 3)

            fetcher = RSSFetcher(
                feeds=feeds,
                request_interval=rss_config.get("REQUEST_INTERVAL", 2000),
                timeout=rss_config.get("TIMEOUT", 15),
                use_proxy=rss_config.get("USE_PROXY", False),
                proxy_url=rss_proxy_url,
                timezone=timezone,
                freshness_enabled=freshness_enabled,
                default_max_age_days=default_max_age_days,
                quality_config=rss_config.get("QUALITY"),
                decision_client=getattr(self.ctx, "jev_client", None),
            )

            # 抓取数据
            rss_data = fetcher.fetch_all()

            self._rss_source_total = len(feeds)
            self._rss_source_failed = len(rss_data.failed_ids)

            # 保存到存储后端
            if self.storage_manager.save_rss_data(rss_data):
                print(f"[RSS] Data saved to storage backend")

                # 处理 RSS 数据（按模式过滤）并返回用于合并推送
                return self._process_rss_data_by_mode(rss_data)
            else:
                print(f"[RSS] Data save failed")
                return None, None, None, set()

        except ImportError as e:
            print(f"[RSS] Missing dependency: {e}")
            print("[RSS] Install feedparser: pip install feedparser")
            return None, None, None, set()
        except Exception as e:
            print(f"[RSS] Crawl failed: {e}")
            return None, None, None, set()

    def _process_rss_data_by_mode(self, rss_data) -> Tuple[Optional[List[Dict]], Optional[List[Dict]], Optional[List[Dict]], set]:
        """
        按报告模式处理 RSS 数据，返回与热榜相同格式的统计结构

        三种模式：
        - daily: 当日汇总，统计=当天所有条目，新增=本次新增条目
        - current: 当前榜单，统计=当前榜单条目，新增=本次新增条目
        - incremental: 增量模式，统计=新增条目，新增=无

        Args:
            rss_data: 当前抓取的 RSSData 对象

        Returns:
            (rss_stats, rss_new_stats, raw_rss_items, rss_new_urls) 元组：
            - rss_stats: RSS 关键词统计列表（与热榜 stats 格式一致）
            - rss_new_stats: RSS 新增关键词统计列表（与热榜 stats 格式一致）
            - raw_rss_items: 原始 RSS 条目列表（用于独立展示区）
            - rss_new_urls: 原始新增 RSS 条目的 URL 集合（未经关键词过滤，用于 AI 模式 is_new 检测）
        """
        from trendradar.core.analyzer import count_rss_frequency

        # 从 display.regions.rss 统一控制 RSS 分析和展示
        rss_display_enabled = self.ctx.config.get("DISPLAY", {}).get("REGIONS", {}).get("RSS", True)

        # 加载关键词配置
        try:
            word_groups, filter_words, global_filters = self.ctx.load_frequency_words(self.frequency_file)
        except FileNotFoundError:
            word_groups, filter_words, global_filters = [], [], []

        timezone = self.ctx.timezone
        max_news_per_keyword = self.ctx.config.get("MAX_NEWS_PER_KEYWORD", 0)
        sort_by_position_first = self.ctx.config.get("SORT_BY_POSITION_FIRST", False)

        rss_stats = None
        rss_new_stats = None
        raw_rss_items = None  # 原始 RSS 条目列表（用于独立展示区）
        rss_new_urls = set()  # 原始新增 RSS URLs（未经关键词过滤）

        # 1. 首先获取原始条目（用于独立展示区，不受 display.regions.rss 影响）
        # 根据模式获取原始条目
        if self.report_mode == "incremental":
            new_items_dict = self.storage_manager.detect_new_rss_items(rss_data)
            if new_items_dict:
                raw_rss_items = self._convert_rss_items_to_list(new_items_dict, rss_data.id_to_name)
        elif self.report_mode == "current":
            latest_data = self.storage_manager.get_latest_rss_data(rss_data.date)
            if latest_data:
                raw_rss_items = self._convert_rss_items_to_list(latest_data.items, latest_data.id_to_name)
        else:  # daily
            all_data = self.storage_manager.get_rss_data(rss_data.date)
            if all_data:
                raw_rss_items = self._convert_rss_items_to_list(all_data.items, all_data.id_to_name)

        # 统计本模式的新鲜度过滤后条目数，不依赖展示开关或关键词匹配结果
        self._rss_total_count = len(raw_rss_items or [])

        # 如果 RSS 展示未启用，跳过关键词分析，只返回原始条目用于独立展示区
        if not rss_display_enabled:
            return None, None, raw_rss_items, rss_new_urls

        # 2. 获取新增条目（用于统计）
        new_items_dict = self.storage_manager.detect_new_rss_items(rss_data)
        new_items_list = None
        if new_items_dict:
            new_items_list = self._convert_rss_items_to_list(new_items_dict, rss_data.id_to_name)
            if new_items_list:
                print(f"[RSS] Detected {len(new_items_list)} new items")
                # 收集原始新增 URLs（未经关键词过滤，用于 AI 模式 is_new 检测）
                rss_new_urls = {item["url"] for item in new_items_list if item.get("url")}

        # 3. 根据模式获取统计条目
        if self.report_mode == "incremental":
            # 增量模式：统计条目就是新增条目
            if not new_items_list:
                print("[RSS] Incremental mode: no new RSS items")
                return None, None, raw_rss_items, rss_new_urls

            rss_stats, _ = count_rss_frequency(
                rss_items=new_items_list,
                word_groups=word_groups,
                filter_words=filter_words,
                global_filters=global_filters,
                new_items=new_items_list,  # 增量模式所有都是新增
                max_news_per_keyword=max_news_per_keyword,
                sort_by_position_first=sort_by_position_first,
                timezone=timezone,
                rank_threshold=self.rank_threshold,
                quiet=False,
            )
            if not rss_stats:
                print("[RSS] Incremental mode: no content matched the keywords")
                # 即使关键词匹配为空，也返回原始条目用于独立展示区
                return None, None, raw_rss_items, rss_new_urls

        elif self.report_mode == "current":
            # 当前榜单模式：统计=当前榜单所有条目
            # raw_rss_items 已在前面获取
            if not raw_rss_items:
                print("[RSS] Current ranking mode: no RSS data")
                return None, None, None, rss_new_urls

            rss_stats, _ = count_rss_frequency(
                rss_items=raw_rss_items,
                word_groups=word_groups,
                filter_words=filter_words,
                global_filters=global_filters,
                new_items=new_items_list,  # 标记新增
                max_news_per_keyword=max_news_per_keyword,
                sort_by_position_first=sort_by_position_first,
                timezone=timezone,
                rank_threshold=self.rank_threshold,
                quiet=False,
            )
            if not rss_stats:
                print("[RSS] Current ranking mode: no content matched the keywords")
                # 即使关键词匹配为空，也返回原始条目用于独立展示区
                return None, None, raw_rss_items, rss_new_urls

            # 生成新增统计
            if new_items_list:
                rss_new_stats, _ = count_rss_frequency(
                    rss_items=new_items_list,
                    word_groups=word_groups,
                    filter_words=filter_words,
                    global_filters=global_filters,
                    new_items=new_items_list,
                    max_news_per_keyword=max_news_per_keyword,
                    sort_by_position_first=sort_by_position_first,
                    timezone=timezone,
                    rank_threshold=self.rank_threshold,
                    quiet=True,
                )

        else:
            # daily 模式：统计=当天所有条目
            # raw_rss_items 已在前面获取
            if not raw_rss_items:
                print("[RSS] Daily summary mode: no RSS data")
                return None, None, None, rss_new_urls

            rss_stats, _ = count_rss_frequency(
                rss_items=raw_rss_items,
                word_groups=word_groups,
                filter_words=filter_words,
                global_filters=global_filters,
                new_items=new_items_list,  # 标记新增
                max_news_per_keyword=max_news_per_keyword,
                sort_by_position_first=sort_by_position_first,
                timezone=timezone,
                rank_threshold=self.rank_threshold,
                quiet=False,
            )
            if not rss_stats:
                print("[RSS] Daily summary mode: no content matched the keywords")
                # 即使关键词匹配为空，也返回原始条目用于独立展示区
                return None, None, raw_rss_items, rss_new_urls

            # 生成新增统计
            if new_items_list:
                rss_new_stats, _ = count_rss_frequency(
                    rss_items=new_items_list,
                    word_groups=word_groups,
                    filter_words=filter_words,
                    global_filters=global_filters,
                    new_items=new_items_list,
                    max_news_per_keyword=max_news_per_keyword,
                    sort_by_position_first=sort_by_position_first,
                    timezone=timezone,
                    rank_threshold=self.rank_threshold,
                    quiet=True,
                )

        return rss_stats, rss_new_stats, raw_rss_items, rss_new_urls

    def _convert_rss_items_to_list(self, items_dict: Dict, id_to_name: Dict) -> List[Dict]:
        """将 RSS 条目字典转换为列表格式，并应用新鲜度过滤（用于推送）"""
        rss_items = []
        filtered_count = 0
        filtered_details = []  # 用于 DEBUG 模式下的详细日志

        # 获取新鲜度过滤配置
        rss_config = self.ctx.rss_config
        freshness_config = rss_config.get("FRESHNESS_FILTER", {})
        freshness_enabled = freshness_config.get("ENABLED", True)
        default_max_age_days = freshness_config.get("MAX_AGE_DAYS", 3)
        timezone = self.ctx.config.get("TIMEZONE", DEFAULT_TIMEZONE)
        debug_mode = self.ctx.config.get("DEBUG", False)

        # 构建 feed_id -> max_age_days 的映射
        feed_max_age_map = {}
        for feed_cfg in self.ctx.rss_feeds:
            feed_id = feed_cfg.get("id", "")
            max_age = feed_cfg.get("max_age_days")
            if max_age is not None:
                try:
                    feed_max_age_map[feed_id] = int(max_age)
                except (ValueError, TypeError):
                    pass

        for feed_id, items in items_dict.items():
            # 确定此 feed 的 max_age_days
            max_days = feed_max_age_map.get(feed_id)
            if max_days is None:
                max_days = default_max_age_days

            for item in items:
                # 应用新鲜度过滤（仅在启用时）
                if freshness_enabled and max_days > 0:
                    if item.published_at and not is_within_days(item.published_at, max_days, timezone):
                        filtered_count += 1
                        # 记录详细信息用于 DEBUG 模式
                        if debug_mode:
                            days_old = calculate_days_old(item.published_at, timezone)
                            feed_name = id_to_name.get(feed_id, feed_id)
                            filtered_details.append({
                                "title": item.title[:50] + "..." if len(item.title) > 50 else item.title,
                                "feed": feed_name,
                                "days_old": days_old,
                                "max_days": max_days,
                            })
                        continue  # 跳过超过指定天数的文章

                rss_items.append({
                    "title": item.title,
                    "feed_id": feed_id,
                    "feed_name": id_to_name.get(feed_id, feed_id),
                    "url": item.url,
                    "published_at": item.published_at,
                    "summary": item.summary,
                    "author": item.author,
                })

        # 输出过滤统计
        if filtered_count > 0:
            print(f"[RSS] Freshness filter: skipped {filtered_count} articles older than the configured limit (retained in the database)")
            # DEBUG 模式下显示详细信息
            if debug_mode and filtered_details:
                print(f"[RSS] Filtered article details ({len(filtered_details)} articles):")
                for detail in filtered_details[:10]:  # 最多显示 10 条
                    days_str = f"{detail['days_old']:.1f}" if detail['days_old'] else "unknown"
                    print(f"  - [{days_str} days old] [{detail['feed']}] {detail['title']} (limit: {detail['max_days']} days)")
                if len(filtered_details) > 10:
                    print(f"  ... and {len(filtered_details) - 10} more filtered articles")

        return rss_items

    def _filter_rss_by_keywords(self, rss_items: List[Dict]) -> List[Dict]:
        """使用关键词文件过滤 RSS 条目"""
        try:
            word_groups, filter_words, global_filters = self.ctx.load_frequency_words(self.frequency_file)
            if word_groups or filter_words or global_filters:
                from trendradar.core.frequency import matches_word_groups
                filtered_items = []
                for item in rss_items:
                    title = item.get("title", "")
                    if matches_word_groups(title, word_groups, filter_words, global_filters):
                        filtered_items.append(item)

                original_count = len(rss_items)
                rss_items = filtered_items
                print(f"[RSS] Items remaining after keyword filtering: {len(rss_items)}/{original_count} items")

                if not rss_items:
                    print("[RSS] No content matched the keyword filter")
                    return []
        except FileNotFoundError:
            # 关键词文件不存在时跳过过滤
            pass
        return rss_items

    def _generate_rss_html_report(self, rss_items: list, feeds_info: dict) -> str:
        """生成 RSS HTML 报告"""
        try:
            from trendradar.report.rss_html import render_rss_html_content
            from pathlib import Path

            html_content = render_rss_html_content(
                rss_items=rss_items,
                total_count=len(rss_items),
                feeds_info=feeds_info,
                get_time_func=self.ctx.get_time,
            )

            # 保存 HTML 文件（扁平化结构：output/html/日期/）
            date_folder = self.ctx.format_date()
            time_filename = self.ctx.format_time()
            output_dir = Path("output") / "html" / date_folder
            output_dir.mkdir(parents=True, exist_ok=True)

            file_path = output_dir / f"rss_{time_filename}.html"
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(html_content)

            print(f"[RSS] HTML report generated: {file_path}")
            return str(file_path)

        except Exception as e:
            print(f"[RSS] Failed to generate HTML report: {e}")
            return None

    def _crawl_web_search_data(
        self, schedule: Optional[ResolvedSchedule] = None
    ) -> Tuple[Optional[List[Dict]], Optional[List[Dict]]]:
        """
        执行联网搜索数据采集与按模式整理

        Returns:
            (search_items, search_new_items) 元组，格式为按搜索主题分组的统计列表；
            如果未启用或无结果返回 (None, None)
        """
        if not self.ctx.web_search_enabled:
            return None, None

        ws_config = self.ctx.web_search_config
        dedup_days = ws_config.get("DEDUP_DAYS", 7)
        today_str = self.ctx.format_date()

        # 调度系统判断：决定本次是否发起新的联网搜索请求
        should_fetch_now = True
        if schedule is not None:
            effective_search = schedule.search if schedule.search is not None else schedule.collect
            if not effective_search:
                print("[Web search] Schedule disables new searches. Loading results already collected today.")
                should_fetch_now = False
            elif schedule.once_search and schedule.period_key:
                scheduler = self.ctx.create_scheduler()
                if scheduler.already_executed(schedule.period_key, "search", today_str):
                    print(
                        f"[Web search] Scheduled period {schedule.period_name or schedule.period_key} "
                        "already ran today. Skipping a repeat request."
                    )
                    should_fetch_now = False
                else:
                    print(
                        f"[Web search] Scheduled period {schedule.period_name or schedule.period_key} "
                        "is running its first search today."
                    )

        if not should_fetch_now:
            # 不发起新请求时，在 daily/current 模式下尝试读取当天已存结果用于汇总报告
            if self.report_mode == "incremental":
                return None, None
            cached_data = (
                self.storage_manager.get_latest_search_data(today_str)
                if self.report_mode == "current"
                else self.storage_manager.get_search_data(today_str)
            )
            if not cached_data:
                return None, None
            self._search_topic_total = len(cached_data.items)
            self._search_topic_failed = len(cached_data.failed_ids)
            return self._process_web_search_data_by_mode(cached_data, new_items_dict=None)

        try:
            from trendradar.crawler.search import load_search_queries, WebSearchFetcher

            queries_file = (
                (schedule.search_file if schedule and schedule.search_file else None)
                or self.search_file
                or ws_config.get("QUERIES_FILE")
                or None
            )
            topics, global_exclude_words, global_exclude_sites = load_search_queries(queries_file)
            if not topics:
                print("[Web search] No valid topics in the search query file")
                return None, None

            # 合并代理配置
            fetcher_ws_config = dict(ws_config)
            if not fetcher_ws_config.get("PROXY_URL") and self.proxy_url:
                fetcher_ws_config["PROXY_URL"] = self.proxy_url

            fetcher = WebSearchFetcher(
                web_search_config=fetcher_ws_config,
                router=self.ctx.get_ai_router(),
                topics=topics,
                global_exclude_words=global_exclude_words,
                global_exclude_sites=global_exclude_sites,
                ai_config=self.ctx.config.get("AI", {}),
                storage_manager=self.storage_manager,
                timezone=self.ctx.timezone,
            )

            search_data = fetcher.fetch_all()
            self._search_topic_total = len(topics)
            self._search_topic_failed = len(search_data.failed_ids)

            # 在保存前先基于历史库检测新增（支持跨天去重）
            new_items_dict = self.storage_manager.detect_new_search_items(
                search_data, dedup_days=dedup_days
            )

            if self.storage_manager.save_search_data(search_data):
                print("[Web search] Saved results to storage")

                # 记录时间段内已完成一次联网搜索
                if (
                    schedule
                    and schedule.once_search
                    and schedule.period_key
                    and len(search_data.failed_ids) < len(topics)
                ):
                    scheduler = self.ctx.create_scheduler()
                    scheduler.record_execution(schedule.period_key, "search", today_str)

                return self._process_web_search_data_by_mode(
                    search_data, new_items_dict=new_items_dict, topics_order=[t.id for t in topics]
                )
            else:
                print("[Web search] Could not save results")
                return None, None

        except FileNotFoundError as e:
            print(f"[Web search] Search query file missing: {e}")
            return None, None
        except Exception as e:
            print(f"[Web search] Search failed: {e}")
            if self.ctx.config.get("DEBUG", False):
                import traceback
                traceback.print_exc()
            return None, None

    def _process_web_search_data_by_mode(
        self,
        search_data,
        new_items_dict: Optional[Dict] = None,
        topics_order: Optional[List[str]] = None,
    ) -> Tuple[Optional[List[Dict]], Optional[List[Dict]]]:
        """按当前报告模式整理联网搜索结果为统一展示结构"""
        search_display_enabled = (
            self.ctx.config.get("DISPLAY", {}).get("REGIONS", {}).get("WEB_SEARCH", True)
        )
        ws_config = self.ctx.web_search_config
        global_max = ws_config.get("MAX_ITEMS_PER_TOPIC", 8)

        # 构建新增 URL 集合（按 topic_id）
        new_url_map: Dict[str, set] = {}
        if new_items_dict:
            for tid, items in new_items_dict.items():
                new_url_map[tid] = {it.url for it in items if it.url}

        # 根据报告模式确定主数据集合
        if self.report_mode == "incremental":
            if not new_items_dict:
                print("[Web search] No new results in incremental mode")
                self._search_total_count = 0
                return None, None
            base_items_dict = new_items_dict
            id_to_name = search_data.id_to_name
            id_to_query = search_data.id_to_query
            id_to_provider = search_data.id_to_provider
        elif self.report_mode == "current":
            latest_data = self.storage_manager.get_latest_search_data(search_data.date) or search_data
            base_items_dict = latest_data.items
            id_to_name = {**latest_data.id_to_name, **search_data.id_to_name}
            id_to_query = {**latest_data.id_to_query, **search_data.id_to_query}
            id_to_provider = {**latest_data.id_to_provider, **search_data.id_to_provider}
        else:  # daily
            all_data = self.storage_manager.get_search_data(search_data.date) or search_data
            base_items_dict = all_data.items
            id_to_name = {**all_data.id_to_name, **search_data.id_to_name}
            id_to_query = {**all_data.id_to_query, **search_data.id_to_query}
            id_to_provider = {**all_data.id_to_provider, **search_data.id_to_provider}

        self._search_total_count = sum(len(v) for v in base_items_dict.values())

        if not search_display_enabled:
            return None, None

        def _format_groups(items_map: Dict, mark_all_new: bool = False) -> List[Dict]:
            ordered_ids = []
            if topics_order:
                for tid in topics_order:
                    if tid in items_map:
                        ordered_ids.append(tid)
            for tid in items_map.keys():
                if tid not in ordered_ids:
                    ordered_ids.append(tid)

            groups: List[Dict] = []
            for tid in ordered_ids:
                raw_list = items_map.get(tid, [])
                if not raw_list:
                    continue
                # 按质量分和发布时间排序
                sorted_list = sorted(
                    raw_list,
                    key=lambda x: (x.score, x.published_at or ""),
                    reverse=True,
                )
                if global_max > 0 and self.report_mode == "daily":
                    # daily 模式合并全天多批结果时，也避免单个主题无限膨胀
                    sorted_list = sorted_list[:max(global_max, len(search_data.items.get(tid, [])))]

                titles = []
                topic_new_urls = new_url_map.get(tid, set())
                for it in sorted_list:
                    time_display = ""
                    if it.published_at:
                        time_display = format_iso_time_friendly(
                            it.published_at, self.ctx.timezone, include_date=True
                        )
                    titles.append({
                        "title": it.title,
                        "url": it.url,
                        "source_name": it.site_name or it.provider,
                        "site_icon": it.site_icon,
                        "time_display": time_display,
                        "published_at": it.published_at,
                        "snippet": it.snippet,
                        "summary": it.summary,
                        "content": it.content,
                        "score": it.score,
                        "raw_score": it.raw_score,
                        "authority": it.authority,
                        "provider": it.provider,
                        "is_new": True if mark_all_new else (it.url in topic_new_urls),
                    })

                if titles:
                    groups.append({
                        "topic_id": tid,
                        "word": id_to_name.get(tid, tid),
                        "query": id_to_query.get(tid, ""),
                        "provider": id_to_provider.get(tid, ws_config.get("PROVIDER", "deepseek")),
                        "count": len(titles),
                        "titles": titles,
                    })
            return groups

        search_stats = _format_groups(
            base_items_dict, mark_all_new=(self.report_mode == "incremental")
        )
        search_new_stats = None
        if self.report_mode != "incremental" and new_items_dict:
            search_new_stats = _format_groups(new_items_dict, mark_all_new=True) or None

        return (search_stats or None), search_new_stats

    def _execute_mode_strategy(
        self, mode_strategy: Dict, results: Dict, id_to_name: Dict, failed_ids: List,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        raw_rss_items: Optional[List[Dict]] = None,
        rss_new_urls: Optional[set] = None,
        search_items: Optional[List[Dict]] = None,
        search_new_items: Optional[List[Dict]] = None,
        schedule: Optional[ResolvedSchedule] = None,
    ) -> Optional[str]:
        """执行模式特定逻辑，支持热榜+RSS+联网搜索合并推送

        简化后的逻辑：
        - 每次运行都生成 HTML 报告（时间戳快照 + latest/{mode}.html + index.html）
        - 根据模式发送通知
        """
        # 调度系统（如外部已解析则复用，避免重复打印调度日志）
        if schedule is None:
            scheduler = self.ctx.create_scheduler()
            schedule = scheduler.resolve()
        self.ctx.schedule_period_key = schedule.period_key

        # 使用 schedule 决定的 report_mode 覆盖全局配置
        effective_mode = schedule.report_mode
        if effective_mode != self.report_mode:
            print(f"[Schedule] Report mode override: {self.report_mode} -> {effective_mode}")
        self.report_mode = effective_mode

        # 重新获取 mode_strategy，确保 report_type 与覆盖后的 report_mode 一致
        mode_strategy = self._get_mode_strategy()

        # 使用 schedule 决定的 frequency_file 覆盖默认值
        self.frequency_file = schedule.frequency_file

        # 使用 schedule 决定的筛选策略覆盖默认值
        self.filter_method = schedule.filter_method or self.ctx.filter_method

        # 使用 schedule 决定的 AI 筛选兴趣文件覆盖默认值
        self.interests_file = schedule.interests_file

        # 使用 schedule 决定的联网搜索任务文件覆盖默认值
        self.search_file = schedule.search_file

        # 如果调度器说既不采集也不搜索，则直接跳过
        if not schedule.collect and schedule.search is not True:
            print("[Schedule] Data collection disabled for the current period; skipping analysis")
            return None
        # 获取当前监控平台ID列表
        current_platform_ids = self.ctx.platform_ids if self.ctx.config["ENABLE_CRAWLER"] else []

        new_titles = self.ctx.detect_new_titles(current_platform_ids) if current_platform_ids else {}
        time_info = self.ctx.format_time()
        try:
            word_groups, filter_words, global_filters = self.ctx.load_frequency_words(self.frequency_file)
        except FileNotFoundError:
            if current_platform_ids:
                raise
            word_groups, filter_words, global_filters = [], [], []

        html_file = None
        stats = []
        ai_result = None
        title_info = None
        standalone_data = None

        # current 模式需要使用完整的历史数据
        if self.report_mode == "current":
            analysis_data = self._load_analysis_data() if current_platform_ids else None
            if analysis_data:
                (
                    all_results,
                    historical_id_to_name,
                    historical_title_info,
                    historical_new_titles,
                    _,
                    _,
                    _,
                ) = analysis_data

                print(
                    f"Current mode: using filtered historical data from platforms: {list(all_results.keys())}"
                )

                # 使用历史数据准备独立展示区数据（包含完整的 title_info）
                standalone_data = self._prepare_standalone_data(
                    all_results, historical_id_to_name, historical_title_info, raw_rss_items
                )

                stats, html_file, ai_result, rss_items, standalone_data, rss_new_items, search_items, search_new_items = self._run_analysis_pipeline(
                    all_results,
                    self.report_mode,
                    historical_title_info,
                    historical_new_titles,
                    word_groups,
                    filter_words,
                    historical_id_to_name,
                    failed_ids=failed_ids,
                    global_filters=global_filters,
                    rss_items=rss_items,
                    rss_new_items=rss_new_items,
                    search_items=search_items,
                    search_new_items=search_new_items,
                    standalone_data=standalone_data,
                    schedule=schedule,
                    rss_new_urls=rss_new_urls,
                )

                combined_id_to_name = {**historical_id_to_name, **id_to_name}
                new_titles = historical_new_titles
                id_to_name = combined_id_to_name
                title_info = historical_title_info
                results = all_results
            elif current_platform_ids and results:
                print("❌ Critical error: could not read the data file just saved")
                raise RuntimeError("Data consistency check failed: could not read the data immediately after saving")
            else:
                # 仅启用了 RSS / 联网搜索，无热榜数据
                title_info = {}
                standalone_data = self._prepare_standalone_data({}, {}, {}, raw_rss_items)
                stats, html_file, ai_result, rss_items, standalone_data, rss_new_items, search_items, search_new_items = self._run_analysis_pipeline(
                    {},
                    self.report_mode,
                    title_info,
                    {},
                    word_groups,
                    filter_words,
                    {},
                    failed_ids=failed_ids,
                    global_filters=global_filters,
                    rss_items=rss_items,
                    rss_new_items=rss_new_items,
                    search_items=search_items,
                    search_new_items=search_new_items,
                    standalone_data=standalone_data,
                    schedule=schedule,
                    rss_new_urls=rss_new_urls,
                )
        elif self.report_mode == "daily":
            # daily 模式：使用全天累计数据
            analysis_data = self._load_analysis_data() if current_platform_ids else None
            if analysis_data:
                (
                    all_results,
                    historical_id_to_name,
                    historical_title_info,
                    historical_new_titles,
                    _,
                    _,
                    _,
                ) = analysis_data

                # 使用历史数据准备独立展示区数据（包含完整的 title_info）
                standalone_data = self._prepare_standalone_data(
                    all_results, historical_id_to_name, historical_title_info, raw_rss_items
                )

                stats, html_file, ai_result, rss_items, standalone_data, rss_new_items, search_items, search_new_items = self._run_analysis_pipeline(
                    all_results,
                    self.report_mode,
                    historical_title_info,
                    historical_new_titles,
                    word_groups,
                    filter_words,
                    historical_id_to_name,
                    failed_ids=failed_ids,
                    global_filters=global_filters,
                    rss_items=rss_items,
                    rss_new_items=rss_new_items,
                    search_items=search_items,
                    search_new_items=search_new_items,
                    standalone_data=standalone_data,
                    schedule=schedule,
                    rss_new_urls=rss_new_urls,
                )

                combined_id_to_name = {**historical_id_to_name, **id_to_name}
                new_titles = historical_new_titles
                id_to_name = combined_id_to_name
                title_info = historical_title_info
                results = all_results
            else:
                # 没有历史数据时使用当前数据
                title_info = self._prepare_current_title_info(results, time_info)
                standalone_data = self._prepare_standalone_data(
                    results, id_to_name, title_info, raw_rss_items
                )
                stats, html_file, ai_result, rss_items, standalone_data, rss_new_items, search_items, search_new_items = self._run_analysis_pipeline(
                    results,
                    self.report_mode,
                    title_info,
                    new_titles,
                    word_groups,
                    filter_words,
                    id_to_name,
                    failed_ids=failed_ids,
                    global_filters=global_filters,
                    rss_items=rss_items,
                    rss_new_items=rss_new_items,
                    search_items=search_items,
                    search_new_items=search_new_items,
                    standalone_data=standalone_data,
                    schedule=schedule,
                    rss_new_urls=rss_new_urls,
                )
        else:
            # incremental 模式：只使用当前抓取的数据
            title_info = self._prepare_current_title_info(results, time_info)
            standalone_data = self._prepare_standalone_data(
                results, id_to_name, title_info, raw_rss_items
            )
            stats, html_file, ai_result, rss_items, standalone_data, rss_new_items, search_items, search_new_items = self._run_analysis_pipeline(
                results,
                self.report_mode,
                title_info,
                new_titles,
                word_groups,
                filter_words,
                id_to_name,
                failed_ids=failed_ids,
                global_filters=global_filters,
                rss_items=rss_items,
                rss_new_items=rss_new_items,
                search_items=search_items,
                search_new_items=search_new_items,
                standalone_data=standalone_data,
                schedule=schedule,
                rss_new_urls=rss_new_urls,
            )

        if html_file:
            print(f"HTML report generated: {html_file}")
            print(f"Latest report updated: output/html/latest/{self.report_mode}.html")

        # 发送通知
        if mode_strategy["should_send_notification"]:
            # standalone_data/rss/search 已在分析流水线中翻译，直接复用
            self._send_notification_if_needed(
                stats,
                mode_strategy["report_type"],
                self.report_mode,
                failed_ids=failed_ids,
                new_titles=new_titles,
                id_to_name=id_to_name,
                html_file_path=html_file,
                rss_items=rss_items,
                rss_new_items=rss_new_items,
                search_items=search_items,
                search_new_items=search_new_items,
                standalone_data=standalone_data,
                ai_result=ai_result,
                current_results=results,
                schedule=schedule,
            )

        # 打开浏览器（仅在非容器环境）
        if self._should_open_browser() and html_file:
            file_url = "file://" + str(Path(html_file).resolve())
            print(f"Opening HTML report: {file_url}")
            webbrowser.open(file_url)
        elif self.is_docker_container and html_file:
            print(f"HTML report generated (Docker): {html_file}")

        return html_file

    def run(self) -> None:
        """执行分析流程"""
        try:
            if not self._initialize_and_check_config():
                return

            # 提前解析调度状态，使报告模式和搜索调度开关在采集阶段即可生效
            scheduler = self.ctx.create_scheduler()
            schedule = scheduler.resolve()
            self.ctx.schedule_period_key = schedule.period_key
            if schedule.report_mode != self.report_mode:
                print(f"[Schedule] Report mode override: {self.report_mode} -> {schedule.report_mode}")
                self.report_mode = schedule.report_mode
            self.frequency_file = schedule.frequency_file
            self.search_file = schedule.search_file

            mode_strategy = self._get_mode_strategy()

            # 如果调度器规定既不采集也不搜索，直接退出
            if not schedule.collect and schedule.search is not True:
                print("[Schedule] Collection and web search are disabled for the current period. Skipping this run.")
                return

            # 1. 抓取热榜数据（如启用且调度允许采集）
            if schedule.collect:
                results, id_to_name, failed_ids = self._crawl_data()
            else:
                results, id_to_name, failed_ids = {}, {}, []

            # 2. 抓取 RSS 数据（如启用且调度允许采集）
            if schedule.collect:
                rss_items, rss_new_items, raw_rss_items, rss_new_urls = self._crawl_rss_data()
            else:
                rss_items, rss_new_items, raw_rss_items, rss_new_urls = None, None, None, set()

            # 3. 抓取联网搜索数据（如启用，支持独立于热榜/RSS 的调度控制）
            search_items, search_new_items = self._crawl_web_search_data(schedule=schedule)

            # 4. 执行模式策略，传递三大数据源进行统一分析、报告生成与合并推送
            self._execute_mode_strategy(
                mode_strategy, results, id_to_name, failed_ids,
                rss_items=rss_items, rss_new_items=rss_new_items,
                raw_rss_items=raw_rss_items, rss_new_urls=rss_new_urls,
                search_items=search_items, search_new_items=search_new_items,
                schedule=schedule,
            )

        except Exception as e:
            print(f"Analysis pipeline failed: {e}")
            if self.ctx.config.get("DEBUG", False):
                raise
        finally:
            # 清理资源（包括过期数据清理和数据库连接关闭）
            self.ctx.cleanup()


def main():
    """主程序入口"""
    parser = argparse.ArgumentParser(
        description="TrendRadar - Trending news aggregation and analysis",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Schedule commands:
  --show-schedule        Show the current schedule (periods and enabled actions)
Diagnostics:
  --doctor               Check the environment and configuration
  --test-notification    Send a test notification to configured channels

Examples:
  python -m trendradar                    # Run normally
  python -m trendradar --show-schedule    # Inspect the current schedule
  python -m trendradar --doctor           # Run diagnostics
  python -m trendradar --test-notification # Test notification connectivity
"""
    )
    parser.add_argument("--show-schedule", action="store_true", help="Show the current schedule")
    parser.add_argument("--doctor", action="store_true", help="Check the environment and configuration")
    parser.add_argument("--test-notification", action="store_true", help="Send a test notification to configured channels")

    args = parser.parse_args()

    debug_mode = False
    try:
        if args.doctor:
            ok = run_doctor()
            if not ok:
                raise SystemExit(1)
            return

        config = load_config()

        if args.show_schedule:
            handle_status_commands(config)
            return

        if args.test_notification:
            ok = run_test_notification(config)
            if not ok:
                raise SystemExit(1)
            return

        version_url = config.get("VERSION_CHECK_URL", "")
        configs_version_url = config.get("CONFIGS_VERSION_CHECK_URL", "")

        need_update = False
        remote_version = None
        if version_url:
            need_update, remote_version = check_all_versions(version_url, configs_version_url)

        analyzer = NewsAnalyzer(config=config)

        if analyzer.is_github_actions and need_update and remote_version:
            analyzer.update_info = {
                "current_version": __version__,
                "remote_version": remote_version,
            }

        debug_mode = analyzer.ctx.config.get("DEBUG", False)
        analyzer.run()
    except FileNotFoundError as e:
        print(f"❌ Configuration file error: {e}")
        print("\nEnsure the following files exist:")
        print("  • config/config.yaml")
        print("  • config/frequency_words.txt")
        print("\nSee the project documentation for configuration instructions")
    except Exception as e:
        print(f"❌ Application error: {e}")
        if debug_mode:
            raise


if __name__ == "__main__":
    main()
