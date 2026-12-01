from datetime import datetime
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mcp_server.services.data_service import DataService
from mcp_server.tools.storage_sync import StorageSyncTools
from trendradar.storage.base import NewsData, NewsItem
from trendradar.storage.local import LocalStorageBackend


class StorageSyncTests(TestCase):
    def test_sync_downloads_news_database_for_the_mcp_reader(self):
        now = datetime(2026, 9, 5)
        day = now.date().isoformat()
        item = NewsItem(title="Synthetic headline", source_id="sync-fixture", rank=3)

        with TemporaryDirectory() as project_root:
            root = Path(project_root)
            bucket = "test-bucket"
            remote_storage = LocalStorageBackend(root / bucket)
            try:
                remote_data = NewsData(
                    date=day,
                    crawl_time="09:00",
                    items={item.source_id: [item]},
                    id_to_name={item.source_id: "Fixture source"},
                )
                self.assertTrue(remote_storage.save_news_data(remote_data))
            finally:
                remote_storage.cleanup()

            def download_file(bucket_name, remote_key, local_path):
                copyfile(root / bucket_name / remote_key, local_path)

            remote_config = {
                "endpoint_url": "https://example.invalid",
                "bucket_name": bucket,
                "access_key_id": "test-key",
                "secret_access_key": "test-secret",
            }
            tools = StorageSyncTools(project_root)
            tools._config = {"storage": {"remote": remote_config}}
            tools._remote_backend = SimpleNamespace(
                bucket_name=bucket,
                list_remote_dates=lambda: [day],
                s3_client=SimpleNamespace(download_file=download_file),
            )
            with patch("trendradar.utils.time.get_configured_time", return_value=now):
                result = tools.sync_from_remote(days=1)

            self.assertTrue(result["success"], result)
            self.assertEqual(result["data"]["synced_dates"], [day], result)
            news = DataService(project_root).get_news_by_date(
                now, platforms=[item.source_id]
            )
            self.assertEqual(
                [(entry["title"], entry["rank"]) for entry in news],
                [(item.title, item.rank)],
            )
