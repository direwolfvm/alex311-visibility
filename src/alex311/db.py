"""Postgres (Cloud SQL) storage layer.

Connection via DATABASE_URL, e.g.
  postgresql://user:pass@localhost:5432/alex311
On Cloud Run, point at the Cloud SQL unix socket:
  postgresql://user:pass@/alex311?host=/cloudsql/PROJECT:REGION:INSTANCE
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from importlib import resources
from typing import Any, Iterable

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def connect(dsn: str | None = None) -> psycopg.Connection:
    dsn = dsn or os.environ["DATABASE_URL"]
    return psycopg.connect(dsn, row_factory=dict_row)


def apply_schema(conn: psycopg.Connection) -> None:
    sql = resources.files("alex311").joinpath("schema.sql").read_text()
    conn.execute(sql)
    conn.commit()


LIST_COLS = [
    "sf_id", "status", "service_name", "service_code", "lat", "long", "address",
    "requested_datetime", "expected_datetime", "updated_datetime",
    "last_updated_datetime", "closed_datetime", "canceled_datetime", "media_count",
]

DETAIL_COLS = [
    "description", "zipcode", "origin", "source", "priority",
    "primary_service_department", "agency_responsible", "status_notes",
    "closure_details", "parent_service_request_id",
    "duplicate_parent_service_request_id", "owner",
]


def upsert_list_records(
    conn: psycopg.Connection, rows: Iterable[tuple[dict, dict]]
) -> int:
    """Upsert (columns, raw_record) pairs from the list endpoint.

    Detail-only columns are left untouched on conflict; enrichment is
    triggered separately by comparing last_updated_datetime to enriched_at.
    """
    now = datetime.now(timezone.utc)
    count = 0
    with conn.cursor() as cur:
        for cols, raw in rows:
            values = {c: cols.get(c) for c in LIST_COLS}
            values["service_request_id"] = cols["service_request_id"]
            values["raw_list"] = Jsonb(raw)
            values["last_ingested_at"] = now
            col_names = list(values)
            placeholders = ", ".join(f"%({c})s" for c in col_names)
            updates = ", ".join(
                f"{c} = EXCLUDED.{c}"
                for c in col_names
                if c != "service_request_id"
            )
            cur.execute(
                f"""INSERT INTO service_requests ({", ".join(col_names)})
                    VALUES ({placeholders})
                    ON CONFLICT (service_request_id) DO UPDATE SET {updates}""",
                values,
            )
            count += 1
    conn.commit()
    return count


def select_needing_enrichment(conn: psycopg.Connection, limit: int) -> list[str]:
    """Case numbers never enriched, or with activity since last enrichment."""
    rows = conn.execute(
        """SELECT service_request_id FROM service_requests
           WHERE enriched_at IS NULL
              OR (last_updated_datetime IS NOT NULL
                  AND last_updated_datetime > enriched_at)
           ORDER BY enriched_at IS NOT NULL, requested_datetime DESC
           LIMIT %s""",
        (limit,),
    ).fetchall()
    return [r["service_request_id"] for r in rows]


def apply_detail(
    conn: psycopg.Connection, service_request_id: str, cols: dict, raw: dict
) -> None:
    values = {c: cols.get(c) for c in DETAIL_COLS}
    values["raw_detail"] = Jsonb(raw)
    values["enriched_at"] = datetime.now(timezone.utc)
    values["srid"] = service_request_id
    sets = ", ".join(f"{c} = %({c})s" for c in values if c != "srid")
    conn.execute(
        f"UPDATE service_requests SET {sets} WHERE service_request_id = %(srid)s",
        values,
    )
    conn.commit()


def upsert_media_rows(conn: psycopg.Connection, rows: list[dict]) -> None:
    with conn.cursor() as cur:
        for r in rows:
            cur.execute(
                """INSERT INTO media (media_id, service_request_id, file_name,
                       mime_type, private, source_url, created_datetime)
                   VALUES (%(media_id)s, %(service_request_id)s, %(file_name)s,
                       %(mime_type)s, %(private)s, %(source_url)s, %(created_datetime)s)
                   ON CONFLICT (media_id) DO UPDATE SET
                       file_name = EXCLUDED.file_name,
                       mime_type = EXCLUDED.mime_type,
                       private = EXCLUDED.private,
                       source_url = EXCLUDED.source_url""",
                r,
            )
    conn.commit()


def select_media_pending_download(conn: psycopg.Connection, limit: int) -> list[dict]:
    return conn.execute(
        """SELECT media_id, service_request_id, file_name, mime_type, source_url, private
           FROM media
           WHERE downloaded_at IS NULL AND download_error IS NULL
             AND source_url IS NOT NULL
           LIMIT %s""",
        (limit,),
    ).fetchall()


def mark_media_downloaded(
    conn: psycopg.Connection, media_id: str, stored_path: str, size: int,
    stored_mime: str | None = None,
) -> None:
    conn.execute(
        """UPDATE media SET stored_path = %s, stored_bytes = %s, stored_mime = %s,
               downloaded_at = now(), download_error = NULL
           WHERE media_id = %s""",
        (stored_path, size, stored_mime, media_id),
    )
    conn.commit()


def select_stored_heic(conn: psycopg.Connection, limit: int) -> list[dict]:
    """Downloaded media that still look like HEIC (candidates for conversion)."""
    return conn.execute(
        """SELECT media_id, service_request_id, file_name, mime_type,
                  stored_path, stored_mime
           FROM media
           WHERE downloaded_at IS NOT NULL AND stored_path IS NOT NULL
             AND COALESCE(stored_mime, '') NOT IN ('image/jpeg', 'image/png',
                                                   'image/gif', 'image/webp')
             AND (mime_type ILIKE '%%hei%%' OR file_name ~* '\\.hei[cf]$'
                  OR stored_mime ILIKE '%%hei%%')
           LIMIT %s""",
        (limit,),
    ).fetchall()


def update_media_stored(
    conn: psycopg.Connection, media_id: str, stored_path: str, size: int,
    stored_mime: str,
) -> None:
    conn.execute(
        """UPDATE media SET stored_path = %s, stored_bytes = %s, stored_mime = %s
           WHERE media_id = %s""",
        (stored_path, size, stored_mime, media_id),
    )
    conn.commit()


def mark_media_failed(conn: psycopg.Connection, media_id: str, error: str) -> None:
    conn.execute(
        "UPDATE media SET download_error = %s WHERE media_id = %s",
        (error[:500], media_id),
    )
    conn.commit()


def start_run(conn: psycopg.Connection, kind: str,
              range_start: datetime | None, range_end: datetime | None) -> int:
    row = conn.execute(
        """INSERT INTO ingest_runs (kind, range_start, range_end)
           VALUES (%s, %s, %s) RETURNING run_id""",
        (kind, range_start, range_end),
    ).fetchone()
    conn.commit()
    return row["run_id"]


def last_successful_ingest(conn: psycopg.Connection) -> datetime | None:
    """When a data-pulling run last completed successfully.

    The staleness signal: transient portal outages are only worth alerting on
    once they have kept us from ingesting for long enough to matter.
    """
    row = conn.execute(
        """SELECT max(finished_at) AS at FROM ingest_runs
           WHERE ok AND kind IN ('incremental', 'backfill')"""
    ).fetchone()
    return row["at"] if row else None


def finish_run(conn: psycopg.Connection, run_id: int, *, ok: bool,
               records_seen: int = 0, records_upserted: int = 0,
               details_fetched: int = 0, media_downloaded: int = 0,
               windows_incomplete: int = 0,
               error: str | None = None) -> None:
    conn.execute(
        """UPDATE ingest_runs SET finished_at = now(), ok = %s,
               records_seen = %s, records_upserted = %s, details_fetched = %s,
               media_downloaded = %s, windows_incomplete = %s, error = %s
           WHERE run_id = %s""",
        (ok, records_seen, records_upserted, details_fetched,
         media_downloaded, windows_incomplete,
         error[:1000] if error else None, run_id),
    )
    conn.commit()


# --------------------------------------------------------- submission layer

def abuse_history(conn: psycopg.Connection, *, address_key: str, sql_prefix: str,
                  submitter_id: str | None, days: int = 30) -> list[dict]:
    """Everything the abuse policy needs to judge one proposed submission.

    Two sources, deliberately. The city's own records show what is already
    happening at an address — a resident who filed directly should still see
    "already reported" — and our attempts table shows what our layer has been
    asked to relay. Rate limits counting only our own traffic would be
    trivially sidestepped while most reports still go direct.

    Address matching is two-stage: SQL narrows on a prefix (cheap, indexable,
    deliberately loose), then the caller re-checks each row with the one
    canonical `abuse.normalize_address`. Reimplementing that normalizer in SQL
    would give us two copies to keep in step, and the suffix spellings are
    exactly where they would drift.
    """
    like = sql_prefix.replace("%", r"\%").replace("_", r"\_") + "%"
    from .abuse import SQL_ADDRESS_EXPR
    return conn.execute(
        """
        SELECT requested_datetime AS at, address, service_name AS category,
               description, closed_datetime AS closed_at,
               NULL::text AS submitter_id, 'city' AS source
          FROM service_requests
         WHERE address IS NOT NULL
           AND requested_datetime > now() - make_interval(days => %(days)s)
           AND {addr} LIKE %(like)s
        UNION ALL
        SELECT created_at AS at, address, service_name AS category,
               description, NULL::timestamptz AS closed_at,
               submitter_id, 'ours' AS source
          FROM submission_attempts
         WHERE created_at > now() - make_interval(days => %(days)s)
           AND outcome <> 'block'
           AND (address_key = %(key)s
                OR (%(sid)s::text IS NOT NULL AND submitter_id = %(sid)s))
        """.format(addr=SQL_ADDRESS_EXPR),
        {"days": days, "like": like, "key": address_key, "sid": submitter_id},
    ).fetchall()


def record_attempt(conn: psycopg.Connection, *, submitter_id: str | None,
                   service_code: str, service_name: str | None, address: str | None,
                   address_key: str, lat: float | None, long: float | None,
                   description: str | None, answers: dict, outcome: str,
                   findings: list, cooldown_until=None,
                   city_address: str | None = None,
                   registry_version: str | None = None,
                   client: str | None = None) -> int:
    """Persist one evaluated attempt. Returns its id.

    Written for every outcome, including `allow`: the rate limits count real
    attempts, and an audit trail with only the refusals in it explains nothing.
    """
    row = conn.execute(
        """INSERT INTO submission_attempts
             (submitter_id, service_code, service_name, address, address_key,
              lat, long, description, answers, outcome, findings, cooldown_until,
              city_address, registry_version, client)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING attempt_id""",
        (submitter_id, service_code, service_name, address, address_key, lat, long,
         description, Jsonb(answers), outcome, Jsonb(findings), cooldown_until,
         city_address, registry_version, client),
    ).fetchone()
    conn.commit()
    return row["attempt_id"]


def queue_attempt(conn: psycopg.Connection, attempt_id: int, contact: dict) -> None:
    """A resident asks for a prepared request to be filed on their behalf.

    Queuing is not approval. The worker only claims rows a person has approved,
    which is the per-request half of the live gate.
    """
    conn.execute(
        """UPDATE submission_attempts
              SET submit_state = 'queued', queued_at = now(), contact = %s
            WHERE attempt_id = %s AND submit_state IN ('prepared', 'queued')""",
        (Jsonb(contact), attempt_id))
    conn.commit()


def approve_attempt(conn: psycopg.Connection, attempt_id: int, actor: str) -> bool:
    """Mark a queued request fit to file. Returns False if it was not queued."""
    row = conn.execute(
        """UPDATE submission_attempts
              SET submit_state = 'approved', approved_at = now(), approved_by = %s
            WHERE attempt_id = %s AND submit_state = 'queued'
            RETURNING attempt_id""",
        (actor, attempt_id)).fetchone()
    conn.commit()
    return row is not None


def attempt_status(conn: psycopg.Connection, attempt_id: int) -> dict | None:
    """What a tester is allowed to watch on their own request.

    Deliberately narrow: enough to draw the timeline and show the City's case
    number, and nothing about anybody else.
    """
    return conn.execute(
        """SELECT attempt_id, submitter_id, approved_by, submit_state, submit_error,
                  tries, queued_at, approved_at, relayed_at, city_case_number,
                  service_name, address, photo_note,
                  (SELECT count(*) FROM attempt_photos p WHERE p.attempt_id = a.attempt_id) AS photos
             FROM submission_attempts a WHERE attempt_id = %s""",
        (attempt_id,)).fetchone()


def retry_attempt(conn: psycopg.Connection, attempt_id: int, actor: str) -> bool:
    """Put a failed request back in the queue. Returns False if it was not failed.

    Not moderation: the request was already released by the person who made it.
    This is for when the City's form changed under us and the worker gave up.
    """
    row = conn.execute(
        """UPDATE submission_attempts
              SET submit_state = 'approved', tries = 0, submit_error = NULL,
                  approved_at = now(), approved_by = %s
            WHERE attempt_id = %s AND submit_state = 'failed'
            RETURNING attempt_id""",
        (actor, attempt_id)).fetchone()
    conn.commit()
    return row is not None


def instrumentation(conn: psycopg.Connection, days: int = 30) -> dict:
    """Counts and timings for the status board.

    The board exists because nobody is standing in the way any more: the way to
    know the thing works is to watch what it does, not to approve each one.
    """
    states = conn.execute(
        """SELECT submit_state, count(*) AS n FROM submission_attempts
            WHERE created_at > now() - make_interval(days => %s)
            GROUP BY submit_state""", (days,)).fetchall()
    outcomes = conn.execute(
        """SELECT outcome, count(*) AS n FROM submission_attempts
            WHERE created_at > now() - make_interval(days => %s)
            GROUP BY outcome""", (days,)).fetchall()
    timing = conn.execute(
        """SELECT count(*) AS filed,
                  percentile_disc(0.5) WITHIN GROUP (
                      ORDER BY extract(epoch FROM relayed_at - approved_at)) AS median_seconds,
                  max(extract(epoch FROM relayed_at - approved_at)) AS slowest_seconds,
                  max(relayed_at) AS last_filed_at
             FROM submission_attempts
            WHERE relayed_at IS NOT NULL AND approved_at IS NOT NULL
              AND created_at > now() - make_interval(days => %s)""", (days,)).fetchone()
    return {"days": days,
            "states": {r["submit_state"]: r["n"] for r in states},
            "outcomes": {r["outcome"]: r["n"] for r in outcomes},
            "filed": timing["filed"] if timing else 0,
            "median_seconds": timing["median_seconds"] if timing else None,
            "slowest_seconds": timing["slowest_seconds"] if timing else None,
            "last_filed_at": timing["last_filed_at"] if timing else None}


def submission_queue(conn: psycopg.Connection,
                     states: tuple = ("queued", "approved", "filing", "filed",
                                      "failed", "cancelled"),
                     limit: int = 50) -> list[dict]:
    """What is waiting to be filed, and what happened to what already was.

    `filed` belongs in the default set: the page this feeds is where someone
    checks whether releasing a request actually produced a City case number,
    and a history that stops at the moment of release cannot answer that.

    It carries the contact details and the policy's findings because they are
    what a release decision turns on. Everything here is somebody else's
    report, which is why only administrators can ask for it.
    """
    return conn.execute(
        """SELECT attempt_id, submitter_id, created_at, queued_at, approved_at,
                  approved_by, submit_state, tries, submit_error, service_code,
                  service_name, address, city_address, description, contact, answers,
                  outcome, findings, city_case_number, relayed_at
             FROM submission_attempts
            WHERE submit_state = ANY(%s)
            ORDER BY COALESCE(approved_at, queued_at, created_at) DESC
            LIMIT %s""",
        (list(states), limit)).fetchall()


def review_queue(conn: psycopg.Connection, limit: int = 50) -> list[dict]:
    """Attempts held for a human, newest first."""
    return conn.execute(
        """SELECT attempt_id, created_at, submitter_id, service_name, address,
                  address_key, description, outcome, findings
             FROM submission_attempts
            WHERE outcome = 'review' AND relayed_at IS NULL
            ORDER BY created_at DESC LIMIT %s""",
        (limit,),
    ).fetchall()


def record_moderation(conn: psycopg.Connection, *, attempt_id: int, actor: str,
                      action: str, reason: str | None = None) -> int:
    row = conn.execute(
        """INSERT INTO moderation_actions (attempt_id, actor, action, reason)
           VALUES (%s, %s, %s, %s) RETURNING action_id""",
        (attempt_id, actor, action, reason),
    ).fetchone()
    conn.commit()
    return row["action_id"]


# --------------------------------------------------------------- accounts

def as_user(conn: psycopg.Connection, user_id: str | None, role: str = "user") -> None:
    """Tell the database who this transaction is for.

    Row-level security on the account tables reads these two settings. They
    are transaction-local (the `true`), so they vanish at commit or rollback
    and can never leak into the next request that borrows this connection.
    """
    conn.execute("SELECT set_config('app.user_id', %s, true), set_config('app.role', %s, true)",
                 (user_id or "", role))


def link_request(conn: psycopg.Connection, *, user_id: str, service_request_id: str,
                 relation: str, attempt_id: int | None = None) -> str:
    """Point an account at a request. Returns the relation that now stands.

    `mine` outranks `following`: following something you later turn out to
    have filed becomes mine, and nothing downgrades mine.
    """
    as_user(conn, user_id)
    row = conn.execute(
        """INSERT INTO request_links (user_id, service_request_id, relation, attempt_id)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (user_id, service_request_id) DO UPDATE
             SET relation = CASE WHEN EXCLUDED.relation = 'mine' THEN 'mine'
                                 ELSE request_links.relation END,
                 attempt_id = COALESCE(EXCLUDED.attempt_id, request_links.attempt_id)
           RETURNING relation""",
        (user_id, service_request_id, relation, attempt_id)).fetchone()
    conn.commit()
    return row["relation"]


def unlink_request(conn: psycopg.Connection, *, user_id: str, service_request_id: str) -> bool:
    as_user(conn, user_id)
    row = conn.execute(
        "DELETE FROM request_links WHERE user_id = %s AND service_request_id = %s RETURNING 1",
        (user_id, service_request_id)).fetchone()
    conn.commit()
    return row is not None


def link_state(conn: psycopg.Connection, *, user_id: str, service_request_id: str) -> str | None:
    as_user(conn, user_id)
    row = conn.execute(
        "SELECT relation FROM request_links WHERE user_id = %s AND service_request_id = %s",
        (user_id, service_request_id)).fetchone()
    return row["relation"] if row else None


def my_links(conn: psycopg.Connection, *, user_id: str) -> list[dict]:
    """An account's requests, with what the mirror currently knows of each.

    The join is LEFT: a request filed minutes ago is not in the mirror until
    the next ingest, and it still belongs on the list.
    """
    as_user(conn, user_id)
    return conn.execute(
        """SELECT l.service_request_id, l.relation, l.created_at AS linked_at,
                  r.status, r.service_name, r.address, r.requested_datetime,
                  r.last_updated_datetime, r.closed_datetime,
                  (r.service_request_id IS NOT NULL) AS in_mirror
             FROM request_links l
             LEFT JOIN service_requests r USING (service_request_id)
            WHERE l.user_id = %s
            ORDER BY (l.relation = 'mine') DESC, l.created_at DESC""",
        (user_id,)).fetchall()


# --------------------------------------------------------------- feedback

def get_feedback(conn: psycopg.Connection, *, user_id: str, service_request_id: str) -> dict | None:
    as_user(conn, user_id)
    return conn.execute(
        """SELECT score, note, relation, status_at_rating, share_score, updated_at
             FROM feedback WHERE user_id = %s AND service_request_id = %s""",
        (user_id, service_request_id)).fetchone()


def save_feedback(conn: psycopg.Connection, *, user_id: str, service_request_id: str,
                  score: int | None, note: str | None, share_score: bool = False) -> dict:
    """Record or revise a verdict. Rating something implies caring about it,
    so a link is made if none exists — `following`, never `mine`."""
    as_user(conn, user_id)
    conn.execute(
        """INSERT INTO request_links (user_id, service_request_id, relation)
           VALUES (%s, %s, 'following') ON CONFLICT DO NOTHING""",
        (user_id, service_request_id))
    row = conn.execute(
        """INSERT INTO feedback (user_id, service_request_id, relation, score, note,
                                 status_at_rating, share_score)
           VALUES (%s, %s,
                   (SELECT relation FROM request_links WHERE user_id = %s AND service_request_id = %s),
                   %s, NULLIF(%s, ''),
                   (SELECT status FROM service_requests WHERE service_request_id = %s),
                   %s)
           ON CONFLICT (user_id, service_request_id) DO UPDATE
             SET score = EXCLUDED.score, note = EXCLUDED.note,
                 share_score = EXCLUDED.share_score,
                 status_at_rating = COALESCE(EXCLUDED.status_at_rating, feedback.status_at_rating),
                 updated_at = now()
           RETURNING score, note, relation, status_at_rating, share_score, updated_at""",
        (user_id, service_request_id, user_id, service_request_id, score, note or "",
         service_request_id, share_score)).fetchone()
    conn.commit()
    return row


def delete_feedback(conn: psycopg.Connection, *, user_id: str, service_request_id: str) -> bool:
    as_user(conn, user_id)
    row = conn.execute(
        "DELETE FROM feedback WHERE user_id = %s AND service_request_id = %s RETURNING 1",
        (user_id, service_request_id)).fetchone()
    conn.commit()
    return row is not None


def resident_resolution(conn: psycopg.Connection, *, days: int = 365) -> dict:
    """What residents said about whether their issue was addressed, in
    aggregate — through two lenses, kept apart.

    The **submitter's** verdict is the primary one: the person who sent the
    request through this site saying what actually happened to it. That is the
    outcome of record for that request and it is shown from the first answer,
    not held back until five have accumulated. The **community** verdict —
    anyone following a request they did not send — is a second lens, reported
    beside it and never blended in.

    Every cell carries its count, so a reader can see how thin the ground is.
    Nothing is suppressed; residents are told on the page where they answer
    that, while the site has few filings, an aggregate for their request type
    may amount to their answer alone. Never selects `note`.
    """
    as_user(conn, None, "analytics")
    rows = conn.execute(
        """SELECT f.relation, r.service_name AS category,
                  r.primary_service_department AS department,
                  f.status_at_rating, f.score,
                  count(*) AS n
             FROM feedback f
             LEFT JOIN service_requests r USING (service_request_id)
            WHERE f.updated_at > now() - make_interval(days => %s)
            GROUP BY 1, 2, 3, 4, 5""", (days,)).fetchall()

    def bucket(subset, keyfn):
        out: dict = {}
        for r in subset:
            k = keyfn(r)
            cell = out.setdefault(k, {"n": 0, "scored": 0, "unresolved": 0, "sum": 0, "not_sure": 0})
            cell["n"] += r["n"]
            if r["score"] is None:
                cell["not_sure"] += r["n"]
            else:
                cell["scored"] += r["n"]; cell["sum"] += r["score"] * r["n"]
                if r["score"] <= 2:
                    cell["unresolved"] += r["n"]
        return {k: {"n": c["n"], "not_sure": c["not_sure"],
                    "mean": round(c["sum"] / c["scored"], 2) if c["scored"] else None,
                    "rated_unresolved": c["unresolved"]}
                for k, c in out.items()}

    def lens(relation):
        subset = [r for r in rows if r["relation"] == relation]
        total = sum(r["n"] for r in subset)
        return {"total_ratings": total,
                "overall": bucket(subset, lambda r: "all").get("all"),
                "by_status_at_rating": bucket(subset, lambda r: r["status_at_rating"] or "unknown"),
                "by_category": bucket(subset, lambda r: r["category"] or "unknown"),
                "by_department": bucket(subset, lambda r: r["department"] or "unknown")}

    return {"days": days, "total_ratings": sum(r["n"] for r in rows),
            "submitter": lens("mine"), "community": lens("following")}


def public_scores(conn: psycopg.Connection, *, service_request_id: str) -> list[dict]:
    """The scores residents chose to show on this request's page.

    Read with no account named, so the only policy that admits rows is
    `shared`. Never selects the note or the account: a score without a name
    is what was offered, and it is all that leaves this function.
    """
    as_user(conn, None, "public")
    return conn.execute(
        """SELECT score, relation, status_at_rating, updated_at
             FROM feedback
            WHERE service_request_id = %s AND share_score
            ORDER BY updated_at""",
        (service_request_id,)).fetchall()


# ------------------------------------------------------------------ support

class OwnRequest(ValueError):
    """You cannot support your own request; it is yours."""


def set_stance(conn: psycopg.Connection, *, user_id: str, service_request_id: str,
               stance: str | None) -> dict:
    """Record (or, with None, withdraw) one person's support for a request
    somebody else sent. Returns the person's stance and the public tally."""
    if stance not in ("support", "oppose", None):
        raise ValueError("stance must be support, oppose or null")
    mine = conn.execute(
        """SELECT 1 FROM request_links WHERE user_id = %s AND service_request_id = %s
            AND relation = 'mine'""", (user_id, service_request_id)).fetchone()
    if mine:
        raise OwnRequest("that request is yours; support is for other people's")
    if stance is None:
        conn.execute("DELETE FROM request_stances WHERE user_id = %s AND service_request_id = %s",
                     (user_id, service_request_id))
    else:
        conn.execute(
            """INSERT INTO request_stances (user_id, service_request_id, stance)
               VALUES (%s, %s, %s)
               ON CONFLICT (user_id, service_request_id) DO UPDATE
                 SET stance = EXCLUDED.stance, updated_at = now()""",
            (user_id, service_request_id, stance))
    conn.commit()
    return {"stance": stance} | stance_tally(conn, service_request_id=service_request_id)


