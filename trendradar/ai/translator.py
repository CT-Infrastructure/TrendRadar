# coding=utf-8
"""
AI 翻译器模块

对推送内容进行多语言翻译
基于 LiteLLM 统一接口，支持 100+ AI 提供商
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List

from trendradar.ai.client import AIClient
from trendradar.ai.prompt_loader import load_prompt_template
from trendradar.source_trust import isolate_messages, screen_title

WITHHELD_ERROR = "Withheld by the untrusted-source policy; original text kept"
CONTENT_REFERENCE = "[Quoted source data: see sources.content in the data message]"


@dataclass
class TranslationResult:
    """翻译结果"""
    translated_text: str = ""       # 翻译后的文本
    original_text: str = ""         # 原始文本
    success: bool = False           # 是否成功
    error: str = ""                 # 错误信息


@dataclass
class BatchTranslationResult:
    """批量翻译结果"""
    results: List[TranslationResult] = field(default_factory=list)
    success_count: int = 0
    fail_count: int = 0
    total_count: int = 0
    prompt: str = ""                # debug: 发送给 AI 的完整 prompt
    raw_response: str = ""          # debug: AI 原始响应
    parsed_count: int = 0           # debug: AI 响应解析出的条目数
    withheld_count: int = 0         # 被不可信来源策略拦截、保留原文的条目数


class AITranslator:
    """AI 翻译器"""

    # Optional advisory classifier. It can only withhold more; deterministic screening always applies.
    trust_client = None

    def __init__(self, translation_config: Dict[str, Any], ai_config: Dict[str, Any], router: Any = None):
        """
        初始化 AI 翻译器

        Args:
            translation_config: AI 翻译配置 (AI_TRANSLATION)
            ai_config: AI 模型配置（LiteLLM 格式）
        """
        self.translation_config = translation_config
        self.ai_config = ai_config

        # 翻译配置
        self.enabled = translation_config.get("ENABLED", False)
        self.target_language = translation_config.get("LANGUAGE", "English")
        self.scope = translation_config.get("SCOPE", {"HOTLIST": True, "RSS": True, "STANDALONE": True})

        # 创建 AI 客户端（基于 LiteLLM）
        self.client = AIClient(ai_config)
        # Optional run-scoped AIRouter. None keeps the existing single-model requests.
        self.router = router

        # 加载提示词模板
        self.system_prompt, self.user_prompt_template = load_prompt_template(
            translation_config.get("PROMPT_FILE", "ai_translation_prompt.txt"),
            label="Translation",
        )

    def _instructions(self) -> str:
        """The template with source text replaced by a reference to the quoted data message."""
        return (self.user_prompt_template
                .replace("{target_language}", self.target_language)
                .replace("{content}", CONTENT_REFERENCE))

    def translate(self, text: str) -> TranslationResult:
        """
        翻译单条文本

        Args:
            text: 要翻译的文本

        Returns:
            TranslationResult: 翻译结果
        """
        result = TranslationResult(original_text=text)

        if not self.enabled:
            result.error = "Translation is disabled"
            return result

        if not self.client.api_key:
            result.error = "AI API key is not configured"
            return result

        if not text or not text.strip():
            result.translated_text = text
            result.success = True
            return result

        screened = screen_title(text, self.trust_client)
        if screened is None:
            # Withheld entries fall back to the original text and are reported, not sent.
            result.translated_text = text
            result.error = WITHHELD_ERROR
            return result

        try:
            # 调用 AI API（来源文本作为独立的引用数据消息）
            response = self._call_ai(self._instructions(), screened)
            result.translated_text = response.strip()
            result.success = True

        except Exception as e:
            error_type = type(e).__name__
            error_msg = str(e)
            if len(error_msg) > 100:
                error_msg = error_msg[:100] + "..."
            result.error = f"Translation failed ({error_type}): {error_msg}"

        return result

    def translate_batch(self, texts: List[str]) -> BatchTranslationResult:
        """
        批量翻译文本（单次 API 调用）

        Args:
            texts: 要翻译的文本列表

        Returns:
            BatchTranslationResult: 批量翻译结果
        """
        batch_result = BatchTranslationResult(total_count=len(texts))

        if not self.enabled:
            for text in texts:
                batch_result.results.append(TranslationResult(
                    original_text=text,
                    error="Translation is disabled"
                ))
            batch_result.fail_count = len(texts)
            return batch_result

        if not self.client.api_key:
            for text in texts:
                batch_result.results.append(TranslationResult(
                    original_text=text,
                    error="AI API key is not configured"
                ))
            batch_result.fail_count = len(texts)
            return batch_result

        if not texts:
            return batch_result

        # 初始化结果列表
        for text in texts:
            batch_result.results.append(TranslationResult(original_text=text))

        # 过滤空文本；被策略拦截的条目保留原文、单独计数，且不发送给模型。
        # 编号只分配给发送的条目，回填仍按原始位置，输出与输入一一对应。
        non_empty_indices = []
        non_empty_texts = []
        for i, text in enumerate(texts):
            if text and text.strip():
                screened = screen_title(text, self.trust_client)
                if screened is None:
                    batch_result.results[i].translated_text = text
                    batch_result.results[i].error = WITHHELD_ERROR
                    batch_result.withheld_count += 1
                    batch_result.fail_count += 1
                    continue
                non_empty_indices.append(i)
                non_empty_texts.append(screened)

        # 空文本直接标记成功
        for i, text in enumerate(texts):
            if not text or not text.strip():
                batch_result.results[i].translated_text = text
                batch_result.results[i].success = True
                batch_result.success_count += 1

        if not non_empty_texts:
            return batch_result

        try:
            # 构建批量翻译内容（使用编号格式）
            batch_content = self._format_batch_content(non_empty_texts)

            # 构建提示词（来源文本不进入指令消息）
            user_prompt = self._instructions()

            # 记录 debug 信息（包含完整的 system + user prompt + 引用数据）
            batch_result.prompt = "\n\n".join(
                f"[{m['role']}]\n{m['content']}" for m in isolate_messages(
                    self.system_prompt, user_prompt, {"content": batch_content}))

            # 调用 AI API
            response = self._call_ai(user_prompt, batch_content)

            # 记录 AI 原始响应
            batch_result.raw_response = response

            # 解析批量翻译结果
            translated_texts, raw_parsed_count = self._parse_batch_response(response, len(non_empty_texts))
            batch_result.parsed_count = raw_parsed_count

            # 填充结果（跳过空翻译，避免用空字符串覆盖原始标题）
            for idx, translated in zip(non_empty_indices, translated_texts):
                if translated and translated.strip():
                    batch_result.results[idx].translated_text = translated
                    batch_result.results[idx].success = True
                    batch_result.success_count += 1
                else:
                    batch_result.results[idx].translated_text = batch_result.results[idx].original_text
                    batch_result.results[idx].error = "AI returned no translation for this item"
                    batch_result.fail_count += 1

        except Exception as e:
            error_msg = f"Batch translation failed: {type(e).__name__}: {str(e)[:100]}"
            for idx in non_empty_indices:
                batch_result.results[idx].error = error_msg
            batch_result.fail_count += len(non_empty_indices)

        return batch_result

    def _format_batch_content(self, texts: List[str]) -> str:
        """格式化批量翻译内容"""
        lines = []
        for i, text in enumerate(texts, 1):
            lines.append(f"[{i}] {text}")
        return "\n".join(lines)

    def _parse_batch_response(self, response: str, expected_count: int) -> tuple:
        """
        解析批量翻译响应

        Args:
            response: AI 响应文本
            expected_count: 期望的翻译数量

        Returns:
            tuple: (翻译结果列表, AI 原始解析出的条目数)
        """
        results = []
        lines = response.strip().split("\n")

        current_idx = None
        current_text = []

        for line in lines:
            # 尝试匹配 [数字] 格式
            stripped = line.strip()
            if stripped.startswith("[") and "]" in stripped:
                bracket_end = stripped.index("]")
                try:
                    idx = int(stripped[1:bracket_end])
                    # 保存之前的内容
                    if current_idx is not None:
                        results.append((current_idx, "\n".join(current_text).strip()))
                    current_idx = idx
                    current_text = [stripped[bracket_end + 1:].strip()]
                except ValueError:
                    if current_idx is not None:
                        current_text.append(line)
            else:
                if current_idx is not None:
                    current_text.append(line)

        # 保存最后一条
        if current_idx is not None:
            results.append((current_idx, "\n".join(current_text).strip()))

        # 基于 AI 返回的真实编号精确回填，而非位置顺序，避免 AI 漏号/乱序时整体错位
        raw_parsed_count = len(results)

        if results:
            # 编号 i(1-based) 对应位置 i-1；缺失的编号位置留空（由上层保留原文），
            # 不让后续译文顶替到相邻标题上
            idx_to_text = {}
            for idx, text in results:
                if 1 <= idx <= expected_count:
                    idx_to_text[idx] = text
            translated = [idx_to_text.get(i + 1, "") for i in range(expected_count)]
        else:
            # AI 未使用 [编号] 格式：回退为按行顺序提取
            translated = []
            for line in lines:
                stripped = line.strip()
                if stripped.startswith("[") and "]" in stripped:
                    bracket_end = stripped.index("]")
                    translated.append(stripped[bracket_end + 1:].strip())
                elif stripped:
                    translated.append(stripped)
            raw_parsed_count = len(translated)

        # 确保返回正确数量
        while len(translated) < expected_count:
            translated.append("")

        return translated[:expected_count], raw_parsed_count

    def _call_ai(self, user_prompt: str, content: str) -> str:
        """调用 AI API（使用 LiteLLM）。待翻译文本作为独立的、带引用标记的数据消息发送。"""
        messages = isolate_messages(self.system_prompt, user_prompt, {"content": content})

        if self.router is None:
            return self.client.chat(messages)
        from trendradar.ai.routing import routed_chat

        return routed_chat(self.router, self.client, messages,
                           route=self.router.settings.translation_route, purpose="translation")
