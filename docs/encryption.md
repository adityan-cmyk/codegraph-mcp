# Encryption at rest and in transit

What is encrypted, with which keys, how to rotate them, and what happens if
a key is lost. Code: `backend/app/security/` (`crypto.py` keyring and
envelope, `registry.py` the one list of encrypted columns, `rotate.py`
rotation CLI/job, `redis_fields.py` Redis counters).

## Threat model

| Threat | Covered by |
|---|---|
| Stolen / leaked Postgres dump, volume snapshot or backup file | Application-level column encryption + `age`-encrypted backups |
| Read access to the Postgres or Redis data directory (host user, misconfigured volume, decommissioned disk) | Column encryption (Postgres), payload / label encryption (Redis), disk encryption (everything else) |
| Someone on the LAN / tailnet reading or tampering with traffic | Caddy TLS (`tls` profile), Redis `requirepass`, Weaviate API key, Postgres SCRAM, optional `sslmode` |
| An attacker who can run code in the backend or indexer container | **Not covered** — the process holds the keys by design. Contain it with the existing hardening (`docs/security.md`). |
| Moving a ciphertext into another column or row type | AES-GCM associated data = `"<table>.<column>"` — decryption fails |

The keys live in the backend/indexer environment (or a mounted secret file),
never in Postgres, Redis or the backups. Code at rest in Postgres is
protected against anyone who gets the database but not the keys.

## Format

**Envelope (per value):** a fresh random 256-bit data key (DEK) encrypts the
value with AES-256-GCM (12-byte random nonce, associated data
`"<table>.<column>"`); the DEK is wrapped by the master key with AES key wrap
(RFC 3394). Stored as

```
enc:v1:<key_id>:<b64 wrapped_dek>:<b64 nonce>:<b64 ciphertext+tag>
```

(standard base64 with padding). JSON/JSONB columns store `{"enc": "<token>"}`.
BYTEA columns (and Redis payloads) store the same token as ASCII bytes.
Values that do not start with `enc:` are read as plaintext (rows written
before encryption was enabled keep working; rotation encrypts them).
The format is byte-compatible with the `oncall-assistant` branch.

**Blind index (deterministic lookups):**
`bi:v1:<key_id>:<b64 HMAC-SHA256(key, context || 0x00 || value)>` — equality
only; leaks which rows share a value, nothing else.

## What is encrypted

Single source: `backend/app/security/registry.py` (`ENCRYPTED_COLUMNS`,
`BLIND_INDEXES`). Rotation and `--report` cover exactly that list.

| Table.column | Kind | Lookup |
|---|---|---|
| `index_code_chunks.content` | text | — (rotation walks `chunk_id`) |
| `code_observations.detail` | text | — |
| `embedding_cache.vector` | bytes | key (content hash) stays plaintext |
| `search_feedback.query_text`, `.reason` | text | `query_bidx` = blind index of the normalized query |
| `query_expansion.query_text` | text | `query_bidx` (unique with `expansion_term`) |
| `query_patterns.query_text` | text | `query_bidx` (unique with `symbol_id`) |
| `ai_feedback.pr_context`, `.results_expected`, `.improvement_suggestions` | text | — |
| `ai_feedback.tools_called`, `.results_used`, `.tool_wins` | json | — |
| `feedback_issues.summary` | text | — |
| `email_log.recipient`, `.subject`, `.metadata` (body copy) | text / json | — |
| `client_tokens.user_name`, `.user_email` | text | `user_email_bidx` (lowercased email) |
| `audit_log.details` | json | — (hash chain is over the plaintext, so rotation keeps it valid) |
| Redis `cg:*` query-cache entries | bytes (AAD `redis.query_cache`) | key = hash of args |
| Redis `mcp:queries:text:*` / `mcp:queries:user:*` counters | field = blind token, label in `<key>:labels` encrypted (`redis.usage_label`) | — |

**Not encrypted, on purpose** — values used in `WHERE` / `ORDER BY` /
`GROUP BY` / `JOIN` or not sensitive: ids, symbol ids, file paths, line
numbers, timestamps, statuses, kinds, scores, ratings, gens, build ids,
expansion terms (symbol short names), caller identity labels (per-user key
id / client IP), `client_id` labels, `rejection_reason`, `admin_settings`,
`index_jobs`, `build_registry`, `index_meta_kv`, `client_tokens.scopes` /
`.expires_at`, `audit_log` actor / action / target.

Known residual plaintext: query-level gap votes use the pseudo symbol id
`_query_level:<normalized query[:80]>` in `search_feedback.symbol_id` and
`symbol_reinforcement` (ids are not encrypted), and the Redis set
`mcp:known_client_ips`.

