"""Detailed SMTP email notifications for build lifecycle, nightly sync, and client activity.

Sends HTML emails with tables for readability in Gmail/clients.

Escaping rule: every interpolated value that can originate outside this
process — client/feedback text, query text, Redis-tracked tool args, request
headers, user names, commit messages, exception text — goes through _e()
before it lands in HTML. Subjects are stripped of CR/LF (header injection).
"""

import contextlib
import html as html_lib
import logging
import smtplib
from email.mime.text import MIMEText

from app.core.config import settings

logger = logging.getLogger(__name__)

_STYLE = """
<style>
  body { font-family: 'Segoe UI', Arial, sans-serif; color: #1a1a2e; margin: 0; padding: 20px; background: #f4f5f7; }
  .card { background: #ffffff; border-radius: 8px; padding: 24px; max-width: 680px; margin: 0 auto;
          box-shadow: 0 1px 3px rgba(0,0,0,0.12); }
  h2 { margin: 0 0 20px 0; font-size: 18px; color: #16213e; border-bottom: 2px solid #0f3460; padding-bottom: 8px; }
  .trend-up { color: #059669; } .trend-down { color: #dc2626; } .trend-flat { color: #8b8fa3; }
  table { border-collapse: collapse; width: 100%; margin: 12px 0 20px 0; }
  th { text-align: left; background: #0f3460; color: #ffffff; padding: 8px 12px; font-size: 13px; }
  td { padding: 8px 12px; border-bottom: 1px solid #e4e6eb; font-size: 13px; }
  tr:nth-child(even) td { background: #f8f9fa; }
  .section { margin: 24px 0 8px 0; font-size: 14px; font-weight: 600; color: #0f3460;
             text-transform: uppercase; letter-spacing: 0.5px; }
  code { font-family: 'Cascadia Code', Consolas, monospace; font-size: 12px;
         background: #eef1f6; padding: 2px 6px; border-radius: 4px; }
  .commit { font-family: Consolas, monospace; font-size: 12px; padding: 4px 0 4px 12px;
            border-left: 3px solid #cbd5e1; margin: 2px 0; color: #334155; }
  .footer { margin-top: 24px; padding-top: 12px; border-top: 1px solid #e4e6eb;
            font-size: 11px; color: #8b8fa3; }
  .warn { background: #fff7ed; border-left: 4px solid #f59e0b; padding: 10px 14px;
          border-radius: 4px; margin: 12px 0; font-size: 13px; }
  .badge { display: inline-block; padding: 3px 10px; border-radius: 12px; font-size: 11px;
           font-weight: 600; text-transform: uppercase; letter-spacing: 0.5px; }
  .badge-nightly { background: #dbeafe; color: #1d4ed8; }
  .badge-manual { background: #f1f5f9; color: #475569; }
  .badge-auto { background: #fae8ff; color: #a21caf; }
  .ok { color: #059669; font-weight: 600; }
  .fail { color: #dc2626; font-weight: 600; }
</style>
"""


def _e(value: object) -> str:
    """HTML-escape any value for interpolation into an email body."""
    return html_lib.escape("" if value is None else str(value), quote=True)


def _clean_subject(subject: str) -> str:
    """Single-line subject: CR/LF would let a value inject mail headers."""
    return " ".join(str(subject).replace("\r", " ").replace("\n", " ").split())


@contextlib.contextmanager
def _redis():
    """Short-lived Redis client that is always closed (no leaked pools)."""
    import redis as redis_lib

    r = redis_lib.Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        yield r
    finally:
        try:
            r.close()
        except Exception:
            logger.debug("redis close failed", exc_info=True)


def _smtp_configured() -> bool:
    return bool(
        settings.smtp_host
        and settings.smtp_port
        and settings.smtp_user
        and settings.smtp_password
        and settings.smtp_to
    )


def _badge(trigger: str) -> str:
    cls = "badge-nightly" if "sync" in trigger else ("badge-auto" if "auto" in trigger else "badge-manual")
    return f"<span class='badge {cls}'>{_e(trigger)}</span>"


