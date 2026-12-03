"""Dedicated index-writer process (`python -m app.indexer`) and the control
plane shared with the API process: active-build pointer, pointer follower,
retention against serving heartbeats, and the index job queue.
See docs/operations.md "Indexer process" and ADR-006."""
