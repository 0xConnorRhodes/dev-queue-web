import copy
import re
import shutil
import subprocess
import sys

import pytest


from dev_queue_web import blueprint as app_module  # noqa: E402
from dev_queue_web import queuelib  # noqa: E402
from conftest import sess  # noqa: E402



# ------------------------------------------------------------ queuelib

def test_guards():
    assert not hasattr(queuelib, "can_pause")
    assert queuelib.can_resume(sess("a", parked=True))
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
    from dev_queue_web import blueprint as app_module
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
    # failed thread is not waiting. Closed records show as a
    # finished round, as failed; an open quota_paused record
    # shows in the Failed section (2026-11-29).
    for doc in (
            # Closed record carrying the stored reset.
            {"state": "closed", "thread_id": "t",
             "thread_status": "failed", "quota_blocked": True,
             "quota_reset_at": PAST_RESET},
            # Its duplicate closed record: no reset, old finish.
            {"state": "closed", "thread_id": "t",
             "thread_status": "failed", "quota_blocked": None,
             "quota_reset_at": None,
             "finished_at": "2026-11-18T15:58:21Z"}):
        assert queuelib.display_status(doc, NOW) == (
            "finished", "failed")
    # A quota_paused record whose reset is long past: the
    # daemon's backstop had its chance; it is not waiting, it
    # is failed.
    assert queuelib.display_status(
        {"state": "quota_paused", "thread_id": "t",
         "thread_status": "failed",
         "quota_reset_at": PAST_RESET}, NOW) == ("failed", "failed")
    # Within the grace window after the reset it is still waiting.
    assert queuelib.display_status(
        {"state": "closed", "thread_id": "t",
         "thread_status": "failed",
         "quota_reset_at": "2026-11-19T11:30:00Z"}, NOW) == (
             "running", "waiting for token reset")


def test_display_status_token_reset_gated_on_quota_gated_models():
    fresh = "2026-11-19T11:00:00Z"  # within FAILED_UNKNOWN_HOLD_SECS of NOW
    glm_fresh = {"state": "failed", "thread_id": "t",
                 "thread_status": "failed", "model": queuelib.GLM_MODEL,
                 "finished_at": fresh, "updated_at": fresh}
    assert queuelib.display_status(glm_fresh, NOW) == (
        "running", "waiting for token reset")
    assert queuelib.resume_pending(glm_fresh, NOW)
    glm_reset = {"state": "running", "thread_id": "t",
                 "thread_status": "failed", "model": "zai/glm-5.3",
                 "quota_reset_at": FUTURE_RESET}
    assert queuelib.display_status(glm_reset, NOW) == (
        "running", "waiting for token reset")
    muse_fresh = {**glm_fresh, "model": queuelib.MUSE_MODEL}
    assert queuelib.display_status(muse_fresh, NOW) == (
        "failed", "failed")
    assert not queuelib.resume_pending(muse_fresh, NOW)
    muse_quota = {"state": "failed", "thread_id": "t",
                  "thread_status": "failed",
                  "model": queuelib.MUSE_MODEL, "quota_blocked": True,
                  "quota_reset_at": FUTURE_RESET,
                  "finished_at": fresh, "updated_at": fresh}
    assert queuelib.display_status(muse_quota, NOW) == (
        "failed", "failed")
    assert not queuelib.resume_pending(muse_quota, NOW)
    muse_paused = {**muse_quota, "state": "quota_paused"}
    assert queuelib.display_status(muse_paused, NOW) == (
        "failed", "failed")
    assert queuelib.is_quota_gated_model(queuelib.GLM_MODEL)
    assert queuelib.is_quota_gated_model(None)
    assert not queuelib.is_quota_gated_model(queuelib.MUSE_MODEL)


def test_failed_external_record_shows_failed_not_waiting(client):
    # Regression, 2026-11-30: three dead project-a GLM M3
    # attempts were discovered as external records (state failed,
    # thread mirrored failed, no quota_reset_at, not
    # quota-paused, threads settled and archived). Their finish
    # was recent, so the freshness window in resume_pending
    # rendered them under Running with a "waiting for token
    # reset" chip. An external record has no daemon-managed
    # resume: failed is failed, in the failed section, with no
    # waiting chip, however fresh the failure.
    fresh = "2026-11-19T11:00:00Z"  # within FAILED_UNKNOWN_HOLD_SECS of NOW
    doc = {"state": "failed", "thread_id": "t", "external": True,
           "thread_status": "failed", "project": "project-a",
           "model": "zai/glm-5.4", "quota_reset_at": None,
           "quota_blocked": None,
           "finished_at": fresh, "updated_at": fresh}
    assert queuelib.resume_pending(doc, NOW) is False
    assert queuelib.display_status(doc, NOW) == ("failed", "failed")
    # Same through the API the managers render: failed section,
    # failed label, and no token-reset chip in the payload. The
    # API shapes with the real clock, so stamp it fresh for real.
    from datetime import datetime, timezone
    real_fresh = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    client.fake.docs["ext1"] = sess(
        "ext1", state="failed", position=0, thread_id="t-ext",
        external=True, thread_status="failed",
        project="project-a", model="zai/glm-5.4",
        finished_at=real_fresh, updated_at=real_fresh)
    body = client.get("/api/state", headers=KEY).get_json()
    failed = {s["id"]: s for s in body["failed"]}
    assert failed["ext1"]["display_label"] == "failed"
    assert failed["ext1"]["project"] == "project-a"
    assert all(s["id"] != "ext1" for s in body["running"])
    # An external record that IS quota-paused still waits.
    assert queuelib.display_status(
        {**doc, "state": "quota_paused"}, NOW) == (
            "running", "waiting for token reset")


def test_index_failed_section_folded_by_default(client):
    # The Failed section loads folded, matching the Android app
    # (2026-11-30): its body starts hidden and its chevron points
    # right, while Finished keeps loading expanded. The heading
    # and count span sit outside the folded body, so they stay
    # visible, and the heading click handler is unchanged.
    html = client.get("/").get_data(as_text=True)
    assert "failed: false" in html
    assert "finished: true" in html
    assert 'id="chevron-failed">▶' in html
    assert 'id="failed" hidden' in html
    assert 'id="chevron-finished">▼' in html
    assert 'id="finished" hidden' not in html
    assert 'id="failed-count"' in html


def test_park_resume_cancel(client):
    r = client.post("/api/sessions/a/pause", headers=KEY, json={})
    assert r.status_code == 404  # pause route removed; park is the only hold
    r = client.post("/api/sessions/a/park", headers=KEY, json={})
    assert r.status_code == 200 and r.get_json()["parked"] is True
    r = client.post("/api/sessions/a/park", headers=KEY, json={})
    assert r.status_code == 409
    r = client.post("/api/sessions/a/resume", headers=KEY, json={})
    assert r.status_code == 200 and r.get_json()["parked"] is False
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


def test_no_native_target_in_payload_or_config(client):
    # Native sessions hold no concurrency target (2026-12-26):
    # the payload does not report one and the config endpoint
    # does not accept one. A stale native_target on the config
    # doc (from before the removal) is dead data, never served.
    client.fake.docs["config"]["native_target"] = 7
    body = client.get("/api/state", headers=KEY).get_json()
    assert "native_target" not in body
    r = client.post("/api/config", headers=KEY,
                    json={"native_target": 4})
    assert r.status_code == 200
    assert "native_target" not in r.get_json()
    assert client.fake.docs["config"]["native_target"] == 7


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


def test_display_status_failed_section():
    # Open failed records go to the Failed section, not Finished
    # and not hidden, even with no thread or a dead thread.
    assert queuelib.display_status(
        {"state": "failed", "thread_id": "t",
         "thread_status": "failed"}, NOW) == ("failed", "failed")
    assert queuelib.display_status(
        {"state": "failed"}) == ("failed", "failed")
    assert not queuelib.can_review(
        sess("x", state="failed", thread_id="t-x",
             thread_status="failed"))


