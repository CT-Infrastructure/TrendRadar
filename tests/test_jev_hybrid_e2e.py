"""Offline end-to-end check of Jev hybrid filtering through the real application path (issue #7).

Each scenario runs ``NewsAnalyzer.run()`` from ``trendradar.__main__`` in a fresh temporary
directory. It uses the shipped config, real SQLite storage, the real AI filter pipeline, the
real scheduler and the real HTML report writer. Only the providers are fake:

- the platform crawler (``DataFetcher.crawl_websites``) returns fixed headlines;
- LiteLLM (``AIClient.chat``) answers tag extraction and classification from keyword rules;
- Jev is a scripted decision client installed in place of ``JevClient``.

Sockets are blocked, notifications are disabled and also patched to fail, and AI analysis,
translation and RSS are off, so nothing leaves the process. The thresholds below are test
values chosen to exercise each branch. They are not calibrated and authorize nothing.

Run as a script with ``--snapshot <scenario>`` to print the normalized outputs as JSON. Running
the defaults snapshot against the pre-change tree (PYTHONPATH=<base checkout>) proves the
defaults are identical to the code before this change. The snapshot mode imports nothing
added by this change.
"""

from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ROLLBACK_ENV = "TRENDRADAR_JEV_HYBRID_ROLLBACK"
REPORT_MODES = ("daily", "current", "incremental")

PLATFORMS = [{"id": "fake-tech", "name": "Fake Tech"}, {"id": "fake-cars", "name": "Fake Cars"}]
HEADLINES = {
    "fake-tech": ["OpenAI ships a new reasoning model", "Nvidia expands chip output",
                  "Sponsored: the best mattress of the year", "TSMC opens a new chip plant",
                  "AI startup raises a seed round", "Celebrity gossip roundup"],
    "fake-cars": ["BYD launches a new electric car", "Tesla cuts electric car prices"],
}
# The fake LiteLLM's answer for each headline. A headline missing here is a valid no-match.
LLM_TAGS = {
    "OpenAI ships a new reasoning model": "AI", "Nvidia expands chip output": "Chips",
    "TSMC opens a new chip plant": "Chips", "AI startup raises a seed round": "AI",
    "BYD launches a new electric car": "EV", "Tesla cuts electric car prices": "EV",
}
TAGS = [("AI", "Artificial intelligence"), ("Chips", "Semiconductors"), ("EV", "Electric vehicles")]
# Test-only values that exercise each branch. Not calibrated; never use them as rollout values.
TEST_THRESHOLDS = {"relevance_threshold": .7, "tag_confidence_threshold": .6}
HYBRID_ACTIVE = {"rollout": "active", "canary_percent": 0, "rollback": False,
                 "rejection_threshold": None, **TEST_THRESHOLDS}

# Which headline exercises which fallback trigger. Every trigger's Jev answer, if it were
# applied, would differ from LiteLLM's, so a leak shows up in the outputs.
JEV_SCRIPT = {
    "OpenAI ships a new reasoning model": ("success", "AI", .95, .9),       # confident: accepted
    "Nvidia expands chip output": ("success", "EV", .9, .3),               # low tag confidence
    "AI startup raises a seed round": ("success", "EV", .4, .9),           # low relevance
    "Sponsored: the best mattress of the year": ("abstain",),              # abstention
    "BYD launches a new electric car": ("api_error",),                     # service error
    "TSMC opens a new chip plant": ("timeout",),                           # timeout
    "Tesla cuts electric car prices": ("budget_exhausted",),               # budget exhaustion
    "Celebrity gossip roundup": ("success", "AI", .9, .9, "fallback"),     # adapter did not say apply
}
FALLBACK_HEADLINES = sorted(set(JEV_SCRIPT) - {"OpenAI ships a new reasoning model"})


def fake_crawl(self, ids, request_interval, domain_rules=None):
    results, id_to_name = {}, {}
    for entry in ids:
        pid, name = entry if isinstance(entry, tuple) else (entry, entry)
        id_to_name[pid] = name
        results[pid] = {title: {"ranks": [rank], "url": f"https://example.invalid/{pid}/{rank}",
                                "mobileUrl": ""}
                        for rank, title in enumerate(HEADLINES.get(pid, []), start=1)}
    return results, id_to_name, []


