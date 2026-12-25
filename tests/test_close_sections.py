"""Close eligibility for the manager's section clear-all.

The manager clears a section by closing every record shown in
it: Failed, Finished, and Reviewed. Reviewed is the reviewed
subset of the Finished display section (reviewed_at set): its
records may still be in state finished, or already in state
closed from the reviewed close, and both shapes stay closable
while they are shown. Closing stamps thread_settled
(queuelib.apply_close), so the record leaves every section at
once.

Display rule (2026-12-25): a closed record whose thread is
settled — or which has no thread at all — is hidden regardless
of its closeout flags, so its unfinished bookkeeping never pins
it in a section and the manager never needs to re-close it.
Only a closed record that still owns a thread mirror shows as a
finished round (or, sole tracker of a live thread, as running).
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
    # reviewed closeout arranged or done; while it still owns a
    # thread mirror it shows under Reviewed until the manager
    # clears it, so the clear's close must accept it and hide it.
    doc = _record(state="closed", engine="pi", backend="t3",
                  thread_id="mcp:r1", thread_status="completed",
                  reviewed_at="2026-12-25T01:00:00Z",
                  closed_at="2026-12-25T01:00:00Z",
                  reviewed_closeout_done=True)
    assert queuelib.display_status(doc)[0] == "finished"
    assert queuelib.can_close(doc)
    queuelib.apply_close(doc)
    assert doc["thread_settled"] is True
    assert queuelib.display_status(doc)[0] == "hidden"


def test_reviewed_record_closed_threadless_hides_itself():
    # Same close, threadless shape (a native record): with no
    # thread to settle, its closeout can never block it anywhere,
    # so the record leaves Reviewed on its own. No record surgery,
    # no manager close needed (2026-12-25: 24 such records).
    doc = _record(state="closed",
                  reviewed_at="2026-12-25T01:00:00Z",
                  closed_at="2026-12-25T01:00:00Z",
                  reviewed_closeout_done=True)
    assert queuelib.display_status(doc)[0] == "hidden"
    assert not queuelib.can_close(doc)


def test_unreviewed_closed_threadless_record_hides_itself():
    # A closed record with no thread is an archived round, full
    # stop: it must not sit in Finished waiting for a closeout
    # that can never complete (2026-12-25: 151 such records), and
    # re-closing it is refused — it is already gone from display.
    doc = _record(state="closed", thread_settled=False,
                  failed_closeout_done=False,
                  closed_at="2026-12-25T01:00:00Z")
    assert queuelib.display_status(doc)[0] == "hidden"
    assert not queuelib.can_close(doc)


def test_closed_settled_threadless_record_hidden_regardless_of_flags():
    # Both finished shapes of the same rule: settled flag set, and
    # settled flag absent entirely (a thinner close). Neither
    # failed_closeout_done nor its absence keeps the record shown.
    for flags in ({"failed_closeout_done": True},
                  {"failed_closeout_done": False},
                  {}):
        doc = _record(state="closed", thread_settled=True,
                      closed_at="2026-12-25T01:00:00Z", **flags)
        assert queuelib.display_status(doc)[0] == "hidden"
        doc = _record(state="closed", closed_at="2026-12-25T01:00:00Z",
                      **flags)
        assert queuelib.display_status(doc)[0] == "hidden"


def test_paseo_closed_threadless_hides_threaded_shows():
    # The 56 paseo records of the same 2026-12-25 pileup: closed
    # with no thread, they hid nowhere. Threadless closes hide;
    # a closed round that still owns a mirror shows as finished.
    paseo = {"backend": "paseo", "agent_id": "agent-7"}
    assert queuelib.display_status(
        _record(state="closed", closed_at="2026-12-25T01:00:00Z",
                **paseo))[0] == "hidden"
    assert queuelib.display_status(
        _record(state="closed", closed_at="2026-12-25T01:00:00Z",
                thread_id="mcp:p1", thread_status="completed",
                **paseo))[0] == "finished"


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
