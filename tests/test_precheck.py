"""Precheck, through the real route: who gets the linked-app limits.

The higher per-submitter limits need both a request naming a linked app
(X-Client) and an account an administrator granted that app. Pinned: the
header alone changes nothing but what is recorded; the grant alone changes
nothing for web reports; together they raise the daily and weekly limits and
nothing else; the client is saved on the attempt; granting is admin-only;
the migration can run twice.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

DB = os.environ.get("DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DB or ("localhost" not in DB and "127.0.0.1" not in DB),
                              reason="needs a local DATABASE_URL")
pytestmark = needs_db

EMAIL, ADMIN = "precheck-rider@test.io", "precheck-admin@test.io"
TOKEN, ADMIN_TOKEN = "precheck-rider-session", "precheck-admin-session"
BUMPY = {"X-Client": "BumpyRide-iOS", "Accept": "application/json"}


@pytest.fixture()
def env():
    from alex311 import db, portal_auth as pa
    c = db.connect(DB)

    def wipe():
        c.execute("SELECT set_config('app.role', 'admin', false)")
        c.execute("DELETE FROM submission_attempts WHERE submitter_id IN "
                  "(SELECT user_id FROM portal_users WHERE email IN (%s, %s))", (EMAIL, ADMIN))
        c.execute("DELETE FROM submission_attempts WHERE address LIKE '%% PRECHECK ST'")
        c.execute("DELETE FROM portal_users WHERE email IN (%s, %s)", (EMAIL, ADMIN))
        c.commit()
    wipe()
    rider = pa.create_user(c, EMAIL)
    admin = pa.create_user(c, ADMIN, role="admin")
    c.execute("SELECT set_config('app.role', 'admin', false)")
    for uid, tok in ((rider.user_id, TOKEN), (admin.user_id, ADMIN_TOKEN)):
        c.execute("INSERT INTO portal_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, now() + interval '1 hour')",
                  (pa._token_hash(tok), uid))
    c.commit()
    from dashboard.app import app
    with TestClient(app) as client:
        client.cookies.set(pa.SESSION_COOKIE, TOKEN)
        yield client, c, rider.user_id
    c.rollback()
    wipe()
    c.close()


def earlier(c, user_id, n, *, hours_ago=1.0):
    """n of the rider's own earlier attempts today, each at its own address."""
    from alex311 import db
    for i in range(n):
        attempt = db.record_attempt(c, submitter_id=user_id, service_code="TESPOTH", service_name=f"Type {i}",
                                    address=f"{i + 1} PRECHECK ST", address_key=f"{i + 1} PRECHECK ST",
                                    lat=None, long=None, description=f"bump {i}", answers={}, outcome="allow",
                                    findings=[])
        c.execute("UPDATE submission_attempts SET created_at = now() - make_interval(secs => %s) WHERE attempt_id = %s",
                  (hours_ago * 3600 + i, attempt))
    c.commit()


def precheck(client, headers=None, address="900 PRECHECK ST"):
    r = client.post("/submit/api/precheck", headers=headers or {"Accept": "application/json"},
                    json={"service_code": "TESPOTH", "service_name": "Pothole", "address": address,
                          "description": "a new bump on the bike lane", "answers": {}})
    assert r.status_code == 200, r.text
    return r.json()


def rules(body):
    return {f["rule"] for f in body["findings"]}


def grant(c, user_id, on=True):
    from alex311 import portal_auth as pa
    pa.set_linked_client(c, user_id, "BumpyRide-iOS", on)


def test_a_default_account_is_held_at_five(env):
    client, c, uid = env
    earlier(c, uid, 5)
    body = precheck(client)
    assert "submitter_daily" in rules(body) and body["outcome"] == "review" and body["linked_app"] is False


def test_the_header_alone_changes_nothing(env):
    client, c, uid = env
    earlier(c, uid, 5)
    body = precheck(client, BUMPY)
    assert "submitter_daily" in rules(body) and body["linked_app"] is False


def test_the_grant_alone_changes_nothing_for_web_reports(env):
    client, c, uid = env
    grant(c, uid)
    earlier(c, uid, 5)
    body = precheck(client)
    assert "submitter_daily" in rules(body) and body["linked_app"] is False


