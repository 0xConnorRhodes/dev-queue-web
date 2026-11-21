import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

os.environ["DEV_QUEUE_API_KEY"] = "test-api-key-for-testing"

import queuelib  # noqa: E402
import app as app_module  # noqa: E402


def sess(_id, state="queued", position=10, paused=False, **kw):
    doc = {"_id": _id, "type": "session", "title": _id, "env": "host-b",
           "state": state, "position": position, "paused": paused,
           "branch_slug": _id, "scopes": [], "_rev": "1-x"}
    doc.update(kw)
    return doc


# ------------------------------------------------------------ queuelib

def test_guards():
    assert queuelib.can_pause(sess("a"))
    assert not queuelib.can_pause(sess("a", paused=True))
    assert not queuelib.can_pause(sess("a", state="running"))
    assert queuelib.can_resume(sess("a", paused=True))
    assert queuelib.can_cancel(sess("a"))
    assert not queuelib.can_cancel(sess("a", state="running"))


def test_reorder_rewrites_positions():
    sessions = [sess("a", position=10), sess("b", position=20),
                sess("c", position=30)]
    changes = queuelib.apply_reorder(sessions, ["c", "a", "b"])
    assert changes == {"c": 10, "a": 20, "b": 30}


def test_move_swaps_neighbours():
    sessions = [sess("a", position=10), sess("b", position=20),
                sess("c", position=30)]
    changes = queuelib.move(sessions, "c", "up")
    assert changes == {"c": 20, "b": 30}
    assert queuelib.move(sessions, "a", "up") == {}


# ------------------------------------------------------------ API

class FakeDB:
    def __init__(self, docs):
        self.docs = {d["_id"]: copy.deepcopy(d) for d in docs}

    def all_docs(self):
        return list(self.docs.values())

    def get(self, doc_id):
        doc = self.docs.get(doc_id)
        return copy.deepcopy(doc) if doc else None

    def update(self, doc):
        self.docs[doc["_id"]] = copy.deepcopy(doc)
        return doc


@pytest.fixture
def client(monkeypatch):
    docs = [
        {"_id": "config", "type": "config", "target": 3,
         "enabled": False, "_rev": "1-x"},
        sess("a", position=10),
        sess("b", position=20, paused=True),
        sess("c", state="running", position=0, thread_id="t-c"),
        sess("d", state="finished", position=0, thread_id="t-d"),
    ]
    fake = FakeDB(docs)
    monkeypatch.setattr(app_module, "_db", lambda: fake)
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        c.fake = fake
        yield c


KEY = {"x-api-key": "test-api-key-for-testing"}


def test_state_requires_key(client):
    assert client.get("/api/state").status_code == 401


def test_state_shape(client):
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["target"] == 3
    assert [s["id"] for s in body["queued"]] == ["a", "b"]
    assert [s["id"] for s in body["running"]] == ["c"]
    assert [s["id"] for s in body["finished"]] == ["d"]


NOW = queuelib._parse_iso("2026-11-19T12:00:00Z")
FUTURE_RESET = "2026-11-19T13:00:00Z"
FUTURE_RESET_2027 = "2027-01-15T20:26:07Z"
# The 2026-11-18 quota wall reset, a day before NOW.
PAST_RESET = "2026-11-18T03:53:42Z"


def test_display_status_closed_round_never_working_off_a_taken_thread():
    # The 2026-11-21 pileup: five records shared one live thread
    # (successive rounds of one Notes session on one branch), and
    # four closed rounds carried the thread's live "running"
    # mirror, so the page showed five working sessions for one
    # live thread. Once an open record has taken the thread, a
    # closed round never reads as working off the mirror; it
    # shows its own outcome. A pending token wait keeps its older
    # rule (tested above).
    for doc, want in (
            # Stale mirror from before the daemon stopped writing
            # it, plus the record's real finish history.
            ({"state": "closed", "thread_id": "t",
              "thread_status": "running", "thread_settled": False,
              "finishes": [{"at": "2026-11-21T03:54:46Z",
                            "outcome": "failed"}]},
             ("finished", "failed")),
            ({"state": "closed", "thread_id": "t",
              "thread_status": "waiting",
              "fail_reason": "session run failed"},
             ("finished", "failed")),
            ({"state": "closed", "thread_id": "t",
              "thread_status": "running",
              "finishes": [{"at": "2026-11-18T20:42:58Z",
                            "outcome": "finished"}]},
             ("finished", "")),
            # After the daemon's fix the mirror is simply gone.
            ({"state": "closed", "thread_id": "t",
              "thread_status": None}, ("finished", ""))):
        assert queuelib.display_status(doc, thread_taken=True) == want


