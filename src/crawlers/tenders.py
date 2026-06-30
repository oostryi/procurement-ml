from procurement_ml.config import TenderCrawlerConfig
from procurement_ml.core.bookkeeping import BookkeepingStore
from procurement_ml.core.feed_walker import crawl
from procurement_ml.core.http_client import ApiClient
from procurement_ml.core.snapshot_writer import SnapshotWriter

STREAM = "tenders"


def run(config: TenderCrawlerConfig) -> None:
    client = ApiClient(config.base_url, config.min_interval_s, config.max_retries)
    store = BookkeepingStore(config.db_path)
    with SnapshotWriter(config.raw_dir, STREAM) as writer:
        crawl(client, store, writer, STREAM, config.feed_path, start_offset=config.start_offset, max_pages=config.max_pages, descending=config.descending)
    store.close()
