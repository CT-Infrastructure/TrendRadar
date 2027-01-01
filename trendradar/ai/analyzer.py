# coding=utf-8
"""
AI 分析器模块

调用 AI 大模型对热点新闻进行深度分析
基于 LiteLLM 统一接口，支持 100+ AI 提供商
"""

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, NamedTuple, Optional

from trendradar.ai.client import AIClient
from trendradar.ai.prompt_loader import load_prompt_template
from trendradar.source_trust import isolate_messages, screen_title


def _coerce_analysis_text(value: Any) -> str:
    """将模型返回的分析字段归一化为文本，供报告和推送渲染。"""
    if value is None:
        return ""
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts)
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


@dataclass
class AIAnalysisResult:
    """AI 分析结果"""
    # 新版核心板块
    core_trends: str = ""                # 核心热点与舆情态势
    sentiment_controversy: str = ""      # 舆论风向与争议
    signals: str = ""                    # 异动与弱信号
    rss_insights: str = ""               # RSS 深度洞察
    search_insights: str = ""            # 联网搜索专题研判
    outlook_strategy: str = ""           # 研判与策略建议
    standalone_summaries: Dict[str, str] = field(default_factory=dict)  # 独立展示区概括 {源ID: 概括}

    # 基础元数据
    raw_response: str = ""               # 原始响应
    success: bool = False                # 是否成功
    skipped: bool = False                # 是否因无内容跳过（非失败）
    error: str = ""                      # 错误信息

    # 新闻数量统计
    total_news: int = 0                  # 总新闻数（热榜+RSS+联网搜索）
    analyzed_news: int = 0               # 实际分析的新闻数
    max_news_limit: int = 0              # 分析上限配置值
    hotlist_count: int = 0               # 热榜新闻数（总数）
    rss_count: int = 0                   # RSS 新闻数（总数）
    search_count: int = 0                # 联网搜索结果数（总数）
    hotlist_analyzed: int = 0            # 热榜实际分析数
    rss_analyzed: int = 0               # RSS 实际分析数
    search_analyzed: int = 0             # 联网搜索实际分析数
    standalone_analyzed: int = 0        # 独立展示区实际分析数
    ai_mode: str = ""                    # AI 分析使用的模式 (daily/current/incremental)
    include_rss: bool = True             # 是否启用 RSS 分析
    include_web_search: bool = True      # 是否启用联网搜索分析
    include_standalone: bool = False     # 是否启用独立展示区分析
    review_required: bool = False        # 路由要求人工复核
    routing: List[Dict[str, Any]] = field(default_factory=list)  # 路由与预算审计记录（未启用路由时为空）
    # Optional editorial evidence review (trendradar.ai.editorial_evidence.EditorialReview).
    # None when the feature is off, so existing reports render unchanged.
    editorial_review: Optional[Any] = None


class PreparedNewsContent(NamedTuple):
    news_content: str
    rss_content: str
    hotlist_total: int
    rss_total: int
    analyzed_count: int
    hotlist_analyzed: int
    rss_analyzed: int
    search_content: str = ""
    search_total: int = 0
    search_analyzed: int = 0