class FakeLiteLLM:
    """Stands in for AIClient.chat: tag extraction and keyword-rule classification."""
    classified: list = []

    def chat(self, messages, **kwargs):
        text = "\n".join(m["content"] for m in messages)
        # Classification sends a separate JSON data message. Also accept the
        # legacy prompt so the snapshot mode can still run against older trees.
        try:
            data = json.loads(messages[-1]["content"])
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("trust") == "untrusted":
            sources = data["sources"]["news_list"]
        else:
            sources = text
        news = re.findall(r"^(\d+)\. \[[^\]]*\] (.+)$", sources, re.M)
        if not news:
            return json.dumps({"tags": [{"tag": t, "description": d} for t, d in TAGS]})
        tag_ids = {name: int(i) for i, name in re.findall(r"^(\d+)\. ([^:\n]+):", text, re.M)}
        FakeLiteLLM.classified.extend(title for _, title in news)
        return json.dumps([{"id": int(i), "tag_id": tag_ids[LLM_TAGS[title]], "score": .8}
                           for i, title in news if title in LLM_TAGS and LLM_TAGS[title] in tag_ids])


class FakeJev:
    """Scripted decision client. It never opens a connection."""
    asked: list = []

    def __init__(self, settings=None, **kwargs):
        pass

    def decide(self, *, state, questions, failure_policy=None):
        from trendradar.ai.jev_client import DecisionAnswer, DecisionResult, DecisionStatus

        title = state["headline"]
        FakeJev.asked.append(title)
        script = JEV_SCRIPT[title]
        if script[0] != "success":
            status = DecisionStatus(script[0])
            return DecisionResult(status, "abstain" if script[0] == "abstain" else "fallback")
        _, tag, relevance, confidence, *action = script
        criteria = questions["category"].criteria
        label = next(lab for lab, text in criteria.items() if text and text.startswith(f"{tag}:"))
        return DecisionResult(DecisionStatus.SUCCESS, action[0] if action else "apply", {
            "relevant": DecisionAnswer("noul", relevance),
            "category": DecisionAnswer("choice", label, confidence, {label: confidence}),
        })


def _blocked(*args, **kwargs):
    raise AssertionError("network or notification attempted in an offline test")


_TIME = re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}|\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}[:\-]\d{2}(?:[:\-]\d{2})?")


def _normalize(html: str) -> str:
    return _TIME.sub("<t>", html)