def test_state_failed_section_above_finished(client):
    # A failed record (state failed, dead thread) lists under
    # failed, not finished or running, with its reason and
    # thread id intact for the detail view. A reviewed_at mark
    # does not hide it. Closing it (state closed) removes it
    # from Failed: it becomes a finished round.
    client.fake.docs["e"] = sess(
        "e", state="failed", position=0, thread_id="t-e",
        thread_status="failed", thread_settled=False,
        finished_at="2026-11-20T00:00:00Z",
        fail_reason="session run failed: boom",
        reviewed_at="2026-11-20T01:00:00Z")
    body = client.get("/api/state", headers=KEY).get_json()
    assert [s["id"] for s in body["failed"]] == ["e"]
    assert body["failed"][0]["fail_reason"] == "session run failed: boom"
    assert body["failed"][0]["thread_id"] == "t-e"
    assert body["failed"][0]["display_section"] == "failed"
    assert all(s["id"] != "e" for s in body["finished"])
    assert all(s["id"] != "e" for s in body["running"])
    assert all(s["id"] != "e" for s in body["reviewed"])
    client.fake.docs["e"]["state"] = "closed"
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["failed"] == []


def test_index_failed_header_above_finished(client):
    page = client.get("/").get_data(as_text=True)
    assert page.index('data-section="failed"') < page.index('data-section="finished"')
    assert 'id="failed"' in page
    # No empty placeholder: the Failed section is hidden when empty.
    assert "Nothing failed." not in page
    assert "Details" in page and "thread" in page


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
    # All five sections fold from their heading, like the Android
    # app. Cold start: Queued/Running/Finished expanded, Failed
    # and Reviewed collapsed. Fold state is in-page only, held in
    # sectionOpen and reapplied by render(), so the 20s refresh
    # does not reset it. Reviewed is grayed out via opacity.
    page = client.get("/").get_data(as_text=True)
    assert 'id="reviewed"' in page
    assert "Mark reviewed" in page and "Unreview" in page
    assert "sectionOpen = {queued: true, running: true, failed: false, finished: true, reviewed: false}" in page
    for name in ("queued", "running", "failed", "finished", "reviewed"):
        assert f'data-section="{name}"' in page
        assert f'id="{name}-count"' in page
        assert f'id="chevron-{name}"' in page
    assert "#reviewed { opacity" in page
    assert 'data-act="review"' in page and 'data-act="unreview"' in page
    # Failed and Reviewed wrappers start hidden; render() unhides
    # them only when their list is non-empty. Queued, Running and
    # Finished headings always show.
    assert 'id="section-failed" hidden' in page
    assert 'id="reviewed" hidden' in page
    assert 'getElementById("section-failed").hidden = !(state.failed || []).length' in page
    assert "reviewed.hidden = !rlist.length" in page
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


def test_token_reset_is_stored_time_in_queue_local_time(monkeypatch):
    # The stored reset, converted to the queue timezone and clearly
    # labelled. November is CST (UTC-6); July is CDT (UTC-5).
    monkeypatch.setattr(queuelib, "QUEUE_TZ", "America/Chicago")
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


def test_state_banner_in_api(client, monkeypatch):
    monkeypatch.setattr(queuelib, "QUEUE_TZ", "America/Chicago")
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


# ------------------------------------------------------------ quota

QUOTA_BODY = {"code": 200, "success": True, "data": {"level": "lite", "limits": [
    {"type": "TIME_LIMIT", "unit": 5, "number": 1, "percentage": 0},
    {"type": "TOKENS_LIMIT", "unit": 3, "number": 5,
     "percentage": 49, "nextResetTime": 1795457242495},
    {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 3},
]}}


@pytest.fixture
def quota_env(monkeypatch):
    """A known key and a clean cache before each quota test."""
    monkeypatch.setattr(app_module, "ZAI_API_KEY", "zai-key")
    app_module._quota_cache.update(at=0.0, used_pct=None, reset=None,
                                   error=None)
    yield
    app_module._quota_cache.update(at=0.0, used_pct=None, reset=None,
                                   error=None)


def fake_fetch(monkeypatch, calls, body=None, exc=None):
    # Patch _fetch_quota (the network hop) only; the real row
    # selection stays under test via the same walk app.py does.
    def stub_fetch():
        calls.append(1)
        if exc is not None:
            raise exc
        data = body if body is not None else QUOTA_BODY
        for limit in data.get("data", {}).get("limits", []):
            if (limit.get("type") in ("TOKENS_LIMIT", "CREDIT_LIMIT")
                    and limit.get("unit") == 3
                    and limit.get("number") == 5):
                reset = app_module._window_reset_str(
                    limit["nextResetTime"]) \
                    if limit.get("nextResetTime") else None
                return round(limit["percentage"]), reset
        raise RuntimeError("no 5-hour TOKENS_LIMIT row in quota "
                           "response (unit 3, number 5)")
    monkeypatch.setattr(app_module, "_fetch_quota", stub_fetch)


def test_quota_requires_key(client, quota_env):
    assert client.get("/api/state").status_code == 401


def test_quota_used_pct_is_taken_directly(client, quota_env, monkeypatch):
    # percentage 49 in the row means 49% USED — never inverted.
    monkeypatch.setattr(queuelib, "QUEUE_TZ", "America/Chicago")
    calls = []
    fake_fetch(monkeypatch, calls)
    body = client.get("/api/state", headers=KEY).get_json()["quota"]
    assert body["used_pct"] == 49
    assert body["error"] is None
    assert body["reset"] == "Mon Nov 23, 12:07 PM CST"


def test_quota_missing_5h_row_is_an_error_not_a_percent(
        client, quota_env, monkeypatch):
    # Only a weekly row (unit 6): error state, never 0%/100%.
    calls = []
    fake_fetch(monkeypatch, calls, body={"data": {"limits": [
        {"type": "TOKENS_LIMIT", "unit": 6, "number": 1,
         "percentage": 3}]}})
    body = client.get("/api/state", headers=KEY).get_json()["quota"]
    assert body["used_pct"] is None
    assert "no 5-hour TOKENS_LIMIT row" in body["error"]


def test_quota_failure_keeps_last_figure_and_shows_raw_error(
        client, quota_env, monkeypatch):
    calls = []
    fake_fetch(monkeypatch, calls)
    body = client.get("/api/state", headers=KEY).get_json()["quota"]
    assert body["used_pct"] == 49 and body["error"] is None
    # Next fetch blows up (after the TTL): last figure kept, raw
    # error shown, gauge still 49.
    app_module._quota_cache["at"] = 0.0
    fake_fetch(monkeypatch, calls, exc=RuntimeError("connection refused"))
    body = client.get("/api/state", headers=KEY).get_json()["quota"]
    assert body["used_pct"] == 49
    assert "connection refused" in body["error"]


def test_quota_caches_across_polls_and_fresh_bypasses(
        client, quota_env, monkeypatch):
    calls = []
    fake_fetch(monkeypatch, calls)
    client.get("/api/state", headers=KEY)
    client.get("/api/state", headers=KEY)  # inside TTL: no re-fetch
    assert len(calls) == 1
    client.get("/api/state?fresh=1", headers=KEY)  # manual refresh
    assert len(calls) == 2


def test_quota_missing_key_is_an_error_state(client, monkeypatch):
    monkeypatch.setattr(app_module, "ZAI_API_KEY", "")
    app_module._quota_cache.update(at=0.0, used_pct=None, reset=None,
                                   error=None)
    body = client.get("/api/state", headers=KEY).get_json()["quota"]
    assert body["used_pct"] is None
    assert body["error"] == "ZAI_API_KEY is not set"


def test_quota_gauge_is_in_the_page_top(client):
    page = client.get("/").get_data(as_text=True)
    assert 'id="glm-tokens"' in page
    # The gauge element sits between the h1 and the token-reset
    # banner: always visible, not only when sessions wait.
    assert page.index('id="glm-tokens"') < page.index('id="token-reset"')
    assert "renderQuota" in page and "% used" in page


def test_no_redirect_handler_surfaces_redirects_as_errors():
    # A login redirect must never be silently followed with the key
    # attached (Android twin).
    assert app_module._NoRedirect().redirect_request(
        None, None, 302, "Found", {}, "https://elsewhere/") is None


# ------------------------------------------------------------ model + start

def test_state_includes_model_fields_all_sections(client):
    client.fake.docs["c"]["model"] = "muse/muse-coding"
    client.fake.docs["d"]["model"] = "muse/muse-coding"
    body = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in body["queued"]}
    # No model on the record displays as Muse (the
    # default since 2026-11-25; renamed from Muse Coding
    # 2026-12-02: Muse is the name).
    assert queued["a"]["model"] == "muse/muse-coding"
    assert queued["a"]["model_label"] == "Muse"
    assert queued["a"]["parked"] is False
    assert queued["a"]["start_requested"] is False
    running = body["running"][0]
    assert running["model"] == "muse/muse-coding"
    assert running["model_label"] == "Muse"
    finished = body["finished"][0]
    assert finished["model"] == "muse/muse-coding"
    assert finished["model_label"] == "Muse"
    # Reviewed section carries the fields too.
    client.fake.docs["d"]["reviewed_at"] = "2026-11-23T12:00:00Z"
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["reviewed"][0]["model_label"] == "Muse"
    assert body["reviewed"][0]["model"] == "muse/muse-coding"