def test_header_and_grant_together_raise_the_limits(env):
    client, c, uid = env
    grant(c, uid)
    earlier(c, uid, 19)
    body = precheck(client, BUMPY)
    assert body["linked_app"] is True and "submitter_daily" not in rules(body) and body["outcome"] == "allow"
    body = precheck(client, BUMPY, address="901 PRECHECK ST")        # that was the 20th today
    f = next(f for f in body["findings"] if f["rule"] == "submitter_daily")
    assert f["detail"]["limit"] == 20 and body["outcome"] == "review"


def test_taking_the_grant_back_restores_the_default(env):
    client, c, uid = env
    grant(c, uid)
    grant(c, uid, on=False)
    earlier(c, uid, 5)
    assert precheck(client, BUMPY)["linked_app"] is False


def test_an_unknown_app_is_recorded_and_grants_nothing(env):
    client, c, uid = env
    grant(c, uid)
    earlier(c, uid, 5)
    body = precheck(client, {"X-Client": "SomethingElse/2.0\x07", "Accept": "application/json"})
    assert body["linked_app"] is False and "submitter_daily" in rules(body)
    row = c.execute("SELECT client FROM submission_attempts WHERE attempt_id = %s", (body["attempt_id"],)).fetchone()
    assert row["client"] == "SomethingElse/2.0"                       # stored, made safe


def test_the_client_is_saved_on_every_attempt(env):
    client, c, uid = env
    a = precheck(client, BUMPY)["attempt_id"]
    b = precheck(client, address="902 PRECHECK ST")["attempt_id"]
    long = precheck(client, {"X-Client": "x" * 300, "Accept": "application/json"}, address="903 PRECHECK ST")["attempt_id"]
    got = {r["attempt_id"]: r["client"] for r in c.execute(
        "SELECT attempt_id, client FROM submission_attempts WHERE attempt_id = ANY(%s)", ([a, b, long],))}
    assert got[a] == "BumpyRide-iOS" and got[b] is None and got[long] == "x" * 64


@pytest.mark.parametrize("linked", [False, True])
def test_the_address_rules_hold_for_both(env, linked):
    client, c, uid = env
    if linked:
        grant(c, uid)
    from alex311 import abuse, db
    for i in range(3):                                                 # three today at one address, by others
        db.record_attempt(c, submitter_id=None, service_code="TESPOTH", service_name=f"Other {i}",
                          address="77 PRECHECK ST", address_key=abuse.normalize_address("77 PRECHECK ST"),
                          lat=None, long=None,
                          description=f"someone else {i}", answers={}, outcome="allow", findings=[])
    body = precheck(client, BUMPY, address="77 PRECHECK ST")
    assert body["linked_app"] is linked and "address_daily" in rules(body) and body["outcome"] == "review"


def test_granting_is_for_administrators(env):
    client, c, uid = env
    r = client.post(f"/submit/api/users/{uid}/linked-clients", json={"client": "BumpyRide-iOS"},
                    headers={"Accept": "application/json"})
    assert r.status_code == 403
    from alex311 import portal_auth as pa
    client.cookies.set(pa.SESSION_COOKIE, ADMIN_TOKEN)
    assert client.post(f"/submit/api/users/{uid}/linked-clients", json={"client": "Nope"}).status_code == 400
    assert client.post("/submit/api/users/nobody/linked-clients", json={"client": "BumpyRide-iOS"}).status_code == 404
    r = client.post(f"/submit/api/users/{uid}/linked-clients", json={"client": "BumpyRide-iOS", "granted": True})
    assert r.status_code == 200 and pa.has_linked_client(c, uid, "BumpyRide-iOS")
    client.post(f"/submit/api/users/{uid}/linked-clients", json={"client": "BumpyRide-iOS", "granted": True})
    assert c.execute("SELECT linked_clients FROM portal_users WHERE user_id = %s", (uid,)).fetchone()["linked_clients"] \
        == ["BumpyRide-iOS"]                                           # granting twice is still one grant
    users = client.get("/submit/api/users").json()["users"]
    assert next(u for u in users if u["user_id"] == uid)["linked_clients"] == ["BumpyRide-iOS"]


def test_the_migration_runs_twice():
    from alex311 import db
    c = db.connect(DB)
    try:
        db.apply_schema(c)
        db.apply_schema(c)
        cols = {r["column_name"] for r in c.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name IN ('submission_attempts', 'portal_users')")}
        assert {"client", "linked_clients"} <= cols
    finally:
        c.close()