def my_stance(conn: psycopg.Connection, *, user_id: str, service_request_id: str) -> str | None:
    row = conn.execute("SELECT stance FROM request_stances WHERE user_id = %s AND service_request_id = %s",
                       (user_id, service_request_id)).fetchone()
    return row["stance"] if row else None


def stance_tally(conn: psycopg.Connection, *, service_request_id: str) -> dict:
    """How many support and how many do not. Counts only: never who."""
    row = conn.execute(
        """SELECT count(*) FILTER (WHERE stance = 'support') AS support,
                  count(*) FILTER (WHERE stance = 'oppose') AS oppose
             FROM request_stances WHERE service_request_id = %s""", (service_request_id,)).fetchone()
    return {"support": row["support"], "oppose": row["oppose"]}


def stance_tallies(conn: psycopg.Connection, service_request_ids: list[str]) -> dict[str, dict]:
    if not service_request_ids:
        return {}
    rows = conn.execute(
        """SELECT service_request_id,
                  count(*) FILTER (WHERE stance = 'support') AS support,
                  count(*) FILTER (WHERE stance = 'oppose') AS oppose
             FROM request_stances WHERE service_request_id = ANY(%s)
            GROUP BY service_request_id""", (service_request_ids,)).fetchall()
    return {r["service_request_id"]: {"support": r["support"], "oppose": r["oppose"]} for r in rows}


def delete_account(conn: psycopg.Connection, *, user_id: str) -> bool:
    """Remove an account and everything hanging off it: sessions, links,
    verdicts (shared or not), watches, devices. The cascade does the work.

    The database half only. The person's sign-in record lives in this site's
    own Identity Platform tenant and is removed by the caller
    (`firebase_auth.delete_tenant_user`) — in the tenant only, never the
    project's default pool, which belongs to another application.
    """
    row = conn.execute("DELETE FROM portal_users WHERE user_id = %s RETURNING 1",
                       (user_id,)).fetchone()
    conn.commit()
    return row is not None