def run_app(*, report_mode="daily", jev=None, hybrid=None, drop_hybrid=False, environ=None,
            jev_client=True):
    """Run NewsAnalyzer end to end in a temp dir. Return normalized, comparable outputs."""
    from trendradar.core.loader import load_config
    from trendradar.__main__ import NewsAnalyzer

    FakeLiteLLM.classified, FakeJev.asked = [], []
    env = {k: v for k, v in os.environ.items() if k != ROLLBACK_ENV} | (environ or {})
    cwd = os.getcwd()
    log = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        (Path(tmp) / "config").symlink_to(ROOT / "config")
        os.chdir(tmp)
        stack.callback(os.chdir, cwd)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        # The storage manager is a process-wide singleton; give every run its own fresh one.
        stack.enter_context(patch("trendradar.storage.manager._storage_manager", None))
        stack.enter_context(patch.object(socket.socket, "connect", _blocked))
        stack.enter_context(patch("trendradar.__main__.DataFetcher.crawl_websites", fake_crawl))
        stack.enter_context(patch("trendradar.ai.client.AIClient.chat", FakeLiteLLM.chat))
        # The real notification gate runs (ENABLE_NOTIFICATION is false); any sender call fails the test.
        stack.enter_context(patch("requests.Session.request", _blocked))
        stack.enter_context(patch("smtplib.SMTP", _blocked))
        stack.enter_context(patch("smtplib.SMTP_SSL", _blocked))
        stack.enter_context(patch("trendradar.__main__.NewsAnalyzer._should_open_browser", lambda self: False))
        stack.enter_context(patch("webbrowser.open", _blocked))
        if jev_client:
            stack.enter_context(patch("trendradar.context.JevClient", FakeJev))
        stack.enter_context(redirect_stdout(log))

        cfg = load_config(str(ROOT / "config" / "config.en.yaml"))
        cfg.update(PLATFORMS=PLATFORMS, REPORT_MODE=report_mode, ENABLE_NOTIFICATION=False, DEBUG=True,
                   ENABLE_CRAWLER=True)
        cfg["FILTER"]["METHOD"] = "ai"
        cfg["SCHEDULE"] = {**cfg.get("SCHEDULE", {}), "enabled": False}
        cfg["RSS"]["ENABLED"] = False
        cfg["AI_ANALYSIS"]["ENABLED"] = False
        cfg["AI_TRANSLATION"]["ENABLED"] = False
        cfg["AI_FILTER"]["BATCH_INTERVAL"] = 0
        cfg["STORAGE"]["BACKEND"] = "local"
        cfg["STORAGE"]["LOCAL"]["DATA_DIR"] = str(Path(tmp) / "output")
        if jev is not None:
            cfg["JEV"] = {**cfg["JEV"], **jev}
        if hybrid is not None:
            cfg["AI_FILTER"]["JEV_HYBRID"] = {**cfg["AI_FILTER"]["JEV_HYBRID"], **hybrid}
        if drop_hybrid:
            cfg["AI_FILTER"].pop("JEV_HYBRID", None)

        NewsAnalyzer(cfg).run()

        html_path = Path(tmp) / "output" / "html" / "latest" / f"{report_mode}.html"
        if not html_path.exists():
            raise AssertionError("no HTML report was written:\n" + log.getvalue()[-3000:])
        html = _normalize(html_path.read_text(encoding="utf-8"))
        matches, analyzed, decisions = [], [], []
        for db in sorted((Path(tmp) / "output").rglob("*.db")):
            with sqlite3.connect(db) as conn:
                names = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
                if "ai_filter_results" in names:
                    matches += conn.execute(
                        "select n.title, t.tag, r.source_type, r.relevance_score from ai_filter_results r "
                        "join news_items n on n.id = r.news_item_id join ai_filter_tags t on t.id = r.tag_id "
                        "where r.status = 'active' order by n.title").fetchall()
                if "ai_filter_analyzed_news" in names:
                    analyzed += conn.execute(
                        "select n.title, a.matched from ai_filter_analyzed_news a "
                        "join news_items n on n.id = a.news_item_id order by n.title").fetchall()
                if "jev_decisions" in names:
                    decisions += conn.execute(
                        "select n.title, d.status, d.relevance_probability from jev_decisions d "
                        "join news_items n on n.id = d.news_item_id "
                        "where d.source_type = 'hotlist' order by n.title").fetchall()
        return {
            "html": html,
            "matches": [list(m) for m in matches],
            "analyzed": [list(a) for a in analyzed],
            "decisions": decisions,
            "llm_classified": sorted(FakeLiteLLM.classified),
            "jev_asked": sorted(FakeJev.asked),
            "log": log.getvalue(),
        }


def comparable(out):
    return {k: out[k] for k in ("html", "matches", "analyzed", "llm_classified")}


class EndToEndHybridTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        # The current behaviour: shipped settings (Jev off, hybrid off), no Jev client at all.
        cls.legacy = {m: run_app(report_mode=m, jev_client=False) for m in REPORT_MODES}

    def test_legacy_run_is_a_real_report(self):
        out = self.legacy["daily"]
        self.assertIn("OpenAI ships a new reasoning model", out["html"])
        self.assertEqual(len(out["matches"]), len(LLM_TAGS))
        self.assertEqual(out["llm_classified"], sorted(t for ts in HEADLINES.values() for t in ts))
        self.assertEqual(out["jev_asked"], [])

    def test_a_defaults_are_identical_to_current_behaviour(self):
        for mode in REPORT_MODES:
            for kwargs in ({}, {"drop_hybrid": True},
                           {"jev": {"enabled": True, "mode": "hybrid"}},   # Jev on, hybrid settings untouched
                           {"hybrid": {"rollout": "active"}, "jev": {"enabled": True, "mode": "hybrid"}}):
                with self.subTest(mode=mode, **{k: str(v) for k, v in kwargs.items()}):
                    out = run_app(report_mode=mode, **kwargs)
                    self.assertEqual(comparable(out), comparable(self.legacy[mode]))
                    if "hybrid" not in kwargs:
                        self.assertEqual(out["jev_asked"], [])

    def test_b_each_fallback_trigger_yields_the_existing_litellm_result(self):
        for mode in REPORT_MODES:
            with self.subTest(mode=mode):
                out = run_app(report_mode=mode, jev={"enabled": True, "mode": "hybrid"}, hybrid=HYBRID_ACTIVE)
                legacy = self.legacy[mode]
                # Only the confident headline skipped LiteLLM; every trigger went to LiteLLM.
                self.assertEqual(out["llm_classified"], FALLBACK_HEADLINES)
                self.assertEqual(out["jev_asked"], sorted(JEV_SCRIPT))
                self.assertEqual([d[0] for d in out["decisions"]], sorted(JEV_SCRIPT))
                self.assertIn(("OpenAI ships a new reasoning model", "success", .95), out["decisions"])
                self.assertIn(["OpenAI ships a new reasoning model", "AI", "hotlist", 1.0], out["matches"])
                # The confident Jev answer agrees with LiteLLM, so reports and analyzed state match legacy.
                self.assertEqual(out["html"], legacy["html"])
                self.assertEqual(out["analyzed"], legacy["analyzed"])
                self.assertEqual([m[:3] for m in out["matches"]], [m[:3] for m in legacy["matches"]])
                for title in FALLBACK_HEADLINES:
                    self.assertEqual([m for m in out["matches"] if m[0] == title],
                                     [m for m in legacy["matches"] if m[0] == title], title)
                line = next(l for l in out["log"].splitlines() if l.startswith("[Jev Hybrid]"))
                self.assertIn("mode=apply", line)
                self.assertIn("accepted=1 rejected=0 fallback=7 abstained=1", line)
                for reason in ("abstain:1", "error:api_error:1", "error:budget_exhausted:1", "error:timeout:1",
                               "low_relevance:1", "low_tag_confidence:1", "not_applied:1"):
                    self.assertIn(reason, line)

    def test_b_control_lower_thresholds_change_the_output(self):
        """Sensitivity check: if a low-confidence answer were applied, the comparison would catch it."""
        out = run_app(jev={"enabled": True, "mode": "hybrid"},
                      hybrid={**HYBRID_ACTIVE, "tag_confidence_threshold": .2})
        self.assertNotEqual(out["matches"], self.legacy["daily"]["matches"])
        self.assertIn(["Nvidia expands chip output", "EV", "hotlist", 1.0], out["matches"])
        self.assertIn(("Nvidia expands chip output", "success", .9), out["decisions"])

    def test_c_rollback_restores_legacy_behaviour(self):
        for mode in REPORT_MODES:
            for kwargs in ({"hybrid": {**HYBRID_ACTIVE, "rollback": True}},
                           {"hybrid": HYBRID_ACTIVE, "environ": {ROLLBACK_ENV: "1"}}):
                with self.subTest(mode=mode, env="environ" in kwargs):
                    out = run_app(report_mode=mode, jev={"enabled": True, "mode": "hybrid"}, **kwargs)
                    self.assertEqual(comparable(out), comparable(self.legacy[mode]))
                    self.assertEqual(out["jev_asked"], [])
                    self.assertIn("[Jev Hybrid] Off:", out["log"])


def _snapshot(scenario: str) -> dict:
    if scenario == "defaults":
        out = run_app(jev_client=False)
    elif scenario == "defaults-all-modes":
        return {m: comparable(run_app(report_mode=m, jev_client=False)) for m in REPORT_MODES}
    else:
        raise SystemExit(f"unknown scenario {scenario}")
    return comparable(out)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--snapshot":
        print(json.dumps(_snapshot(sys.argv[2]), ensure_ascii=False, sort_keys=True))
    else:
        unittest.main()
