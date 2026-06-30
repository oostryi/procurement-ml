import logging
from collections.abc import Callable

from procurement_ml.core.bookkeeping import BookkeepingStore
from procurement_ml.core.http_client import ApiClient, FetchError
from procurement_ml.core.snapshot_writer import SnapshotWriter

log = logging.getLogger(__name__)


def crawl(
    client: ApiClient,
    store: BookkeepingStore,
    writer: SnapshotWriter,
    stream: str,
    feed_path: str,
    parse_detail: Callable[[dict], dict] | None = None,
    start_offset: str | None = None,
    max_pages: int | None = None,
    descending: bool = False,
) -> None:
    """Generic two-stage discovery → detail feed walker.

    Offset is committed to SQLite only after each batch's details are
    durably written to Parquet, guaranteeing resume-without-gaps if the
    process dies mid-batch (at most one batch is reprocessed, never skipped).

    start_offset: used only when there is no committed offset (first run).
    For tenders this should be the float-epoch string for 2023-01-01 so the
    crawler does not walk the entire pre-2023 history.

    max_pages: stop after this many feed pages regardless of feed state.
    The offset is committed so the next run resumes cleanly from that point.
    None = run until the feed is exhausted.

    descending: when True adds descending=1 to every request so the feed
    walks newest → oldest. Use a separate db_path from ascending crawls of
    the same stream — they cannot share an offset.
    """
    offset = store.get_offset(stream)
    if offset is None:
        offset = start_offset
    params: dict = {"feed": "changes", "limit": 100}
    if descending:
        params["descending"] = "1"
    if offset is not None:
        params["offset"] = offset

    pages_fetched = 0
    while True:
        page = client.get_json(feed_path, params)
        items = page.get("data", [])
        if not items:
            log.info("stream=%s reached end of feed", stream)
            break

        for item in items:
            store.upsert_entity(stream, item["id"], item["dateModified"])

        for entity_id in store.pending(stream):
            try:
                detail = client.get_json(f"{feed_path}/{entity_id}")["data"]
                payload = parse_detail(detail) if parse_detail else detail
                writer.append(
                    entity_id,
                    detail.get("dateModified", ""),
                    payload,
                    str(params.get("offset", "")),
                )
                store.mark_fetched(stream, entity_id)
            except FetchError:
                store.mark_failed(stream, entity_id)
                log.warning("stream=%s entity=%s fetch failed", stream, entity_id)

        nxt = page.get("next_page", {}).get("offset")
        if nxt is None:
            log.warning("stream=%s next_page.offset absent mid-feed; halting without commit", stream)
            break

        writer.flush()  # durable before the offset is committed; crash here re-processes batch, never skips
        store.commit_offset(stream, str(nxt))
        params["offset"] = nxt
        pages_fetched += 1
        log.info("stream=%s offset=%s batch=%d pages=%d", stream, nxt, len(items), pages_fetched)

        if max_pages is not None and pages_fetched >= max_pages:
            log.info("stream=%s reached max_pages=%d; stopping", stream, max_pages)
            break