def test_display_status_closed_sole_tracker_still_working():
    # The mirror side of the pileup rule: a closed record that is
    # still the live thread's ONLY tracker keeps showing running
    # a different tool's hold button: a chat follow-up
    # resumed the session after the manager closed the record, and no
    # open record adopts the thread).
    doc = {"state": "closed", "thread_id": "t",
           "thread_status": "running", "thread_settled": False,
           "finishes": [{"at": "2026-11-20T03:54:46Z",
                         "outcome": "failed"}]}
    assert queuelib.display_status(doc) == ("running", "working")
    doc["thread_status"] = "waiting"
    assert queuelib.display_status(doc) == ("running", "working")
    # When that thread's run ends, the same record reads as done
    # (same as the older closed+completed contract).
    doc["thread_status"] = "completed"
    assert queuelib.display_status(doc) == ("finished", "")


def test_open_threads_helper():
    sessions = [
        {"thread_id": "t1", "state": "running"},
        {"thread_id": "t2", "state": "closed"},
        {"thread_id": None, "state": "queued"},
    ]
    import app as app_module
    assert app_module._open_threads(sessions) == {"t1"}


def test_display_status_standard():
    # the owner's standard: one current status per session; a session
    # failed on the token wall is still running while its resume
    # is genuinely pending; settled is hidden.
    base = {"thread_id": "t", "state": "running"}
    assert queuelib.display_status(
        {**base, "thread_settled": True}) == ("hidden", "")
    assert queuelib.display_status(
        {"state": "cancelled", "thread_id": "t"}) == ("hidden", "")
    assert queuelib.display_status(
        {"state": "queued"}) == ("queued", "")
    assert queuelib.display_status(
        {**base, "thread_status": "failed",
         "quota_reset_at": FUTURE_RESET}, NOW) == (
            "running", "waiting for token reset")
    assert queuelib.display_status(
        {**base, "thread_status": "running"}) == ("running", "working")
    assert queuelib.display_status(
        {**base, "thread_status": "completed"}) == ("finished", "")
    # A closed record follows its thread while the resume is
    # pending: failed thread, still running.
    assert queuelib.display_status(
        {"state": "closed", "thread_id": "t",
         "thread_status": "failed",
         "quota_reset_at": FUTURE_RESET}, NOW) == (
             "running", "waiting for token reset")
    assert queuelib.display_status(
        {"state": "closed", "thread_id": "t",
         "thread_status": "completed"}) == ("finished", "")
    assert queuelib.display_status(
        {"state": "quota_paused", "thread_id": "t",
         "thread_status": "failed",
         "quota_reset_at": FUTURE_RESET}, NOW) == (
             "running", "waiting for token reset")


def test_display_status_dead_failed_thread_is_finished():
    # Regression, 2026-11-19: one dead failed thread (reset a day
    # past, Pi long gone) showed as TWO sessions "waiting for
    # token reset" because two closed records point at it, and the
    # rule labelled any failed thread as waiting forever. A dead
    # failed thread is finished, as failed.
    for doc in (
            # Closed record carrying the stored reset.
            {"state": "closed", "thread_id": "t",
             "thread_status": "failed", "quota_blocked": True,
             "quota_reset_at": PAST_RESET},
            # Its duplicate closed record: no reset, old finish.
            {"state": "closed", "thread_id": "t",
             "thread_status": "failed", "quota_blocked": None,
             "quota_reset_at": None,
             "finished_at": "2026-11-18T15:58:21Z"},
            # A quota_paused record whose reset is long past: the
            # daemon's backstop had its chance; it is not waiting.
            {"state": "quota_paused", "thread_id": "t",
             "thread_status": "failed",
             "quota_reset_at": PAST_RESET}):
        assert queuelib.display_status(doc, NOW) == (
            "finished", "failed")
    # Within the grace window after the reset it is still waiting.
    assert queuelib.display_status(
        {"state": "closed", "thread_id": "t",
         "thread_status": "failed",
         "quota_reset_at": "2026-11-19T11:30:00Z"}, NOW) == (
             "running", "waiting for token reset")


