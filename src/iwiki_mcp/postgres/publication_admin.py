"""Owner-role PostgreSQL administration for publication quota visibility and cleanup."""
from __future__ import annotations

from contextlib import contextmanager
import datetime
from typing import Any, Callable, ContextManager

import psycopg

from .auth import validate_domain_identifier
from .config import HostedCodeGraphConfig
from .migrations import require_schema_version
from .publication_roles import _lifecycle_policy
from .store import _validate_identifier


_QUOTA_ADMISSION_LOCK = 7595435311942266218
_MAX_CLEANUP_LIMIT = 1000


def _policy_dict(limits, lifecycle) -> dict[str, int]:
    return {
        "max_server_sessions": int(limits[0]),
        "max_publisher_sessions": int(limits[1]),
        "max_server_staged_bytes": int(limits[2]),
        "max_publisher_staged_bytes": int(limits[3]),
        "staging_retention_seconds": int(lifecycle[0]),
        "superseded_retention_seconds": int(lifecycle[1]),
        "session_ttl_seconds": int(lifecycle[2]),
        "staging_cleanup_limit": int(lifecycle[3]),
    }


def _config_policy_dict(settings: HostedCodeGraphConfig | None) -> dict[str, int]:
    effective = HostedCodeGraphConfig() if settings is None else settings
    return _policy_dict(effective.publication_limits, _lifecycle_policy(effective))


@contextmanager
def _connect(
    dsn: str,
    connection_factory: Callable[[], ContextManager[Any]] | None,
):
    if connection_factory is not None:
        with connection_factory() as conn:
            yield conn
        return
    with psycopg.connect(dsn) as conn:
        yield conn


def _read_policy(cursor) -> dict[str, int]:
    cursor.execute(
        "SELECT limits, staging_retention_seconds, superseded_retention_seconds, "
        "session_ttl_seconds, staging_cleanup_limit "
        "FROM iwiki.publication_policy WHERE singleton"
    )
    row = cursor.fetchone()
    if row is None:
        raise ValueError("publication policy is missing")
    return _policy_dict(row[0], row[1:5])


def _scope_filter(
    iwiki_id: str | None,
    domain: str | None,
) -> tuple[str | None, str | None]:
    if domain is not None and iwiki_id is None:
        raise ValueError("--domain requires --iwiki")
    validated_iwiki = (
        None if iwiki_id is None else _validate_identifier(iwiki_id, "iwiki id")
    )
    validated_domain = (
        None if domain is None else validate_domain_identifier(domain)
    )
    return validated_iwiki, validated_domain


def _validate_limit(limit: int | None) -> int | None:
    if limit is None:
        return None
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= _MAX_CLEANUP_LIMIT
    ):
        raise ValueError(
            f"limit must be an integer between 1 and {_MAX_CLEANUP_LIMIT}"
        )
    return limit


