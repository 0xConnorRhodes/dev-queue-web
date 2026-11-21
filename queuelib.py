"""Shared rules for the dev session queue tool.

The queue itself lives in the CouchDB database `dev-session-queue`, written by
the manager's queue script and the dev-queue daemon. This module holds the
pure logic the web tool needs: display shaping, per-entry action
guards, and reorder math. The daemon and the script implement the same
rules on their side.
"""

QUEUED = "queued"
ACTIVE_STATES = ("launching", "running", "quota_paused")


def clean(doc):
    """Shape a session doc for the UI."""
    finishes = doc.get("finishes") or []
    last_finish = finishes[-1] if finishes else None
    if last_finish is None and doc.get("finished_at"):
        # Records written before finish history existed.
        last_finish = {"at": doc["finished_at"],
                       "outcome": doc.get("state", "")}
    section, sublabel = display_status(doc)
    return {
        "id": doc.get("_id"),
        "title": doc.get("title", ""),
        "env": doc.get("env", ""),
        "state": doc.get("state", ""),
        "paused": bool(doc.get("paused")),
        "position": doc.get("position", 0),
        "branch": ("t3/" + doc["branch_slug"]) if doc.get("branch_slug")
                  else "",
        "scopes": doc.get("scopes", []),
        "thread_id": doc.get("thread_id"),
        "external": bool(doc.get("external")),
        "owning_chat_id": doc.get("owning_chat_id"),
        "created_at": doc.get("created_at", ""),
        "launched_at": doc.get("launched_at"),
        "finished_at": doc.get("finished_at"),
        "reviewed_at": doc.get("reviewed_at"),
        "quota_reset_at": doc.get("quota_reset_at"),
        "fail_reason": doc.get("fail_reason"),
        "finish_count": len(finishes) if finishes else
                        (1 if last_finish else 0),
        "last_finish": last_finish,
        "finishes": finishes if finishes else
                    ([last_finish] if last_finish else []),
        "display_section": section,
        "display_label": sublabel,
    }


def history_sorted(cleaned):
    """Sessions with at least one recorded run outcome, newest last
    outcome first. Kept for the record data; the page no longer has
    a history section (the owner's standard shows one current status
    per session, and settled sessions not at all).
    """
    done = [s for s in cleaned if s.get("last_finish")]
    done.sort(key=lambda s: s["last_finish"]["at"], reverse=True)
    return done


THREAD_WORKING = ("running", "waiting")
THREAD_DONE = ("completed", "idle", "interrupted")

# A failed thread is "waiting for token reset" only while its
# resume is genuinely pending, mirroring the daemon's
# thread_holds_slot bound (the queue daemon): until the quota reset
# stored on the record plus a grace window, or, with no stored
# reset, a bounded window after the failure. Past that the thread
# is dead (Pi exits 30 minutes after a failed run and the daemon's
# post-reset follow-up has had its chance), so the session is
# finished, as failed, and must not show as waiting forever. The
# unbounded version of this rule showed one dead thread as two
# sessions "waiting for token reset" for a day (2026-11-19).
RESUME_GRACE_SECS = 60 * 60
FAILED_UNKNOWN_HOLD_SECS = 6 * 60 * 60