def test_state_passes_status_log_through(client):
    log = [{"summary": "started", "at": "2026-12-02T10:00:00Z"},
           {"summary": "half done", "at": "2026-12-02T10:05:00Z"}]
    client.fake.docs["a"]["status_log"] = log
    body = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in body["queued"]}
    assert queued["a"]["status_log"] == log
    # A record written before the feed existed shapes as empty.
    assert queued["b"]["status_log"] == []


def test_set_model_accepts_all_dropdown_ids(client):
    for model, label in (("muse/muse-coding", "Muse"),
                         ("zai/glm-5.3-flash", "GLM-5.3-Flash"),
                         ("zai/glm-5.3", "GLM-5.3"),
                         ("zai/glm-5.4", "GLM-5.4")):
        r = client.post("/api/sessions/a/model", headers=KEY,
                        json={"model": model})
        assert r.status_code == 200
        assert r.get_json()["model"] == model
        assert r.get_json()["model_label"] == label
        assert client.fake.docs["a"]["model"] == model
        assert r.get_json()["provider"] == "pi"
        assert client.fake.docs["a"]["provider"] == "pi"


def test_set_model_rejects_other_ids(client):
    r = client.post("/api/sessions/a/model", headers=KEY,
                    json={"model": "openai/gpt-5"})
    assert r.status_code == 400
    assert "openai/gpt-5" in r.get_json()["error"]
    assert "model" not in client.fake.docs["a"]


def test_set_model_and_start_reject_non_queued(client):
    for sid in ("c", "d"):  # running, finished
        r = client.post(f"/api/sessions/{sid}/model", headers=KEY,
                        json={"model": "muse/muse-coding"})
        assert r.status_code == 409
        r = client.post(f"/api/sessions/{sid}/start", headers=KEY, json={})
        assert r.status_code == 409


def test_start_sets_start_requested(client):
    r = client.post("/api/sessions/a/start", headers=KEY, json={})
    assert r.status_code == 200
    assert r.get_json()["start_requested"] is True
    assert client.fake.docs["a"]["start_requested"] is True


def test_resume_pending_fallback_uses_latest_activity():
    # Follow-up run on a long-closed record: finished_at is a
    # day old, but the thread ran (and failed) an hour ago, which
    # the daemon mirrors as a fresh updated_at. The no-stored-
    # reset fallback must measure from that latest activity, not
    # the original finish, or the wait shows finished/failed.
    doc = {"state": "closed", "thread_id": "t",
           "thread_status": "failed", "quota_reset_at": None,
           "finished_at": "2026-11-18T12:00:00Z",
           "updated_at": "2026-11-19T11:00:00Z"}
    assert queuelib.resume_pending(doc, NOW) is True
    assert queuelib.display_status(doc, NOW) == (
        "running", "waiting for token reset")
    # Both stamps old: the thread is dead, finished as failed.
    doc["updated_at"] = "2026-11-18T12:30:00Z"
    assert queuelib.resume_pending(doc, NOW) is False
    assert queuelib.display_status(doc, NOW) == (
        "finished", "failed")
    # A stored reset is unchanged by the fallback change.
    doc["updated_at"] = "2026-11-19T11:00:00Z"
    doc["quota_reset_at"] = FUTURE_RESET
    assert queuelib.resume_pending(doc, NOW) is True
    doc["quota_reset_at"] = PAST_RESET
    assert queuelib.resume_pending(doc, NOW) is False


# ------------------------------------------------------------ park

def test_can_park_states():
    for state in ("failed", "closed", "quota_paused",
                  "queued", "running"):
        assert queuelib.can_park(sess("x", state=state))
    for state in ("finished", "launching", "cancelled"):
        assert not queuelib.can_park(sess("x", state=state))
    assert not queuelib.can_park(
        sess("x", state="closed", parked=True))


def test_park_route_transitions_record(client):
    client.fake.docs["e"] = sess("e", state="closed", position=0, thread_id="t-e")
    r = client.post("/api/sessions/e/park", headers=KEY)
    assert r.status_code == 200
    doc = client.fake.docs["e"]
    assert doc["state"] == "queued"
    assert doc["parked"] is True
    assert doc["quota_blocked"] is False
    assert doc["quota_reset_at"] is None
    # It now shows in the queue as Parked.
    body = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in body["queued"]}
    assert queued["e"]["display_label"] == "Parked"
    assert queued["e"]["parked"] is True
    assert "e" not in {s["id"] for s in body["finished"]}


def test_park_route_rejects_finished(client):
    # a finished session's work is done;
    # there is nothing to park. The backend refuses it, not
    # just the buttons.
    r = client.post("/api/sessions/d/park", headers=KEY)
    assert r.status_code == 409
    assert client.fake.docs["d"]["state"] == "finished"


def test_park_route_accepts_running_and_rejects_repark(client):
    client.fake.docs["e"] = sess("e", state="closed", position=0, thread_id="t-e")
    # Parking a running session: same record transition; the
    # daemon stops the live run.
    r = client.post("/api/sessions/c/park", headers=KEY)
    assert r.status_code == 200
    doc = client.fake.docs["c"]
    assert doc["state"] == "queued"
    assert doc["parked"] is True
    assert client.post("/api/sessions/c/park",
                       headers=KEY).status_code == 409
    assert client.post("/api/sessions/e/park",
                       headers=KEY).status_code == 200
    assert client.post("/api/sessions/e/park",
                       headers=KEY).status_code == 409


def test_resume_parked_in_flight_is_noop_success(client):
    client.fake.docs["e"] = sess("e", state="closed", position=0, thread_id="t-e")
    # Regression (2026-11-25): the operator tapped Resume on the parked
    # Clock card; the first resume cleared paused but the card
    # still showed Parked + Resume until the daemon's next cycle,
    # and the second tap 409'd ("cannot resume a session in state
    # queued") even though the resume had taken effect.
    assert client.post("/api/sessions/e/park",
                       headers=KEY).status_code == 200
    assert client.post("/api/sessions/e/resume",
                       headers=KEY).status_code == 200
    doc = client.fake.docs["e"]
    assert doc["parked"] is False and doc["resume_requested"] is True
    # Second resume while the daemon has not yet run: 200, and
    # the display reads Resuming with no Parked label.
    assert client.post("/api/sessions/e/resume",
                       headers=KEY).status_code == 200
    assert queuelib.display_status(doc) == ("queued", "Resuming")
    body = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in body["queued"]}
    assert queued["e"]["display_label"] == "Resuming"


def test_resume_accepts_parked_record(client):
    client.fake.docs["e"] = sess("e", state="closed", position=0, thread_id="t-e")
    assert client.post("/api/sessions/e/park",
                       headers=KEY).status_code == 200
    r = client.post("/api/sessions/e/resume", headers=KEY)
    assert r.status_code == 200
    doc = client.fake.docs["e"]
    assert doc["parked"] is False
    # With a thread, resume is signalled for the daemon's
    # resume-by-follow-up path.
    assert doc["resume_requested"] is True


def test_hand_parked_clock_record_displays_parked(client):
    # The exact record the manager wrote by hand on 2026-11-25 for
    # sess-677aeb4aa815: queued, paused, parked, thread settled.
    client.fake.docs["sess-677aeb4aa815"] = sess(
        "sess-677aeb4aa815", state="queued",
        parked=True, thread_id="mcp:4f0ac3bf",
        thread_settled=True, quota_blocked=False,
        quota_reset_at=None)
    assert queuelib.display_status(
        client.fake.docs["sess-677aeb4aa815"]) == ("queued", "Parked")
    body = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in body["queued"]}
    rec = queued["sess-677aeb4aa815"]
    assert rec["display_label"] == "Parked" and rec["parked"] is True
    assert rec["display_section"] == "queued"


def test_ordinary_queued_is_not_parked(client):
    body = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in body["queued"]}
    assert "paused" not in queued["b"]
    assert queued["b"]["parked"] is False
    assert queued["b"]["display_label"] != "Parked"


# ------------------------------------------------------------ projects