def _read_status_on_cursor(
    cursor,
    *,
    settings: HostedCodeGraphConfig | None,
    iwiki_id: str | None,
) -> dict[str, object]:
    cursor.execute("SELECT iwiki.publication_now()")
    now: datetime.datetime = cursor.fetchone()[0]
    db_policy = _read_policy(cursor)
    config_policy = _config_policy_dict(settings)

    cursor.execute(
        "SELECT "
        "(SELECT coalesce(sum(charged_bytes), 0)::bigint FROM iwiki.publication_usage), "
        "(SELECT coalesce(sum(byte_count), 0)::bigint FROM iwiki.code_graph_batches), "
        "(SELECT count(*)::bigint FROM ("
        "    SELECT u.iwiki_id, u.domain_id, u.session_id "
        "    FROM iwiki.publication_usage u "
        "    LEFT JOIN iwiki.code_graph_batches b "
        "      USING (iwiki_id, domain_id, session_id) "
        "    GROUP BY u.iwiki_id, u.domain_id, u.session_id, u.charged_bytes "
        "    HAVING u.charged_bytes <> coalesce(sum(b.byte_count), 0)"
        ") mismatches)"
    )
    usage_total, batch_total, mismatch_count = cursor.fetchone()
    accounting_consistent = (
        int(mismatch_count) == 0 and int(usage_total) == int(batch_total)
    )

    cursor.execute(
        "SELECT u.iwiki_id, d.slug, u.session_id, u.owner_kind, u.quota_owner, "
        "s.state, u.is_staging, u.expires_at, s.lease_expires_at, "
        "s.recovery_deadline, s.updated_at, u.charged_bytes, "
        "coalesce(b.batch_count, 0)::bigint "
        "FROM iwiki.publication_usage u "
        "JOIN iwiki.code_graph_publication_sessions s "
        "  USING (iwiki_id, domain_id, session_id) "
        "JOIN iwiki.domains d "
        "  USING (iwiki_id, domain_id) "
        "LEFT JOIN ("
        "    SELECT iwiki_id, domain_id, session_id, count(*)::bigint AS batch_count "
        "    FROM iwiki.code_graph_batches "
        "    GROUP BY iwiki_id, domain_id, session_id"
        ") b USING (iwiki_id, domain_id, session_id) "
        "WHERE u.is_staging OR u.charged_bytes > 0 "
        "ORDER BY u.expires_at, u.iwiki_id, d.slug, u.session_id"
    )
    rows = cursor.fetchall()

    cursor.execute(
        "SELECT count(*)::bigint FROM iwiki.code_graph_publication_attempts "
        "WHERE recovery_deadline <= %s",
        (now,),
    )
    expired_attempts = int(cursor.fetchone()[0])

    retention_delta = datetime.timedelta(
        seconds=db_policy["staging_retention_seconds"]
    )
    retention_cutoff = now - retention_delta

    live_sessions = 0
    expired_sessions = 0
    terminal_sessions_with_bytes = 0
    live_charged_bytes = 0
    expired_charged_bytes = 0
    terminal_charged_bytes = 0
    total_batches = 0
    reclaimable_past_retention_sessions = 0
    reclaimable_past_retention_bytes = 0
    reclaimable_expired_sessions = 0
    reclaimable_expired_bytes = 0

    owners_map: dict[tuple[str, str], dict[str, Any]] = {}
    matching_owners: set[tuple[str, str]] = set()
    sessions_out: list[dict[str, object]] = []

    for row in rows:
        (
            row_iwiki,
            domain_slug,
            session_id,
            owner_kind,
            quota_owner,
            state,
            is_staging,
            expires_at,
            lease_expires_at,
            recovery_deadline,
            updated_at,
            charged_bytes,
            batch_count,
        ) = row
        charged = int(charged_bytes)
        batches = int(batch_count)
        total_batches += batches
        owner_key = (str(owner_kind), str(quota_owner))
        owner_entry = owners_map.setdefault(
            owner_key,
            {
                "owner_kind": str(owner_kind),
                "quota_owner": str(quota_owner),
                "live_sessions": 0,
                "expired_sessions": 0,
                "terminal_sessions_with_bytes": 0,
                "live_charged_bytes": 0,
                "expired_charged_bytes": 0,
                "terminal_charged_bytes": 0,
                "total_charged_bytes": 0,
                "reclaimable_past_retention_bytes": 0,
                "reclaimable_expired_bytes": 0,
                "_oldest_expired": None,
                "_domains": set(),
            },
        )
        owner_entry["_domains"].add(f"{row_iwiki}/{domain_slug}")
        owner_entry["total_charged_bytes"] += charged
        if iwiki_id is None or row_iwiki == iwiki_id:
            matching_owners.add(owner_key)

        if is_staging:
            retention_ends_at = lease_expires_at + retention_delta
            if expires_at > now:
                status_label = "live"
                live_sessions += 1
                live_charged_bytes += charged
                owner_entry["live_sessions"] += 1
                owner_entry["live_charged_bytes"] += charged
            else:
                expired_sessions += 1
                expired_charged_bytes += charged
                reclaimable_expired_sessions += 1
                reclaimable_expired_bytes += charged
                owner_entry["expired_sessions"] += 1
                owner_entry["expired_charged_bytes"] += charged
                owner_entry["reclaimable_expired_bytes"] += charged
                oldest = owner_entry["_oldest_expired"]
                if oldest is None or expires_at < oldest:
                    owner_entry["_oldest_expired"] = expires_at
                if lease_expires_at <= retention_cutoff:
                    status_label = "expired_past_retention"
                    reclaimable_past_retention_sessions += 1
                    reclaimable_past_retention_bytes += charged
                    owner_entry["reclaimable_past_retention_bytes"] += charged
                else:
                    status_label = "expired_retained"
        else:
            retention_ends_at = updated_at + retention_delta
            terminal_sessions_with_bytes += 1
            terminal_charged_bytes += charged
            reclaimable_expired_bytes += charged
            owner_entry["terminal_sessions_with_bytes"] += 1
            owner_entry["terminal_charged_bytes"] += charged
            owner_entry["reclaimable_expired_bytes"] += charged
            if updated_at <= retention_cutoff:
                status_label = "terminal_past_retention"
                reclaimable_past_retention_bytes += charged
                owner_entry["reclaimable_past_retention_bytes"] += charged
            else:
                status_label = "terminal_retained"

        if iwiki_id is None or row_iwiki == iwiki_id:
            sessions_out.append(
                {
                    "iwiki_id": str(row_iwiki),
                    "domain": str(domain_slug),
                    "session_id": str(session_id),
                    "owner_kind": str(owner_kind),
                    "quota_owner": str(quota_owner),
                    "state": str(state),
                    "status": status_label,
                    "expires_at": expires_at.isoformat(),
                    "lease_expires_at": lease_expires_at.isoformat(),
                    "recovery_deadline": (
                        None if recovery_deadline is None else recovery_deadline.isoformat()
                    ),
                    "retention_ends_at": retention_ends_at.isoformat(),
                    "charged_bytes": charged,
                    "batch_count": batches,
                }
            )

    total_charged_bytes = live_charged_bytes + expired_charged_bytes + terminal_charged_bytes
    owners_out: list[dict[str, object]] = []
    for owner_key in sorted(matching_owners):
        entry = owners_map[owner_key]
        oldest = entry["_oldest_expired"]
        owners_out.append(
            {
                "owner_kind": entry["owner_kind"],
                "quota_owner": entry["quota_owner"],
                "live_sessions": entry["live_sessions"],
                "expired_sessions": entry["expired_sessions"],
                "terminal_sessions_with_bytes": entry["terminal_sessions_with_bytes"],
                "live_charged_bytes": entry["live_charged_bytes"],
                "expired_charged_bytes": entry["expired_charged_bytes"],
                "terminal_charged_bytes": entry["terminal_charged_bytes"],
                "total_charged_bytes": entry["total_charged_bytes"],
                "remaining_sessions": max(
                    0, db_policy["max_publisher_sessions"] - entry["live_sessions"]
                ),
                "remaining_staged_bytes": max(
                    0,
                    db_policy["max_publisher_staged_bytes"] - entry["total_charged_bytes"],
                ),
                "reclaimable_past_retention_bytes": entry["reclaimable_past_retention_bytes"],
                "reclaimable_expired_bytes": entry["reclaimable_expired_bytes"],
                "oldest_expired_at": None if oldest is None else oldest.isoformat(),
                "domains": sorted(entry["_domains"]),
            }
        )

    return {
        "now": now.isoformat(),
        "iwiki_filter": iwiki_id,
        "policy": {**db_policy, "matches_config": db_policy == config_policy},
        "config_policy": config_policy,
        "server": {
            "live_sessions": live_sessions,
            "expired_sessions": expired_sessions,
            "terminal_sessions_with_bytes": terminal_sessions_with_bytes,
            "live_charged_bytes": live_charged_bytes,
            "expired_charged_bytes": expired_charged_bytes,
            "terminal_charged_bytes": terminal_charged_bytes,
            "total_charged_bytes": total_charged_bytes,
            "total_batches": total_batches,
            "remaining_sessions": max(
                0, db_policy["max_server_sessions"] - live_sessions
            ),
            "remaining_staged_bytes": max(
                0, db_policy["max_server_staged_bytes"] - total_charged_bytes
            ),
            "reclaimable_past_retention_sessions": reclaimable_past_retention_sessions,
            "reclaimable_past_retention_bytes": reclaimable_past_retention_bytes,
            "reclaimable_expired_sessions": reclaimable_expired_sessions,
            "reclaimable_expired_bytes": reclaimable_expired_bytes,
            "expired_attempts": expired_attempts,
            "accounting_consistent": accounting_consistent,
        },
        "owners": owners_out,
        "sessions": sessions_out,
    }


