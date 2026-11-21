"""Dev Queue — the T3 dev session queue, on the web.

tools.example.com/personal/dev_session_queue, behind the host's SSO. Backed by
the CouchDB database `dev-session-queue` (provisioned in
the host's database provisioning), shared with the queue daemon and
the manager's queue script.

Shows the queue in its single order plus running and finished
sessions, and lets the operator reorder, pause, resume, and cancel waiting
entries, and set the daemon's target. All actions are per-entry; the
daemon stays the only actor that launches or stops anything, and
cancelling or pausing here never touches a running session.

All API routes require the dedicated viewer key (DEV_QUEUE_API_KEY,
injected as DEV_QUEUE_API_KEY by the host). The index page embeds it
so the browser can call the API, following the saves pattern. It is
NOT any master server key.
"""

import os
import sys
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, jsonify, render_template, request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import queuelib  # noqa: E402
from _couch import CouchDB  # noqa: E402

app = Flask(__name__)
app.json.ensure_ascii = False

DB_NAME = os.getenv("DEV_QUEUE_DB", "dev-session-queue")
_KEY_ENV = "DEV_QUEUE_" + "API_KEY"
API_KEY = os.environ.get(_KEY_ENV, "")
if not API_KEY:
    raise RuntimeError("DEV_QUEUE_API_KEY is not set")


def require_api_key(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        provided_key = request.headers.get("x-api-key")
        if not provided_key or provided_key != API_KEY:
            return jsonify({"error": "Invalid API Key"}), 401
        return f(*args, **kwargs)

    return decorated


def _db():
    return CouchDB(DB_NAME)


def _sessions(db=None):
    db = db or _db()
    return [d for d in db.all_docs() if d.get("type") == "session"]


def _get_session(db, session_id):
    doc = db.get(session_id)
    if not doc or doc.get("type") != "session":
        return None
    return doc


@app.route("/")
def index():
    return render_template("index.html", api_key=API_KEY)


def _open_threads(sessions):
    """Thread ids claimed by an open record (not closed or
    cancelled). A closed record sharing such a thread is a
    superseded round: its live mirror belongs to the successor
    (see queuelib.display_status).
    """
    return {s["thread_id"] for s in sessions
            if s.get("thread_id")
            and s.get("state") not in ("closed", "cancelled")}


@app.route("/api/state", methods=["GET"])
@require_api_key
def state():
    db = _db()
    cfg = db.get("config") or {}
    raw = _sessions(db)
    taken = _open_threads(raw)
    sessions = [queuelib.clean(s, thread_taken=s.get("thread_id")
                               in taken) for s in raw]
    queued = sorted((s for s in sessions if s["state"] == "queued"),
                    key=lambda s: s["position"])
    running = [s for s in sessions
               if s["display_section"] == "running"]
    running.sort(key=lambda s: s.get("launched_at") or "")
    finished = [s for s in sessions
                if s["display_section"] == "finished"
                and not s.get("reviewed_at")]
    finished.sort(key=lambda s: s.get("finished_at") or "",
                  reverse=True)
    # Reviewed is the operator's manual layer on finished records: a
    # reviewed_at mark set here, read here, and never touched by the
    # daemon or the manager. Newest review first.
    reviewed = [s for s in sessions
                if s["display_section"] == "finished"
                and s.get("reviewed_at")]
    reviewed.sort(key=lambda s: s.get("reviewed_at") or "",
                  reverse=True)
    reset = queuelib.token_reset(sessions)
    return jsonify({
        "target": cfg.get("target", 3),
        "enabled": bool(cfg.get("enabled")),
        "queued": queued,
        "running": running,
        "finished": finished,
        "reviewed": reviewed,
        "token_reset": queuelib.format_token_reset(reset)
                       if reset else None,
    })


@app.route("/api/config", methods=["POST"])
@require_api_key
def set_config():
    body = request.get_json(force=True) or {}
    db = _db()
    cfg = db.get("config")
    if cfg is None:
        return jsonify({"error": "config doc missing"}), 500
    if "target" in body:
        target = int(body["target"])
        if target < 0 or target > 10:
            return jsonify({"error": "target must be 0..10"}), 400
        cfg["target"] = target
    if "enabled" in body:
        cfg["enabled"] = bool(body["enabled"])
    db.update(cfg)
    return jsonify({"target": cfg.get("target"),
                    "enabled": bool(cfg.get("enabled"))})


def _action(session_id, guard, apply_fn, verb):
    db = _db()
    doc = _get_session(db, session_id)
    if doc is None:
        return jsonify({"error": "no such session"}), 404
    if not guard(doc):
        return jsonify({"error": f"cannot {verb} a session in state "
                                 f"{doc.get('state')}"}), 409
    apply_fn(doc)
    db.update(doc)
    return jsonify(queuelib.clean(doc))


@app.route("/api/sessions/<path:session_id>/pause", methods=["POST"])
@require_api_key
def pause(session_id):
    return _action(session_id, queuelib.can_pause,
                   lambda d: d.update(paused=True), "pause")


@app.route("/api/sessions/<path:session_id>/resume", methods=["POST"])
@require_api_key
def resume(session_id):
    return _action(session_id, queuelib.can_resume,
                   lambda d: d.update(paused=False), "resume")


@app.route("/api/sessions/<path:session_id>/cancel", methods=["POST"])
@require_api_key
def cancel(session_id):
    return _action(session_id, queuelib.can_cancel,
                   lambda d: d.update(state="cancelled"), "cancel")


@app.route("/api/sessions/<path:session_id>/review", methods=["POST"])
@require_api_key
def review(session_id):
    def mark(d):
        d["reviewed_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    def guard(d):
        taken = _open_threads(_sessions(_db()))
        return queuelib.can_review(
            d, thread_taken=d.get("thread_id") in taken)
    return _action(session_id, guard, mark, "review")


@app.route("/api/sessions/<path:session_id>/unreview", methods=["POST"])
@require_api_key
def unreview(session_id):
    return _action(session_id, queuelib.can_unreview,
                   lambda d: d.pop("reviewed_at", None), "unreview")


@app.route("/api/sessions/<path:session_id>/move", methods=["POST"])
@require_api_key
def move(session_id):
    body = request.get_json(force=True) or {}
    direction = body.get("direction")
    if direction not in ("up", "down"):
        return jsonify({"error": "direction must be up or down"}), 400
    db = _db()
    sessions = _sessions(db)
    changes = queuelib.move(sessions, session_id, direction)
    _apply_positions(db, sessions, changes)
    return jsonify({"moved": session_id, "changes": changes})


@app.route("/api/reorder", methods=["POST"])
@require_api_key
def reorder():
    body = request.get_json(force=True) or {}
    ordered_ids = body.get("order") or []
    db = _db()
    sessions = _sessions(db)
    changes = queuelib.apply_reorder(sessions, ordered_ids)
    _apply_positions(db, sessions, changes)
    return jsonify({"changes": changes})


def _apply_positions(db, sessions, changes):
    by_id = {s["_id"]: s for s in sessions}
    for doc_id, pos in changes.items():
        doc = by_id[doc_id]
        doc["position"] = pos
        db.update(doc)