def _trend(current: float, previous: float | None, higher_is_good: bool = True) -> str:
    """Small trend indicator comparing to previous value.

    Guards against nonsense percentages: skips when either value is too
    small to be a real build (test runs, fresh installs). Changes under
    100% show as a percentage; larger ones show as a multiplier (2.1x).
    """
    if previous is None or previous < 50 or current < 50:
        return ""
    pct = (current - previous) / previous * 100
    if abs(pct) < 1:
        return "<div class='trend trend-flat'>&#8212; flat</div>"
    arrow = "&#9650;" if pct > 0 else "&#9660;"
    cls = "trend-up" if (pct > 0) == higher_is_good else "trend-down"
    if abs(pct) >= 100:
        mult = current / previous if pct > 0 else previous / current
        return f"<div class='trend {cls}'>{arrow} {mult:.1f}x</div>"
    return f"<div class='trend {cls}'>{arrow} {abs(pct):.0f}%</div>"


def _stat_cards(cards: list[dict]) -> str:
    """Row of stat cards using a real HTML table — the only layout Gmail
    renders reliably. All cards get equal height via a fixed-height trend cell."""
    cells = "".join(
        f"<td width='25%' style='background:#f8f9fb;border-radius:8px;padding:14px 10px;"
        f"text-align:center;border-top:3px solid #0f3460;vertical-align:top;'>"
        f"<div style='font-size:22px;font-weight:700;color:#0f3460;line-height:1.2;'>{c['num']}</div>"
        f"<div style='font-size:10px;text-transform:uppercase;letter-spacing:0.8px;color:#8b8fa3;margin-top:4px;'>{c['label']}</div>"
        f"<div style='font-size:11px;margin-top:4px;height:16px;line-height:16px;'>{c.get('trend_html', '')}</div>"
        f"</td>"
        for c in cards
    )
    return f"<table role='presentation' width='100%' cellpadding='0' cellspacing='8' style='border-spacing:8px 0;margin-bottom:20px;'><tr>{cells}</tr></table>"