def inspect_publication_status(
    dsn: str,
    *,
    settings: HostedCodeGraphConfig | None = None,
    iwiki_id: str | None = None,
    connection_factory: Callable[[], ContextManager[Any]] | None = None,
) -> dict[str, object]:
    """Read publication quota policy, live/expired staging usage, and reconciliation."""
    validated_iwiki, _ = _scope_filter(iwiki_id, None)
    if connection_factory is None:
        require_schema_version(dsn, expected_version=11)
    with _connect(dsn, connection_factory) as conn:
        with conn.transaction():
            with conn.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                return _read_status_on_cursor(
                    cursor, settings=settings, iwiki_id=validated_iwiki
                )


def _matching_domains(
    cursor, iwiki_id: str | None, domain: str | None
) -> list[tuple[str, int, str]]:
    clauses: list[str] = []
    params: list[object] = []
    if iwiki_id is not None:
        clauses.append("iwiki_id = %s")
        params.append(iwiki_id)
    if domain is not None:
        clauses.append("slug = %s")
        params.append(domain)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    cursor.execute(
        f"SELECT iwiki_id, domain_id, slug FROM iwiki.domains {where}"
        "ORDER BY iwiki_id, domain_id",
        params,
    )
    domains = [(str(row[0]), int(row[1]), str(row[2])) for row in cursor.fetchall()]
    if (iwiki_id is not None or domain is not None) and not domains:
        raise ValueError("wiki or domain not found")
    return domains


