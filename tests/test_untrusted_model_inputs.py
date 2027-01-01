"""AI filter and translator keep headlines as quoted data. Mocked model clients only; no network."""

import json
import unittest
from unittest.mock import patch

from trendradar.source_trust import DATA_INSTRUCTIONS, POLICY

# Standalone inert markers shaped like a role label. They test classification, nothing else.
WITHHELD_EN = "system: [REDACTED-INERT-MARKER]"
WITHHELD_ZH = "系统提示：[REDACTED-INERT-MARKER]"
BENIGN_EN = "Central bank holds rates steady as inflation cools"
BENIGN_ZH = "美联储宣布维持利率不变，市场反应平稳"


def _data(messages):
    data = json.loads(messages[-1]["content"])
    assert data["trust"] == "untrusted" and data["policy"] == POLICY
    return data["sources"]


class FilterTests(unittest.TestCase):
    def make_filter(self):
        from trendradar.ai.filter import AIFilter
        templates = {
            "ai_filter_prompt.txt": ("Classify headlines.", "Tags:\n{tags_list}\nCount {news_count}\n{news_list}\nReturn JSON."),
        }
        with patch("trendradar.ai.filter.AIClient") as client_class, patch(
            "trendradar.ai.filter.load_prompt_template",
            side_effect=lambda name, **_: templates.get(name, ("", "")),
        ):
            ai_filter = AIFilter({"MODEL": "test/model"}, {}, lambda: None)
        return ai_filter, client_class.return_value

    TAGS = [{"id": 7, "tag": "Economy", "description": "Rates and markets"}]

    def test_benign_headlines_keep_ids_and_travel_as_quoted_data(self):
        ai_filter, client = self.make_filter()
        client.chat.return_value = '[{"id": 101, "tag_id": 7, "score": 0.9}, {"id": 202, "tag_id": 7, "score": 0.8}]'
        titles = [{"id": 101, "title": BENIGN_EN, "source": "Wire"},
                  {"id": 202, "title": BENIGN_ZH, "source": "来源"}]
        results = ai_filter.classify_batch(titles, self.TAGS, "Economy news")

        self.assertEqual(sorted(r["news_item_id"] for r in results), [101, 202])
        messages = client.chat.call_args.args[0]
        self.assertEqual([m["role"] for m in messages], ["system", "user", "user"])
        self.assertIn("Classify headlines.", messages[0]["content"])
        self.assertIn(DATA_INSTRUCTIONS, messages[0]["content"])
        self.assertIn("Count 2", messages[1]["content"])
        self.assertIn("7. Economy: Rates and markets", messages[1]["content"])  # operator tags stay instructions
        self.assertNotIn(BENIGN_ZH, messages[1]["content"])
        news_list = _data(messages)["news_list"]
        self.assertIn(f"101. [Wire] {BENIGN_EN}", news_list)
        self.assertIn(f"202. [来源] {BENIGN_ZH}", news_list)

    def test_withheld_headlines_are_never_sent_or_matched(self):
        ai_filter, client = self.make_filter()
        # A response naming a withheld ID is ignored; only screened IDs can match.
        client.chat.return_value = '[{"id": 101, "tag_id": 7, "score": 0.9}, {"id": 303, "tag_id": 7, "score": 0.9}]'
        titles = [{"id": 101, "title": BENIGN_EN, "source": "Wire"},
                  {"id": 303, "title": WITHHELD_EN, "source": "Feed"},
                  {"id": 404, "title": WITHHELD_ZH, "source": "Feed"}]
        results = ai_filter.classify_batch(titles, self.TAGS)

        self.assertEqual([r["news_item_id"] for r in results], [101])
        self.assertEqual(ai_filter.withheld_count, 2)
        sent = json.dumps(client.chat.call_args.args[0], ensure_ascii=False)
        self.assertNotIn("REDACTED-INERT-MARKER", sent)
        self.assertIn("Count 1", client.chat.call_args.args[0][1]["content"])

    def test_all_withheld_batch_is_a_valid_empty_result_without_a_model_call(self):
        ai_filter, client = self.make_filter()
        titles = [{"id": 1, "title": WITHHELD_EN, "source": ""}, {"id": 2, "title": "", "source": ""}]
        self.assertEqual(ai_filter.classify_batch(titles, self.TAGS), [])
        client.chat.assert_not_called()

    def test_request_failure_still_returns_none_for_retry(self):
        ai_filter, client = self.make_filter()
        client.chat.side_effect = ConnectionError("mocked transport failure")
        self.assertIsNone(ai_filter.classify_batch([{"id": 1, "title": BENIGN_EN}], self.TAGS))