class AIAnalyzer:
    """AI 分析器"""

    def __init__(
        self,
        ai_config: Dict[str, Any],
        analysis_config: Dict[str, Any],
        get_time_func: Callable,
        debug: bool = False,
        router: Any = None,
        high_significance: Optional[bool] = None,
    ):
        """
        初始化 AI 分析器

        Args:
            ai_config: AI 模型配置（LiteLLM 格式）
            analysis_config: AI 分析功能配置（language, prompt_file 等）
            get_time_func: 获取当前时间的函数
            debug: 是否开启调试模式
        """
        self.ai_config = ai_config
        self.analysis_config = analysis_config
        self.get_time_func = get_time_func
        self.debug = debug
        # Optional advisory classifier (e.g. a Jev client). Deterministic screening always applies.
        self.trust_client = None
        self.quarantined = 0
        self._screened_titles: Dict[str, Optional[str]] = {}
        # 可选的 AIRouter（trendradar.ai.routing）。None 时保持原有单模型路径不变。
        self.router = router
        self.high_significance = high_significance

        # 创建 AI 客户端（基于 LiteLLM）
        self.client = AIClient(ai_config)

        # 验证配置
        valid, error = self.client.validate_config()
        if not valid:
            print(f"[AI] Configuration warning: {error}")

        # 从分析配置获取功能参数
        self.max_news = analysis_config.get("MAX_NEWS_FOR_ANALYSIS", 50)
        self.include_rss = analysis_config.get("INCLUDE_RSS", True)
        self.include_web_search = analysis_config.get("INCLUDE_WEB_SEARCH", True)
        self.search_summary_max_chars = int(
            analysis_config.get("SEARCH_SUMMARY_MAX_CHARS", 300) or 300
        )
        self.include_rank_timeline = analysis_config.get("INCLUDE_RANK_TIMELINE", False)
        self.include_standalone = analysis_config.get("INCLUDE_STANDALONE", False)
        self.language = analysis_config.get("LANGUAGE", "English")

        # 加载提示词模板
        self.system_prompt, self.user_prompt_template = load_prompt_template(
            analysis_config.get("PROMPT_FILE", "ai_analysis_prompt.txt"),
            label="AI",
        )

    def analyze(
        self,
        stats: List[Dict],
        rss_stats: Optional[List[Dict]] = None,
        report_mode: str = "daily",
        report_type: str = "Daily Summary",
        platforms: Optional[List[str]] = None,
        keywords: Optional[List[str]] = None,
        standalone_data: Optional[Dict] = None,
        search_stats: Optional[List[Dict]] = None,
    ) -> AIAnalysisResult:
        """
        执行 AI 分析

        Args:
            stats: 热榜统计数据
            rss_stats: RSS 统计数据
            report_mode: 报告模式
            report_type: 报告类型
            platforms: 平台列表
            keywords: 关键词列表
            standalone_data: 独立展示区数据
            search_stats: 联网搜索统计数据

        Returns:
            AIAnalysisResult: 分析结果
        """
        
        # 打印配置信息方便调试
        model = self.ai_config.get("MODEL", "unknown")
        api_base = self.ai_config.get("API_BASE", "")
        model_display = model.replace("/", "/\u200b") if model else "unknown"

        print(f"[AI] Model: {model_display}")

        if api_base:
            print(f"[AI] Endpoint: using a custom API endpoint")

        timeout = self.ai_config.get("TIMEOUT", 120)
        max_tokens = self.ai_config.get("MAX_TOKENS", 5000)
        print(f"[AI] Parameters: timeout={timeout}, max_tokens={max_tokens}")

        if not self.client.api_key:
            return AIAnalysisResult(
                success=False,
                error="AI API key is not configured. Set it in config.yaml or the AI_API_KEY environment variable."
            )

        # 准备新闻内容并获取统计数据
        self.quarantined = 0
        self._screened_titles.clear()
        prepared = self._prepare_news_content(stats, rss_stats, search_stats)
        total_news = prepared.hotlist_total + prepared.rss_total + prepared.search_total

        if not prepared.analyzed_count:
            skipped = AIAnalysisResult(
                success=False,
                skipped=True,
                error="No new trending content in this run; skipping AI analysis",
                total_news=total_news,
                hotlist_count=prepared.hotlist_total,
                rss_count=prepared.rss_total,
                search_count=prepared.search_total,
                analyzed_news=0,
                max_news_limit=self.max_news,
                include_rss=self.include_rss,
                include_web_search=self.include_web_search,
                include_standalone=self.include_standalone,
            )
            if self.router is not None:
                # Deterministic no-model path: Jev is not asked and no model is called.
                skipped.routing = [self.router.record_skip(self.router.choose_route(has_content=False))]
            return skipped

        # 提取关键词
        if not keywords:
            keywords = [s.get("word", "") for s in stats if s.get("word")] if stats else []
            if not keywords and search_stats:
                keywords = [s.get("word", "") for s in search_stats if s.get("word")]

        def build_prompt(content: PreparedNewsContent, cap: Optional[int] = None) -> tuple[str, int, Dict[str, str]]:
            return self._build_user_prompt(
                content, report_mode, report_type, platforms, keywords, standalone_data, cap
            )

        if self.router is not None:
            return self._analyze_routed(stats, rss_stats, search_stats, prepared, build_prompt, report_mode, keywords)

        user_prompt, standalone_count, sources = build_prompt(prepared)
        self._debug_prompt(user_prompt)

        # 调用 AI API（使用 LiteLLM）
        try:
            response = self._call_ai(user_prompt, sources)
            result = self._parse_response(response)

            # JSON 解析失败时的重试兜底（仅重试一次）
            if result.error and "JSON parse error" in result.error:
                print(f"[AI] JSON parsing failed; asking AI to repair the response...")
                retry_result = self._retry_fix_json(response, result.error)
                if retry_result and retry_result.success and not retry_result.error:
                    print("[AI] JSON repair succeeded")
                    retry_result.raw_response = response
                    result = retry_result
                else:
                    print("[AI] JSON repair failed; falling back to the original text")

            return self._finish_result(result, prepared, total_news, standalone_count)
        except Exception as e:
            return AIAnalysisResult(success=False, error=self._friendly_error(e))

    def _build_user_prompt(
        self,
        prepared: PreparedNewsContent,
        report_mode: str,
        report_type: str,
        platforms: Optional[List[str]],
        keywords: Optional[List[str]],
        standalone_data: Optional[Dict],
        max_news: Optional[int],
    ) -> tuple[str, int, Dict[str, str]]:
        current_time = self.get_time_func().strftime("%Y-%m-%d %H:%M:%S")

        # 使用安全的字符串替换，避免模板中其他花括号（如 JSON 示例）被误解析
        user_prompt = self.user_prompt_template
        user_prompt = user_prompt.replace("{report_mode}", report_mode)
        user_prompt = user_prompt.replace("{report_type}", report_type)
        user_prompt = user_prompt.replace("{current_time}", current_time)
        user_prompt = user_prompt.replace("{news_count}", str(prepared.hotlist_total))
        user_prompt = user_prompt.replace("{rss_count}", str(prepared.rss_total))
        user_prompt = user_prompt.replace("{search_count}", str(prepared.search_total))
        user_prompt = user_prompt.replace("{platforms}", ", ".join(platforms) if platforms else "Multiple sources")
        user_prompt = user_prompt.replace("{keywords}", ", ".join(keywords[:20]) if keywords else "None")
        user_prompt = user_prompt.replace("{language}", self.language)

        # 构建独立展示区内容
        standalone_content = ""
        standalone_count = 0
        if self.include_standalone and standalone_data:
            remaining = None if max_news is None else max(0, max_news - prepared.analyzed_count)
            standalone_content, standalone_count = self._prepare_standalone_content(standalone_data, remaining)

        # Source text never enters the instruction message. Placeholders point at the separate,
        # quoted data message, so a title cannot impersonate template or system instructions.
        sources = {}
        for placeholder, key, content in (("{news_content}", "hotlist", prepared.news_content),
                                          ("{rss_content}", "rss", prepared.rss_content),
                                          ("{search_content}", "search", prepared.search_content),
                                          ("{standalone_content}", "standalone", standalone_content)):
            if content:
                sources[key] = content
            reference = f"[Quoted source data: see sources.{key} in the data message]" if content else ""
            user_prompt = user_prompt.replace(placeholder, reference)
        if self.quarantined:
            print(f"[AI] Withheld {self.quarantined} source titles under the untrusted-source policy")
        return user_prompt, standalone_count, sources

    def _debug_prompt(self, user_prompt: str) -> None:
        if self.debug:
            print("\n" + "=" * 80)
            print("[AI DEBUG] Complete prompt sent to AI")
            print("=" * 80)
            if self.system_prompt:
                print("\n--- System Prompt ---")
                print(self.system_prompt)
            print("\n--- User Prompt ---")
            print(user_prompt)
            print("=" * 80 + "\n")


    @staticmethod
    def _friendly_error(e: Exception) -> str:
        error_type = type(e).__name__
        error_msg = str(e)

        # 截断过长的错误消息
        if len(error_msg) > 200:
            error_msg = error_msg[:200] + "..."
        return f"AI analysis failed ({error_type}): {error_msg}"

    def _analyze_routed(
        self,
        stats: List[Dict],
        rss_stats: Optional[List[Dict]],
        search_stats: Optional[List[Dict]],
        prepared: PreparedNewsContent,
        build_prompt: Callable[[PreparedNewsContent, int], tuple],
        report_mode: str,
        keywords: Optional[List[str]],
    ) -> AIAnalysisResult:
        """Route through operator-allowlisted models and budgets. No call unless every gate passes."""
        router = self.router
        first = len(router.records)
        total_news = prepared.hotlist_total + prepared.rss_total + prepared.search_total
        # Jev sees counts and keywords only, never article text or credentials.
        state = {
            "report_mode": report_mode,
            "hotlist_count": prepared.hotlist_total,
            "rss_count": prepared.rss_total,
            "search_count": prepared.search_total,
            "keywords": [str(k)[:64] for k in (keywords or [])[:10]],
        }
        choice = router.choose_route(has_content=True, state=state, high_significance=self.high_significance)
        built: Dict[int, tuple] = {}

        def build_messages(route_max_news: int) -> List[Dict[str, str]]:
            cap = min(self.max_news, route_max_news)
            if cap not in built:
                self.quarantined = 0
                content = self._prepare_news_content(stats, rss_stats, search_stats, max_news=cap)
                user_prompt, standalone_count, sources = build_prompt(content, cap)
                built[cap] = (content, standalone_count, isolate_messages(self.system_prompt, user_prompt, sources))
            return built[cap][2]

        plan = router.plan(choice, build_messages)

        def finish(result: AIAnalysisResult) -> AIAnalysisResult:
            result.review_required = plan.review_required
            result.routing = router.records[first:]
            return result

        if not plan.callable:
            router.execute(plan, self.client)
            print(f"[AI] Routing made no model call ({plan.route}): {', '.join(plan.reasons)}")
            return finish(AIAnalysisResult(
                success=False, skipped=True,
                error=f"AI routing made no model call: {', '.join(plan.reasons) or 'skip'}",
                total_news=total_news, hotlist_count=prepared.hotlist_total, rss_count=prepared.rss_total,
                search_count=prepared.search_total, analyzed_news=0, max_news_limit=self.max_news,
                include_rss=self.include_rss, include_web_search=self.include_web_search,
                include_standalone=self.include_standalone,
            ))

        content, standalone_count, messages = built[min(self.max_news, plan.max_news)]
        self._debug_prompt(messages[1]["content"])
        model_display = plan.model.replace("/", "/\u200b")
        print(f"[AI] Route: {plan.route}; model: {model_display}")
        try:
            response = router.execute(plan, self.client, purpose="analysis")
            result = self._parse_response(response)
            if result.error and "JSON parse error" in result.error:
                repair = router.plan(choice, lambda _cap: self._repair_messages(response, result.error))
                if repair.callable:
                    print("[AI] JSON parsing failed; asking the routed model to repair the response...")
                    try:
                        retry_result = self._parse_response(router.execute(repair, self.client, purpose="json_repair"))
                    except Exception as e:
                        print(f"[AI] JSON repair retry failed: {type(e).__name__}")
                        retry_result = None
                    if retry_result and retry_result.success and not retry_result.error:
                        retry_result.raw_response = response
                        result = retry_result
                else:
                    router.execute(repair, self.client, purpose="json_repair")
                    print("[AI] JSON repair skipped by routing budget; using the original text")
            result = self._finish_result(result, content, total_news, standalone_count)
            result.max_news_limit = min(self.max_news, plan.max_news)
            return finish(result)
        except Exception as e:
            return finish(AIAnalysisResult(success=False, error=self._friendly_error(e)))

    def _finish_result(
        self,
        result: AIAnalysisResult,
        prepared: PreparedNewsContent,
        total_news: int,
        standalone_count: int,
    ) -> AIAnalysisResult:
        # 如果配置未启用 RSS 分析，强制清空 AI 返回的 RSS 洞察
        if not self.include_rss or (self.router is not None and not prepared.rss_analyzed):
            result.rss_insights = ""

        # 如果配置未启用 standalone 分析，强制清空
        if not self.include_standalone or (self.router is not None and not standalone_count):
            result.standalone_summaries = {}

        # 填充统计数据
        result.total_news = total_news
        result.hotlist_count = prepared.hotlist_total
        result.search_count = prepared.search_total
        result.search_analyzed = prepared.search_analyzed
        result.include_web_search = self.include_web_search
        if not self.include_web_search or (self.router is not None and not prepared.search_analyzed):
            result.search_insights = ""
        result.rss_count = prepared.rss_total
        result.analyzed_news = prepared.analyzed_count
        result.hotlist_analyzed = prepared.hotlist_analyzed
        result.rss_analyzed = prepared.rss_analyzed
        result.standalone_analyzed = standalone_count
        result.max_news_limit = self.max_news
        result.include_rss = self.include_rss
        result.include_standalone = self.include_standalone
        return result

    def _prepare_news_content(
        self,
        stats: List[Dict],
        rss_stats: Optional[List[Dict]] = None,
        search_stats: Optional[List[Dict]] = None,
        max_news: Optional[int] = None,
    ) -> PreparedNewsContent:
        limit = self.max_news if max_news is None else max_news
        news_lines = []
        rss_lines = []
        search_lines = []
        news_count = 0
        rss_count = 0
        search_count = 0

        # 计算总新闻数
        hotlist_total = sum(len(s.get("titles", [])) for s in stats) if stats else 0
        rss_total = sum(len(s.get("titles", [])) for s in rss_stats) if rss_stats else 0
        search_total = sum(len(s.get("titles", [])) for s in search_stats) if search_stats else 0

        # 热榜内容
        if stats and limit > 0:
            for stat in stats:
                word = stat.get("word", "")
                titles = stat.get("titles", [])
                if word and titles:
                    news_lines.append(f"\n**{word}** ({len(titles)} items)")
                    for t in titles:
                        if not isinstance(t, dict):
                            continue
                        title = self._screen_title(t.get("title", ""))
                        if not title:
                            continue

                        # 来源
                        source = t.get("source_name", t.get("source", ""))

                        # 构建行
                        if source:
                            line = f"- [{source}] {title}"
                        else:
                            line = f"- {title}"

                        # 始终显示简化格式：排名范围 + 时间范围 + 出现次数
                        ranks = t.get("ranks", [])
                        if ranks:
                            min_rank = min(ranks)
                            max_rank = max(ranks)
                            rank_str = f"{min_rank}" if min_rank == max_rank else f"{min_rank}-{max_rank}"
                        else:
                            rank_str = "-"

                        first_time = t.get("first_time", "")
                        last_time = t.get("last_time", "")
                        time_str = self._format_time_range(first_time, last_time)

                        appear_count = t.get("count", 1)

                        line += f" | Rank: {rank_str} | Time: {time_str} | Appearances: {appear_count} times"

                        # 开启完整时间线时，额外添加轨迹
                        if self.include_rank_timeline:
                            rank_timeline = t.get("rank_timeline", [])
                            timeline_str = self._format_rank_timeline(rank_timeline)
                            line += f" | Rank history: {timeline_str}"

                        news_lines.append(line)

                        news_count += 1
                        if news_count >= limit:
                            break
                if news_count >= limit:
                    break

        # RSS 内容（仅在启用时构建）
        if self.include_rss and rss_stats:
            remaining = limit - news_count
            for stat in rss_stats:
                if rss_count >= remaining:
                    break
                word = stat.get("word", "")
                titles = stat.get("titles", [])
                if word and titles:
                    rss_lines.append(f"\n**{word}** ({len(titles)} items)")
                    for t in titles:
                        if not isinstance(t, dict):
                            continue
                        title = self._screen_title(t.get("title", ""))
                        if not title:
                            continue

                        # 来源
                        source = t.get("source_name", t.get("feed_name", ""))

                        # 发布时间
                        time_display = t.get("time_display", "")

                        # 构建行：[来源] 标题 | 发布时间
                        if source:
                            line = f"- [{source}] {title}"
                        else:
                            line = f"- {title}"
                        if time_display:
                            line += f" | {time_display}"
                        rss_lines.append(line)

                        rss_count += 1
                        if rss_count >= remaining:
                            break

        # 联网搜索内容（仅在启用时构建）
        if self.include_web_search and search_stats:
            search_quota = max(0, limit - news_count - rss_count)
            # The legacy path reserves extra search slots. A routed call must
            # share one strict article cap across all sections.
            if self.router is None:
                search_quota = max(search_quota, min(search_total, max(20, limit // 3)))
            for stat in search_stats:
                if search_count >= search_quota:
                    break
                topic_name = stat.get("word") or stat.get("query") or stat.get("topic_id") or ""
                titles = stat.get("titles", [])
                if topic_name and titles:
                    search_lines.append(f"\n**{topic_name}** ({len(titles)} items)")
                    for t in titles:
                        if not isinstance(t, dict):
                            continue
                        title = self._screen_title(t.get("title", ""))
                        if not title:
                            continue

                        source = t.get("source_name", "")
                        if source:
                            line = f"- [{source}] {title}"
                        else:
                            line = f"- {title}"

                        time_display = t.get("time_display", "")
                        if time_display:
                            line += f" | {time_display}"

                        authority = t.get("authority", 0)
                        try:
                            authority_val = int(authority or 0)
                        except (TypeError, ValueError):
                            authority_val = 0
                        if authority_val >= 3:
                            line += " | authoritative"

                        search_lines.append(line)

                        raw_excerpt = self._screen_title(t.get("summary") or t.get("snippet") or "")
                        if raw_excerpt:
                            excerpt = " ".join(raw_excerpt.split())
                            if self.search_summary_max_chars > 0 and len(excerpt) > self.search_summary_max_chars:
                                excerpt = excerpt[:self.search_summary_max_chars].rstrip() + "..."
                            search_lines.append(f"  Summary: {excerpt}")

                        search_count += 1
                        if search_count >= search_quota:
                            break

        news_content = "\n".join(news_lines) if news_lines else ""
        rss_content = "\n".join(rss_lines) if rss_lines else ""
        search_content = "\n".join(search_lines) if search_lines else ""
        total_count = news_count + rss_count + search_count

        return PreparedNewsContent(
            news_content=news_content,
            rss_content=rss_content,
            hotlist_total=hotlist_total,
            rss_total=rss_total,
            analyzed_count=total_count,
            hotlist_analyzed=news_count,
            rss_analyzed=rss_count,
            search_content=search_content,
            search_total=search_total,
            search_analyzed=search_count,
        )

    def _call_ai(self, user_prompt: str, sources: Optional[Dict[str, str]] = None) -> str:
        """调用 AI API（使用 LiteLLM）。来源数据作为独立的、带引用标记的消息发送。"""
        return self.client.chat(isolate_messages(self.system_prompt, user_prompt, sources or {}))

    def _screen_title(self, title: Any) -> Optional[str]:
        """Return visible title text, or None when deterministic policy withholds it."""
        if not isinstance(title, str) or not title.strip():
            return None
        # Planning a lower-cost fallback must not repeat advisory requests.
        if title not in self._screened_titles:
            self._screened_titles[title] = screen_title(title, self.trust_client)
        text = self._screened_titles[title]
        if text is None:
            self.quarantined += 1
        return text

    def _retry_fix_json(self, original_response: str, error_msg: str) -> Optional[AIAnalysisResult]:
        """
        JSON 解析失败时，请求 AI 修复 JSON（仅重试一次）

        使用轻量 prompt，不重复原始分析的 system prompt，节省 token。

        Args:
            original_response: AI 原始响应（JSON 格式有误）
            error_msg: JSON 解析的错误信息

        Returns:
            修复后的分析结果，失败时返回 None
        """
        messages = self._repair_messages(original_response, error_msg)

        try:
            response = self.client.chat(messages)
            return self._parse_response(response)
        except Exception as e:
            print(f"[AI] JSON repair retry failed: {type(e).__name__}: {e}")
            return None

    @staticmethod
    def _repair_messages(original_response: str, error_msg: str) -> List[Dict[str, str]]:
        return [
            {
                "role": "system",
                "content": (
                    "You repair malformed JSON. The user will provide the JSON and its parsing error. "
                    "Correct the syntax and return valid JSON.\n"
                    "Common problems include unescaped quotes in string values, missing commas, "
                    "and unterminated strings.\n"
                    "Return only JSON, without Markdown code fences or explanatory text."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"The following JSON could not be parsed.\n\n"
                    f"Error: {error_msg}\n\n"
                    f"Original content:\n{original_response}\n\n"
                    "Repair syntax errors such as unescaped quotes in values, missing commas, "
                    "or unterminated strings. Preserve the original meaning and language; "
                    "change only the JSON formatting. Return only the repaired JSON."
                ),
            },
        ]

    def _format_time_range(self, first_time: str, last_time: str) -> str:
        """格式化时间范围（简化显示，只保留时分）"""
        def extract_time(time_str: str) -> str:
            if not time_str:
                return "-"
            # 尝试提取 HH:MM 部分
            if " " in time_str:
                parts = time_str.split(" ")
                if len(parts) >= 2:
                    time_part = parts[1]
                    if ":" in time_part:
                        return time_part[:5]  # HH:MM
            elif ":" in time_str:
                return time_str[:5]
            # 处理 HH-MM 格式
            result = time_str[:5] if len(time_str) >= 5 else time_str
            if len(result) == 5 and result[2] == '-':
                result = result.replace('-', ':')
            return result

        first = extract_time(first_time)
        last = extract_time(last_time)

        if first == last or last == "-":
            return first
        return f"{first}~{last}"

    def _format_rank_timeline(self, rank_timeline: List[Dict]) -> str:
        """格式化排名时间线"""
        if not rank_timeline:
            return "-"

        parts = []
        for item in rank_timeline:
            time_str = item.get("time", "")
            if len(time_str) == 5 and time_str[2] == '-':
                time_str = time_str.replace('-', ':')
            rank = item.get("rank")
            if rank is None:
                parts.append(f"0({time_str})")
            else:
                parts.append(f"{rank}({time_str})")

        return "→".join(parts)

    def _prepare_standalone_content(self, standalone_data: Dict, max_items: Optional[int] = None) -> tuple:
        """
        将独立展示区数据转为文本，注入 AI 分析 prompt

        Args:
            standalone_data: 独立展示区数据 {"platforms": [...], "rss_feeds": [...]}

        Returns:
            tuple: (格式化的文本内容, 独立展示区条目数)
        """
        lines = []
        standalone_count = 0

        # 热榜平台
        for platform in standalone_data.get("platforms", []):
            platform_id = platform.get("id", "")
            platform_name = platform.get("name", platform_id)
            items = platform.get("items", [])
            if not items:
                continue

            first_item = True
            for item in items:
                if max_items is not None and standalone_count >= max_items:
                    return "\n".join(lines), standalone_count
                title = self._screen_title(item.get("title", ""))
                if not title:
                    continue

                if first_item:
                    lines.append(f"### [{platform_name}]")
                    first_item = False
                standalone_count += 1
                line = f"- {title}"

                # 排名信息
                ranks = item.get("ranks", [])
                if ranks:
                    min_rank = min(ranks)
                    max_rank = max(ranks)
                    rank_str = f"{min_rank}" if min_rank == max_rank else f"{min_rank}-{max_rank}"
                    line += f" | Rank: {rank_str}"

                # 时间范围
                first_time = item.get("first_time", "")
                last_time = item.get("last_time", "")
                if first_time:
                    time_str = self._format_time_range(first_time, last_time)
                    line += f" | Time: {time_str}"

                # 出现次数
                count = item.get("count", 1)
                if count > 1:
                    line += f" | Appearances: {count} times"

                # 排名轨迹（如果启用）
                if self.include_rank_timeline:
                    rank_timeline = item.get("rank_timeline", [])
                    if rank_timeline:
                        timeline_str = self._format_rank_timeline(rank_timeline)
                        line += f" | Rank history: {timeline_str}"

                lines.append(line)
            if not first_item:
                lines.append("")

        # RSS 源
        for feed in standalone_data.get("rss_feeds", []):
            feed_id = feed.get("id", "")
            feed_name = feed.get("name", feed_id)
            items = feed.get("items", [])
            if not items:
                continue

            first_item = True
            for item in items:
                if max_items is not None and standalone_count >= max_items:
                    return "\n".join(lines), standalone_count
                title = self._screen_title(item.get("title", ""))
                if not title:
                    continue

                if first_item:
                    lines.append(f"### [{feed_name}]")
                    first_item = False
                standalone_count += 1
                line = f"- {title}"
                published_at = item.get("published_at", "")
                if published_at:
                    line += f" | {published_at}"

                lines.append(line)
            if not first_item:
                lines.append("")
        return "\n".join(lines), standalone_count

    def _parse_response(self, response: str) -> AIAnalysisResult:
        """解析 AI 响应"""
        result = AIAnalysisResult(raw_response=response)

        if not response or not response.strip():
            result.error = "AI returned an empty response"
            return result

        # 提取 JSON 文本（去掉 markdown 代码块标记）
        json_str = response

        if "```json" in response:
            parts = response.split("```json", 1)
            if len(parts) > 1:
                code_block = parts[1]
                end_idx = code_block.find("```")
                if end_idx != -1:
                    json_str = code_block[:end_idx]
                else:
                    json_str = code_block
        elif "```" in response:
            parts = response.split("```", 2)
            if len(parts) >= 2:
                json_str = parts[1]

        json_str = json_str.strip()
        if not json_str:
            result.error = "Extracted JSON is empty"
            result.core_trends = response[:500] + "..." if len(response) > 500 else response
            result.success = True
            return result

        # 第一步：标准 JSON 解析
        data = None
        parse_error = None

        try:
            data = json.loads(json_str)
        except json.JSONDecodeError as e:
            parse_error = e

        # 第二步：json_repair 本地修复
        if data is None:
            try:
                from json_repair import repair_json
                repaired = repair_json(json_str, return_objects=True)
                if isinstance(repaired, dict):
                    data = repaired
                    print("[AI] JSON repaired locally (json_repair)")
            except Exception:
                pass

        # 两步都失败，记录错误（后续由 analyze 方法的重试机制处理）
        if data is None:
            if parse_error:
                error_context = json_str[max(0, parse_error.pos - 30):parse_error.pos + 30] if json_str and parse_error.pos else ""
                result.error = f"JSON parse error (position {parse_error.pos}): {parse_error.msg}"
                if error_context:
                    result.error += f"; context: ...{error_context}..."
            else:
                result.error = "JSON parsing failed"
            # 兜底：使用已提取的 json_str（不含 markdown 标记），避免推送中出现 ```json
            result.core_trends = json_str[:500] + "..." if len(json_str) > 500 else json_str
            result.success = True
            return result

        # 解析成功，提取字段
        try:
            result.core_trends = _coerce_analysis_text(data.get("core_trends", ""))
            result.sentiment_controversy = _coerce_analysis_text(data.get("sentiment_controversy", ""))
            result.signals = _coerce_analysis_text(data.get("signals", ""))
            result.rss_insights = _coerce_analysis_text(data.get("rss_insights", ""))
            result.search_insights = _coerce_analysis_text(data.get("search_insights", ""))
            result.outlook_strategy = _coerce_analysis_text(data.get("outlook_strategy", ""))

            # 解析独立展示区概括
            summaries = data.get("standalone_summaries", {})
            if isinstance(summaries, dict):
                result.standalone_summaries = {
                    str(k): str(v) for k, v in summaries.items()
                }

            result.success = True
        except (KeyError, TypeError, AttributeError) as e:
            result.error = f"Field extraction error: {type(e).__name__}: {e}"
            result.core_trends = json_str[:500] + "..." if len(json_str) > 500 else json_str
            result.success = True

        return result
