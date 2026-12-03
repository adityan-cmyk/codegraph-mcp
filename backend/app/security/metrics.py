"""Prometheus metrics for encryption at rest (default registry — exported by
app.core.prom_metrics.exposition() at GET /api/metrics)."""

from prometheus_client import Gauge

ENCRYPTED_VALUES_BY_KEY = Gauge(
    "encrypted_values_by_key",
    "Stored values per encryption / blind-index key id (from rotate --report or the rotate_keys job); "
    "<plaintext> and old key ids must reach 0 before an old key is retired",
    ["table_column", "key_id"],
)