**Outside Postgres — needs disk encryption:** Weaviate stores chunk text and
vectors, Neo4j stores symbols/edges, Loki/Prometheus store logs/metrics.
Put the Docker data root on an encrypted volume (LUKS / dm-crypt for
`/var/lib/docker`, or `"data-root"` in `/etc/docker/daemon.json` pointing at a
LUKS-mounted path) and keep host swap encrypted. Both indexes are rebuildable
from the (encrypted) Postgres snapshot.

### Behavior changes from encrypting query text

- Vote dedupe compares the blind index of the **normalized** query
  (lowercased, whitespace-collapsed, 200 chars) — same semantics as the old
  SQL `lower(regexp_replace(...))` match.
- `query_expansion` lookups are now normalized too (previously exact,
  case-sensitive text) — `"Payment Flow"` and `"payment  flow"` share
  expansions.
- Similar-query boosts (`get_similar_query_boosts`): the exact match uses the
  blind index over all rows; the substring match ("stored query contains the
  first 40 chars of this one", formerly SQL `LIKE`) now runs in Python over
  the 500 most recently seen `query_patterns` rows
  (`SIMILAR_QUERY_CANDIDATES`). Older, rarely seen patterns no longer match
  fuzzily.
- `get_recent_suggestions` filters blank suggestions after decryption.

## Keys

| Variable | Meaning |
|---|---|
| `ENCRYPTION_KEYS` | JSON `{key_id: base64 32-byte key}` or `{key_id: {"key": "...", "created": "YYYY-MM-DD"}}` (both forms may be mixed) |
| `ENCRYPTION_KEYS_FILE` | Path to a file with the same JSON (docker secret / mounted file); set this **or** `ENCRYPTION_KEYS` |
| `ENCRYPTION_ACTIVE_KEY` | Key id for new writes (optional with exactly one key) |
| `BLIND_INDEX_KEYS` / `BLIND_INDEX_KEYS_FILE` / `BLIND_INDEX_ACTIVE_KEY` | Same, for blind indexes (separate keys) |
| `ENCRYPTION_KEY_MAX_AGE_DAYS` | `0` = off. Active key older than this (by its `created` date) → warning at boot, and log + email from `rotate --report` / the `rotate_keys` job |

**Fail closed:** with `ENVIRONMENT` other than `local`, the backend (lifespan)
and the indexer (`python -m app.indexer`) refuse to start when
`ENCRYPTION_KEYS` or `BLIND_INDEX_KEYS` is unset or malformed. With
`ENVIRONMENT=local` and no keys, values are stored in plaintext and one
warning is logged.

Generate keys (32 random bytes, base64):

```bash
python3 -c 'import base64,os;print(base64.b64encode(os.urandom(32)).decode())'
# .env (single line JSON)
ENCRYPTION_KEYS={"k2026a":{"key":"<b64>","created":"2026-12-03"}}
ENCRYPTION_ACTIVE_KEY=k2026a
BLIND_INDEX_KEYS={"b2026a":{"key":"<b64>","created":"2026-12-03"}}
BLIND_INDEX_ACTIVE_KEY=b2026a
```

Keep a copy of both key sets **off the host** (password manager / sealed
envelope / a second machine you own). The backup `age` identity is a
different secret — store it separately too.

## Rotation runbook

1. Generate a new key; **add** it to `ENCRYPTION_KEYS` (keep every old key)
   and set `ENCRYPTION_ACTIVE_KEY` to the new id. Same for
   `BLIND_INDEX_KEYS` / `BLIND_INDEX_ACTIVE_KEY` if rotating those.
2. Redeploy backend + indexer (new writes use the new key; reads accept all
   listed keys; blind-index lookups try every blind key, so dedupe and
   expansions keep matching during the transition).
3. Re-encrypt existing rows:

   ```bash
   docker exec oncall-backend python -m app.security.rotate --dry-run    # counts only
   docker exec oncall-backend python -m app.security.rotate --batch 500
   # INDEXER_MODE=external: let the indexer run it as a job instead
   docker exec oncall-backend python -m app.security.rotate --enqueue
   ```

   Batched, each batch its own short transaction; rows already under the
   active key are skipped — safe to interrupt and re-run. Exit code 1 =
   some values could not be decrypted (logged with their ids).
4. Verify: `python -m app.security.rotate --report` — every column should
   show only the new key id (and `<null>`). The gauge
   `encrypted_values_by_key{table_column,key_id}` shows the same.
5. Only then remove the old key from the keyring and redeploy.

Notes: a blind-index rotation that collides with a row the app already wrote
under the new key (unique `query_bidx` in `query_expansion` /
`query_patterns`) drops the stale duplicate row (its counters are lost).
Redis query-cache entries and usage labels written under an old key become
unreadable once that key is removed — they are a cache / 7-day counters; a
decrypt failure is a cache miss. The same rotation also encrypts any
plaintext rows (first-time migration).

## Lost keys

There is no recovery. A value encrypted under a key that no longer exists is
unrecoverable — keep the off-host copy current. Impact if it happens:

- `index_code_chunks.content`: re-index from the repository (full rebuild);
  the snapshot is derived from source.
- Feedback, issues, email log, user names/emails: lost. Revoke and re-issue
  per-user keys (`token_hash` still authenticates, but attribution is gone).
- Delete undecryptable rows once you accept the loss; `rotate` reports them
  as `failed` and leaves them in place.

## Backups

`scripts/backup-postgres.sh` encrypts every dump with
[age](https://age-encryption.org) to all recipients in
`BACKUP_AGE_RECIPIENTS` (comma list) and writes `oncall-<stamp>.sql.gz.age`.
Without recipients it refuses to run unless `BACKUP_ALLOW_PLAINTEXT=1`. The
nightly restore test decrypts with `BACKUP_AGE_IDENTITY_FILE` (host only).
The dump contains the column ciphertext as well, so it is encrypted twice;
restoring it needs both the age identity and the application keys.

```bash
sudo apt install age
age-keygen -o ~/.config/codegraph/backup.age-identity     # prints "Public key: age1..."
chmod 600 ~/.config/codegraph/backup.age-identity
# .env
BACKUP_AGE_RECIPIENTS=age1...                             # comma list; old,new during rotation
BACKUP_AGE_IDENTITY_FILE=/home/adi/.config/codegraph/backup.age-identity
```

Copy the identity file off-host (it is the only way to read backups) and do
not put it in `backups/` or the off-site target. Recipient rotation: add the
new recipient next to the old one, keep the old identity until the last dump
encrypted to it has aged out of retention (7 days locally, 7 days on a legacy
rsync target, `BACKUP_OFFSITE_KEEP_DAYS` — default 30 — on the rclone
remote), then drop it.

Off-host copies (`scripts/backup-offsite.sh`, enabled by
`BACKUP_OFFSITE_REMOTE`; details in
[operations.md](operations.md#backups)) carry **only** the age ciphertext:
the script refuses any file that is not `*.age` with an age header, so a
plaintext dump never leaves the host, and the remote provider can read
nothing without the age identity. Keep the identity out of the rclone remote
too. Restoring from the remote:
`rclone copy <remote>/postgres/oncall-<stamp>.sql.gz.age backups/postgres/`,
then restore it manually:

```bash
age -d -i "$BACKUP_AGE_IDENTITY_FILE" backups/postgres/oncall-<stamp>.sql.gz.age | gunzip | \
  docker exec -i oncall-postgres psql -U oncall -d oncall
```

## In transit

- **TLS for clients:** `COMPOSE_PROFILES=…,tls` starts Caddy
  (`deploy/Caddyfile`): HTTPS on 8443 (API), 8444 (MCP), 3443 (Grafana).
  `CADDY_TLS=internal` (default; trust Caddy's root cert on clients) or
  `CADDY_TLS="/certs/cert.pem /certs/key.pem"` with the files in
  `deploy/certs/`; `CADDY_HOSTNAME` sets the served name. Then publish the
  plain ports on loopback only: `BACKEND_BIND=127.0.0.1`,
  `GRAFANA_BIND=127.0.0.1`, and add the Caddy container's address to
  `TRUSTED_PROXY_CIDRS` so rate limits see client IPs.
- **Redis:** `requirepass` from `REDIS_PASSWORD` (required by compose; use a
  URL-safe value, e.g. `openssl rand -hex 32`); `REDIS_URL` carries it.
- **Weaviate:** API-key auth (`WEAVIATE_API_KEY`, required by compose),
  anonymous access disabled; the backend sends the key.
- **Postgres:** SCRAM-SHA-256 for TCP (`POSTGRES_HOST_AUTH_METHOD`,
  `POSTGRES_INITDB_ARGS` — applied when the volume is initialized; an
  existing volume keeps its `pg_hba.conf`, check with
  `docker exec oncall-postgres grep -v '^#' /var/lib/postgresql/data/pg_hba.conf`).
  For a Postgres on another host, append `?sslmode=verify-full&sslrootcert=/path/ca.pem`
  to `POSTGRES_DSN`.
- Backend ↔ Postgres/Redis/Weaviate/Neo4j traffic stays on the compose
  bridge network (no published ports beyond loopback).