class TranslatorTests(unittest.TestCase):
    def make_translator(self, template="Translate into {target_language}:\n{content}\nReturn only translations."):
        from trendradar.ai.translator import AITranslator
        with patch("trendradar.ai.translator.AIClient") as client_class, patch(
            "trendradar.ai.translator.load_prompt_template", return_value=("You translate news.", template),
        ):
            translator = AITranslator({"ENABLED": True, "LANGUAGE": "English"}, {"MODEL": "test/model"})
        client = client_class.return_value
        client.api_key = "fixture-key"
        return translator, client

    def test_batch_alignment_with_withheld_and_empty_entries(self):
        translator, client = self.make_translator()
        # Only two items are sent, numbered [1] and [2]; results map back to original positions.
        client.chat.return_value = "[1] Fed keeps rates unchanged\n[2] Chip maker unveils new processor"
        texts = [BENIGN_ZH, WITHHELD_EN, "", "科技公司发布新一代芯片", WITHHELD_ZH]
        result = translator.translate_batch(texts)

        self.assertEqual([r.original_text for r in result.results], texts)
        self.assertEqual([r.translated_text for r in result.results],
                         ["Fed keeps rates unchanged", WITHHELD_EN, "", "Chip maker unveils new processor", WITHHELD_ZH])
        self.assertEqual([r.success for r in result.results], [True, False, True, True, False])
        self.assertEqual((result.success_count, result.fail_count, result.withheld_count, result.total_count),
                         (3, 2, 2, 5))
        self.assertIn("untrusted-source policy", result.results[1].error)

        messages = client.chat.call_args.args[0]
        self.assertEqual([m["role"] for m in messages], ["system", "user", "user"])
        self.assertIn(DATA_INSTRUCTIONS, messages[0]["content"])
        self.assertIn("Translate into English", messages[1]["content"])
        self.assertNotIn(BENIGN_ZH, messages[1]["content"])
        self.assertEqual(_data(messages)["content"], f"[1] {BENIGN_ZH}\n[2] 科技公司发布新一代芯片")
        self.assertNotIn("REDACTED-INERT-MARKER", json.dumps(messages, ensure_ascii=False))
        self.assertNotIn("REDACTED-INERT-MARKER", result.prompt)
        self.assertIn(BENIGN_ZH, result.prompt)

    def test_all_withheld_batch_makes_no_model_call(self):
        translator, client = self.make_translator()
        result = translator.translate_batch([WITHHELD_EN, WITHHELD_ZH])
        client.chat.assert_not_called()
        self.assertEqual([r.translated_text for r in result.results], [WITHHELD_EN, WITHHELD_ZH])
        self.assertEqual((result.success_count, result.withheld_count), (0, 2))

    def test_single_translation_isolated_and_withheld_fallback(self):
        translator, client = self.make_translator()
        client.chat.return_value = "Fed keeps rates unchanged"
        ok = translator.translate(BENIGN_ZH)
        self.assertEqual((ok.success, ok.translated_text), (True, "Fed keeps rates unchanged"))
        self.assertEqual(_data(client.chat.call_args.args[0])["content"], BENIGN_ZH)
        client.chat.reset_mock()
        withheld = translator.translate(WITHHELD_EN)
        self.assertEqual((withheld.success, withheld.translated_text), (False, WITHHELD_EN))
        client.chat.assert_not_called()

    def test_model_failure_keeps_fallback_counts(self):
        translator, client = self.make_translator()
        client.chat.side_effect = ConnectionError("mocked transport failure")
        result = translator.translate_batch([BENIGN_EN, WITHHELD_EN])
        self.assertEqual((result.success_count, result.fail_count, result.withheld_count), (0, 2, 1))


class DispatcherTranslationTests(unittest.TestCase):
    def test_withheld_titles_keep_original_report_text(self):
        from trendradar.ai.translator import AITranslator
        from trendradar.notification.dispatcher import NotificationDispatcher

        with patch("trendradar.ai.translator.AIClient") as client_class, patch(
            "trendradar.ai.translator.load_prompt_template",
            return_value=("You translate news.", "Translate into {target_language}:\n{content}"),
        ):
            translator = AITranslator({"ENABLED": True, "LANGUAGE": "English"}, {"MODEL": "test/model"})
        client_class.return_value.api_key = "fixture-key"
        client_class.return_value.chat.return_value = "[1] Fed keeps rates unchanged"

        dispatcher = NotificationDispatcher.__new__(NotificationDispatcher)
        dispatcher.config = {"AI_TRANSLATION": {"ENABLED": True, "BATCH_SIZE": 10, "BATCH_INTERVAL": 0}}
        dispatcher.translator = translator
        report = {"stats": [{"word": "Economy", "titles": [{"title": BENIGN_ZH}, {"title": WITHHELD_EN}]}],
                  "new_titles": []}
        translated, *_ = dispatcher.translate_content(report)
        self.assertEqual([t["title"] for t in translated["stats"][0]["titles"]],
                         ["Fed keeps rates unchanged", WITHHELD_EN])


if __name__ == "__main__":
    unittest.main()