def test_clean_shows_unresolvable_project_as_unknown():
    projects = queuelib.DEFAULT_PROJECTS
    assert queuelib.clean(sess("x"), projects=projects)["project"] == "unknown"
    doc = sess("y", project="project-a",
               project_id="mcp:00000000-0000-0000-0000-000000000003",
               project_path="/srv/work/project-a")
    assert queuelib.clean(doc, projects=projects)["project"] == "project-a"
    by_path = sess("z", project_path="/srv/work/project-a")
    assert queuelib.clean(by_path, projects=projects)["project"] == "project-a"


def test_enqueue_project_a_record_via_api(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "probe", "brief": "list files and stop",
        "branch_slug": "probe-1", "project": "project-a",
        "env": "host-a", "scopes": "src"})
    assert r.status_code == 201
    body = r.get_json()
    assert body["project"] == "project-a"
    assert body["state"] == "queued"
    doc = client.fake.docs[body["id"]]
    assert doc["project_id"] == queuelib.DEFAULT_PROJECTS["project-a"]["project_id"]
    assert doc["project_path"] == queuelib.DEFAULT_PROJECTS["project-a"]["project_path"]
    assert doc["scopes"] == ["src"]
    state = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in state["queued"]}
    assert queued[body["id"]]["project"] == "project-a"


def test_enqueue_exclusive_flag_round_trips(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "probe", "brief": "list files and stop",
        "branch_slug": "probe-excl", "env": "host-a",
        "scopes": "the queue daemon", "exclusive": True})
    assert r.status_code == 201
    body = r.get_json()
    assert body["exclusive"] is True
    assert client.fake.docs[body["id"]]["exclusive"] is True
    state = client.get("/api/state", headers=KEY).get_json()
    queued = {s["id"]: s for s in state["queued"]}
    assert queued[body["id"]]["exclusive"] is True
    # A record enqueued without the flag reads back false.
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "probe", "brief": "list files and stop",
        "branch_slug": "probe-plain", "env": "host-a",
        "scopes": "the queue daemon"})
    assert r.status_code == 201
    assert r.get_json()["exclusive"] is False


def test_enqueue_duplicate_guard_is_per_project(client):
    payload = {"title": "t", "brief": "b", "branch_slug": "dup-1"}
    assert client.post("/api/enqueue", headers=KEY,
                       json=payload).status_code == 201
    # Same slug in example-project again: refused.
    assert client.post("/api/enqueue", headers=KEY,
                       json=payload).status_code == 400
    # Same slug in project-a: a different repo, allowed.
    other = dict(payload, project="project-a")
    assert client.post("/api/enqueue", headers=KEY,
                       json=other).status_code == 201
    # Unknown project: refused.
    bad = dict(payload, branch_slug="other-1", project="nope")
    assert client.post("/api/enqueue", headers=KEY,
                       json=bad).status_code == 400


def test_enqueue_retry_of_failed_record_supersedes_it(client):
    # sess-83221f6f454d (2026-12-13): a failed record held its
    # branch slug while it stayed open, so the retry enqueue
    # rejected 400 against its own predecessor forever. The
    # enqueue now supersedes the failed predecessor: closed in
    # the same operation, finishes log preserved, new record
    # queued under the same slug.
    client.fake.docs["old"] = sess(
        "old", state="failed", branch_slug="retried-slug",
        project="project-a",
        project_id=queuelib.DEFAULT_PROJECTS["project-a"]["project_id"],
        project_path=queuelib.DEFAULT_PROJECTS["project-a"]["project_path"],
        finishes=[{"at": "2026-12-13T18:49:34Z",
                   "outcome": "auto_retry"},
                  {"at": "2026-12-13T18:51:16Z", "outcome": "failed"}])
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "Retried", "brief": "b", "branch_slug": "retried-slug",
        "project": "project-a", "env": "host-a"})
    assert r.status_code == 201, r.get_json()
    new_id = r.get_json()["id"]
    assert client.fake.docs[new_id]["state"] == "queued"
    old = client.fake.docs["old"]
    assert old["state"] == "closed"
    assert old["closed_at"]
    assert [f["outcome"] for f in old["finishes"]] == \
        ["auto_retry", "failed"]
    # A failed record still waiting on a quota reset displays as
    # running (its live thread mirrors the failed run) and is NOT
    # superseded: the retry still rejects.
    client.fake.docs["waits"] = sess(
        "waits", state="failed", branch_slug="waiting-slug",
        project="project-a",
        project_id=queuelib.DEFAULT_PROJECTS["project-a"]["project_id"],
        project_path=queuelib.DEFAULT_PROJECTS["project-a"]["project_path"],
        thread_id="t-waits", thread_status="failed",
        quota_blocked=True, quota_reset_at="2099-01-01T00:00:00Z")
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "Again", "brief": "b", "branch_slug": "waiting-slug",
        "project": "project-a", "env": "host-a"})
    assert r.status_code == 400
    assert client.fake.docs["waits"]["state"] == "failed"


def test_projects_endpoint_reads_config_doc(client):
    r = client.get("/api/projects", headers=KEY)
    assert r.status_code == 200
    assert r.get_json()["projects"] == list(queuelib.DEFAULT_PROJECTS)
    # Change the doc and the endpoint follows: the registry is
    # the doc, not a code copy.
    client.fake.docs["config"]["projects"] = {
        "only-proj": {"name": "only-proj", "project_id": "mcp:only-1",
                      "project_path": "/tmp/only"}}
    r = client.get("/api/projects", headers=KEY)
    assert r.get_json()["projects"] == ["only-proj"]


def test_enqueue_unknown_project_error_lists_known(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "bad-1",
        "project": "nope"})
    assert r.status_code == 400
    error = r.get_json()["error"]
    assert "unknown project" in error
    for name in queuelib.DEFAULT_PROJECTS:
        assert name in error


def test_enqueue_resolves_project_from_config_doc(client):
    # A project that exists only in the config doc (no code copy
    # knows it) enqueues and stamps the doc's resolved values.
    client.fake.docs["config"]["projects"]["testproj"] = {
        "name": "testproj", "project_id": "mcp:test-9",
        "project_path": "/tmp/testproj"}
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "tp-1",
        "project": "testproj", "env": "host-a"})
    assert r.status_code == 201
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["project"] == "testproj"
    assert doc["project_id"] == "mcp:test-9"
    assert doc["project_path"] == "/tmp/testproj"
    # And a seeded project the doc no longer carries is refused.
    del client.fake.docs["config"]["projects"]["project-b"]
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "fm-1",
        "project": "project-b"})
    assert r.status_code == 400


def test_enqueue_seeds_projects_when_config_lacks_them(client):
    del client.fake.docs["config"]["projects"]
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "seed-1",
        "project": "project-a"})
    assert r.status_code == 201
    assert client.fake.docs["config"]["projects"] == \
        queuelib.DEFAULT_PROJECTS


# --------------------------------- single model registry (2026-11-30)

def test_provider_for_every_registry_entry():
    for model, _label, provider in queuelib.MODEL_OPTIONS:
        assert queuelib.provider_for(model) == provider
    assert queuelib.provider_for("claude-opus-5-5") == "claudeAgent"
    assert queuelib.provider_for("claude-haiku-5-5") == "claudeAgent"


def test_models_endpoint_returns_registry(client):
    r = client.get("/api/models", headers=KEY)
    assert r.status_code == 200
    models = r.get_json()["models"]
    assert [m["model"] for m in models] == [m for m, _, _ in queuelib.MODEL_OPTIONS]
    assert {m["model"]: m["provider"] for m in models}["claude-fable-5-2"] == "claudeAgent"
    # Muse is native: it advertises no provider, and its engine.
    assert {m["model"]: m["provider"] for m in models}["muse/muse-coding"] is None
    assert {m["model"]: m["engine"] for m in models}["muse/muse-coding"] == "muse-native"
    assert all(set(m) == {"model", "label", "provider", "engine", "aliases"} for m in models)


def test_enqueue_rejects_provider_field(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "prov-1",
        "provider": "pi"})
    assert r.status_code == 400
    assert "provider" in r.get_json()["error"]


def test_enqueue_rejects_unknown_model(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "unk-1",
        "model": "openai/gpt-5"})
    assert r.status_code == 400
    # Resolution refuses, naming the accepted words.
    assert "opus" in r.get_json()["error"]


def test_enqueue_resolves_model_word(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "word-1",
        "model": "opus"})
    assert r.status_code == 201
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["model"] == "claude-opus-5-5"
    assert doc["provider"] == "claudeAgent"


