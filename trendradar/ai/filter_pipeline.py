# coding=utf-8
"""
AI 筛选流水线

从 context.py 提取的完整 AI 筛选业务流程：
标签管理 → 待分类新闻收集 → 批量 AI 分类 → 结果保存 → 报告数据转换
"""

from typing import Any, Callable, Dict, List, Optional

from trendradar.ai.filter import AIFilter, AIFilterResult
from trendradar.storage.base import JevUploadPending
from trendradar.utils.time import (
    DEFAULT_TIMEZONE,
    convert_time_for_display,
    format_iso_time_friendly,
    is_within_days,
)


class AIFilterPipeline:
    """AI 筛选流水线，编排标签提取、批量分类、结果存储的完整流程"""

    def __init__(
        self,
        config: Dict[str, Any],
        storage_manager: Any,
        get_time_func: Callable,
        jev_client: Any = None,
        jev_shadow_recorder: Any = None,
        router: Any = None,
    ):
        self.config = config
        self.storage = storage_manager
        self.get_time = get_time_func
        self._jev_client = jev_client
        self._jev_shadow_recorder = jev_shadow_recorder
        self.router = router  # optional run-scoped AIRouter (ai_routing)

        self._ai_config = config.get("AI", {})
        self._filter_config = config.get("AI_FILTER", {})
        self._debug = config.get("DEBUG", False)

        rss_config = config.get("RSS", {})
        self._rss_enabled = rss_config.get("ENABLED", False)
        self._rss_feeds = rss_config.get("FEEDS", [])

        freshness_config = rss_config.get("FRESHNESS_FILTER", {})
        self._freshness_enabled = freshness_config.get("ENABLED", True)
        self._default_max_age_days = freshness_config.get("MAX_AGE_DAYS", 3)
        self._timezone = config.get("TIMEZONE", DEFAULT_TIMEZONE)

        self._priority_sort_enabled = config.get("FILTER", {}).get("PRIORITY_SORT_ENABLED", False)
        self._rank_threshold = config.get("RANK_THRESHOLD", 50)
        self._max_news = config.get("MAX_NEWS_PER_KEYWORD", 0)

        self._feed_max_age_map = self._build_feed_max_age_map()
        self.last_jev_hybrid_telemetry = None

    def _build_feed_max_age_map(self) -> Dict[str, int]:
        result = {}
        for feed_cfg in self._rss_feeds:
            feed_id = feed_cfg.get("id", "")
            max_age = feed_cfg.get("max_age_days")
            if max_age is not None:
                try:
                    result[feed_id] = int(max_age)
                except (ValueError, TypeError):
                    pass
        return result

    def run(self, interests_file: Optional[str] = None) -> Optional[AIFilterResult]:
        """
        执行 AI 智能筛选完整流程

        1. 读取兴趣描述文件，计算 hash
        2. 对比数据库 prompt_hash，决定是否重新提取标签
        3. 收集待分类新闻（去重）
        4. 按 batch_size 分组调用 AI 分类
        5. 保存结果
        6. 查询 active 结果，按标签分组返回
        """
        filter_config = self._filter_config

        ai_filter = AIFilter(self._ai_config, filter_config, self.get_time, self._debug, router=self.router)
        if (self.config.get("JEV") or {}).get("screen_sources") is True:
            ai_filter.trust_client = self._jev_client

        configured_interests = interests_file or filter_config.get("INTERESTS_FILE")
        effective_interests_file = configured_interests or "ai_interests.txt"

        if self._debug:
            print(f"[AI Filter][DEBUG] === Configuration ===")
            print(f"[AI Filter][DEBUG] Storage backend: {self.storage.backend_name}")
            print(f"[AI Filter][DEBUG] batch_size={filter_config.get('BATCH_SIZE', 200)}, "
                  f"batch_interval={filter_config.get('BATCH_INTERVAL', 5)}")
            print(f"[AI Filter][DEBUG] interests_file={effective_interests_file}")
            print(f"[AI Filter][DEBUG] prompt_file={filter_config.get('PROMPT_FILE', 'prompt.txt')}")
            print(f"[AI Filter][DEBUG] extract_prompt_file={filter_config.get('EXTRACT_PROMPT_FILE', 'extract_prompt.txt')}")

        # 1. 读取兴趣描述
        interests_content = ai_filter.load_interests_content(configured_interests)
        if not interests_content:
            return AIFilterResult(success=False, error="Interests file is empty or missing")

        current_hash = ai_filter.compute_interests_hash(interests_content, effective_interests_file)

        if self._debug:
            print(f"[AI Filter][DEBUG] Interests hash: {current_hash}")
            print(f"[AI Filter][DEBUG] Interests content ({len(interests_content)} characters):\n{interests_content}")

        # 2. 开启批量模式
        self.storage.begin_batch()

        # 3. 检查提示词是否变更
        stored_hash = self.storage.get_latest_prompt_hash(interests_file=effective_interests_file)

        if self._debug:
            print(f"[AI Filter][DEBUG] Stored database hash: {stored_hash}")
            print(f"[AI Filter][DEBUG] Hash comparison: stored={stored_hash} vs current={current_hash} → {'match' if stored_hash == current_hash else 'mismatch'}")

        if stored_hash != current_hash:
            self._handle_tag_update(
                ai_filter, interests_content, current_hash, stored_hash,
                effective_interests_file, filter_config,
            )

        # 获取当前 active 标签
        active_tags = self.storage.get_active_ai_filter_tags(interests_file=effective_interests_file)
        if self._debug:
            print(f"[AI Filter][DEBUG] Active tags retrieved from database: {len(active_tags)}")
            for t in active_tags:
                print(f"[AI Filter][DEBUG]   id={t['id']} tag={t['tag']} priority={t.get('priority', 9999)} version={t.get('version')} hash={t.get('prompt_hash', '')[:8]}...")

        if not active_tags:
            self.storage.end_batch()
            return AIFilterResult(success=False, error="No tags are available")

        print(f"[AI Filter] Using {len(active_tags)} tags")

        # 4. 收集待分类新闻
        pending_news, pending_rss, all_news, analyzed_hotlist, all_rss, analyzed_rss, freshness_filtered_rss = self._collect_pending_news(effective_interests_file)

        self._print_pending_stats(
            all_news, analyzed_hotlist, pending_news,
            all_rss, analyzed_rss, pending_rss, freshness_filtered_rss,
        )

        total_pending = len(pending_news) + len(pending_rss)
        if total_pending == 0:
            print("[AI Filter] No new articles to classify")

        # 5a. Jev 混合筛选（默认关闭）：仅高置信度决策替代 LiteLLM，其余全部回退
        pending = {"hotlist": pending_news, "rss": pending_rss}
        mode, reason = self.jev_hybrid_mode()
        self.last_jev_hybrid_telemetry = None
        hybrid_plan = None
        llm_news, llm_rss = pending_news, pending_rss
        if mode == "apply":
            hybrid_plan = self._run_jev_hybrid(
                mode, reason, pending, active_tags, interests_content,
                effective_interests_file, current_hash,
            )
            llm_news = hybrid_plan.fallback_items["hotlist"]
            llm_rss = hybrid_plan.fallback_items["rss"]
        elif mode == "off" and reason not in ("rollout_off", "jev_inactive"):
            print(f"[Jev Hybrid] Off: {reason}; using the existing classifier")

        # 5. 批量分类
        total_results, succeeded_news_ids, succeeded_rss_ids = self._classify_batches(
            ai_filter, llm_news, llm_rss, active_tags, interests_content, filter_config,
        )
        if hybrid_plan is not None:
            total_results = total_results + hybrid_plan.results
            succeeded_news_ids = succeeded_news_ids + hybrid_plan.decided_ids["hotlist"]
            succeeded_rss_ids = succeeded_rss_ids + hybrid_plan.decided_ids["rss"]

        # 6. 保存结果
        self._save_results(
            total_results, succeeded_news_ids, succeeded_rss_ids,
            effective_interests_file, current_hash,
        )

        # 6b. Jev 影子分类：只记录，不影响任何结果或状态
        # Observe only after the baseline has run, so shadow requests cannot use up
        # its routing budget. The two shadow switches share one pass.
        if mode == "shadow":
            self._run_jev_hybrid(
                mode, reason, pending, active_tags, interests_content,
                effective_interests_file, current_hash,
                baseline=(total_results, succeeded_news_ids, succeeded_rss_ids),
            )
        elif mode == "off" and self.jev_shadow_enabled() and total_pending:
            self._run_jev_shadow(
                pending, active_tags, interests_content,
                effective_interests_file, current_hash,
                baseline=(total_results, succeeded_news_ids, succeeded_rss_ids),
            )

        # The remote backend defers uploads until the end of the batch. A pending
        # ledger upload leaves the committed results readable locally. Cleanup
        # retries the upload and preserves the database if the outage continues.
        try:
            self.storage.end_batch()
        except JevUploadPending:
            print("[AI Filter] Database upload pending. Using local results and retrying at cleanup.")

        # 8. 查询并组装返回结果
        all_results = self.storage.get_active_ai_filter_results(interests_file=effective_interests_file)

        if self._debug:
            print(f"[AI Filter][DEBUG] === Final summary ===")
            print(f"[AI Filter][DEBUG] Active classification results in database: {len(all_results)} items")
            tag_counts: dict = {}
            for r in all_results:
                tag_name = r.get("tag", "?")
                src_type = r.get("source_type", "?")
                key = f"{tag_name}({src_type})"
                tag_counts[key] = tag_counts.get(key, 0) + 1
            for key, count in sorted(tag_counts.items()):
                print(f"[AI Filter][DEBUG]   {key}: {count} items")

        return self._build_filter_result(all_results, active_tags, total_pending)

    def jev_shadow_enabled(self) -> bool:
        """Opt-in: ai_filter.jev_shadow plus an active jev configuration."""
        if self._jev_client is None or self._filter_config.get("JEV_SHADOW") is not True:
            return False
        try:
            from trendradar.core.jev_config import JevSettings
            return JevSettings.from_mapping(self.config.get("JEV")).active
        except Exception:
            return False

    def _observe_jev(self, pending, active_tags, interests_content, effective_interests_file, current_hash):
        from trendradar.ai.jev_shadow import InMemoryShadowRecorder, JevShadowClassifier, ShadowContext
        from trendradar.core.jev_config import JevSettings

        settings = JevSettings.from_mapping(self.config.get("JEV"))
        if self._jev_shadow_recorder is None:
            self._jev_shadow_recorder = InMemoryShadowRecorder()
        classifier = JevShadowClassifier(
            self._jev_client, self._jev_shadow_recorder, max_workers=settings.max_concurrency,
            include_importance=self._filter_config.get("JEV_SHADOW_IMPORTANCE", True) is not False,
        )
        context = ShadowContext(
            date=self.get_time().strftime("%Y-%m-%d"), interests_file=effective_interests_file,
            interests_hash=current_hash, model=settings.model,
        )
        tags = [dict(t) for t in active_tags]
        observations = []
        for source_type, items in pending.items():
            observations.extend(classifier.classify(
                items, source_type=source_type, active_tags=tags,
                interests_content=interests_content, context=context,
            ))
        return observations

    def _run_jev_shadow(self, pending, active_tags, interests_content,
                        effective_interests_file, current_hash, *, baseline) -> None:
        """Observe Jev decisions for this run's pending headlines. Never raises and never writes AI-filter state."""
        try:
            from trendradar.ai.jev_shadow import summarize
            observations = self._observe_jev(pending, active_tags, interests_content,
                                             effective_interests_file, current_hash)
            print(summarize(observations))
            self._record_jev_agreement(observations, *baseline)
        except Exception as exc:
            print(f"[Jev Shadow] Skipped after an internal error: {type(exc).__name__}")

    def jev_hybrid_mode(self) -> tuple:
        """("off" | "shadow" | "apply", reason) for ai_filter.jev_hybrid. Any config error means off."""
        try:
            from trendradar.ai.jev_hybrid import plan_mode
            from trendradar.core.jev_config import HybridSettings, JevSettings
            hybrid = HybridSettings.from_mapping(self._filter_config.get("JEV_HYBRID"))
            jev = JevSettings.from_mapping(self.config.get("JEV"))
        except Exception:
            return "off", "invalid_config"
        return plan_mode(hybrid, jev, client_present=self._jev_client is not None)

    def _run_jev_hybrid(self, mode, reason, pending, active_tags, interests_content,
                        effective_interests_file, current_hash, *, baseline=None):
        """Return a HybridPlan. Never raises.

        In "apply" mode, headlines Jev decides with enough confidence skip LiteLLM and
        every other headline falls back to it. In "shadow" mode nothing changes.
        """
        from trendradar.ai.jev_hybrid import build_plan, fallback_plan, in_canary
        try:
            from trendradar.core.jev_config import HybridSettings

            hybrid = HybridSettings.from_mapping(self._filter_config.get("JEV_HYBRID"))
            percent = 100 if mode == "shadow" or hybrid.rollout == "active" else hybrid.canary_percent
            asked = {st: [n for n in items if in_canary(st, n, percent)] for st, items in pending.items()}
            canary = {st: {n["id"] for n in items} for st, items in asked.items()}
            observations = self._observe_jev(asked, active_tags, interests_content,
                                             effective_interests_file, current_hash)
            if baseline is not None:
                self._record_jev_agreement(observations, *baseline)
            by_id = {st: {} for st in pending}
            for observation in observations:
                by_id[observation.source_type][observation.news_item_id] = observation
            plan = build_plan(mode, reason, hybrid, pending, by_id, canary, active_tags)
        except Exception as exc:
            print(f"[Jev Hybrid] Internal error ({type(exc).__name__}); using the existing classifier")
            plan = fallback_plan(pending, mode, "hybrid_error")
        self.last_jev_hybrid_telemetry = plan.telemetry
        print(plan.telemetry.summary())
        return plan

    def _handle_tag_update(
        self,
        ai_filter: AIFilter,
        interests_content: str,
        current_hash: str,
        stored_hash: Optional[str],
        effective_interests_file: str,
        filter_config: Dict,
    ) -> None:
        new_version = self.storage.get_latest_ai_filter_tag_version() + 1
        threshold = filter_config.get("RECLASSIFY_THRESHOLD", 0.6)

        if stored_hash is None:
            print(f"[AI Filter] First run ({effective_interests_file}); extracting tags...")
            tags_data = ai_filter.extract_tags(interests_content)
            if not tags_data:
                self.storage.end_batch()
                raise _TagExtractionError()
            tags_data = _with_ordered_priorities(tags_data, start_priority=1)
            saved_count = self.storage.save_ai_filter_tags(tags_data, new_version, current_hash, interests_file=effective_interests_file)
            print(f"[AI Filter] Saved {saved_count} tags (version {new_version})")
            return

        old_tags = self.storage.get_active_ai_filter_tags(interests_file=effective_interests_file)
        update_result = ai_filter.update_tags(old_tags, interests_content)

        if update_result is None:
            print(f"[AI Filter] AI tag update failed; extracting tags again")
            tags_data = ai_filter.extract_tags(interests_content)
            if not tags_data:
                self.storage.end_batch()
                raise _TagExtractionError()
            tags_data = _with_ordered_priorities(tags_data, start_priority=1)
            deprecated_count = self.storage.deprecate_all_ai_filter_tags(interests_file=effective_interests_file)
            self.storage.clear_analyzed_news(interests_file=effective_interests_file)
            saved_count = self.storage.save_ai_filter_tags(tags_data, new_version, current_hash, interests_file=effective_interests_file)
            print(f"[AI Filter] Retired {deprecated_count} old tags; saved {saved_count} new tags (version {new_version})")
            return

        change_ratio = update_result["change_ratio"]
        keep_tags = update_result["keep"]
        add_tags = update_result["add"]
        remove_tags = update_result["remove"]

        if self._debug:
            print(f"[AI Filter][DEBUG] AI tag update: keep={len(keep_tags)}, add={len(add_tags)}, remove={len(remove_tags)}, change_ratio={change_ratio:.2f}, threshold={threshold:.2f}")

        if change_ratio >= threshold:
            print(f"[AI Filter] Interests file changed: {effective_interests_file} (AI change_ratio={change_ratio:.2f} >= threshold={threshold:.2f} -> full reclassification)")
            tags_data = ai_filter.extract_tags(interests_content)
            if not tags_data:
                self.storage.end_batch()
                raise _TagExtractionError()
            tags_data = _with_ordered_priorities(tags_data, start_priority=1)
            deprecated_count = self.storage.deprecate_all_ai_filter_tags(interests_file=effective_interests_file)
            self.storage.clear_analyzed_news(interests_file=effective_interests_file)
            saved_count = self.storage.save_ai_filter_tags(tags_data, new_version, current_hash, interests_file=effective_interests_file)
            print(f"[AI Filter] Retired {deprecated_count} old tags; saved {saved_count} new tags (version {new_version})")
        else:
            self._apply_incremental_update(
                old_tags, keep_tags, add_tags, remove_tags,
                change_ratio, threshold, new_version, current_hash,
                effective_interests_file,
            )

    def _apply_incremental_update(
        self,
        old_tags, keep_tags, add_tags, remove_tags,
        change_ratio, threshold, new_version, current_hash,
        effective_interests_file,
    ) -> None:
        print(f"[AI Filter] Interests file changed: {effective_interests_file} (AI change_ratio={change_ratio:.2f} < threshold={threshold:.2f} -> incremental update)")
        print(f"[AI Filter]   Keeping {len(keep_tags)} tags, adding {len(add_tags)}, retiring {len(remove_tags)}")

        if remove_tags:
            remove_set = set(remove_tags)
            removed_ids = [t["id"] for t in old_tags if t["tag"] in remove_set]
            if removed_ids:
                self.storage.deprecate_specific_ai_filter_tags(removed_ids)
                if self._debug:
                    print(f"[AI Filter][DEBUG] Retired tag IDs: {removed_ids}")

        keep_with_priority = []
        if keep_tags:
            self.storage.update_ai_filter_tag_descriptions(keep_tags, interests_file=effective_interests_file)
            keep_with_priority = _with_ordered_priorities(keep_tags, start_priority=1)
            self.storage.update_ai_filter_tag_priorities(keep_with_priority, interests_file=effective_interests_file)

        if add_tags:
            add_start = keep_with_priority[-1]["priority"] + 1 if keep_with_priority else 1
            add_with_priority = _with_ordered_priorities(add_tags, start_priority=add_start)
            saved_count = self.storage.save_ai_filter_tags(add_with_priority, new_version, current_hash, interests_file=effective_interests_file)
            if self._debug:
                print(f"[AI Filter][DEBUG] Saved new tags: {saved_count} tags")

        self.storage.update_ai_filter_tags_hash(effective_interests_file, current_hash)

        if add_tags:
            cleared = self.storage.clear_unmatched_analyzed_news(interests_file=effective_interests_file)
            if cleared > 0:
                print(f"[AI Filter]   Cleared {cleared} unmatched records; they will be analyzed again using the new tags")

    def _collect_pending_news(self, effective_interests_file: str):
        all_news = self.storage.get_all_news_ids()
        analyzed_hotlist = self.storage.get_analyzed_news_ids("hotlist", interests_file=effective_interests_file)
        pending_news = [n for n in all_news if n["id"] not in analyzed_hotlist]

        pending_rss = []
        freshness_filtered_rss = 0
        all_rss = []
        analyzed_rss = set()

        if self._rss_enabled:
            all_rss = self.storage.get_all_rss_ids()

            fresh_rss = []
            for n in all_rss:
                published_at = n.get("published_at", "")
                feed_id = n.get("source_id", "")
                max_days = self._feed_max_age_map.get(feed_id, self._default_max_age_days)
                if self._freshness_enabled and max_days > 0 and published_at:
                    if not is_within_days(published_at, max_days, self._timezone):
                        freshness_filtered_rss += 1
                        continue
                fresh_rss.append(n)

            analyzed_rss = self.storage.get_analyzed_news_ids("rss", interests_file=effective_interests_file)
            pending_rss = [n for n in fresh_rss if n["id"] not in analyzed_rss]

        return pending_news, pending_rss, all_news, analyzed_hotlist, all_rss, analyzed_rss, freshness_filtered_rss

    def _print_pending_stats(self, all_news, analyzed_hotlist, pending_news, all_rss, analyzed_rss, pending_rss, freshness_filtered_rss):
        hotlist_total = len(all_news)
        hotlist_skipped = len(analyzed_hotlist)
        hotlist_pending = len(pending_news)
        print(f"[AI Filter] Trending: total {hotlist_total} items; already analyzed: {hotlist_skipped} items; sending to AI now: {hotlist_pending} items")
        if self._rss_enabled:
            rss_total = len(all_rss)
            rss_skipped = len(analyzed_rss)
            rss_pending = len(pending_rss)
            freshness_info = f", age-filtered {freshness_filtered_rss} items" if freshness_filtered_rss > 0 else ""
            print(f"[AI Filter] RSS: total {rss_total} items{freshness_info}, already analyzed: {rss_skipped} items; sending to AI now: {rss_pending} items")

    def _classify_batches(self, ai_filter, pending_news, pending_rss, active_tags, interests_content, filter_config):
        batch_size = filter_config.get("BATCH_SIZE", 200)
        batch_interval = filter_config.get("BATCH_INTERVAL", 5)
        total_results = []
        batch_count = 0

        succeeded_news_ids = []
        for i in range(0, len(pending_news), batch_size):
            if batch_count > 0 and batch_interval > 0:
                import time
                print(f"[AI Filter] Waiting between batches: {batch_interval} seconds...")
                time.sleep(batch_interval)
            batch = pending_news[i:i + batch_size]
            titles_for_ai = [
                {"id": n["id"], "title": n["title"], "source": n.get("source_name", "")}
                for n in batch
            ]
            batch_results = ai_filter.classify_batch(titles_for_ai, active_tags, interests_content)
            batch_count += 1
            if batch_results is None:
                print(f"[AI Filter] Trending batch {i // batch_size + 1}: {len(batch)} items -> classification failed; will retry on the next run")
                continue
            for r in batch_results:
                r["source_type"] = "hotlist"
            total_results.extend(batch_results)
            succeeded_news_ids.extend(n["id"] for n in batch)
            print(f"[AI Filter] Trending batch {i // batch_size + 1}: {len(batch)} items -> {len(batch_results)} matches")

        succeeded_rss_ids = []
        for i in range(0, len(pending_rss), batch_size):
            if batch_count > 0 and batch_interval > 0:
                import time
                print(f"[AI Filter] Waiting between batches: {batch_interval} seconds...")
                time.sleep(batch_interval)
            batch = pending_rss[i:i + batch_size]
            titles_for_ai = [
                {"id": n["id"], "title": n["title"], "source": n.get("source_name", "")}
                for n in batch
            ]
            batch_results = ai_filter.classify_batch(titles_for_ai, active_tags, interests_content)
            batch_count += 1
            if batch_results is None:
                print(f"[AI Filter] RSS batch {i // batch_size + 1}: {len(batch)} items -> classification failed; will retry on the next run")
                continue
            for r in batch_results:
                r["source_type"] = "rss"
            total_results.extend(batch_results)
            succeeded_rss_ids.extend(n["id"] for n in batch)
            print(f"[AI Filter] RSS batch {i // batch_size + 1}: {len(batch)} items -> {len(batch_results)} matches")

        return total_results, succeeded_news_ids, succeeded_rss_ids

    def _record_jev_agreement(self, observations, total_results, succeeded_news_ids, succeeded_rss_ids) -> None:
        """Count shadow-vs-LiteLLM agreement for headlines both classified this run. Metrics only."""
        metrics = getattr(self._jev_client, "metrics_collector", None)
        if not getattr(metrics, "enabled", False):
            return
        decided = {("hotlist", i) for i in succeeded_news_ids} | {("rss", i) for i in succeeded_rss_ids}
        baseline_tags = {(r.get("source_type", "hotlist"), r.get("news_item_id")): r.get("tag_id")
                         for r in total_results}
        for o in observations:
            key = (o.source_type, o.news_item_id)
            # Only completed Jev decisions on headlines whose LiteLLM batch succeeded are comparable.
            if o.outcome not in ("success", "unmatched") or key not in decided:
                continue
            metrics.record_agreement(o.category_tag_id == baseline_tags.get(key))

    def _save_results(self, total_results, succeeded_news_ids, succeeded_rss_ids, effective_interests_file, current_hash):
        if total_results:
            saved = self.storage.save_ai_filter_results(total_results)
            print(f"[AI Filter] Saved {saved} classification results")
            if self._debug and saved != len(total_results):
                print(f"[AI Filter][DEBUG] !! Saved count mismatch: expected {len(total_results)}, actual {saved} (duplicate records may have been skipped)")

        matched_hotlist_ids = {r["news_item_id"] for r in total_results if r.get("source_type") == "hotlist"}
        matched_rss_ids = {r["news_item_id"] for r in total_results if r.get("source_type") == "rss"}

        if succeeded_news_ids:
            self.storage.save_analyzed_news(
                succeeded_news_ids, "hotlist", effective_interests_file,
                current_hash, matched_hotlist_ids
            )

        if succeeded_rss_ids:
            self.storage.save_analyzed_news(
                succeeded_rss_ids, "rss", effective_interests_file,
                current_hash, matched_rss_ids
            )

        if succeeded_news_ids or succeeded_rss_ids:
            total_analyzed = len(succeeded_news_ids) + len(succeeded_rss_ids)
            total_matched = len(matched_hotlist_ids) + len(matched_rss_ids)
            print(f"[AI Filter] Recorded analysis status for {total_analyzed} articles (matched {total_matched}, unmatched {total_analyzed - total_matched})")

    def _build_filter_result(
        self,
        raw_results: List[Dict],
        tags: List[Dict],
        total_processed: int,
    ) -> AIFilterResult:
        tag_priority_map = {}
        for idx, t in enumerate(tags, start=1):
            tag_name = str(t.get("tag", "")).strip() if isinstance(t, dict) else ""
            if not tag_name:
                continue
            try:
                tag_priority_map[tag_name] = int(t.get("priority", idx))
            except (TypeError, ValueError):
                tag_priority_map[tag_name] = idx

        tag_groups: Dict[str, Dict] = {}
        seen_titles: Dict[str, set] = {}

        for r in raw_results:
            tag_name = r["tag"]
            if tag_name not in tag_groups:
                raw_priority = r.get("tag_priority", tag_priority_map.get(tag_name, 9999))
                try:
                    tag_position = int(raw_priority)
                except (TypeError, ValueError):
                    tag_position = 9999
                tag_groups[tag_name] = {
                    "tag": tag_name,
                    "description": r.get("tag_description", ""),
                    "position": tag_position,
                    "count": 0,
                    "items": [],
                }
                seen_titles[tag_name] = set()

            title = r["title"]
            if title in seen_titles[tag_name]:
                continue
            seen_titles[tag_name].add(title)

            tag_groups[tag_name]["items"].append({
                "title": title,
                "source_id": r.get("source_id", ""),
                "source_name": r.get("source_name", ""),
                "url": r.get("url", ""),
                "mobile_url": r.get("mobile_url", ""),
                "rank": r.get("rank", 0),
                "ranks": r.get("ranks", []),
                "first_time": r.get("first_time", ""),
                "last_time": r.get("last_time", ""),
                "count": r.get("count", 1),
                "relevance_score": r.get("relevance_score", 0),
                "source_type": r.get("source_type", "hotlist"),
            })
            tag_groups[tag_name]["count"] += 1

        if self._priority_sort_enabled:
            sorted_tags = sorted(
                tag_groups.values(),
                key=lambda x: (x.get("position", 9999), -x["count"], x["tag"]),
            )
        else:
            sorted_tags = sorted(
                tag_groups.values(),
                key=lambda x: (-x["count"], x.get("position", 9999), x["tag"]),
            )

        total_matched = sum(t["count"] for t in sorted_tags)

        return AIFilterResult(
            tags=sorted_tags,
            total_matched=total_matched,
            total_processed=total_processed,
            success=True,
        )

    def convert_to_report_data(
        self,
        ai_filter_result: AIFilterResult,
        mode: str = "daily",
        new_titles: Optional[Dict] = None,
        rss_new_urls: Optional[set] = None,
    ) -> tuple:
        """
        将 AI 筛选结果转换为与关键词匹配相同的数据结构

        Returns:
            (hotlist_stats, rss_stats, rss_new_stats)
        """
        hotlist_stats = []
        rss_stats = []
        rss_new_stats = []
        min_score = self._filter_config.get("MIN_SCORE", 0)

        latest_time = None
        if mode == "current":
            for tag_data in ai_filter_result.tags:
                for item in tag_data.get("items", []):
                    if item.get("source_type", "hotlist") == "hotlist":
                        last_time = item.get("last_time", "")
                        if last_time and (latest_time is None or last_time > latest_time):
                            latest_time = last_time
            if latest_time:
                print(f"[AI Filter] Current mode: latest timestamp {latest_time}; filtering articles no longer ranked")

        filtered_count = 0
        for tag_data in ai_filter_result.tags:
            tag_name = tag_data.get("tag", "")
            items = tag_data.get("items", [])
            if not items:
                continue

            hotlist_titles = []
            rss_titles = []

            for item in items:
                source_type = item.get("source_type", "hotlist")

                if mode == "current" and latest_time and source_type == "hotlist":
                    if item.get("last_time", "") != latest_time:
                        filtered_count += 1
                        continue

                if min_score > 0:
                    score = item.get("relevance_score", 0)
                    if score < min_score:
                        continue

                first_time = item.get("first_time", "")
                last_time = item.get("last_time", "")
                if source_type == "rss":
                    if self._freshness_enabled and first_time:
                        feed_id = item.get("source_id", "")
                        max_days = self._feed_max_age_map.get(feed_id, self._default_max_age_days)
                        if max_days > 0 and not is_within_days(first_time, max_days, self._timezone):
                            continue
                    time_display = format_iso_time_friendly(first_time, self._timezone, include_date=True) if first_time else ""
                else:
                    if first_time and last_time and first_time != last_time:
                        first_display = convert_time_for_display(first_time)
                        last_display = convert_time_for_display(last_time)
                        time_display = f"[{first_display} ~ {last_display}]"
                    elif first_time:
                        time_display = convert_time_for_display(first_time)
                    else:
                        time_display = ""

                if source_type == "rss":
                    is_new = False
                    if rss_new_urls:
                        item_url = item.get("url", "")
                        is_new = item_url in rss_new_urls if item_url else False
                else:
                    is_new = False
                    if new_titles:
                        item_source_id = item.get("source_id", "")
                        item_title = item.get("title", "")
                        if item_source_id in new_titles:
                            is_new = item_title in new_titles[item_source_id]

                if mode == "incremental" and not is_new:
                    continue

                title_entry = {
                    "title": item.get("title", ""),
                    "source_name": item.get("source_name", ""),
                    "url": item.get("url", ""),
                    "mobile_url": item.get("mobile_url", ""),
                    "ranks": item.get("ranks", []),
                    "rank_threshold": self._rank_threshold,
                    "count": item.get("count", 1),
                    "is_new": is_new,
                    "time_display": time_display,
                    "matched_keyword": tag_name,
                }

                if source_type == "rss":
                    rss_titles.append(title_entry)
                else:
                    hotlist_titles.append(title_entry)

            if hotlist_titles:
                if self._max_news > 0:
                    hotlist_titles = hotlist_titles[:self._max_news]
                hotlist_stats.append({
                    "word": tag_name,
                    "count": len(hotlist_titles),
                    "position": tag_data.get("position", 9999),
                    "titles": hotlist_titles,
                })

            if rss_titles:
                if self._max_news > 0:
                    rss_titles = rss_titles[:self._max_news]
                rss_stats.append({
                    "word": tag_name,
                    "count": len(rss_titles),
                    "position": tag_data.get("position", 9999),
                    "titles": rss_titles,
                })
                new_rss_titles = [t for t in rss_titles if t.get("is_new")]
                if new_rss_titles:
                    rss_new_stats.append({
                        "word": tag_name,
                        "count": len(new_rss_titles),
                        "position": tag_data.get("position", 9999),
                        "titles": new_rss_titles,
                    })

        if mode == "current" and filtered_count > 0:
            total_kept = sum(s["count"] for s in hotlist_stats)
            print(f"[AI Filter] Current mode: filtered {filtered_count} articles no longer ranked; retained {total_kept} currently ranked articles")

        if min_score > 0:
            hotlist_kept = sum(s["count"] for s in hotlist_stats)
            rss_kept = sum(s["count"] for s in rss_stats)
            total_kept = hotlist_kept + rss_kept
            parts = [f"Trending {hotlist_kept} items"]
            if rss_kept > 0:
                parts.append(f"RSS {rss_kept} items")
            print(f"[AI Filter] Score filter: min_score={min_score}; kept {total_kept} items with score >= {min_score} ({', '.join(parts)})")

        sort_key_priority = lambda x: (x.get("position", 9999), -x["count"], x["word"])
        sort_key_count = lambda x: (-x["count"], x.get("position", 9999), x["word"])
        sort_key = sort_key_priority if self._priority_sort_enabled else sort_key_count
        hotlist_stats.sort(key=sort_key)
        rss_stats.sort(key=sort_key)
        rss_new_stats.sort(key=sort_key)

        return hotlist_stats, rss_stats, rss_new_stats


class _TagExtractionError(Exception):
    pass


def _with_ordered_priorities(tags: List[Dict], start_priority: int = 1) -> List[Dict]:
    normalized: List[Dict] = []
    priority = start_priority
    for tag_data in tags:
        if not isinstance(tag_data, dict):
            continue
        tag_name = str(tag_data.get("tag", "")).strip()
        if not tag_name:
            continue
        item = dict(tag_data)
        item["tag"] = tag_name
        item["priority"] = priority
        normalized.append(item)
        priority += 1
    return normalized
