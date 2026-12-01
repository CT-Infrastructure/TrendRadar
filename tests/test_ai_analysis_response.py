"""Tests for normalizing structured AI analysis sections."""

import json
import os
import unittest
from html import escape
from unittest.mock import patch

# Keep standalone test runs offline during LiteLLM's import.
with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from trendradar.ai.analyzer import AIAnalyzer, _coerce_analysis_text
    from trendradar.ai.formatter import render_ai_analysis_markdown
    from trendradar.report.html import render_html_content


class AnalysisResponseNormalizationTests(unittest.TestCase):
    def test_string_is_preserved(self):
        self.assertEqual(_coerce_analysis_text("summary"), "summary")
        self.assertEqual(_coerce_analysis_text("  中文\n"), "  中文\n")

    def test_list_is_renderable_text(self):
        self.assertEqual(
            _coerce_analysis_text(["first", {"title": "second"}, 3]),
            'first\n{"title": "second"}\n3',
        )

    def test_null_and_scalar_values_are_safe(self):
        self.assertEqual(_coerce_analysis_text(None), "")
        self.assertEqual(_coerce_analysis_text([]), "")
        self.assertEqual(_coerce_analysis_text(42), "42")

    def test_json_values_have_consistent_text_inside_and_outside_lists(self):
        cases = (
            (True, "true"),
            (False, "false"),
            (
                {"title": "中文", "flag": True, "note": None},
                '{"title": "中文", "flag": true, "note": null}',
            ),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(_coerce_analysis_text(value), expected)
                self.assertEqual(_coerce_analysis_text([value]), expected)

    def test_structured_response_renders_in_markdown_and_html(self):
        sections = {
            "core_trends": "Key trends",
            "sentiment_controversy": "Sentiment and debate",
            "signals": "Emerging signals",
            "rss_insights": "RSS insights",
            "outlook_strategy": "Outlook and recommendations",
        }
        payload = {
            field: [f"<{field}> & 中文", {"title": f"{heading} & <热点>"}]
            for field, heading in sections.items()
        }
        response = json.dumps(payload, ensure_ascii=False)
        result = AIAnalyzer.__new__(AIAnalyzer)._parse_response(response)
        self.assertTrue(result.success)

        markdown = render_ai_analysis_markdown(result)
        html = render_html_content(
            report_data={
                "stats": [], "new_titles": [], "failed_ids": [], "total_new_count": 0,
            },
            total_titles=0,
            ai_analysis=result,
        )
        for field, heading in sections.items():
            with self.subTest(section=heading):
                title, detail = payload[field]
                lines = f'{title}\n{{"title": "{detail["title"]}"}}'
                self.assertIn(f"**{heading}**\n{lines}", markdown)
                self.assertIn(escape(lines).replace("\n", "<br>"), html)
                self.assertNotIn(title, html)


if __name__ == "__main__":
    unittest.main()