def test_enqueue_defaults_when_model_omitted(client):
    # No model field at all: the record stamps the queue config's
    # default_model (the seed, zai/glm-5.3-flash, in this fixture),
    # not a hardcoded client-side default.
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "word-2"})
    assert r.status_code == 201
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["model"] == "zai/glm-5.3-flash"
    assert doc["engine"] == "pi"
    assert doc["provider"] == "pi"


def test_set_model_resolves_word(client):
    r = client.post("/api/sessions/a/model", headers=KEY,
                    json={"model": "opus"})
    assert r.status_code == 200
    assert client.fake.docs["a"]["model"] == "claude-opus-5-5"
    assert client.fake.docs["a"]["provider"] == "claudeAgent"
    # A set model is explicit: the quota fallback never touches it.
    assert client.fake.docs["a"]["model_defaulted"] is False


def test_enqueue_accepts_disabled_table_combo(client):
    # Provider enablement is gone (2026-12-28): the (env, project)
    # table that refused claudeAgent for host-b/example-project was
    # stale data; provider availability is discovered at launch.
    # A Claude model enqueues for that combination now.
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "dis-1",
        "env": "host-b", "project": "example-project",
        "model": "claude-opus-5-5"})
    assert r.status_code == 201
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["provider"] == "claudeAgent"


def test_build_enqueue_accepts_any_model_any_env_project():
    # Enablement removed (2026-12-28): any registry model validates
    # for any (env, project), including combinations the seeded
    # table refused and combinations it never named. The provider
    # still derives from the model, unchanged.
    from dev_queue_web import model_registry
    projects = {"example-project": {"name": "example-project",
                                    "project_id": "p",
                                    "project_path": "/tmp/e"},
                "project-b": {"name": "project-b",
                              "project_id": "p2",
                              "project_path": "/tmp/pb"}}
    for model in model_registry.MODELS:
        for env, project in (("host-a", "example-project"),
                             ("host-b", "example-project"),
                             ("host-c", "example-project"),
                             ("host-b", "project-b")):
            rec = queuelib.build_enqueue_record(
                [], title="t", brief="b", branch_slug="x-any",
                env=env, project=project, model=model,
                projects=projects)
            assert rec["model"] == model
            assert rec["provider"] == model_registry.provider_for(model)


def test_validate_model_rejects_unknown_naming_valid():
    # The one remaining model check: validate_model rejects a model
    # that is not in the registry, naming the valid models, and
    # returns the derived provider for anything it accepts.
    from dev_queue_web import model_registry
    try:
        model_registry.validate_model("gpt-9", "host-a", "example-project")
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "model must be one of" in str(e)
        assert "gpt-9" in str(e)
        assert "claude-opus-5-5" in str(e)
    for model in model_registry.MODELS:
        assert model_registry.validate_model(
            model, "host-b", "example-project") \
            == model_registry.provider_for(model)


def test_enqueue_claude_on_host_a_and_cli_alias_fields(client):
    r = client.post("/api/create", headers=KEY, json={
        "title": "t", "brief_text": "b", "slug": "alias-1",
        "env": "host-a", "project_key": "example-project",
        "scopes": ["apps"], "owning_chat_id": "chat-9",
        "model": "claude-sonnet-5-5", "parked": True})
    assert r.status_code == 201
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["provider"] == "claudeAgent"
    assert doc["branch_slug"] == "alias-1"
    assert doc["owning_chat_id"] == "chat-9"
    assert doc["parked"] is True


def test_set_model_claude_stores_claude_agent(client):
    r = client.post("/api/sessions/a/model", headers=KEY,
                    json={"model": "claude-opus-5-5"})
    assert r.status_code == 200
    assert r.get_json()["provider"] == "claudeAgent"
    assert client.fake.docs["a"]["provider"] == "claudeAgent"


def test_set_model_rejects_provider_field(client):
    r = client.post("/api/sessions/a/model", headers=KEY,
                    json={"model": "claude-opus-5-5", "provider": "pi"})
    assert r.status_code == 400
    assert "provider" in r.get_json()["error"]


def test_close_failed_record_with_settle_semantics(client):
    client.fake.docs["x"] = sess(
        "x", state="failed", position=0, thread_id="t-x",
        thread_status="failed", fail_reason="boom",
        finished_at="2026-11-24T09:00:00Z")
    assert client.get("/api/state", headers=KEY).get_json()["failed"]
    r = client.post("/api/sessions/x/close", headers=KEY, json={})
    assert r.status_code == 200
    doc = client.fake.docs["x"]
    assert doc["state"] == "closed"
    assert doc["closed_at"]
    assert doc["thread_settled"] is True
    assert doc["failed_closeout_done"] is False
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["failed"] == []
    assert all(s["id"] != "x" for s in body["finished"])
    # Closing again is a conflict, not a second close.
    r = client.post("/api/sessions/x/close", headers=KEY, json={})
    assert r.status_code == 409


def test_close_failed_record_whose_thread_is_gone(client):
    client.fake.docs["y"] = sess(
        "y", state="failed", position=0, fail_reason="boom",
        finished_at="2026-11-24T09:00:00Z")
    r = client.post("/api/sessions/y/close", headers=KEY, json={})
    assert r.status_code == 200
    assert client.fake.docs["y"]["state"] == "closed"


def test_close_rejects_non_failed(client):
    r = client.post("/api/sessions/a/close", headers=KEY, json={})
    assert r.status_code == 409
    assert client.fake.docs["a"]["state"] == "queued"


# ------------------------------------------------------- native sessions

def native_sess(_id, state="running", **kw):
    doc = sess(_id, state=state, engine="muse-native",
               brief="do the thing", thread_id=None,
               worker_status={"summary": "half done",
                              "updated_at": "2026-12-02T10:00:00Z"},
               review_rounds=1,
               review_log=[{"round": 1, "at": "2026-12-02T11:00:00Z",
                            "result": "defects", "defects": ["bug"],
                            "note": None}],
               needs_input=None,
               run_log=[{"at": "2026-12-02T10:30:00Z",
                         "command": "pytest", "rc": 0,
                         "output_tail": "ok"}],
               escalated_at=None)
    doc.update(kw)
    return doc


def test_display_status_native_states():
    # A queued chat-originated record labels what it waits on
    # (the worker spawn), never a target or a queue position.
    assert queuelib.display_status(native_sess("n", state="queued")) == \
        ("queued", "preparing worktree")
    assert queuelib.display_status(native_sess(
        "n", state="queued", worktree_ready_at="2026-12-26T10:00:00Z")) == \
        ("queued", "worktree ready")
    assert queuelib.display_status(native_sess(
        "n", state="queued", origin="daemon",
        worktree_ready_at="2026-12-26T10:00:00Z")) == \
        ("queued", "awaiting dispatch")
    assert queuelib.display_status(native_sess("n", state="running")) == \
        ("running", "working")
    assert queuelib.display_status(
        native_sess("n", state="ready_for_review")) == \
        ("finished", "ready for review")
    assert queuelib.display_status(native_sess("n", state="finished")) == \
        ("finished", "")
    assert queuelib.display_status(native_sess("n", state="failed")) == \
        ("failed", "failed")


def test_clean_carries_native_fields():
    cleaned = queuelib.clean(native_sess("n"))
    assert cleaned["engine"] == "muse-native"
    assert cleaned["brief"] == "do the thing"
    assert cleaned["worker_status"]["summary"] == "half done"
    assert cleaned["review_rounds"] == 1
    assert cleaned["review_log"][0]["result"] == "defects"
    assert cleaned["run_log"][0]["command"] == "pytest"
    assert cleaned["needs_input"] is None
    assert cleaned["escalated_at"] is None


def test_clean_defaults_engine_to_pi():
    cleaned = queuelib.clean(sess("p"))
    assert cleaned["engine"] == "pi"


def test_clean_native_record_provider_none_even_when_stale():
    # Records written before the muse/provider fix carry a stored
    # provider "pi" on a native Muse record; display shaping
    # derives the provider and must not repeat the stale field.
    cleaned = queuelib.clean(native_sess(
        "n", model="muse/muse-coding", provider="pi"))
    assert cleaned["engine"] == "muse-native"
    assert cleaned["provider"] is None


def test_clean_pi_engine_muse_record_keeps_pi_provider():
    cleaned = queuelib.clean(sess("p", model="muse/muse-coding",
                                  provider="pi"))
    assert cleaned["provider"] == "pi"


def test_clean_passes_exclusive_through():
    assert queuelib.clean(sess("s1", exclusive=True))["exclusive"] is True
    assert queuelib.clean(sess("s2"))["exclusive"] is False