def _parse_iso(s):
    if not s:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(
            s.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def resume_pending(doc, now_ts=None):
    """Whether a failed session's token-reset resume is pending."""
    import time
    if now_ts is None:
        now_ts = time.time()
    reset = _parse_iso(doc.get("quota_reset_at"))
    if reset is not None:
        return now_ts <= reset + RESUME_GRACE_SECS
    if doc.get("state") == "quota_paused" or doc.get("quota_blocked"):
        # The daemon is actively managing this wait and stores the
        # reset when it processes the record.
        return True
    # No stored reset and no daemon-managed wait: a fresh failure
    # may still be inside its resume window; an old one is dead.
    last = _parse_iso(doc.get("finished_at")) or _parse_iso(
        doc.get("updated_at"))
    if last is not None:
        return now_ts - last <= FAILED_UNKNOWN_HOLD_SECS
    return False


def display_status(doc, now_ts=None):
    """The one status the web UI shows for a session.

    the owner's standard: the page is a superset of what T3 shows,
    plus the queue. A session has a single current status. Running
    covers both a session actively working and a session failed on
    the token wall waiting for the reset, because its work is not
    done and it will resume. Finished means the work is complete.
    A session whose thread is settled in T3 is not shown at all.

    A failed thread counts as waiting for the reset only while
    that resume is genuinely pending (see resume_pending); a dead
    failed thread shows as finished, with sublabel "failed".

    A closed record never shows as working off a live thread
    mirror: follow-up rounds reuse the thread and run under their
    own records, so the mirror on the closed round is someone
    else's status. It shows finished, with its own outcome; a
    pending token wait is decided before this rule.

    Returns (section, sublabel): section is "queued", "running",
    "finished", or "hidden".
    """
    if doc.get("thread_settled"):
        return ("hidden", "")
    state = doc.get("state")
    if state == "cancelled":
        return ("hidden", "")
    if not doc.get("thread_id"):
        if state in ("queued", "launching"):
            return ("queued", "")
        return ("hidden", "")
    if state == "quota_paused":
        if resume_pending(doc, now_ts):
            return ("running", "waiting for token reset")
        return ("finished", "failed")
    ts = doc.get("thread_status")
    if ts == "failed":
        if resume_pending(doc, now_ts):
            return ("running", "waiting for token reset")
        return ("finished", "failed")
    if state == "closed":
        # A closed record is an archived round. A live "running"
        # or "waiting" mirror on it belongs to the follow-up round
        # that took over the shared thread (2026-11-21 pileup:
        # four closed rounds showed running off one live thread),
        # not to this session. Show this record's own outcome. A
        # pending token wait still shows above: the thread may yet
        # resume this work.
        failed = bool(doc.get("fail_reason")) or (
            (doc.get("finishes") or [{}])[-1].get("outcome")
            == "failed")
        return ("finished", "failed" if failed else "")
    if ts in THREAD_WORKING:
        return ("running", "working")
    if ts in THREAD_DONE:
        return ("finished", "")
    # No mirrored thread status yet: fall back to the record state.
    if state == "failed":
        if resume_pending(doc, now_ts):
            return ("running", "waiting for token reset")
        return ("finished", "failed")
    if state == "running":
        return ("running", "working")
    return ("finished", "")


QUEUE_TZ = "UTC"


def token_reset(sessions):
    """The soonest stored token reset among sessions genuinely
    waiting on tokens, or None.

    "Genuinely waiting" is display_status's own verdict: a session
    under Running labelled "waiting for token reset". That keeps the
    banner in lockstep with resume_pending and its daemon twin
    (thread_holds_slot): closed records with a pending resume count,
    dead failed threads do not, and no stale reset survives its
    session. Only a stored quota_reset_at is ever shown — never a
    computed estimate — so a daemon-managed wait whose reset is not
    yet stored contributes no time. Returns an aware UTC datetime.
    """
    resets = []
    for s in sessions:
        if (s.get("display_section") == "running"
                and s.get("display_label") == "waiting for token reset"):
            reset = _parse_iso(s.get("quota_reset_at"))
            if reset is not None:
                resets.append(reset)
    if not resets:
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(min(resets), timezone.utc)


def format_token_reset(dt):
    """An aware datetime in the queue's configured local time."""
    from zoneinfo import ZoneInfo
    local = dt.astimezone(ZoneInfo(QUEUE_TZ))
    # %-I strips the leading zero on 12-hour time (Linux strftime).
    stamp = local.strftime("%a %b %-d, %-I:%M %p %Z")
    return f"Tokens reset at {stamp}"


def queued_sorted(sessions):
    """Waiting entries in their single queue order."""
    return sorted((s for s in sessions if s.get("state") == QUEUED),
                  key=lambda s: s.get("position", 0))


def can_pause(doc):
    return doc.get("state") == QUEUED and not doc.get("paused")


def can_resume(doc):
    return doc.get("state") == QUEUED and bool(doc.get("paused"))


def can_cancel(doc):
    return doc.get("state") == QUEUED


def can_review(doc):
    """The operator's reviewed layer: a manual mark on finished records
    only. It never changes the record's lifecycle state or anything
    the daemon reads; reviewed_at is set here and read here.
    """
    return display_status(doc)[0] == "finished" \
        and not doc.get("reviewed_at")


def can_unreview(doc):
    return bool(doc.get("reviewed_at"))


def apply_reorder(sessions, ordered_ids):
    """Rewrite positions for the queued entries named in ordered_ids.

    Returns {doc_id: new_position} for entries whose position changes.
    Entries not named keep their relative order after the named ones.
    """
    queued = queued_sorted(sessions)
    by_id = {s["_id"]: s for s in queued}
    order = [i for i in ordered_ids if i in by_id]
    order += [s["_id"] for s in queued if s["_id"] not in set(order)]
    changes = {}
    for idx, doc_id in enumerate(order):
        new_pos = (idx + 1) * 10
        if by_id[doc_id].get("position") != new_pos:
            changes[doc_id] = new_pos
    return changes


def move(sessions, doc_id, direction):
    """Swap a queued entry with its neighbour. Returns the reorder map."""
    ids = [s["_id"] for s in queued_sorted(sessions)]
    if doc_id not in ids:
        return {}
    i = ids.index(doc_id)
    j = i - 1 if direction == "up" else i + 1
    if j < 0 or j >= len(ids):
        return {}
    ids[i], ids[j] = ids[j], ids[i]
    return apply_reorder(sessions, ids)
