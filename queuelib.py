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


def display_status(doc):
    """The one status the web UI shows for a session.

    the owner's standard: the page is a superset of what T3 shows,
    plus the queue. A session has a single current status. Running
    covers both a session actively working and a session failed on
    the token wall waiting for the reset, because its work is not
    done and it will resume. Finished means the work is complete.
    A session whose thread is settled in T3 is not shown at all.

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
        return ("running", "waiting for token reset")
    ts = doc.get("thread_status")
    if ts == "failed":
        return ("running", "waiting for token reset")
    if ts in THREAD_WORKING:
        return ("running", "working")
    if ts in THREAD_DONE:
        return ("finished", "")
    # No mirrored thread status yet: fall back to the record state.
    if state == "failed":
        return ("running", "waiting for token reset")
    if state == "running":
        return ("running", "working")
    return ("finished", "")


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
