"""Offline regression coverage for the Jev settings loaded from YAML."""

import io
import os
import tempfile
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, asdict
from pathlib import Path
from unittest.mock import patch

import yaml

# Package initialization imports LiteLLM, which can fetch its model cost map.
with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from trendradar.core.jev_config import JevConfig
    from trendradar.core.loader import load_config


CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


class JevConfigTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.config_path = Path(directory) / "config.yaml"
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(redirect_stdout(io.StringIO()))

    def _load_values(self, values):
        self.config_path.write_text(yaml.safe_dump(values), encoding="utf-8")
        return load_config(str(self.config_path))

    def _assert_default_settings(self, settings):
        self.assertIsInstance(settings, JevConfig)
        self.assertEqual(
            asdict(settings),
            {
                "enabled": False,
                "mode": "off",
                "model": "",
                "timeout_seconds": 10.0,
                "max_concurrency": 1,
                "max_requests_per_run": 20,
                "failure_policy": "fallback",
            },
        )
        self.assertEqual(settings.effective_mode, "off")

    def _assert_invalid_section(self, section, field="jev", redacted=()):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            with self.assertRaises(ValueError) as raised:
                self._load_values({"jev": section})
        self.assertIn(field, str(raised.exception))
        diagnostics = output.getvalue() + "".join(
            traceback.format_exception(raised.exception)
        )
        for value in redacted:
            self.assertNotIn(value, diagnostics)

    def test_omitted_empty_and_null_sections_default_off(self):
        for values in ({}, {"jev": {}}, {"jev": None}):
            with self.subTest(values=values):
                self._assert_default_settings(self._load_values(values)["JEV"])

    def test_shipped_templates_explicitly_default_off(self):
        for name in ("config.yaml", "config.en.yaml"):
            with self.subTest(name=name):
                path = CONFIG_DIR / name
                section = yaml.safe_load(path.read_text(encoding="utf-8"))["jev"]
                self.assertIs(section["enabled"], False)
                self.assertEqual(section["mode"], "off")
                self._assert_default_settings(load_config(str(path))["JEV"])

    def test_loaded_settings_are_frozen(self):
        settings = self._load_values({})["JEV"]
        with self.assertRaises(FrozenInstanceError):
            settings.enabled = True

    def test_staged_modes_and_enabled_off_need_no_model(self):
        for enabled, mode in ((False, "shadow"), (False, "hybrid"), (True, "off")):
            with self.subTest(enabled=enabled, mode=mode):
                section = {"enabled": enabled, "mode": mode}
                settings = self._load_values({"jev": section})["JEV"]
                self.assertIs(settings.enabled, enabled)
                self.assertEqual(settings.mode, mode)
                self.assertEqual(settings.model, "")
                self.assertEqual(settings.effective_mode, "off")

    def test_modes_and_numeric_boundaries_with_independent_models(self):
        for mode, timeout, concurrency, budget in (
            ("shadow", 0.25, 1, 1),
            ("hybrid", 60, 8, 100),
        ):
            with self.subTest(mode=mode):
                section = {
                    "enabled": True,
                    "mode": mode,
                    "model": "jev-fixture-model",
                    "timeout_seconds": timeout,
                    "max_concurrency": concurrency,
                    "max_requests_per_run": budget,
                    "failure_policy": "fallback",
                }
                with patch.dict(os.environ, {"AI_MODEL": "fixture/litellm-override"}):
                    config = self._load_values(
                        {"ai": {"model": "fixture/litellm"}, "jev": section}
                    )
                self.assertEqual(config["AI"]["MODEL"], "fixture/litellm-override")
                settings = config["JEV"]
                self.assertIsInstance(settings, JevConfig)
                self.assertEqual(asdict(settings), section)
                self.assertIs(type(settings.timeout_seconds), float)
                self.assertEqual(settings.effective_mode, mode)

    def test_active_modes_require_their_own_nonblank_model(self):
        for mode in ("shadow", "hybrid"):
            for model_settings in ({}, {"model": ""}, {"model": " \t"}):
                with self.subTest(mode=mode, model_settings=model_settings):
                    with self.assertRaisesRegex(ValueError, r"jev\.model"):
                        self._load_values(
                            {
                                "ai": {"model": "fixture/litellm"},
                                "jev": {"enabled": True, "mode": mode, **model_settings},
                            }
                        )

    def test_invalid_fields_are_rejected_even_when_disabled(self):
        invalid_values = {
            "enabled": (1, "true", None),
            "mode": (False, "OFF", "unsupported", None),
            "model": (7, False, None),
            "timeout_seconds": (
                True, "10", 0, -1, 60.001, 10**309, float("nan"), float("inf"),
                -float("inf"), None,
            ),
            "max_concurrency": (True, "1", 1.0, 0, 9, None),
            "max_requests_per_run": (True, "20", 20.0, 0, 101, None),
            "failure_policy": (False, "Fallback", "fallback ", None),
        }
        for field, values in invalid_values.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self._assert_invalid_section({field: value}, f"jev.{field}")

    def test_malformed_sections_and_diagnostics_are_redacted(self):
        marker = "unexpected-fixture-value"
        for section in (False, 0, "", [], [marker], marker):
            with self.subTest(section=section):
                self._assert_invalid_section(section, redacted=(marker,))
        unknown_key = "unknown-fixture-key"
        self._assert_invalid_section(
            {unknown_key: marker}, redacted=(unknown_key, marker)
        )
        self._assert_invalid_section(
            {"mode": marker}, "jev.mode", redacted=(marker,)
        )
        self._assert_invalid_section(
            {"model": [marker]}, "jev.model", redacted=(marker,)
        )

    def test_missing_or_disabled_section_preserves_existing_ai_and_filter_settings(self):
        values = {
            "ai": {"model": "fixture/litellm", "extra_params": {"top_p": 0.7}},
            "ai_analysis": {"enabled": True},
            "ai_translation": {"enabled": True, "scope": {"rss": False}},
            "ai_filter": {"enabled": True, "min_score": 0.4},
            "filter": {"priority_sort_enabled": True},
        }
        without_jev = self._load_values(values)
        with_disabled_jev = self._load_values(
            {**values, "jev": {"enabled": False, "mode": "hybrid"}}
        )
        self.assertEqual(without_jev["AI"]["MODEL"], "fixture/litellm")
        self.assertEqual(without_jev["AI"]["EXTRA_PARAMS"], {"top_p": 0.7})
        self.assertTrue(without_jev["AI_ANALYSIS"]["ENABLED"])
        self.assertTrue(without_jev["AI_TRANSLATION"]["ENABLED"])
        self.assertFalse(without_jev["AI_TRANSLATION"]["SCOPE"]["RSS"])
        self.assertEqual(without_jev["AI_FILTER"]["MIN_SCORE"], 0.4)
        self.assertEqual(
            without_jev["FILTER"], {"METHOD": "ai", "PRIORITY_SORT_ENABLED": True}
        )
        for key in ("AI", "AI_ANALYSIS", "AI_TRANSLATION", "AI_FILTER", "FILTER"):
            with self.subTest(key=key):
                self.assertEqual(with_disabled_jev[key], without_jev[key])
        self.assertEqual(with_disabled_jev["JEV"].effective_mode, "off")


if __name__ == "__main__":
    unittest.main()