def test_queuelib_build_enqueue_record_exclusive_flag():
    projects = {"example-project": {"name": "example-project", "project_id": "p",
                          "project_path": "/tmp/example-project"}}
    record = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="slug-1",
        projects=projects)
    assert record["exclusive"] is False
    record = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="slug-2",
        projects=projects, exclusive=True)
    assert record["exclusive"] is True


# ------------------------------------------------------------ answers

def _pending_doc():
    return sess("q", state="running", position=0, thread_id="t-q",
                needs_input={"question": "which host?",
                             "at": "2026-12-02T12:30:00Z",
                             "wake_sent": True},
                input_history=[])


def test_answer_writes_history_and_clears_pending(client):
    client.fake.update(_pending_doc())
    r = client.post("/api/sessions/q/answer", headers=KEY,
                    json={"answer": "the laptop"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["needs_input"] is None
    assert len(body["input_history"]) == 1
    entry = body["input_history"][0]
    assert entry["question"] == "which host?"
    assert entry["at"] == "2026-12-02T12:30:00Z"
    assert entry["answer"] == "the laptop"
    assert entry["answered_at"]
    assert entry["answer_wake_sent"] is False
    stored = client.fake.docs["q"]
    assert stored["needs_input"] is None
    assert stored["input_history"][0]["answer"] == "the laptop"


def test_answer_requires_pending_question(client):
    r = client.post("/api/sessions/a/answer", headers=KEY,
                    json={"answer": "x"})
    assert r.status_code == 409


def test_answer_rejects_empty(client):
    client.fake.update(_pending_doc())
    r = client.post("/api/sessions/q/answer", headers=KEY,
                    json={"answer": "  "})
    assert r.status_code == 400
    r = client.post("/api/sessions/q/answer", headers=KEY, json={})
    assert r.status_code == 400
    assert client.fake.docs["q"]["needs_input"] is not None


def test_answer_second_time_conflicts(client):
    client.fake.update(_pending_doc())
    assert client.post("/api/sessions/q/answer", headers=KEY,
                       json={"answer": "one"}).status_code == 200
    assert client.post("/api/sessions/q/answer", headers=KEY,
                       json={"answer": "two"}).status_code == 409


def test_clean_carries_input_history():
    history = [{"question": "q?", "at": "t0", "answer": "a",
                "answered_at": "t1", "answer_wake_sent": True}]
    cleaned = queuelib.clean(sess("h", input_history=history))
    assert cleaned["input_history"] == history
    assert queuelib.clean(sess("h2"))["input_history"] == []


def test_apply_answer_appends_newest_last():
    doc = sess("z", needs_input={"question": "one?",
                                 "at": "t0", "wake_sent": True})
    queuelib.apply_answer(doc, "first", answered_at="t1")
    doc["needs_input"] = {"question": "two?", "at": "t2",
                          "wake_sent": True}
    queuelib.apply_answer(doc, "second", answered_at="t3")
    assert [e["answer"] for e in doc["input_history"]] == \
        ["first", "second"]
    assert doc["needs_input"] is None


def test_clean_passes_review_packet_through():
    packet = {"built_at": "2026-12-02T00:00:00Z",
              "head_sha": "aaa111", "files_changed": [],
              "out_of_scope": [],
              "run_checks": {"passed": True, "summary": "ok"},
              "suites": [], "notes": None, "build_error": None}
    doc = sess("a", state="finished", review_packet=packet)
    assert queuelib.clean(doc)["review_packet"] == packet
    assert queuelib.clean(sess("b"))["review_packet"] is None


# ------------------------------------------------------- push endpoints

def test_push_register_requires_key(client):
    assert client.post("/api/push/register", json={}).status_code == 401


def test_push_register_and_unregister(client):
    r = client.post("/api/push/register", headers=KEY, json={
        "device_id": "dev-1", "endpoint": "https://ntfy.sh/upXYZ"})
    assert r.status_code == 200
    assert r.get_json() == {"devices": 1}
    doc = client.fake.docs["push_endpoints"]
    assert doc["type"] == "push_endpoints"
    assert doc["devices"] == {"dev-1": "https://ntfy.sh/upXYZ"}
    # Re-registering the same device upserts, never duplicates.
    r = client.post("/api/push/register", headers=KEY, json={
        "device_id": "dev-1", "endpoint": "https://ntfy.sh/upABC"})
    assert r.get_json() == {"devices": 1}
    assert client.fake.docs["push_endpoints"]["devices"]["dev-1"] == \
        "https://ntfy.sh/upABC"
    r = client.post("/api/push/unregister", headers=KEY,
                    json={"device_id": "dev-1"})
    assert r.get_json() == {"devices": 0}
    assert client.fake.docs["push_endpoints"]["devices"] == {}


def test_push_register_rejects_non_https_and_missing_fields(client):
    r = client.post("/api/push/register", headers=KEY, json={
        "device_id": "dev-1", "endpoint": "http://127.0.0.1:9999/x"})
    assert r.status_code == 400
    r = client.post("/api/push/register", headers=KEY,
                    json={"device_id": "dev-1"})
    assert r.status_code == 400
    assert "push_endpoints" not in client.fake.docs
# ------------------------------------------------------------ page script

def test_index_inline_script_parses(client, tmp_path):
    # 2026-12-03: a missing "(" in a forEach call made the page's
    # whole inline script unparseable, so the browser loaded the
    # shell and never fetched any data. Pin the rendered script to
    # node --check so a syntax slip fails here instead of there.
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    html = client.get("/").get_data(as_text=True)
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert blocks, "index page has no inline script"
    for i, block in enumerate(blocks):
        f = tmp_path / f"inline-{i}.js"
        f.write_text(block)
        proc = subprocess.run([node, "--check", str(f)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, (
            f"inline script block {i} does not parse:\n{proc.stderr}")



def test_display_status_closed_stale_quota_never_waits():
    # A closed record whose close left stale quota fields
    # behind: quota_blocked set, no stored reset, and every
    # activity stamp at or before the close. That wait is the
    # failure the session was closed with, not a live resume:
    # it must not promote the record to waiting.
    doc = {"state": "closed", "thread_id": "t",
           "thread_status": "failed", "thread_settled": False,
           "quota_blocked": True, "quota_reset_at": None,
           "closed_at": "2026-11-19T11:30:00Z",
           "finished_at": "2026-11-19T11:00:00Z",
           "updated_at": "2026-11-19T11:31:00Z"}
    assert queuelib.resume_pending(doc, NOW) is False
    assert queuelib.display_status(doc, NOW) == ("finished", "failed")
    # Activity genuinely after the close (a follow-up run
    # failing on the wall) on the same record still waits.
    doc["updated_at"] = "2026-11-19T11:45:00Z"
    assert queuelib.resume_pending(doc, NOW) is True
    assert queuelib.display_status(doc, NOW) == (
        "running", "waiting for token reset")
    # And the same stale fields on an open record still wait.
    doc["state"] = "failed"
    doc["updated_at"] = "2026-11-19T11:31:00Z"
    assert queuelib.resume_pending(doc, NOW) is True


def test_close_clears_live_flags(client):
    # A failed record whose quota wait already lapsed (so it is
    # closable) still carries the stale fields; the close clears
    # them in the same write, alongside the settle semantics.
    client.fake.docs["x"] = sess(
        "x", state="failed", position=0, thread_id="t-x",
        thread_status="failed", fail_reason="boom",
        quota_blocked=True, quota_reset_at=PAST_RESET,
        resume_requested=True, wake_sent=True,
        finished_at="2026-11-18T03:50:00Z")
    r = client.post("/api/sessions/x/close", headers=KEY, json={})
    assert r.status_code == 200
    doc = client.fake.docs["x"]
    assert doc["state"] == "closed"
    assert doc["quota_blocked"] is False
    assert doc["quota_reset_at"] is None
    assert doc["resume_requested"] is False
    assert doc["wake_sent"] is False
    assert doc["thread_settled"] is True
    assert doc["failed_closeout_done"] is False


def test_reclose_repairs_unarranged_closeout(client):
    # A record closed by a thinner write (no closeout flags)
    # can be closed again through the web close, which arranges
    # the closeout the first close skipped. Once arranged, a
    # further close conflicts again.
    client.fake.docs["x"] = sess(
        "x", state="closed", position=0, thread_id="t-x",
        closed_at="2026-11-24T10:00:00Z",
        finished_at="2026-11-24T09:00:00Z")
    r = client.post("/api/sessions/x/close", headers=KEY, json={})
    assert r.status_code == 200
    doc = client.fake.docs["x"]
    assert doc["state"] == "closed"
    assert doc["thread_settled"] is True
    assert doc["failed_closeout_done"] is False
    r = client.post("/api/sessions/x/close", headers=KEY, json={})
    assert r.status_code == 409


# --------------------------------- config default model (2026-12-10)

def test_state_carries_default_model_seed_and_options(client):
    body = client.get("/api/state", headers=KEY).get_json()
    # The fixture config has no default_model: the seed (the value
    # in force when the setting moved into the config doc) shows.
    assert body["default_model"] == "zai/glm-5.3-flash"
    assert [m["model"] for m in body["models"]] == \
        [m for m, _, _ in queuelib.MODEL_OPTIONS]


def test_set_config_default_model_round_trip(client):
    r = client.post("/api/config", headers=KEY,
                    json={"default_model": "zai/glm-5.4"})
    assert r.status_code == 200
    assert r.get_json()["default_model"] == "zai/glm-5.4"
    assert client.fake.docs["config"]["default_model"] == "zai/glm-5.4"
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["default_model"] == "zai/glm-5.4"


def test_set_config_default_model_resolves_words(client):
    r = client.post("/api/config", headers=KEY,
                    json={"default_model": "opus"})
    assert r.status_code == 200
    assert r.get_json()["default_model"] == "claude-opus-5-5"


def test_set_config_default_model_rejects_unknown(client):
    r = client.post("/api/config", headers=KEY,
                    json={"default_model": "nope-1"})
    assert r.status_code == 400
    assert "nope-1" in r.get_json()["error"]
    assert "default_model" not in client.fake.docs["config"]


def test_enqueue_without_model_stamps_config_default(client):
    # No model field at all: the record carries the config default
    # (the seed here, since the fixture config has none yet).
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "dm-1"})
    assert r.status_code == 201
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["model"] == "zai/glm-5.3-flash"
    # The stamp marks the model as defaulted, so the daemon's
    # quota fallback (2026-12-18) treats the record as put on
    # GLM by the default, not by Connor.
    assert doc["model_defaulted"] is True
    assert client.fake.docs["config"]["default_model"] == \
        "zai/glm-5.3-flash"
    # After the default changes, the next model-less
    # enqueue stamps the new value.
    client.post("/api/config", headers=KEY,
                json={"default_model": "zai/glm-5.4"})
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "dm-2"})
    assert r.status_code == 201
    assert client.fake.docs[r.get_json()["id"]]["model"] == "zai/glm-5.4"


