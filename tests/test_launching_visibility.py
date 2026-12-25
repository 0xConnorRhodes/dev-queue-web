"""Launching records are visible in the manager's active
listing (2026-12-25, mirroring the daemon's queuelib).

A native record in state "launching" used to fold into the
"queued" display section, while /api/state builds its queued
listing from state "queued": the record appeared in no listing
at all, and an unattached launch was invisible until its record
was queried by id. It now shows in the running listing with its
state, its launch time, and the health reason the daemon
persisted.
"""

from conftest import sess

KEY = {"x-api-key": "test-api-key-for-testing"}
NOW = "2026-12-25T18:00:00Z"


def launching(_id="lx", **kw):
    kw.setdefault("engine", "muse-native")
    kw.setdefault("launched_at", NOW)
    kw.setdefault("launch_started_at", NOW)
    kw.setdefault("health", {"attached": False, "stalled": False,
                             "reason": "dispatch wake not yet "
                                       "delivered",
                             "checked_at": NOW})
    return sess(_id, state="launching", position=0, **kw)


def test_launching_native_shows_running_with_reason():
    doc = launching()
    from dev_queue_web import queuelib
    section, label = queuelib.display_status(doc)
    assert section == "running", (
        "INVARIANT BROKEN: a launching record is not in the "
        f"running section (section={section!r})")
    assert label == "launching: dispatch wake not yet delivered", (
        "INVARIANT BROKEN: the launching label does not carry "
        f"the health reason (label={label!r})")
    cleaned = queuelib.clean(doc)
    assert cleaned["display_section"] == "running"
    assert cleaned["state"] == "launching"
    assert cleaned["launched_at"] == NOW
    assert cleaned["launch_started_at"] == NOW
    assert cleaned["health"]["reason"] == \
        "dispatch wake not yet delivered"


def test_launching_native_in_state_running_listing(client):
    client.fake.docs["lx"] = launching()
    body = client.get("/api/state", headers=KEY).get_json()
    ids = [s["id"] for s in body["running"]]
    assert "lx" in ids, (
        "INVARIANT BROKEN: a launching record is missing from "
        f"/api/state's running listing (running={ids!r}, "
        f"queued={[s['id'] for s in body['queued']]!r})")
    assert "lx" not in [s["id"] for s in body["queued"]]


def test_launch_failed_still_shows_in_queue(client):
    doc = launching("lf", launch_failed=True, parked=True)
    from dev_queue_web import queuelib
    assert queuelib.display_status(doc) == ("queued", "launch failed")