def _html(subject: str, body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">{_STYLE}</head>
<body><div class="card">
<h2>{_e(subject)}</h2>
{body_html}
<div class="footer">codegraph-mcp · automated notification</div>
</div></body></html>"""


def _kv_table(rows: list[tuple[str, str]]) -> str:
    """Two-column key-value table."""
    cells = "".join(f"<tr><td><b>{k}</b></td><td>{v}</td></tr>" for k, v in rows)
    return f"<table><tr><th style='width:35%'>Field</th><th>Value</th></tr>{cells}</table>"


def _in_tests() -> bool:
    """True when running under pytest — never send emails or pollute stats from tests."""
    import os
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


_EMAIL_LOG_SCHEMA_READY = False


def _ensure_email_log_schema() -> None:
    global _EMAIL_LOG_SCHEMA_READY
    if _EMAIL_LOG_SCHEMA_READY:
        return
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(settings.postgres_dsn, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS email_log (
                    id         SERIAL PRIMARY KEY,
                    sender     TEXT NOT NULL,
                    recipient  TEXT NOT NULL,
                    subject    TEXT NOT NULL,
                    sent_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    metadata   JSONB NOT NULL DEFAULT '{}'
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS email_log_sent_at_idx ON email_log (sent_at)")
        conn.commit()
    _EMAIL_LOG_SCHEMA_READY = True


# The audit log keeps a truncated copy of the body — enough to see what was
# sent; full digests (~50KB each) made email_log the fastest-growing table.
_EMAIL_LOG_BODY_MAX = 4000


def prune_email_log(retention_days: int = 90) -> int:
    """Retention: delete email_log rows older than the window."""
    import psycopg

    _ensure_email_log_schema()
    with psycopg.connect(settings.postgres_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM email_log WHERE sent_at < NOW() - make_interval(days => %s)",
                (retention_days,),
            )
            deleted = cur.rowcount
        conn.commit()
    logger.info("Email log retention prune: %d rows", deleted)
    return deleted


def _log_email(sender: str, recipient: str, subject: str, metadata: dict) -> None:
    """Best-effort audit trail of every sent (or failed) email.

    Never raises — email delivery must not fail because logging failed.
    metadata carries the full mail content as a JSON object plus delivery
    status/attempts/error.
    """
    if _in_tests():
        return
    try:
        import psycopg
        from psycopg.rows import dict_row

        # recipients, subject and the body copy in metadata are encrypted
        # at rest (app/security/registry.py)
        from app.security.registry import encrypt_value

        _ensure_email_log_schema()
        with psycopg.connect(settings.postgres_dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO email_log (sender, recipient, subject, metadata)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        sender,
                        encrypt_value("email_log", "recipient", recipient),
                        encrypt_value("email_log", "subject", subject),
                        encrypt_value("email_log", "metadata", metadata),
                    ),
                )
            conn.commit()
    except Exception:
        logger.debug("Failed to log email to Postgres: %s", subject, exc_info=True)


def send_email(subject: str, body_html: str, retries: int = 3, retry_delay: float = 30.0) -> bool:
    """Send an HTML email with retries for transient DNS/network failures."""
    if _in_tests():
        logger.debug("Skipping notification during tests: %s", subject)
        return False
    if not _smtp_configured():
        logger.debug("SMTP not configured, skipping notification: %s", subject)
        return False

    subject = _clean_subject(subject)
    sender = settings.smtp_from or settings.smtp_user
    recipient = ", ".join(settings.smtp_to)

    for attempt in range(1, retries + 1):
        try:
            msg = MIMEText(_html(subject, body_html), "html")
            msg["Subject"] = subject
            msg["From"] = sender
            msg["To"] = recipient

            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
                if settings.smtp_use_tls:
                    server.starttls()
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(msg)

            try:
                from app.core.prom_metrics import EMAILS
                EMAILS.labels(status="sent").inc()
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
            logger.info("Notification sent: %s", subject)
            _log_email(sender, recipient, subject, {
                "status": "sent",
                "attempts": attempt,
                "smtp_host": settings.smtp_host,
                "body_html": _html(subject, body_html)[:_EMAIL_LOG_BODY_MAX],
            })
            return True
        except Exception as exc:
            if attempt < retries:
                logger.warning(
                    "Email attempt %d/%d failed (%s), retrying in %.0fs: %s",
                    attempt, retries, type(exc).__name__, retry_delay, subject,
                )
                import time
                time.sleep(retry_delay)
            else:
                try:
                    from app.core.prom_metrics import EMAILS
                    EMAILS.labels(status="failed").inc()
                except Exception:
                    logger.debug("non-fatal error swallowed", exc_info=True)
                logger.warning("Failed to send notification after %d attempts: %s", retries, subject, exc_info=True)
                _log_email(sender, recipient, subject, {
                    "status": "failed",
                    "attempts": attempt,
                    "smtp_host": settings.smtp_host,
                    "error": f"{type(exc).__name__}: {exc}",
                    "body_html": _html(subject, body_html)[:_EMAIL_LOG_BODY_MAX],
                })
    return False


def _short(commit: str | None) -> str:
    return f"<code>{_e(commit[:12])}</code>" if commit else "unknown"


def _commit_range(from_commit: str | None, to_commit: str | None) -> str:
    """Single-line inline commit range: old → new (no wrapping/stacking)."""
    old = _e(from_commit[:12]) if from_commit else "unknown"
    new = _e(to_commit[:12]) if to_commit else "unknown"
    return (
        f"<span style='white-space:nowrap;font-family:Consolas,monospace;font-size:12px'>"
        f"{old} <span style='color:#0f3460;font-weight:700'>&rarr;</span> {new}</span>"
    )


def _fmt_duration(sec: float) -> str:
    if sec > 3600:
        return f"{sec / 3600:.1f} hours"
    if sec > 60:
        return f"{sec / 60:.0f} min"
    return f"{sec:.0f}s"


def _estimate_completion(total_symbols: int) -> str:
    """Estimate build duration from historical data stored in Redis."""
    try:
        import json
        with _redis() as r:
            history = r.lrange("build:duration_history", -5, -1)
        if not history:
            return "unknown <i>(no history yet — will improve)</i>"
        rates = []
        for h in history:
            entry = json.loads(h)
            if entry.get("symbols", 0) > 0 and entry.get("duration_sec", 0) > 0:
                rates.append(entry["duration_sec"] / entry["symbols"])
        if not rates:
            return "unknown"
        est_sec = sum(rates) / len(rates) * total_symbols
        return f"~{_fmt_duration(est_sec)}"
    except Exception:
        return "unknown"


def _record_build_duration(total_symbols: int, duration_sec: float) -> None:
    if _in_tests():
        return
    try:
        import json
        import time
        with _redis() as r:
            r.lpush("build:duration_history", json.dumps({
                "symbols": total_symbols,
                "duration_sec": duration_sec,
                "timestamp": time.time(),
            }))
            r.ltrim("build:duration_history", 0, 19)
            r.expire("build:duration_history", 90 * 86400)  # 90 days, refreshed each build
    except Exception:
        logger.debug("Failed to record build duration", exc_info=True)


def notify_build_started(
    build_type: str,
    total_symbols: int,
    from_commit: str | None = None,
    to_commit: str | None = None,
    files_changed: int | None = None,
    trigger: str = "manual",
) -> None:
    cards = [
        {"num": f"{total_symbols:,}", "label": "symbols to index"},
    ]
    if files_changed is not None:
        cards.append({"num": str(files_changed), "label": "files changed"})

    rows = [
        ("Build type", f"<b>{_e(build_type)}</b>"),
        ("Trigger", _badge(trigger)),
    ]
    if from_commit or to_commit:
        rows.append(("Commit range", _commit_range(from_commit, to_commit)))
    rows.append(("Estimated completion", _estimate_completion(total_symbols)))

    send_email(
        subject=f"[codegraph] Build started — {total_symbols:,} symbols ({trigger})",
        body_html=_stat_cards(cards) + _kv_table(rows),
    )


def _get_previous_build_stats() -> dict:
    """Fetch previous build stats from Redis for trend comparison."""
    try:
        import json
        with _redis() as r:
            raw = r.get("build:last_stats")
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def _save_build_stats(stats: dict) -> None:
    if _in_tests():
        return
    try:
        import json
        with _redis() as r:
            r.set("build:last_stats", json.dumps(stats), ex=90 * 86400)  # 90 days
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)


def notify_build_completed(
    build_type: str,
    graph_nodes: int,
    graph_edges: int,
    semantic_documents: int,
    duration_sec: float | None = None,
    from_commit: str | None = None,
    to_commit: str | None = None,
    trigger: str = "manual",
    commit_messages: list[str] | None = None,
    changed_files: list[str] | None = None,
    high_impact_symbols: list[dict] | None = None,
    symbols_added: int | None = None,
    symbols_removed: int | None = None,
) -> None:
    prev = _get_previous_build_stats()

    # Stat cards row — the headline numbers
    cards = [
        {"num": f"{graph_nodes:,}", "label": "graph nodes",
         "trend_html": _trend(graph_nodes, prev.get("nodes"))},
        {"num": f"{graph_edges:,}", "label": "graph edges",
         "trend_html": _trend(graph_edges, prev.get("edges"))},
        {"num": f"{semantic_documents:,}", "label": "semantic docs",
         "trend_html": _trend(semantic_documents, prev.get("docs"))},
    ]
    if duration_sec is not None:
        cards.append({"num": _fmt_duration(duration_sec), "label": "duration",
                      "trend_html": _trend(duration_sec, prev.get("duration"), higher_is_good=False)})

    html_parts = [
        _stat_cards(cards),
        _kv_table([
            ("Build type", f"<b>{_e(build_type)}</b>"),
            ("Trigger", _badge(trigger)),
        ] + ([("Commit range", _commit_range(from_commit, to_commit))] if from_commit or to_commit else [])),
    ]

    # Commits merged
    if commit_messages:
        commits_html = "".join(f"<div class='commit'>{_e(msg)}</div>" for msg in commit_messages[:20])
        more = f"<div style='color:#8b8fa3;font-size:12px'>&hellip; and {len(commit_messages) - 20} more</div>" if len(commit_messages) > 20 else ""
        html_parts.append(f"<div class='section'>Commits merged ({len(commit_messages)})</div>{commits_html}{more}")

    # Files changed — grouped by directory
    if changed_files:
        by_dir: dict[str, int] = {}
        for f in changed_files:
            parts = f.split("/")
            d = "/".join(parts[:3]) if len(parts) > 3 else f
            by_dir[d] = by_dir.get(d, 0) + 1
        rows = "".join(
            f"<tr><td><code>{_e(d)}</code></td><td style='text-align:right'><b>{c}</b></td></tr>"
            for d, c in sorted(by_dir.items(), key=lambda x: -x[1])[:10]
        )
        html_parts.append(
            f"<div class='section'>Files changed — by area ({len(changed_files)} total)</div>"
            f"<table><tr><th>Directory</th><th style='text-align:right'>Files</th></tr>{rows}</table>"
        )

    # High-impact symbols
    if high_impact_symbols:
        rows = "".join(
            f"<tr><td style='text-align:right'><b>{_e(s['callers'])}</b></td><td><code>{_e(s['symbol_id'])}</code></td></tr>"
            for s in high_impact_symbols[:10]
        )
        html_parts.append(
            f"<div class='section'>High-impact symbols changed</div>"
            f"<table><tr><th style='width:90px'>Callers</th><th>Symbol</th></tr>{rows}</table>"
        )

    # Symbol delta
    if symbols_added is not None or symbols_removed is not None:
        html_parts.append(
            f"<div class='section'>Symbol changes</div>"
            f"<table>"
            f"<tr><td><b>Added</b></td><td><span class='ok'>+{symbols_added or 0}</span></td></tr>"
            f"<tr><td><b>Removed</b></td><td><span class='fail'>-{symbols_removed or 0}</span></td></tr>"
            f"</table>"
        )

    if duration_sec is not None:
        _record_build_duration(semantic_documents, duration_sec)

    _save_build_stats({
        "nodes": graph_nodes,
        "edges": graph_edges,
        "docs": semantic_documents,
        "duration": duration_sec,
    })

    files_part = f", {len(changed_files)} files" if changed_files else ""
    send_email(
        subject=f"[codegraph] {build_type} build done — {graph_nodes:,} nodes{files_part}"
                + (f" ({_fmt_duration(duration_sec)})" if duration_sec else ""),
        body_html="".join(html_parts),
    )


def notify_build_failed(build_type: str, error: str, trigger: str = "manual") -> None:
    send_email(
        subject=f"[codegraph] Build FAILED — {build_type}",
        body_html=(
            _kv_table([
                ("Build type", f"<b>{_e(build_type)}</b>"),
                ("Trigger", _e(trigger)),
                ("Status", "<span class='fail'>FAILED</span>"),
            ])
            + f"<div class='section'>Error</div><div class='warn' style='font-family:Consolas,monospace'>{_e(error[:2000])}</div>"
            + "<div class='footer'>Check logs: <code>docker logs oncall-backend --tail 100</code></div>"
        ),
    )


def notify_nightly_sync_failed(stage: str, error: str, detail: str = "") -> None:
    body = _kv_table([
        ("Failed stage", f"<span class='fail'>{_e(stage)}</span>"),
        ("Time", "last night"),
    ]) + f"<div class='section'>Error</div><div class='warn' style='font-family:Consolas,monospace'>{_e(error[:1000])}</div>"
    if detail:
        body += f"<div class='section'>Detail</div><div style='font-family:Consolas,monospace;font-size:12px'>{_e(detail[:2000])}</div>"
    body += "<div class='footer'>Check logs: <code>~/repos/on-call-assistance/logs/nightly-sync.log</code></div>"
    send_email(
        subject=f"[codegraph] Nightly sync FAILED — {stage}",
        body_html=body,
    )


def _usage_section() -> str:
    """MCP usage over the last 24h + unique clients + top queries."""
    try:
        from datetime import date, timedelta

        today = date.today().strftime("%Y%m%d")
        yesterday = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
        with _redis() as r:
            total = int(r.get(f"mcp:queries:total:{today}") or 0) + int(r.get(f"mcp:queries:total:{yesterday}") or 0)
            clients = int(r.scard("mcp:known_client_ips") or 0)
            text_key = f"mcp:queries:text:{today}"
            # fields are blind tokens + an encrypted label side hash
            # (app/security/redis_fields.py); plaintext fields still read
            from app.security.redis_fields import read_counts

            top = read_counts(r, text_key)
        top_queries = sorted(top.items(), key=lambda kv: -int(kv[1]))[:5]

        cards = [
            {"num": f"{total:,}", "label": "tool calls (24h)"},
            {"num": str(clients), "label": "known clients"},
        ]
        html = "<div class='section'>MCP usage</div>" + _stat_cards(cards)
        if top_queries:
            rows = "".join(
                f"<tr><td style='text-align:right'><b>{_e(count)}</b></td><td><code>{_e(q[:80])}</code></td></tr>"
                for q, count in top_queries
            )
            html += f"<table><tr><th style='width:70px'>Calls</th><th>Top queries today</th></tr>{rows}</table>"
        return html
    except Exception:
        return ""


def _index_health_section() -> str:
    """Index provenance: gen, model, collection, snapshot age, last build duration."""
    try:
        import json
        from app.rag.retrieval.graph import graph_index
        from app.rag.retrieval.semantic import semantic_index

        stats = graph_index.get_stats()
        nodes, edges = stats.get("graph_nodes", 0), stats.get("graph_edges", 0)

        collection = "?"
        snapshot_age = "?"
        try:
            from app.core.index_store import index_metadata_store
            snap = index_metadata_store.load_snapshot()
            if snap:
                if snap.created_at:
                    import datetime as _dt
                    snapshot_age = f"{(_dt.datetime.now(_dt.UTC) - snap.created_at).days}d old"
                else:
                    snapshot_age = "unknown"
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
        try:
            if hasattr(semantic_index, "get_active_collection_name"):
                collection = semantic_index.get_active_collection_name()
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

        with _redis() as r:
            history = r.lrange("build:duration_history", 0, 0)
        last_build = "unknown"
        if history:
            entry = json.loads(history[0])
            if entry.get("duration_sec"):
                last_build = _fmt_duration(entry["duration_sec"]) + " ago" if entry.get("timestamp") else "unknown"
                import time as _t
                age_s = _t.time() - entry.get("timestamp", 0)
                last_build = f"{_fmt_duration(entry['duration_sec'])} build, {age_s / 3600:.0f}h ago"

        return (
            "<div class='section'>Index health</div>"
            + _kv_table([
                ("Graph", f"{nodes:,} nodes, {edges:,} edges"),
                ("Embedding model", "BAAI/bge-base-en-v1.5 (768-dim)"),
                ("Weaviate collection", f"<code>{_e(collection)}</code>"),
                ("Snapshot age", snapshot_age),
                ("Last build", last_build),
            ])
        )
    except Exception:
        return ""


def _reinforcement_section() -> str:
    """Progress toward the next autobuild + feedback stats."""
    try:
        from app.rag.reinforcement import ai_feedback_store
        stats = ai_feedback_store.get_feedback_stats()
        unconsumed = stats.get("unconsumed_accepted", 0)
        progress = min(int(unconsumed / 10 * 100), 100)
        return (
            "<div class='section'>Reinforcement loop</div>"
            + _kv_table([
                ("Accepted feedback (unconsumed)", f"{unconsumed} / 10 toward autobuild"),
                ("Autobuild progress", f"{progress}%"),
                ("Total feedback", f"{stats.get('pending', 0) + stats.get('accepted', 0) + stats.get('rejected', 0) + stats.get('consumed', 0)}"),
            ])
        )
    except Exception:
        return ""


def _recent_commits_section(n: int = 3) -> str:
    """Last few commits at HEAD — what the index currently represents."""
    try:
        import subprocess

        from app.core.repos import configured_repos, is_multi_repo

        targets = ([(r.name, r.path) for r in configured_repos() if r.path] if is_multi_repo()
                   else [(None, settings.codebase_root_path)] if settings.codebase_root_path else [])
        rows = ""
        for name, repo in targets:
            out = subprocess.run(
                ["git", "log", "--oneline", f"-{n}"],
                cwd=repo, capture_output=True, text=True, timeout=15, check=False,
            )
            commits = [l.strip() for l in out.stdout.splitlines() if l.strip()]
            prefix = f"{name}: " if name else ""
            rows += "".join(f"<div class='commit'>{_e(prefix + c)}</div>" for c in commits)
        if not rows:
            return ""
        return f"<div class='section'>At HEAD (indexed)</div>{rows}"
    except Exception:
        return ""


def notify_sync_up_to_date(head_commit: str | None) -> None:
    """Nightly sync ran, no new changes — brief confirmation email."""
    try:
        from app.rag.retrieval.graph import graph_index
        stats = graph_index.get_stats()
        nodes, edges = stats.get("graph_nodes", 0), stats.get("graph_edges", 0)
    except Exception:
        nodes, edges = 0, 0

    commit = head_commit[:12] if head_commit else "unknown"
    send_email(
        subject=f"[codegraph] Nightly sync — up to date ({nodes:,} nodes)",
        body_html=(
            _stat_cards([
                {"num": f"{nodes:,}", "label": "graph nodes"},
                {"num": f"{edges:,}", "label": "graph edges"},
            ])
            + _kv_table([
                ("Status", "<span class='ok'>Up to date — no reindex needed</span>"),
                ("Trigger", _badge("nightly_sync")),
                ("Head commit", f"<code>{_e(commit)}</code>"),
            ])
        ),
    )


def notify_daily_digest() -> None:
    """Daily digest — usage, index health, reinforcement progress, HEAD state.

    Sent by the 6pm cron via POST /api/index/digest. Independent of the
    nightly sync (which only emails when a build actually runs or fails).
    """
    try:
        from app.rag.retrieval.graph import graph_index
        stats = graph_index.get_stats()
        nodes, edges = stats.get("graph_nodes", 0), stats.get("graph_edges", 0)
    except Exception:
        nodes, edges = 0, 0
    try:
        from app.rag.retrieval.semantic import semantic_index
        docs = semantic_index.get_stats().get("semantic_documents", 0)
    except Exception:
        docs = 0

    up_to_date, head_commit = "?", "unknown"
    try:
        from app.rag.ingestion.git_ingestor import get_last_indexed_commit, get_current_head
        last, head = get_last_indexed_commit(), get_current_head()
        up_to_date = "<span class='ok'>Up to date</span>" if last == head else "<span class='fail'>Behind head</span>"
        head_commit = head[:12]
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)

    body = (
        _stat_cards([
            {"num": f"{nodes:,}", "label": "graph nodes"},
            {"num": f"{edges:,}", "label": "graph edges"},
            {"num": f"{docs:,}", "label": "semantic docs"},
        ])
        + _kv_table([
            ("Index status", up_to_date),
            ("Head commit", f"<code>{_e(head_commit)}</code>"),
        ])
        + _usage_section()
        + _index_health_section()
        + _reinforcement_section()
        + _feedback_summary_section()
        + _feedback_suggestions_section()
        + _feedback_issues_section()
        + _recent_commits_section()
    )

    send_email(
        subject=f"[codegraph] Daily digest — {nodes:,} nodes, index {'current' if 'ok' in up_to_date else 'behind'}",
        body_html=body,
    )


def _feedback_summary_section() -> str:
    """What feedback arrived in the last 24h — both channels, gate status
    included. The suggestions/issues sections below show slices of this;
    this is the overview agents want at a glance."""
    try:
        from app.rag.reinforcement.ai_feedback_store import (
            get_recent_feedback,
            get_tool_win_stats,
        )
        ai_rows = get_recent_feedback(hours=24, limit=20)
    except Exception:
        ai_rows = []
    try:
        from app.rag.reinforcement.feedback_store import get_search_feedback_window

        search = get_search_feedback_window(hours=24, limit=10)
    except Exception:
        search = {"total": 0, "positive": 0, "negative": 0, "recent": []}

    ai_count = len(ai_rows)
    ratings = [r["quality_rating"] for r in ai_rows if r.get("quality_rating")]
    avg_rating = f"{sum(ratings) / len(ratings):.1f} / 5" if ratings else "—"
    status_counts: dict[str, int] = {}
    for r in ai_rows:
        status_counts[r.get("status", "?")] = status_counts.get(r.get("status", "?"), 0) + 1
    status_line = ", ".join(f"{_e(k)}: {v}" for k, v in sorted(status_counts.items())) or "—"

    try:
        wins = get_tool_win_stats()
        top_wins = wins.get("wins_by_tool") or {}
        wins_line = (
            ", ".join(f"{_e(t)} ({_e(n)})" for t, n in list(top_wins.items())[:3])
            if top_wins else "—"
        )
    except Exception:
        wins_line = "—"

    summary = _kv_table([
        ("AI reviews (24h)", f"{ai_count} — avg rating {avg_rating}"),
        ("Gate status", status_line),
        ("Search feedback (24h)", f"{search.get('total', 0)} "
                                  f"(<span class='ok'>+{search.get('positive', 0)}</span> / "
                                  f"<span class='fail'>-{search.get('negative', 0)}</span>)"),
        ("Top tools by wins (all-time)", wins_line),
    ])

    rows = ""
    for r in ai_rows[:8]:
        gist = (r.get("results_expected") or r.get("improvement_suggestions")
                or r.get("pr_context") or "")[:160].replace(chr(10), " ")
        when = r["created_at"].strftime("%H:%M") if r.get("created_at") else ""
        rating = f"{r['quality_rating']}/5" if r.get("quality_rating") else "—"
        rows += (f"<tr><td>{when}</td><td>ai</td><td>{_e(rating)}</td>"
                 f"<td>{_e(r.get('status', ''))}</td><td>{_e(gist)}</td></tr>")
    for s in search.get("recent", [])[:5]:
        when = s["created_at"].strftime("%H:%M") if s.get("created_at") else ""
        mark = "<span class='ok'>+1</span>" if (s.get("feedback") or 0) > 0 else "<span class='fail'>-1</span>"
        gist = (s.get("reason") or s.get("query_text") or "")[:160].replace(chr(10), " ")
        rows += f"<tr><td>{when}</td><td>search</td><td>{mark}</td><td>—</td><td>{_e(gist)}</td></tr>"

    table = (f"<table><tr><th>Time</th><th>Source</th><th>Rating</th><th>Gate</th><th>Gist</th></tr>{rows}</table>"
             if rows else "<div class='muted'>No feedback entries in the window.</div>")
    return (
        "<div class='section'>Feedback received (24h)</div>"
        + summary + table
    )


def _feedback_suggestions_section() -> str:
    """Improvement suggestions from recently accepted agent feedback."""
    try:
        from app.rag.reinforcement.ai_feedback_store import get_recent_suggestions
        suggestions = get_recent_suggestions(hours=24, limit=10)
    except Exception:
        return ""
    if not suggestions:
        return ""
    rows = ""
    for s in suggestions:
        text = str(s.get("improvement_suggestions") or "").strip()
        if not text:
            continue
        fb_type = s.get("feedback_type") or "ranking"
        short_id = (s.get("feedback_id") or "")[:8]
        rows += (
            f"<tr><td><b>{_e(fb_type)}</b></td>"
            f"<td>{_e(text[:400].replace(chr(10), ' '))}</td>"
            f"<td>{_e(short_id)}</td></tr>"
        )
    if not rows:
        return ""
    return (
        "<div class='section'>Improvement suggestions (24h) — from accepted agent feedback</div>"
        f"<table><tr><th>Type</th><th>Suggestion</th><th>Ref</th></tr>{rows}</table>"
    )


def _feedback_issues_section() -> str:
    """Recent feedback-routed issues: tool bugs and index gaps reported by
    agents — routed away from weight adjustment into this backlog."""
    try:
        from app.rag.reinforcement.ai_feedback_store import get_recent_issues
        issues = get_recent_issues(hours=24)
    except Exception:
        return ""
    if not issues:
        return ""
    rows = "".join(
        f"<tr><td><b>{_e(i['issue_type'])}</b></td><td>{_e(i['summary'][:200])}</td><td>{i['created_at'].strftime('%H:%M')}</td></tr>"
        for i in issues
    )
    return (
        "<div class='section'>Feedback issues (24h) — bugs reported via feedback, not weight signals</div>"
        f"<table><tr><th>Type</th><th>Summary</th><th>Time</th></tr>{rows}</table>"
    )


def notify_new_client(client_ip: str, path: str, user_agent: str = "", user_name: str = "", user_email: str = "") -> None:
    who_plain = ""
    if user_name or user_email:
        who_plain = f"{user_name} <{user_email}>" if user_email else user_name
    send_email(
        subject=f"[codegraph] New MCP client: {(who_plain or client_ip)[:120]}",
        body_html=(
            _kv_table([
                ("Client IP", f"<code>{_e(client_ip)}</code>"),
                ("User", _e(who_plain) if who_plain else "(shared token — no attribution)"),
                ("Path", _e(path[:300])),
                ("User-Agent", f"<code>{_e(user_agent[:200])}</code>"),
            ])
            + "<div class='warn'>First time this IP has successfully authenticated. "
              "If you don't recognize it, rotate <code>MCP_AUTH_TOKEN</code> immediately.</div>"
        ),
    )


def notify_expiring_keys(within_days: int = 7) -> int:
    """Daily (reinforcement/indexer prune tick): email the admins a list of
    active per-user keys expiring within ``within_days``. Returns how many
    keys were listed (0 = no email sent)."""
    from app.core.client_tokens import keys_expiring_within

    keys = keys_expiring_within(within_days)
    if not keys:
        return 0
    rows = "".join(
        "<tr>"
        f"<td>{_e(k.get('id'))}</td>"
        f"<td>{_e(k.get('user_name'))} &lt;{_e(k.get('user_email'))}&gt;</td>"
        f"<td><code>{_e(k.get('token_prefix'))}</code></td>"
        f"<td>{_e(', '.join(k.get('scopes') or []))}</td>"
        f"<td>{_e((k.get('expires_at') or '')[:16].replace('T', ' '))} UTC</td>"
        "</tr>"
        for k in keys
    )
    send_email(
        subject=f"[codegraph] {len(keys)} user key(s) expire within {within_days} days",
        body_html=(
            "<table><tr><th>id</th><th>user</th><th>prefix</th><th>scopes</th><th>expires</th></tr>"
            f"{rows}</table>"
            "<div class='footer'>Extend: <code>PUT /api/admin/users/{id}/expiry?days=90</code> · "
            "rotate: <code>POST /api/admin/users/{id}/rotate</code> (or the Grafana user-key panel).</div>"
        ),
    )
    return len(keys)