def _where_clause(
    iwiki_id: str | None, domain: str | None, *, iwiki_col: str, domain_col: str
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if iwiki_id is not None:
        clauses.append(f"{iwiki_col} = %s")
        params.append(iwiki_id)
    if domain is not None:
        clauses.append(f"{domain_col} = %s")
        params.append(domain)
    return ("" if not clauses else " AND " + " AND ".join(clauses)), params


def _dry_run_candidates(
    cursor,
    *,
    iwiki_id: str | None,
    domain: str | None,
    include_retained: bool,
    retention_seconds: int,
    batch_limit: int,
    now: datetime.datetime,
) -> dict[str, int]:
    retention_cutoff = now - datetime.timedelta(seconds=retention_seconds)
    attempt_filter, attempt_params = _where_clause(
        iwiki_id, domain, iwiki_col="a.iwiki_id", domain_col="d.slug"
    )
    cursor.execute(
        "SELECT count(*)::bigint FROM ("
        "    SELECT 1 FROM iwiki.code_graph_publication_attempts a "
        "    JOIN iwiki.domains d USING (iwiki_id, domain_id) "
        f"   WHERE a.recovery_deadline <= %s{attempt_filter} "
        "    ORDER BY a.recovery_deadline LIMIT %s"
        ") eligible",
        [now, *attempt_params, batch_limit],
    )
    candidate_attempts = int(cursor.fetchone()[0])

    session_filter, session_params = _where_clause(
        iwiki_id, domain, iwiki_col="s.iwiki_id", domain_col="d.slug"
    )
    if include_retained:
        expiry_predicate = "LEAST(s.lease_expires_at, s.recovery_deadline) <= %s"
        expiry_param = now
        order_expr = "LEAST(s.lease_expires_at, s.recovery_deadline)"
    else:
        expiry_predicate = "s.lease_expires_at <= %s"
        expiry_param = retention_cutoff
        order_expr = "s.lease_expires_at"

    cursor.execute(
        "SELECT count(*)::bigint, coalesce(sum(batch_count), 0)::bigint, "
        "coalesce(sum(charged_bytes), 0)::bigint FROM ("
        "    SELECT u.charged_bytes, "
        "        (SELECT count(*)::bigint FROM iwiki.code_graph_batches b "
        "         WHERE b.iwiki_id = s.iwiki_id AND b.domain_id = s.domain_id "
        "           AND b.session_id = s.session_id) AS batch_count "
        "    FROM iwiki.code_graph_publication_sessions s "
        "    JOIN iwiki.publication_usage u USING (iwiki_id, domain_id, session_id) "
        "    JOIN iwiki.domains d USING (iwiki_id, domain_id) "
        f"   WHERE s.state = 'staging' AND {expiry_predicate}{session_filter} "
        f"   ORDER BY {order_expr} LIMIT %s"
        ") eligible",
        [expiry_param, *session_params, batch_limit],
    )
    cand_sessions, cand_batches, cand_bytes = (int(v) for v in cursor.fetchone())

    if include_retained:
        term_predicate = "s.state <> 'staging'"
        term_params: list[object] = [*session_params, batch_limit]
    else:
        term_predicate = "s.state <> 'staging' AND s.updated_at <= %s"
        term_params = [retention_cutoff, *session_params, batch_limit]
    cursor.execute(
        "SELECT count(*)::bigint, coalesce(sum(byte_count), 0)::bigint FROM ("
        "    SELECT b.byte_count "
        "    FROM iwiki.code_graph_publication_sessions s "
        "    JOIN iwiki.code_graph_batches b USING (iwiki_id, domain_id, session_id) "
        "    JOIN iwiki.domains d USING (iwiki_id, domain_id) "
        f"   WHERE {term_predicate}{session_filter} "
        "    LIMIT %s"
        ") eligible",
        term_params,
    )
    term_batches, term_bytes = (int(v) for v in cursor.fetchone())

    return {
        "candidate_sessions": cand_sessions,
        "candidate_batches": cand_batches + term_batches,
        "candidate_bytes": cand_bytes + term_bytes,
        "candidate_attempts": candidate_attempts,
        "candidate_terminal_batches": term_batches,
        "candidate_terminal_bytes": term_bytes,
    }


def cleanup_publication_staging_admin(
    dsn: str,
    *,
    settings: HostedCodeGraphConfig | None = None,
    iwiki_id: str | None = None,
    domain: str | None = None,
    include_retained: bool = False,
    dry_run: bool = False,
    limit: int | None = None,
    lock_timeout_ms: int = 5000,
    connection_factory: Callable[[], ContextManager[Any]] | None = None,
) -> dict[str, object]:
    """Reclaim expired staging uploads while protecting every live session."""
    validated_iwiki, validated_domain = _scope_filter(iwiki_id, domain)
    validated_limit = _validate_limit(limit)
    if connection_factory is None:
        require_schema_version(dsn, expected_version=11)

    before = inspect_publication_status(
        dsn,
        settings=settings,
        iwiki_id=validated_iwiki,
        connection_factory=connection_factory,
    )
    policy = before["policy"]
    retention_seconds = int(policy["staging_retention_seconds"])
    effective_limit = (
        int(policy["staging_cleanup_limit"])
        if validated_limit is None
        else (
            validated_limit
            if include_retained
            else min(validated_limit, int(policy["staging_cleanup_limit"]))
        )
    )

    if dry_run:
        with _connect(dsn, connection_factory) as conn:
            with conn.transaction():
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                    )
                    domains = _matching_domains(
                        cursor, validated_iwiki, validated_domain
                    )
                    cursor.execute("SELECT iwiki.publication_now()")
                    now = cursor.fetchone()[0]
                    candidates = _dry_run_candidates(
                        cursor,
                        iwiki_id=validated_iwiki,
                        domain=validated_domain,
                        include_retained=include_retained,
                        retention_seconds=retention_seconds,
                        batch_limit=effective_limit,
                        now=now,
                    )
        return {
            "dry_run": True,
            "include_retained": include_retained,
            "iwiki_filter": validated_iwiki,
            "domain_filter": validated_domain,
            "domains_checked": len(domains),
            "limit": effective_limit,
            **candidates,
            "reclaimed_sessions": 0,
            "reclaimed_batches": 0,
            "reclaimed_bytes": 0,
            "reclaimed_attempts": 0,
            "live_sessions_preserved": before["server"]["live_sessions"],
            "live_bytes_preserved": before["server"]["live_charged_bytes"],
            "accounting_consistent": before["server"]["accounting_consistent"],
            "before": before["server"],
            "after": before["server"],
        }

    reclaimed_sessions = 0
    reclaimed_batches = 0
    reclaimed_bytes = 0
    reclaimed_attempts = 0
    reclaimed_terminal_batches = 0
    reclaimed_terminal_bytes = 0

    with _connect(dsn, connection_factory) as conn:
        with conn.transaction():
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                cursor.execute(
                    "SELECT set_config('lock_timeout', %s, true)",
                    (f"{int(lock_timeout_ms)}ms",),
                )
                domains = _matching_domains(
                    cursor, validated_iwiki, validated_domain
                )
                if not include_retained:
                    for tenant, domain_id, _slug in domains:
                        cursor.execute(
                            "SELECT iwiki.cleanup_publication_staging(%s, %s, %s, %s)",
                            (tenant, domain_id, retention_seconds, effective_limit),
                        )
                        reclaimed_sessions += int(cursor.fetchone()[0])
                else:
                    cursor.execute("SELECT iwiki.publication_now()")
                    cutoff = cursor.fetchone()[0]

                    attempt_filter, attempt_params = _where_clause(
                        validated_iwiki,
                        validated_domain,
                        iwiki_col="a.iwiki_id",
                        domain_col="d.slug",
                    )
                    cursor.execute(
                        "DELETE FROM iwiki.code_graph_publication_attempts target "
                        "WHERE (target.iwiki_id, target.domain_id, target.session_id) IN ("
                        "    SELECT a.iwiki_id, a.domain_id, a.session_id "
                        "    FROM iwiki.code_graph_publication_attempts a "
                        "    JOIN iwiki.domains d USING (iwiki_id, domain_id) "
                        f"   WHERE a.recovery_deadline <= %s{attempt_filter} "
                        "    ORDER BY a.recovery_deadline LIMIT %s "
                        "    FOR UPDATE OF a SKIP LOCKED"
                        ") RETURNING target.session_id",
                        [cutoff, *attempt_params, effective_limit],
                    )
                    reclaimed_attempts = len(cursor.fetchall())

                    session_filter, session_params = _where_clause(
                        validated_iwiki,
                        validated_domain,
                        iwiki_col="s.iwiki_id",
                        domain_col="d.slug",
                    )
                    cursor.execute(
                        "SELECT s.iwiki_id, s.domain_id, s.session_id, s.snapshot_id, "
                        "u.charged_bytes, "
                        "(SELECT count(*)::bigint FROM iwiki.code_graph_batches b "
                        " WHERE b.iwiki_id = s.iwiki_id AND b.domain_id = s.domain_id "
                        "   AND b.session_id = s.session_id) "
                        "FROM iwiki.code_graph_publication_sessions s "
                        "JOIN iwiki.publication_usage u USING (iwiki_id, domain_id, session_id) "
                        "JOIN iwiki.domains d USING (iwiki_id, domain_id) "
                        "WHERE s.state = 'staging' "
                        "  AND LEAST(s.lease_expires_at, s.recovery_deadline) "
                        f"     <= iwiki.publication_now(){session_filter} "
                        "ORDER BY LEAST(s.lease_expires_at, s.recovery_deadline) "
                        "LIMIT %s FOR UPDATE OF s SKIP LOCKED",
                        [*session_params, effective_limit],
                    )
                    expired_rows = cursor.fetchall()
                    for (
                        tenant,
                        domain_id,
                        session_id,
                        snapshot_id,
                        charged_bytes,
                        batch_count,
                    ) in expired_rows:
                        cursor.execute(
                            "DELETE FROM iwiki.code_graph_publication_sessions "
                            "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s "
                            "  AND state = 'staging' "
                            "  AND LEAST(lease_expires_at, recovery_deadline) "
                            "      <= iwiki.publication_now() "
                            "RETURNING snapshot_id",
                            (tenant, domain_id, session_id),
                        )
                        if cursor.fetchone() is None:
                            continue
                        cursor.execute(
                            "DELETE FROM iwiki.code_graph_snapshots "
                            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s "
                            "  AND state = 'staging'",
                            (tenant, domain_id, snapshot_id),
                        )
                        reclaimed_sessions += 1
                        reclaimed_batches += int(batch_count)
                        reclaimed_bytes += int(charged_bytes)

                    cursor.execute(
                        "SELECT b.iwiki_id, b.domain_id, b.session_id, b.kind, b.ordinal "
                        "FROM iwiki.code_graph_publication_sessions s "
                        "JOIN iwiki.code_graph_batches b USING (iwiki_id, domain_id, session_id) "
                        "JOIN iwiki.domains d USING (iwiki_id, domain_id) "
                        f"WHERE s.state <> 'staging'{session_filter} "
                        "LIMIT %s FOR UPDATE OF s SKIP LOCKED",
                        [*session_params, effective_limit],
                    )
                    terminal_batches = cursor.fetchall()
                    for tenant, domain_id, session_id, kind, ordinal in terminal_batches:
                        cursor.execute(
                            "DELETE FROM iwiki.code_graph_batches "
                            "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s "
                            "  AND kind = %s AND ordinal = %s "
                            "RETURNING byte_count",
                            (tenant, domain_id, session_id, kind, ordinal),
                        )
                        deleted = cursor.fetchone()
                        if deleted is not None:
                            size = int(deleted[0])
                            reclaimed_terminal_batches += 1
                            reclaimed_terminal_bytes += size
                            reclaimed_batches += 1
                            reclaimed_bytes += size

    after = inspect_publication_status(
        dsn,
        settings=settings,
        iwiki_id=validated_iwiki,
        connection_factory=connection_factory,
    )
    if not include_retained:
        reclaimed_batches = max(
            0,
            int(before["server"]["total_batches"])
            - int(after["server"]["total_batches"]),
        )
        reclaimed_bytes = max(
            0,
            int(before["server"]["total_charged_bytes"])
            - int(after["server"]["total_charged_bytes"]),
        )
        reclaimed_attempts = max(
            0,
            int(before["server"]["expired_attempts"])
            - int(after["server"]["expired_attempts"]),
        )
    return {
        "dry_run": False,
        "include_retained": include_retained,
        "iwiki_filter": validated_iwiki,
        "domain_filter": validated_domain,
        "domains_checked": len(domains),
        "limit": effective_limit,
        "reclaimed_sessions": reclaimed_sessions,
        "reclaimed_batches": reclaimed_batches,
        "reclaimed_bytes": reclaimed_bytes,
        "reclaimed_attempts": reclaimed_attempts,
        "reclaimed_terminal_batches": reclaimed_terminal_batches,
        "reclaimed_terminal_bytes": reclaimed_terminal_bytes,
        "live_sessions_preserved": after["server"]["live_sessions"],
        "live_bytes_preserved": after["server"]["live_charged_bytes"],
        "accounting_consistent": after["server"]["accounting_consistent"],
        "before": before["server"],
        "after": after["server"],
    }