def test_pause_resume_cancel(client):
    r = client.post("/api/sessions/a/pause", headers=KEY, json={})
    assert r.status_code == 200 and r.get_json()["paused"] is True
    r = client.post("/api/sessions/a/pause", headers=KEY, json={})
    assert r.status_code == 409
    r = client.post("/api/sessions/a/resume", headers=KEY, json={})
    assert r.status_code == 200 and r.get_json()["paused"] is False
    r = client.post("/api/sessions/c/cancel", headers=KEY, json={})
    assert r.status_code == 409  # running sessions are never cancelled
    r = client.post("/api/sessions/b/cancel", headers=KEY, json={})
    assert r.status_code == 200
    assert client.fake.docs["b"]["state"] == "cancelled"


def test_move_and_reorder(client):
    r = client.post("/api/sessions/b/move", headers=KEY,
                    json={"direction": "up"})
    assert r.status_code == 200
    body = client.get("/api/state", headers=KEY).get_json()
    assert [s["id"] for s in body["queued"]] == ["b", "a"]


def test_set_target(client):
    r = client.post("/api/config", headers=KEY, json={"target": 5})
    assert r.status_code == 200 and r.get_json()["target"] == 5
    r = client.post("/api/config", headers=KEY, json={"target": 99})
    assert r.status_code == 400


def test_state_sequential_rounds_on_one_branch(client):
    # The 2026-11-21 reproduction, at API level: successive rounds
    # of one session share one live thread, so both records point
    # at the same thread_id. Only the adopted current round shows
    # under Running; the closed round lands under Finished with
    # its own outcome, and the reviewed flow still accepts it.
    client.fake.docs["old"] = sess(
        "old", state="closed", position=0, thread_id="t-notes",
        thread_status="running", thread_settled=False,
        finished_at="2026-11-21T03:54:46Z",
        finishes=[{"at": "2026-11-21T03:54:46Z",
                   "outcome": "failed"}],
        fail_reason="session run failed (thread status failed)")
    client.fake.docs["new"] = sess(
        "new", state="running", position=0, thread_id="t-notes",
        thread_status="running", thread_settled=False)
    body = client.get("/api/state", headers=KEY).get_json()
    assert [s["id"] for s in body["running"]] == ["c", "new"]
    finished = {s["id"]: s for s in body["finished"]}
    assert finished["old"]["display_label"] == "failed"
    assert all(s["id"] != "old" for s in body["running"])
    # The closed round is reviewable like any finished record.
    r = client.post("/api/sessions/old/review", headers=KEY, json={})
    assert r.status_code == 200
    body = client.get("/api/state", headers=KEY).get_json()
    assert all(s["id"] != "old" for s in body["finished"])
    assert [s["id"] for s in body["reviewed"]] == ["old"]


