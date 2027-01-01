"""Offline contract and persistence checks through the application's StorageManager."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from io import BytesIO
from pathlib import Path
from shutil import copyfile
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from botocore.exceptions import IncompleteReadError
from botocore.response import StreamingBody

from trendradar.ai.filter_pipeline import AIFilterPipeline
from trendradar.ai.jev_decisions import JevDecision, JevDecisionKey
from trendradar.storage.manager import StorageManager
from trendradar.storage.base import JevUploadPending


DAY = "2025-12-21"
HISTORICAL = Path(__file__).resolve().parents[1] / "output" / "news" / f"{DAY}.db"


def article(**changes):
    context = dict(date=DAY, source_type="hotlist", source_id="toutiao", news_item_id=1,
                   title="示例 headline", content="Article text", interests_file="interests.txt",
                   interests_hash="interests.txt:hash", tag_version=1, model="jev",
                   model_version="1", policy_version="3")
    context.update(changes)
    return JevDecisionKey.for_article(**context)


MATCH = JevDecision(status="success", relevance_probability=0.91, category_tag_id=1,
                    category_confidence=0.72, newsworthiness="noteworthy", route="lightweight")
UNMATCHED = JevDecision(status="unmatched")


class JevStorageTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.manager = StorageManager(backend_type="local", data_dir=self.root)
        self.addCleanup(self.manager.cleanup)

    def test_historical_sqlite_and_existing_report_scores_survive_migration(self):
        path = self.root / "news" / f"{DAY}.db"
        path.parent.mkdir()
        copyfile(HISTORICAL, path)
        with closing(sqlite3.connect(path)) as db:
            historical = db.execute("SELECT * FROM news_items ORDER BY id").fetchall()
            self.assertGreater(len(historical), 1000)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='jev_decisions'").fetchone())

        # Populate the tables that a pre-Jev AI user would already have.
        self.manager.save_ai_filter_tags([{"tag": "Existing tag"}], 1, "old-hash", DAY, "interests.txt")
        tag_id = self.manager.get_active_ai_filter_tags(DAY, "interests.txt")[0]["id"]
        self.manager.save_ai_filter_results([dict(news_item_id=1, tag_id=tag_id, relevance_score=0.43)], DAY)
        self.manager.save_analyzed_news([1, 2], "hotlist", "interests.txt", "old-hash", {1}, DAY)
        pipeline = AIFilterPipeline({}, self.manager, lambda: datetime.fromisoformat(DAY))

        def old_report():
            rows = self.manager.get_active_ai_filter_results(DAY, "interests.txt")
            tags = self.manager.get_active_ai_filter_tags(DAY, "interests.txt")
            result = pipeline._build_filter_result(rows, tags, total_processed=2)
            return result, pipeline.convert_to_report_data(result)

        previous = old_report()
        self.assertEqual(previous[0].tags[0]["items"][0]["relevance_score"], 0.43)
        self.manager.cleanup()
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TABLE jev_decisions")
            db.commit()

        key = article()
        self.assertEqual(self.manager.get_or_compute_jev_decision(key, lambda: MATCH), MATCH)
        self.assertEqual(self.manager.get_analyzed_news_ids("hotlist", DAY, "interests.txt"), {1, 2})
        self.assertEqual(old_report(), previous)
        self.manager.cleanup()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT * FROM news_items ORDER BY id").fetchall(), historical)
            self.assertEqual(db.execute("SELECT relevance_score FROM ai_filter_results").fetchall(), [(0.43,)])
            self.assertEqual(db.execute("SELECT relevance_probability FROM jev_decisions").fetchall(), [(0.91,)])
        self.assertEqual(self.manager.get_cached_jev_decision(key), MATCH)

    def test_cache_key_invalidates_every_input_and_keeps_version_history(self):
        classify = Mock(return_value=MATCH)
        key = article()
        self.manager.get_or_compute_jev_decision(key, classify)
        self.manager.get_or_compute_jev_decision(article(), classify)
        changes = dict(
            title="different", content="different", date="2025-12-22", source_type="rss",
            source_id="another", news_item_id=2, interests_file="second.txt", interests_hash="changed",
            tag_version=2, model="new-model", model_version="2", policy_version="4", purpose="urgency",
        )
        for field, value in changes.items():
            with self.subTest(field=field):
                changed = article(**{field: value})
                self.assertNotEqual(changed.cache_key, key.cache_key)
                self.assertEqual(self.manager.get_or_compute_jev_decision(changed, classify), MATCH)
        self.assertEqual(classify.call_count, len(changes) + 1)
        self.assertEqual(len(self.manager.get_jev_decision_history(key)), 1)
        db = self.root / "news" / f"{DAY}.db"
        self.assertNotIn(b"Article text", db.read_bytes())

    def test_ttl_expires_at_boundary_and_shorter_current_policy_wins(self):
        key = article()
        classify = Mock(return_value=UNMATCHED)
        with patch("trendradar.storage.manager.time.time", return_value=100):
            self.manager.get_or_compute_jev_decision(key, classify, ttl_seconds=10)
        for now, ttl, expected in ((109, 10, UNMATCHED), (106, 5, None), (99, 50, None), (110, 20, None)):
            with patch("trendradar.storage.manager.time.time", return_value=now):
                self.assertEqual(self.manager.get_cached_jev_decision(key, ttl_seconds=ttl), expected)
        with patch("trendradar.storage.manager.time.time", return_value=110):
            self.manager.get_or_compute_jev_decision(key, classify, ttl_seconds=0)
            self.manager.get_or_compute_jev_decision(key, classify, ttl_seconds=0)
        self.assertEqual(classify.call_count, 3)
        with self.assertRaises(ValueError):
            self.manager.get_or_compute_jev_decision(key, classify, ttl_seconds=-1)
        self.assertEqual(classify.call_count, 3)

    def test_failed_invalid_and_abstained_attempts_are_individually_retryable(self):
        key = article()
        classify = Mock(side_effect=[
            TimeoutError("do not persist private exception text"), object(),
            ValueError("malformed answer"), JevDecision.from_adapter_failure("abstain"), UNMATCHED,
        ])
        actual = [self.manager.get_or_compute_jev_decision(key, classify) for _ in range(6)]
        self.assertEqual([d.status for d in actual], ["failed", "failed", "failed", "abstain", "unmatched", "unmatched"])
        self.assertEqual([d.error_code for d in actual[:3]], ["timeout", "invalid_response", "invalid_response"])
        self.assertEqual(classify.call_count, 5)
        records = self.manager.get_jev_decision_history(key)
        self.assertEqual([r.decision for r in records], actual[:5][::-1])
        self.assertTrue(all(r.expires_at is None for r in records[1:]))
        self.assertEqual(self.manager.get_analyzed_news_ids("hotlist", DAY, "interests.txt"), set())
        self.assertNotIn(b"private exception text", (self.root / "news" / f"{DAY}.db").read_bytes())
        self.manager.save_jev_decision(key, JevDecision.from_adapter_failure("quota"))
        self.assertIsNone(self.manager.get_cached_jev_decision(key))
        self.assertEqual(self.manager.get_or_compute_jev_decision(article(news_item_id=2), lambda: MATCH), MATCH)

    def test_malformed_outputs_and_untrusted_identifiers(self):
        invalid = [dict(status="success"), dict(status="failed", error_code="raw exception"),
                   dict(status="unmatched", category_tag_id=1), dict(status="abstain", route="deep"),
                   dict(status="success", relevance_probability=float("nan")),
                   dict(status="success", category_confidence=1.01),
                   dict(status="success", category_tag_id=True), dict(status="success", route="secret-model")]
        for output in invalid:
            with self.subTest(output=output), self.assertRaises(ValueError):
                JevDecision(**output)
        for values in (dict(date="../outside"), dict(source_type="other"), dict(source_id=""),
                       dict(news_item_id=False), dict(tag_version=-1), dict(model_version="")):
            with self.subTest(values=values), self.assertRaises(ValueError):
                article(**values)
        self.assertNotEqual(article(title="a", content="bc").cache_key, article(title="ab", content="c").cache_key)

    def test_parallel_requests_share_one_call_and_do_not_share_sqlite_connections(self):
        entered = Event()
        release = Event()

        def classify():
            entered.set()
            self.assertTrue(release.wait(5))
            return MATCH

        callback = Mock(side_effect=classify)
        with ThreadPoolExecutor(max_workers=4) as workers:
            one = workers.submit(self.manager.get_or_compute_jev_decision, article(), callback)
            self.assertTrue(entered.wait(5))
            two = workers.submit(self.manager.get_or_compute_jev_decision, article(), callback)
            independent = workers.submit(self.manager.get_or_compute_jev_decision, article(source_type="rss"), lambda: UNMATCHED)
            self.assertEqual(independent.result(timeout=5), UNMATCHED)
            release.set()
            self.assertEqual(one.result(timeout=5), MATCH)
            self.assertEqual(two.result(timeout=5), MATCH)
        self.assertEqual(callback.call_count, 1)
        self.assertEqual(len(self.manager.get_jev_decision_history(article())), 1)

    def test_remote_batch_and_public_pull_read_the_same_sqlite_ledger(self):
        remote_key = f"news/{DAY}.db"
        objects = {remote_key: HISTORICAL.read_bytes()}
        s3 = Mock()
        s3.head_object.side_effect = lambda Bucket, Key: {"ContentLength": len(objects[Key])}
        s3.get_object.side_effect = lambda Bucket, Key: {
            "Body": StreamingBody(BytesIO(objects[Key]), len(objects[Key]))}
        s3.put_object.side_effect = lambda **request: objects.update({request["Key"]: request["Body"]})
        config = dict(bucket_name="fixture", access_key_id="test", secret_access_key="test",
                      endpoint_url="https://example.invalid")
        remote = StorageManager(backend_type="remote", remote_config=config)
        self.addCleanup(remote.cleanup)
        pull = StorageManager(backend_type="local", remote_config=config, data_dir=self.root,
                              pull_enabled=True, pull_days=1)
        self.addCleanup(pull.cleanup)
        with patch("trendradar.storage.remote.boto3.client", return_value=s3):
            # An interrupted download must not masquerade as a usable local DB.
            download = s3.get_object.side_effect
            s3.get_object.side_effect = lambda **_: {"Body": StreamingBody(BytesIO(b"partial"), 50)}
            with self.assertRaises(IncompleteReadError):
                remote.get_jev_decision_history(article())
            self.assertEqual(list((remote.get_backend().temp_dir / "news").iterdir()), [])
            s3.get_object.side_effect = download
            remote.begin_batch()
            remote.save_jev_decision(article(), MATCH)
            remote.save_jev_decision(article(source_type="rss"), UNMATCHED)
            s3.put_object.assert_not_called()
            remote.end_batch()
            self.assertEqual(s3.put_object.call_count, 1)
            self.assertEqual(set(objects), {remote_key})
            s3.put_object.side_effect = OSError("offline fixture write failed")
            with self.assertRaises(OSError):
                remote.save_jev_decision(article(), JevDecision.from_adapter_failure("timeout"))
            s3.put_object.side_effect = lambda **request: objects.update({request["Key"]: request["Body"]})
            self.assertIsNone(remote.get_cached_jev_decision(article()))
            self.assertEqual(s3.put_object.call_count, 3)
            upload = s3.put_object.side_effect
            remote.begin_batch()
            remote.save_jev_decision(article(source_type="rss"), UNMATCHED)
            s3.put_object.side_effect = OSError("offline batch write failure")
            with self.assertRaises(JevUploadPending):
                remote.end_batch()
            with self.assertRaisesRegex(JevUploadPending, "awaiting upload"):
                remote.cleanup()
            self.assertTrue((remote.get_backend().temp_dir / remote_key).is_file())
            s3.put_object.side_effect = upload
            remote.end_batch()
            with patch("trendradar.storage.remote.RemoteStorageBackend._get_configured_time",
                       return_value=datetime.fromisoformat(DAY)):
                self.assertEqual(pull.pull_from_remote(), 1)
                self.assertEqual(pull.pull_from_remote(), 0)
        self.assertEqual([r.decision.status for r in pull.get_jev_decision_history(article())],
                         ["failed", "success"])
        self.assertEqual(pull.get_cached_jev_decision(article(source_type="rss")), UNMATCHED)
        self.assertGreater(len(pull.get_all_news_ids(DAY)), 1000)