def test_enqueue_with_model_word_is_explicit(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "dm-1b",
        "model": "glm flash"})
    assert r.status_code == 201
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["model"] == "zai/glm-5.3-flash"
    assert doc["model_defaulted"] is False


def test_enqueue_with_invalid_stored_default_fails_loudly(client):
    client.fake.docs["config"]["default_model"] = "nope-1"
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "dm-3"})
    assert r.status_code == 400
    assert "nope-1" in r.get_json()["error"]


def test_queuelib_ensure_default_model():
    cfg = {}
    assert queuelib.ensure_default_model(cfg) == "zai/glm-5.3-flash"
    assert cfg["default_model"] == "zai/glm-5.3-flash"
    cfg = {"default_model": "zai/glm-5.4"}
    assert queuelib.ensure_default_model(cfg) == "zai/glm-5.4"
    with pytest.raises(ValueError):
        queuelib.ensure_default_model({"default_model": "nope-1"})


# ------------------------------------------------------------ paseo backend

# Fake serverIds, one shape per host: the map lives in
# the host service config config, the tests pin the link shape, not the
# deployment's current ids.
SERVER_IDS = {"host-a": "srv_mf", "host-b": "srv_tp",
              "host-c": "srv_vo"}


def test_paseo_server_ids_parsing():
    assert queuelib._parse_paseo_server_ids(
        "host-a=srv_a,host-b=srv_b,host-c=srv_c") == {
            "host-a": "srv_a", "host-b": "srv_b",
            "host-c": "srv_c"}
    # Whitespace also works, so the host config may use either.
    assert queuelib._parse_paseo_server_ids(
        "host-a=srv_a host-b=srv_b\nhost-c=srv_c") == {
            "host-a": "srv_a", "host-b": "srv_b",
            "host-c": "srv_c"}
    assert queuelib._parse_paseo_server_ids("") == {}
    assert queuelib._parse_paseo_server_ids("garbage") == {}


def test_clean_paseo_record_fields(monkeypatch):
    monkeypatch.setattr(queuelib, "PASEO_SERVER_IDS", SERVER_IDS)
    c = queuelib.clean(sess(
        "p1", state="running", backend="paseo", agent_id="agent-7",
        workspace_id="wks-7", env="host-b"))
    assert c["backend"] == "paseo"
    assert c["agent_id"] == "agent-7"
    assert c["workspace_id"] == "wks-7"
    assert c["branch"] == "paseo/p1"
    # The link is the Paseo web app deep link (the browser pairs
    # through Paseo's relay), not the host's tailnet endpoint:
    # it must open off the tailnet too (a phone).
    assert c["paseo_url"] == "https://app.paseo.sh/h/srv_tp/agent/agent-7"


def test_paseo_link_names_host_server_and_agent(monkeypatch):
    # One deep link per host: app.paseo.sh, that host's serverId,
    # the session's own agent. And nothing credential-shaped:
    # no query string, no pairing offer (pairing is a one-time
    # browser-side step).
    from urllib.parse import urlparse
    monkeypatch.setattr(queuelib, "PASEO_SERVER_IDS", SERVER_IDS)
    for env_name, server_id in SERVER_IDS.items():
        c = queuelib.clean(sess("p1", state="running", backend="paseo",
                                agent_id="agent-7", env=env_name))
        assert c["paseo_url"] == (
            f"https://app.paseo.sh/h/{server_id}/agent/agent-7")
        parts = urlparse(c["paseo_url"])
        assert (parts.scheme, parts.netloc) == ("https", "app.paseo.sh")
        assert parts.path == f"/h/{server_id}/agent/agent-7"
        assert parts.query == ""
        assert "offer" not in parts.fragment
        assert "key" not in c["paseo_url"].lower()


def test_paseo_link_needs_agent_and_known_host(monkeypatch):
    monkeypatch.setattr(queuelib, "PASEO_SERVER_IDS", SERVER_IDS)
    # Not launched yet: no agent id, nothing to land on.
    c = queuelib.clean(sess("p1", state="queued", backend="paseo",
                            env="host-a"))
    assert c["paseo_url"] is None
    # Host with no configured serverId: no link rather than a
    # dead tailnet URL.
    c = queuelib.clean(sess("p2", state="running", backend="paseo",
                            agent_id="agent-9", env="freeside"))
    assert c["paseo_url"] is None


def test_api_state_ships_paseo_deep_link(client, monkeypatch):
    # The page builds the "open in Paseo" anchor from the API
    # payload, so the payload itself must carry the deep link.
    monkeypatch.setattr(queuelib, "PASEO_SERVER_IDS", SERVER_IDS)
    client.fake.docs["p1"] = sess(
        "p1", state="running", backend="paseo", agent_id="agent-7",
        env="host-a", position=0, launched_at="2026-12-12T10:00:00Z")
    body = client.get("/api/state", headers=KEY).get_json()
    running = {s["id"]: s for s in body["running"]}
    assert running["p1"]["paseo_url"] == (
        "https://app.paseo.sh/h/srv_mf/agent/agent-7")


def test_clean_legacy_record_is_t3():
    c = queuelib.clean(sess("t1", state="running", thread_id="t-1"))
    assert c["backend"] == "t3"
    assert c["agent_id"] is None
    assert c["branch"] == "t3/t1"
    assert c["paseo_url"] is None


def test_clean_native_record_has_no_backend():
    c = queuelib.clean(sess("n1", state="running",
                            engine="muse-native",
                            model="muse/muse-coding"))
    assert c["backend"] is None