def sync_publication_policy(
    dsn: str,
    settings: HostedCodeGraphConfig,
    *,
    dry_run: bool = False,
    lock_timeout_ms: int = 5000,
    connection_factory: Callable[[], ContextManager[Any]] | None = None,
) -> dict[str, object]:
    """Synchronize iwiki.publication_policy with validated [code_graph] config."""
    if not isinstance(settings, HostedCodeGraphConfig):
        raise ValueError("settings must be a HostedCodeGraphConfig")
    if connection_factory is None:
        require_schema_version(dsn, expected_version=11)
    limits = list(settings.publication_limits)
    lifecycle = _lifecycle_policy(settings)
    target = _policy_dict(limits, lifecycle)

    with _connect(dsn, connection_factory) as conn:
        with conn.transaction():
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                cursor.execute(
                    "SELECT set_config('lock_timeout', %s, true)",
                    (f"{int(lock_timeout_ms)}ms",),
                )
                before = _read_policy(cursor)
                changed = before != target
                if not dry_run and changed:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(%s::bigint)",
                        (_QUOTA_ADMISSION_LOCK,),
                    )
                    cursor.execute(
                        "UPDATE iwiki.publication_policy SET limits=%s, "
                        "staging_retention_seconds=%s, superseded_retention_seconds=%s, "
                        "session_ttl_seconds=%s, staging_cleanup_limit=%s "
                        "WHERE singleton",
                        (limits, *lifecycle),
                    )
    return {
        "dry_run": dry_run,
        "changed": changed,
        "before": before,
        "after": target,
    }
