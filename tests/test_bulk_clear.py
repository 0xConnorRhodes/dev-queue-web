"""The bulk clear: one POST closes every record the display rules
show in a named section (2026-12-25).

Why: the manager's clear-all used to send one POST per record
(292 calls for a 292-record Finished section), and each record
stayed displayed until the daemon settled its closeout. The bulk
endpoint closes the whole section in one request, and the display
rule (closed + no thread, or settled thread, hides regardless of
failed_closeout_done) makes every record it closes leave
/api/state on the very next read — no daemon round trip, no
record surgery.
"""

import pytest

from dev_queue_web import blueprint as app_module
from dev_queue_web import queuelib
from conftest import sess

KEY = {"x-api-key": "test-api-key-for-testing"}


def fin(_id, **kw):
    """A record displaying under Finished: a closed round whose
    thread mirror is done."""
    return sess(_id, state="closed", position=0,
                thread_id="t-" + _id, thread_status="completed",
                finished_at="2026-12-25T00:00:00Z", **kw)


def stuck(_id, **kw):
    """The production shape (2026-12-25): closed, threadless, no
    settle flags — e.g. sess-d58faf0fc4da. The display rule hides
    it; the bulk clear must never need to touch it."""
    return sess(_id, state="closed", position=0,
                thread_id=None, thread_settled=False,
                failed_closeout_done=False,
                closed_at="2026-12-25T05:07:19Z",
                finished_at="2026-12-18T23:26:35Z", **kw)


def rfr(_id, **kw):
    """A native record finished and waiting on mark-done."""
    return sess(_id, state="ready_for_review", position=0,
                engine="muse-native", backend=None,
                finished_at="2026-12-25T00:00:00Z", **kw)


def live_tracker(_id, thread_id, **kw):
    """A closed record that is its live thread's ONLY tracker:
    shows running; a clear must leave it alone."""
    return sess(_id, state="closed", position=0,
                thread_id=thread_id, thread_status="running",
                thread_settled=False,
                closed_at="2026-12-25T01:00:00Z", **kw)


def state_body(client):
    return client.get("/api/state", headers=KEY).get_json()


# ------------------------------------------------------- the contract


def test_clear_requires_key_and_named_section(client):
    assert client.post("/api/sessions/clear").status_code == 401
    r = client.post("/api/sessions/clear", headers=KEY, json={})
    assert r.status_code == 400
    r = client.post("/api/sessions/clear", headers=KEY,
                    json={"section": "running"})
    assert r.status_code == 400
    assert "failed, finished, reviewed" in r.get_json()["error"]
    # Nothing written by the refusals.
    assert client.fake.docs["d"]["state"] == "finished"


def test_clear_finished_section_in_one_call(client):
    client.fake.docs["f1"] = fin("f1")
    client.fake.docs["f2"] = fin("f2", reviewed_at="2026-12-25T01:00:00Z")
    client.fake.docs["f3"] = rfr("f3")
    client.fake.docs["x"] = sess("x", state="failed", position=0,
                                 thread_id="t-x",
                                 thread_status="failed",
                                 fail_reason="boom",
                                 finished_at="2026-12-24T09:00:00Z")
    r = client.post("/api/sessions/clear", headers=KEY,
                    json={"section": "finished"})
    assert r.status_code == 200
    body = r.get_json()
    # d (base fixture), f1 (finished round) and f3 (ready for
    # review) selected; f2 belongs to the Reviewed split; x to
    # Failed.
    assert body == {"section": "finished", "closed": 3, "skipped": 0,
                    "skip_reasons": {}}
    for doc_id in ("d", "f1", "f3"):
        doc = client.fake.docs[doc_id]
        assert doc["state"] == "closed"
        assert doc["closed_at"]
        assert doc["thread_settled"] is True
        assert doc["failed_closeout_done"] is False
    # All of them leave the display at once: no daemon settle
    # waited on.
    after = state_body(client)
    assert after["finished"] == []
    assert after["failed"][0]["id"] == "x"
    assert after["reviewed"][0]["id"] == "f2"


def test_clear_reviewed_and_failed_splits(client):
    client.fake.docs["r1"] = fin("r1", reviewed_at="2026-12-25T01:00:00Z")
    client.fake.docs["f1"] = sess("f1", state="failed", position=0,
                                  thread_id="t-f1",
                                  thread_status="failed",
                                  fail_reason="boom",
                                  finished_at="2026-12-24T09:00:00Z")
    # A quota wait still in progress displays under Running, not
    # Failed: selection is display rules, so the clear must leave
    # the live wait alone.
    client.fake.docs["w1"] = sess(
        "w1", state="quota_paused", position=0,
        thread_id="t-w1", thread_status="failed",
        quota_reset_at="2027-01-15T20:26:07Z")
    r = client.post("/api/sessions/clear", headers=KEY,
                    json={"section": "reviewed"})
    assert r.get_json() == {"section": "reviewed", "closed": 1,
                            "skipped": 0, "skip_reasons": {}}
    assert state_body(client)["reviewed"] == []
    assert client.fake.docs["r1"]["state"] == "closed"
    r = client.post("/api/sessions/clear", headers=KEY,
                    json={"section": "failed"})
    assert r.get_json() == {"section": "failed", "closed": 1,
                            "skipped": 0, "skip_reasons": {}}
    assert client.fake.docs["f1"]["state"] == "closed"
    assert client.fake.docs["w1"]["state"] == "quota_paused"
    running = {s["id"] for s in state_body(client)["running"]}
    assert "w1" in running