def test_state_failed_thread_shows_running(client):
    # A session whose thread failed on the token wall shows under
    # Running with the waiting-for-reset label, even after its
    # record was closed, while its resume is genuinely pending
    # (stored reset still ahead), until the thread settles.
    from datetime import datetime, timedelta, timezone
    future_reset = (datetime.now(timezone.utc)
                    + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    client.fake.docs["e"] = sess(
        "e", state="closed", position=0, thread_id="t-e",
        thread_status="failed", thread_settled=False,
        quota_blocked=True, quota_reset_at=future_reset)
    body = client.get("/api/state", headers=KEY).get_json()
    running = {s["id"]: s for s in body["running"]}
    assert running["e"]["display_label"] == "waiting for token reset"
    client.fake.docs["e"]["thread_settled"] = True
    body = client.get("/api/state", headers=KEY).get_json()
    assert all(s["id"] != "e" for s in body["running"])


def test_state_dead_failed_thread_shows_finished(client):
    # The same record with its reset a day in the past is dead:
    # it shows under Finished as failed, never as waiting.
    client.fake.docs["e"] = sess(
        "e", state="closed", position=0, thread_id="t-e",
        thread_status="failed", thread_settled=False,
        quota_blocked=True, quota_reset_at="2020-01-01T00:00:00Z",
        finished_at="2020-01-01T00:00:00Z")
    body = client.get("/api/state", headers=KEY).get_json()
    assert all(s["id"] != "e" for s in body["running"])
    finished = {s["id"]: s for s in body["finished"]}
    assert finished["e"]["display_label"] == "failed"


# ------------------------------------------------------------ reviewed


def fin(_id, **kw):
    # A record that displays under Finished: closed, thread done.
    return sess(_id, state="closed", position=0, thread_id="t-" + _id,
                thread_status="completed", **kw)


def test_review_guards():
    assert queuelib.can_review(fin("f"))
    assert not queuelib.can_review(
        fin("f", reviewed_at="2026-11-21T00:00:00Z"))
    assert not queuelib.can_review(sess("q"))  # queued is not finished
    assert not queuelib.can_review(sess("r", state="running",
                                       thread_id="t-r",
                                       thread_status="running"))
    assert not queuelib.can_review(fin("f", thread_settled=True))
    assert not queuelib.can_unreview(fin("f"))
    assert queuelib.can_unreview(
        fin("f", reviewed_at="2026-11-21T00:00:00Z"))


def test_reviewed_is_a_display_layer_only():
    # The mark rides along; it does not change the record's own
    # status, and a record with no mark is unaffected.
    assert queuelib.clean(fin("f"))["reviewed_at"] is None
    marked = fin("f", reviewed_at="2026-11-21T01:00:00Z")
    c = queuelib.clean(marked)
    assert c["reviewed_at"] == "2026-11-21T01:00:00Z"
    assert c["display_section"] == "finished"
    assert queuelib.display_status(marked) == ("finished", "")
    # It can never feed the token-reset banner: still finished.
    assert queuelib.token_reset([c]) is None


def test_state_reviewed_list_starts_empty(client):
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["reviewed"] == []
    assert [s["id"] for s in body["finished"]] == ["d"]


def test_mark_reviewed_moves_to_reviewed_section(client):
    r = client.post("/api/sessions/d/review", headers=KEY, json={})
    assert r.status_code == 200
    # Persisted on the record itself, lifecycle state untouched.
    assert client.fake.docs["d"]["reviewed_at"]
    assert client.fake.docs["d"]["state"] == "finished"
    body = client.get("/api/state", headers=KEY).get_json()
    assert [s["id"] for s in body["finished"]] == []
    assert [s["id"] for s in body["reviewed"]] == ["d"]
    # Reviewing twice is a no-op error, not a second mark.
    r = client.post("/api/sessions/d/review", headers=KEY, json={})
    assert r.status_code == 409


def test_unreview_returns_to_finished(client):
    client.fake.docs["d"]["reviewed_at"] = "2026-11-21T01:00:00Z"
    r = client.post("/api/sessions/d/unreview", headers=KEY, json={})
    assert r.status_code == 200
    assert "reviewed_at" not in client.fake.docs["d"]
    body = client.get("/api/state", headers=KEY).get_json()
    assert [s["id"] for s in body["finished"]] == ["d"]
    assert body["reviewed"] == []
    assert client.post("/api/sessions/d/unreview", headers=KEY,
                       json={}).status_code == 409


def test_reviewed_sorted_newest_first(client):
    client.fake.docs["d"]["reviewed_at"] = "2026-11-21T01:00:00Z"
    client.fake.docs["g"] = fin("g", reviewed_at="2026-11-21T02:00:00Z")
    body = client.get("/api/state", headers=KEY).get_json()
    assert [s["id"] for s in body["reviewed"]] == ["g", "d"]


def test_index_renders_collapsed_gray_reviewed_section(client):
    # The Reviewed section is a details element with no open
    # attribute (collapsed by default; the 20s refresh must not
    # re-collapse it, which is why render() only touches its inner
    # list) and the whole section is grayed out via opacity.
    page = client.get("/").get_data(as_text=True)
    assert 'id="reviewed"' in page
    assert "Mark reviewed" in page and "Unreview" in page
    import re
    tag = re.search(r'<details id="reviewed"[^>]*>', page).group(0)
    assert "open" not in tag
    assert "#reviewed { opacity" in page
    assert 'data-act="review"' in page and 'data-act="unreview"' in page
    # The click wiring covers every section's buttons, including
    # Finished (regression: Finished buttons were left unwired).
    assert 'querySelectorAll("button[data-act]")' in page


# ------------------------------------------------------------ banner


def waiting(_id, reset=None, **kw):
    # A session the daemon genuinely holds as waiting for the
    # token reset (record still open or resume still pending).
    return sess(_id, state="quota_paused", position=0, thread_id="t-" + _id,
                thread_status="failed", quota_reset_at=reset, **kw)


def test_token_reset_soonest_of_waiting_sessions():
    # Two sessions waiting on different resets: the banner shows
    # the soonest stored reset, not the first one seen.
    sessions = [
        queuelib.clean(waiting("a", "2027-01-15T23:30:00Z")),
        queuelib.clean(waiting("b", "2027-01-15T20:26:07Z")),
    ]
    assert queuelib.token_reset(
        sessions).timestamp() == queuelib._parse_iso(
            "2027-01-15T20:26:07Z")


def test_token_reset_is_stored_time_in_queue_local_time():
    # The stored reset, converted to America/Chicago and clearly
    # labelled. November is CST (UTC-6); July is CDT (UTC-5).
    from datetime import datetime, timezone
    assert queuelib.format_token_reset(datetime.fromtimestamp(
        queuelib._parse_iso("2026-11-19T20:26:07Z"), timezone.utc)) == \
        "Tokens reset at Thu Nov 19, 2:26 PM CST"
    assert queuelib.format_token_reset(datetime.fromtimestamp(
        queuelib._parse_iso("2026-07-01T18:00:00Z"), timezone.utc)) == \
        "Tokens reset at Wed Jul 1, 1:00 PM CDT"


def test_token_reset_none_when_nothing_waiting():
    # Working, finished, settled, queued: none of these wait on
    # tokens, so no banner time at all.
    sessions = [
        queuelib.clean(sess("a", position=10)),
        queuelib.clean(sess("w", state="running", thread_id="t-w",
                            thread_status="running")),
        queuelib.clean(sess("f", state="finished", thread_id="t-f",
                            thread_status="completed")),
    ]
    assert queuelib.token_reset(sessions) is None


def test_token_reset_dead_failed_thread_is_not_waiting():
    # Regression, 2026-11-19: a closed record past its stored reset
    # is a dead failed thread — not waiting — so it must not feed
    # the banner, not even through its duplicate record.
    sessions = [
        queuelib.clean({"_id": "d1", "type": "session", "title": "d1",
                        "env": "host-b", "state": "closed",
                        "thread_id": "t", "thread_status": "failed",
                        "quota_blocked": True,
                        "quota_reset_at": PAST_RESET}),
        queuelib.clean({"_id": "d2", "type": "session", "title": "d2",
                        "env": "host-b", "state": "closed",
                        "thread_id": "t", "thread_status": "failed",
                        "quota_reset_at": None,
                        "finished_at": "2026-11-18T15:58:21Z"}),
    ]
    assert queuelib.token_reset(sessions) is None


def test_token_reset_closed_record_pending_counts():
    # A closed record whose resume is genuinely pending (stored
    # reset still ahead) IS waiting: the banner shows its reset.
    sessions = [queuelib.clean(
        {"_id": "c", "type": "session", "title": "c", "env": "host-b",
         "state": "closed", "thread_id": "t", "thread_status": "failed",
         "quota_reset_at": FUTURE_RESET_2027})]
    assert queuelib.token_reset(
        sessions).timestamp() == queuelib._parse_iso(FUTURE_RESET_2027)


def test_token_reset_needs_a_stored_time():
    # A waiting session the daemon has not stored a reset for yet
    # contributes no time; only another waiter's stored reset does.
    no_reset = waiting("x")
    assert queuelib.token_reset([queuelib.clean(no_reset)]) is None
    both = [queuelib.clean(no_reset),
            queuelib.clean(waiting("y", "2027-01-15T21:30:00Z"))]
    assert queuelib.token_reset(
        both).timestamp() == queuelib._parse_iso(
            "2027-01-15T21:30:00Z")


def test_state_banner_in_api(client):
    # The soonest stored reset reaches the page as the banner text,
    # and disappears once nothing waits on tokens.
    client.fake.docs["e"] = waiting(
        "e", "2027-01-15T23:00:00Z", thread_settled=False)
    client.fake.docs["g"] = waiting(
        "g", "2027-01-15T20:26:07Z", thread_settled=False)
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["token_reset"] == "Tokens reset at Fri Jan 15, 2:26 PM CST"
    client.fake.docs["e"]["state"] = "closed"
    client.fake.docs["e"]["quota_reset_at"] = PAST_RESET
    del client.fake.docs["g"]
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["token_reset"] is None
