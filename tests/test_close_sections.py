"""Close eligibility for the manager's section clear-all.

The manager clears a section by closing every record shown in
it: Failed, Finished, and Reviewed. Reviewed is the reviewed
subset of the Finished display section (reviewed_at set): its
records may still be in state finished, or already in state
closed from the reviewed close, and both shapes stay closable
while they are shown. Closing stamps thread_settled
(queuelib.apply_close), so the record leaves every section at
once.
"""

from dev_queue_web import queuelib


def _record(**kw):
    base = {"_id": "sess-close-x", "type": "session",
            "state": "finished", "engine": "muse-native",
            "backend": None,
            "finishes": [{"at": "2026-12-25T00:00:00Z",
                          "outcome": "finished"}],
            "finished_at": "2026-12-25T00:00:00Z"}
    base.update(kw)
    return base


def test_failed_record_still_closable():
    doc = _record(state="failed")
    assert queuelib.display_status(doc)[0] == "failed"
    assert queuelib.can_close(doc)
    queuelib.apply_close(doc)
    assert doc["state"] == "closed"
    assert queuelib.display_status(doc)[0] == "hidden"


def test_finished_record_closable_and_leaves_section():
    doc = _record()
    assert queuelib.display_status(doc)[0] == "finished"
    assert not doc.get("reviewed_at")
    assert queuelib.can_close(doc)
    queuelib.apply_close(doc)
    assert doc["state"] == "closed"
    assert doc["thread_settled"] is True
    assert doc["failed_closeout_done"] is False
    assert queuelib.display_status(doc)[0] == "hidden"


def test_reviewed_record_still_in_finished_state_closable():
    doc = _record(reviewed_at="2026-12-25T01:00:00Z")
    assert queuelib.display_status(doc)[0] == "finished"
    assert queuelib.can_close(doc)
    queuelib.apply_close(doc)
    assert queuelib.display_status(doc)[0] == "hidden"


def test_reviewed_record_already_closed_by_reviewed_close_closable():
    # The reviewed close leaves the record state closed with its
    # reviewed closeout arranged or done; it still shows under
    # Reviewed until the manager clears it, so the clear's close
    # must accept it and hide it.
    doc = _record(state="closed",
                  reviewed_at="2026-12-25T01:00:00Z",
                  closed_at="2026-12-25T01:00:00Z",
                  reviewed_closeout_done=True)
    assert queuelib.display_status(doc)[0] == "finished"
    assert queuelib.can_close(doc)
    queuelib.apply_close(doc)
    assert doc["thread_settled"] is True
    assert queuelib.display_status(doc)[0] == "hidden"


def test_unreviewed_closed_record_closable():
    doc = _record(state="closed",
                  closed_at="2026-12-25T01:00:00Z")
    assert queuelib.display_status(doc)[0] == "finished"
    assert queuelib.can_close(doc)
    queuelib.apply_close(doc)
    assert queuelib.display_status(doc)[0] == "hidden"


def test_repair_case_still_closable_when_hidden():
    # A closed record closed by a thinner write (thread present,
    # neither closeout flag ever set) re-closes so the skipped
    # closeout gets arranged, even though thread_settled already
    # hides it from every section.
    doc = _record(state="closed", thread_id="mcp:gone-1",
                  thread_settled=True,
                  closed_at="2026-12-25T01:00:00Z")
    assert queuelib.display_status(doc)[0] == "hidden"
    assert queuelib.closeout_unarranged(doc)
    assert queuelib.can_close(doc)


def test_settled_record_not_closable_again():
    doc = _record(state="closed", thread_settled=True,
                  closed_at="2026-12-25T01:00:00Z",
                  failed_closeout_done=True)
    assert queuelib.display_status(doc)[0] == "hidden"
    assert not queuelib.can_close(doc)


def test_open_records_not_closable():
    assert not queuelib.can_close(_record(state="queued"))
    assert not queuelib.can_close(_record(state="running"))


def test_closed_sole_tracker_of_live_thread_not_closable():
    # A closed record that is its live thread's only tracker
    # shows as running while the thread works; the section rule
    # must not close it out from under the live run.
    doc = _record(state="closed", engine="pi", backend="t3",
                  thread_id="mcp:live-1", thread_status="running",
                  failed_closeout_done=False,
                  closed_at="2026-12-25T01:00:00Z")
    assert queuelib.display_status(doc)[0] == "running"
    assert not queuelib.can_close(doc)