def test_clear_skips_records_the_guard_refuses(client, monkeypatch):
    """The guard is consulted per record and a refusal is
    reported, never forced (a companion daemon change may create
    such shapes; the route must not close out from under live
    work whatever the selection said)."""
    client.fake.docs["f1"] = fin("f1")
    client.fake.docs["f2"] = fin("f2")
    real_can_close = queuelib.can_close

    def refusing_guard(doc, thread_taken=False):
        if doc["_id"] == "f2":
            return False
        return real_can_close(doc, thread_taken=thread_taken)

    monkeypatch.setattr(queuelib, "can_close", refusing_guard)
    r = client.post("/api/sessions/clear", headers=KEY,
                    json={"section": "finished"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["closed"] == 2  # d and f1
    assert body["skipped"] == 1
    assert body["skip_reasons"] == {"guard refused: displays as "
                                    "finished": 1}
    # The refused record is untouched (never stamped, never
    # rewritten); the accepted one closed with settle semantics.
    assert not client.fake.docs["f2"].get("thread_settled")
    assert client.fake.docs["f1"]["thread_settled"] is True


# ------------------------------------------------- production shape


def test_clear_whole_production_shaped_section_in_one_call(client):
    """~300 records mixing the four production shapes: finished
    rounds, ready_for_review natives, already-closed-unsettled
    threadless records (the 151 Finished + 24 Reviewed pileup of
    2026-12-25), and live-thread sole trackers. One call empties
    the section; the stuck records were already gone from display;
    the trackers stay under Running untouched."""
    docs = {}
    for i in range(150):
        docs[f"fin-{i}"] = fin(f"fin-{i}")
    for i in range(70):
        docs[f"rfr-{i}"] = rfr(f"rfr-{i}")
    for i in range(51):
        docs[f"stuck-{i}"] = stuck(f"stuck-{i}")
    for i in range(29):
        docs[f"stuckr-{i}"] = stuck(
            f"stuckr-{i}", reviewed_at="2026-12-25T01:00:00Z")
    docs["live-1"] = live_tracker("live-1", "mcp:live-1")
    docs["live-2"] = live_tracker("live-2", "mcp:live-2")
    client.fake.docs.update(docs)
    assert len(client.fake.docs) - 5 == 302  # config + a..d fixtures

    before = state_body(client)
    # The stuck records do not wait for the clear at all: the
    # display rule drops them the moment it ships.
    assert not [s for s in before["finished"]
                if s["id"].startswith("stuck")]
    assert not [s for s in before["reviewed"]
                if s["id"].startswith("stuckr")]
    selected = len(before["finished"]) + len(before["reviewed"])
    assert selected == 221  # 150 fin + 70 rfr + the base d record
    assert {s["id"] for s in before["finished"]} >= {
        f"fin-{i}" for i in range(150)} | {f"rfr-{i}" for i in range(70)}
    trackers = {s["id"] for s in before["running"]}
    assert {"live-1", "live-2"} <= trackers

    r = client.post("/api/sessions/clear", headers=KEY,
                    json={"section": "finished"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["section"] == "finished"
    assert body["closed"] == 221
    assert body["skipped"] == 0

    after = state_body(client)
    assert after["finished"] == []
    assert after["reviewed"] == []
    # The live thread trackers were never selected: still running,
    # with their closeout untouched (sole mirrors of live runs).
    assert {"live-1", "live-2"} <= {
        s["id"] for s in after["running"]}
    for doc_id in ("live-1", "live-2"):
        doc = client.fake.docs[doc_id]
        assert doc["state"] == "closed"
        assert not doc.get("thread_settled")
    # Every record the call closed carries the settle semantics.
    for i in range(150):
        doc = client.fake.docs[f"fin-{i}"]
        assert doc["state"] == "closed" and doc["thread_settled"]
    for i in range(70):
        doc = client.fake.docs[f"rfr-{i}"]
        assert doc["state"] == "closed" and doc["thread_settled"]


def test_clear_on_empty_section_is_a_counted_noop(client):
    r = client.post("/api/sessions/clear", headers=KEY,
                    json={"section": "reviewed"})
    assert r.get_json() == {"section": "reviewed", "closed": 0,
                            "skipped": 0, "skip_reasons": {}}