def test_enqueue_record_backend_fields():
    projects = {"example-project": {"name": "example-project", "project_id": "p1",
                          "project_path": "/repo"}}
    rec = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="x", project="example-project",
        model="glm flash", projects=projects, backend="paseo")
    assert rec["backend"] == "paseo"
    assert rec["agent_id"] is None
    rec = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="x", project="example-project",
        model="glm flash", projects=projects)
    assert rec["backend"] == "paseo"  # cutover default (2026-12-11)
    try:
        queuelib.build_enqueue_record(
            [], title="t", brief="b", branch_slug="x",
            project="example-project", model="glm flash", projects=projects,
            backend="smoke-signals")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_apply_resume_sets_resume_requested_for_paseo_agent():
    doc = sess("p1", state="queued", parked=True, backend="paseo",
               agent_id="agent-7")
    queuelib.apply_resume(doc)
    assert doc["parked"] is False
    assert doc["resume_requested"] is True
    doc = sess("t1", state="queued", parked=True, thread_id="t-1")
    queuelib.apply_resume(doc)
    assert doc["resume_requested"] is True
    doc = sess("n1", state="queued", parked=True)
    queuelib.apply_resume(doc)
    assert doc.get("resume_requested") is not True


def test_display_status_paseo_record_states():
    base = dict(backend="paseo", agent_id="agent-7")
    assert queuelib.display_status(
        sess("p1", state="running", **base)) == ("running", "working")
    assert queuelib.display_status(
        sess("p2", state="finished", **base)) == ("finished", "")
    assert queuelib.display_status(
        sess("p3", state="failed", **base)) == ("failed", "failed")
    # Closed with no thread: hidden (2026-12-25 rule); a closed
    # round that still owns a mirror shows as a finished round.
    assert queuelib.display_status(
        sess("p4", state="closed", **base)) == ("hidden", "")
    assert queuelib.display_status(
        sess("p4b", state="closed", thread_id="mcp:p1",
             thread_status="completed", **base)) == ("finished", "")
    c = queuelib.clean(sess("p5", state="finished", **base))
    assert c["display_section"] == "finished"

# ----------------------- enqueue-time registration (2026-12-15)

def test_enqueue_registers_unknown_project(client):
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "w-1",
        "project": "widget", "env": "host-a",
        "project_path": "/srv/work/widget",
        "project_remote_url":
            "git@github.com:0xConnorRhodes/widget.git"})
    assert r.status_code == 201, r.get_json()
    entry = client.fake.docs["config"]["projects"]["widget"]
    assert entry["project_path"] == "/srv/work/widget"
    assert entry["remote_url"] == \
        "git@github.com:0xConnorRhodes/widget.git"
    assert entry["project_id"].startswith("prj_")
    doc = client.fake.docs[r.get_json()["id"]]
    assert doc["project"] == "widget"
    assert doc["project_id"] == entry["project_id"]
    assert doc["project_path"] == "/srv/work/widget"


def test_enqueue_registration_conflict_rejected(client):
    client.fake.docs["config"]["projects"]["widget"] = {
        "name": "widget", "project_id": "prj_0123456789abcdef",
        "project_path": "/srv/work/widget"}
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "w-2",
        "project": "widget", "project_path": "/srv/work/other"})
    assert r.status_code == 400
    assert "already registered" in r.get_json()["error"]
    assert not [d for d in client.fake.docs.values()
                if d.get("branch_slug") == "w-2"]


def test_enqueue_registration_same_path_is_noop(client):
    client.fake.docs["config"]["projects"]["widget"] = {
        "name": "widget", "project_id": "prj_0123456789abcdef",
        "project_path": "/srv/work/widget"}
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "w-3",
        "project": "widget", "env": "host-a",
        "project_path": "/srv/work/widget"})
    assert r.status_code == 201, r.get_json()
    entry = client.fake.docs["config"]["projects"]["widget"]
    assert entry["project_id"] == "prj_0123456789abcdef"


# ------------------------------------------------------------ Android build capability
# 2026-12-23: Android dev sessions run only on the deployment's
# Android-capable hosts. The host list is data (the queue config
# doc's android_build_hosts, seeded by the daemon); this sanitized
# tree names no hosts and fails the check open until the list is
# present.

def test_android_enqueue_refused_off_build_hosts():
    projects = {"example-project": {"name": "example-project",
                                    "project_id": "p",
                                    "project_path": "/tmp/e"},
                "android-podcasts": {"name": "android-podcasts",
                                     "project_id": "p2",
                                     "project_path": "/tmp/ap"}}
    with pytest.raises(ValueError) as e:
        queuelib.build_enqueue_record(
            [], title="t", brief="b", branch_slug="cap-1",
            env="host-a", project="android-podcasts",
            projects=projects,
            android_build_hosts=["host-b", "host-c"])
    assert "host-b" in str(e.value) and "host-c" in str(e.value)


def test_android_enqueue_accepted_on_build_host():
    projects = {"example-project": {"name": "example-project",
                                    "project_id": "p",
                                    "project_path": "/tmp/e"},
                "android-podcasts": {"name": "android-podcasts",
                                     "project_id": "p2",
                                     "project_path": "/tmp/ap"}}
    record = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="cap-2",
        env="host-b", project="android-podcasts",
        projects=projects,
        android_build_hosts=["host-b", "host-c"])
    assert record["env"] == "host-b"


def test_android_enqueue_fails_open_without_host_list():
    projects = {"example-project": {"name": "example-project",
                                    "project_id": "p",
                                    "project_path": "/tmp/e"},
                "android-podcasts": {"name": "android-podcasts",
                                     "project_id": "p2",
                                     "project_path": "/tmp/ap"}}
    # No list at all: no fleet knowledge, no refusal.
    record = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="cap-3",
        env="host-a", project="android-podcasts", projects=projects)
    assert record["env"] == "host-a"
    # An explicit empty list is the same fail-open choice.
    record = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="cap-4",
        env="host-a", project="android-podcasts", projects=projects,
        android_build_hosts=[])
    assert record["env"] == "host-a"


def test_non_android_enqueue_never_refused_by_capability():
    projects = {"example-project": {"name": "example-project",
                                    "project_id": "p",
                                    "project_path": "/tmp/e"},
                "android-podcasts": {"name": "android-podcasts",
                                     "project_id": "p2",
                                     "project_path": "/tmp/ap"}}
    record = queuelib.build_enqueue_record(
        [], title="t", brief="b", branch_slug="cap-5",
        env="host-a", projects=projects,
        android_build_hosts=["host-b"])
    assert record["env"] == "host-a"


def test_enqueue_api_refuses_android_off_build_hosts(client):
    client.fake.docs["config"]["android_build_hosts"] = \
        ["host-b", "host-c"]
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "cap-api-1",
        "env": "host-a", "scopes": "apps/android/podcasts"})
    assert r.status_code == 400
    assert "host-b" in r.get_json()["error"]
    assert not [d for d in client.fake.docs.values()
                if d.get("branch_slug") == "cap-api-1"]


def test_enqueue_api_allows_android_on_build_host(client):
    client.fake.docs["config"]["android_build_hosts"] = \
        ["host-b", "host-c"]
    r = client.post("/api/enqueue", headers=KEY, json={
        "title": "t", "brief": "b", "branch_slug": "cap-api-2",
        "env": "host-b", "scopes": "apps/android/podcasts"})
    assert r.status_code == 201, r.get_json()
    assert client.fake.docs[r.get_json()["id"]]["env"] == "host-b"


# ------------------------------------------------ launch-failed resume

def _launch_failed(_id):
    return sess(_id, state="launching", parked=True,
                engine="muse-native", launch_failed=True,
                fail_reason="native worker never attached",
                native_wake_sent=True, launch_redispatches=2,
                dispatch_wake_id="wake-event:x",
                dispatch_delivered_at="2026-12-24T00:00:00Z")


def test_launch_failed_resumes_to_queued(client):
    client.fake.docs["lf"] = _launch_failed("lf")
    assert queuelib.display_status(client.fake.docs["lf"]) == \
        ("queued", "launch failed")
    r = client.post("/api/sessions/lf/resume", headers=KEY, json={})
    assert r.status_code == 200, r.get_json()
    doc = client.fake.docs["lf"]
    assert doc["state"] == "queued"
    assert doc["launch_failed"] is False
    assert doc["fail_reason"] is None
    assert doc["parked"] is False
    assert doc["native_wake_sent"] is False
    assert doc["dispatch_wake_id"] is None


def test_launch_failed_start_now(client):
    client.fake.docs["lf"] = _launch_failed("lf")
    r = client.post("/api/sessions/lf/start", headers=KEY, json={})
    assert r.status_code == 200, r.get_json()
    doc = client.fake.docs["lf"]
    assert doc["state"] == "queued"
    assert doc["launch_failed"] is False
    assert doc["start_requested"] is True


def test_plain_launching_is_not_resumable(client):
    client.fake.docs["l"] = sess("l", state="launching",
                                 engine="muse-native")
    r = client.post("/api/sessions/l/resume", headers=KEY, json={})
    assert r.status_code == 409
