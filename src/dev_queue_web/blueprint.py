"""Dev session queue web: the dev session queue, on the web.

A Flask blueprint package for a shared web-tools host: the host
calls dev_queue_web.register(host_app, url_prefix) and serves the
tool at that prefix behind its own SSO. Backed by a CouchDB
database (default `dev-session-queue`), shared with the queue
daemon and the manager script that drive the same records.

Shows the queue in its single order plus running and finished
sessions, and lets the operator reorder, park, resume, and cancel
waiting entries, and set the daemon's target. All actions are
per-entry; the daemon stays the only actor that launches or stops
anything. Park is the only hold; there is no pause.

All API routes require the dedicated viewer key (DEV_QUEUE_API_KEY,
provided by the host). The index page embeds it so the browser can
call the API. It is NOT any master server key.

The GLM token gauge (always visible near the top) reads Z.ai's
quota monitor server-side with the key from the host configuration
(ZAI_API_KEY). That key NEVER reaches the browser: the page only
ever sees the percentage. Same call as the queue daemon's quota
gate and the queue's Android manager gauge: raw key in the
Authorization header (not Bearer), redirects disabled, the 5h
TOKENS_LIMIT row (unit 3, number 5), whose `percentage` is USED.
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import Blueprint, jsonify, render_template, request

from . import queuelib  # noqa: E402
from .couch import CouchDB  # noqa: E402

bp = Blueprint("dev_queue_web", __name__,
               template_folder="templates")

# The package version, stamped on every response this blueprint
# serves. The host deploys this package by fast-forwarding a
# serving clone and restarting, so the header is the live version
# signal: `curl -I` the page and compare with the repo.
VERSION = "0.2.0"


@bp.after_request
def _version_header(response):
    response.headers["X-Dev-Queue-Web"] = VERSION
    return response


def register(host_app, url_prefix):
    """Mount this tool on the shared web-tools host.

    The mount contract: the host calls register() with its Flask
    app and the URL prefix for this tool. The one host-level
    setting this package depends on is unescaped UTF-8 JSON, which
    the standalone app set for itself before the split; register()
    sets it on the host so responses stay byte-identical.
    """
    host_app.json.ensure_ascii = False
    host_app.register_blueprint(bp, url_prefix=url_prefix)

DB_NAME = os.getenv("DEV_QUEUE_DB", "dev-session-queue")
_KEY_ENV = "DEV_QUEUE_" + "API_KEY"
API_KEY = os.environ.get(_KEY_ENV, "")
if not API_KEY:
    raise RuntimeError("DEV_QUEUE_API_KEY is not set")

# The Z.ai key is never embedded in a page; the quota endpoint only
# ships the percentage. Absent at import (dev worktrees, tests): the
# gauge shows the error and the rest of the queue works.
ZAI_API_KEY = os.environ.get("ZAI_API_KEY", "")
ZAI_QUOTA_URL = os.environ.get(
    "ZAI_QUOTA_URL", "https://api.z.ai/api/monitor/usage/quota/limit")
# Same order as the daemon's QUOTA_CACHE_SECS: repeated page loads
# and the 20s polling must not hammer the quota monitor.
QUOTA_CACHE_SECS = 60


def require_api_key(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        provided_key = request.headers.get("x-api-key")
        if not provided_key or provided_key != API_KEY:
            return jsonify({"error": "Invalid API Key"}), 401
        return f(*args, **kwargs)

    return decorated


# ---------------------------------------------------------------- quota

# Last good figure survives a failed fetch: the gauge keeps showing
# it alongside the raw error (Android gauge semantics).
_quota_cache = {"at": 0.0, "used_pct": None, "reset": None,
                "error": None}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """An HTML login redirect must surface as an error, never be
    silently followed with the key attached (Android twin)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _quota_opener():
    # the host runs gunicorn under `uv run`, whose CPython default CA
    # store misses the host system bundle (and the local interception
    # CA in it) — the daemon hit this first.
    import ssl
    ctx = None
    system_ca = Path("/etc/ssl/certs/ca-certificates.crt")
    if system_ca.exists():
        ctx = ssl.create_default_context(cafile=str(system_ca))
    return urllib.request.build_opener(_NoRedirect(),
                                       urllib.request.HTTPSHandler(
                                           context=ctx))


def _window_reset_str(ms):
    """Epoch-ms nextResetTime in the configured local time, same clock and
    format as the daemon-driven banner (queuelib.format_token_reset)."""
    from zoneinfo import ZoneInfo
    local = datetime.fromtimestamp(ms / 1000.0,
                                   timezone.utc).astimezone(
                                       ZoneInfo(queuelib.QUEUE_TZ))
    return local.strftime("%a %b %-d, %-I:%M %p %Z")


def _fetch_quota():
    """The 5h window as (used_pct, reset_str); raises on any failure.
    The row's `percentage` is USED, taken directly — never inverted.
    Missing row is an error, never 0% or 100%."""
    req = urllib.request.Request(
        ZAI_QUOTA_URL, headers={"Authorization": ZAI_API_KEY})
    with _quota_opener().open(req, timeout=20) as r:
        data = json.loads(r.read().decode())
    for limit in data.get("data", {}).get("limits", []):
        # The Android gauge treats CREDIT_LIMIT as the same window
        # (Z.ai has used both names for the coding-plan row).
        if (limit.get("type") in ("TOKENS_LIMIT", "CREDIT_LIMIT")
                and limit.get("unit") == 3
                and limit.get("number") == 5):
            pct = limit.get("percentage")
            if pct is None:
                raise RuntimeError("quota row has no percentage")
            reset = _window_reset_str(limit["nextResetTime"]) \
                if limit.get("nextResetTime") else None
            return round(pct), reset
    raise RuntimeError(
        "no 5-hour TOKENS_LIMIT row in quota response (unit 3, number 5)")


def _quota_state(fresh=False):
    """Cached gauge payload; fresh=True (manual refresh) bypasses the
    TTL. On failure the raw error rides along and the last good
    figure is kept."""
    if not fresh and time.time() - _quota_cache["at"] < QUOTA_CACHE_SECS:
        return dict(_quota_cache)
    if not ZAI_API_KEY:
        _quota_cache.update(at=time.time(), used_pct=None, reset=None,
                            error="ZAI_API_KEY is not set")
        return dict(_quota_cache)
    try:
        used_pct, reset = _fetch_quota()
        _quota_cache.update(at=time.time(), used_pct=used_pct,
                            reset=reset, error=None)
    except Exception as e:
        _quota_cache.update(at=time.time(),
                            error=f"quota fetch failed: {e}")
    return dict(_quota_cache)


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


@bp.route("/")
def index():
    # A UNIQUE template filename, not the usual index.html: the shared
    # web-tools host mounts several blueprint packages in one process,
    # and Flask resolves a template name against every blueprint's
    # folder in registration order, so a bare index.html renders
    # whichever package registered first (all of them ship one). A
    # name only this package uses pins the page to THIS blueprint.
    return render_template("dev_queue.html", api_key=API_KEY)


def _open_threads(sessions):
    """Thread ids claimed by an open record (not closed or
    cancelled). A closed record sharing such a thread is a
    superseded round: its live mirror belongs to the successor
    (see queuelib.display_status).
    """
    return {s["thread_id"] for s in sessions
            if s.get("thread_id")
            and s.get("state") not in ("closed", "cancelled")}


# The sections the bulk clear names. Reviewed is the reviewed
# subset of the Finished display section (reviewed_at set),
# exactly as /api/state splits it.
CLEAR_SECTIONS = ("failed", "finished", "reviewed")


def _in_section(cleaned, section):
    """The one membership test for a display section, shared by
    /api/state and the bulk clear, so the two can never drift.
    Takes an already-shaped record (queuelib.clean output).
    """
    if section == "failed":
        return cleaned["display_section"] == "failed"
    if section == "finished":
        return (cleaned["display_section"] == "finished"
                and not cleaned.get("reviewed_at"))
    if section == "reviewed":
        return (cleaned["display_section"] == "finished"
                and bool(cleaned.get("reviewed_at")))
    return False


@bp.route("/api/state", methods=["GET"])
@require_api_key
def state():
    db = _db()
    cfg = db.get("config") or {}
    raw = _sessions(db)
    taken = _open_threads(raw)
    sessions = [queuelib.clean(s, thread_taken=s.get("thread_id")
                               in taken,
                               projects=cfg.get("projects"))
                for s in raw]
    queued = sorted((s for s in sessions if s["state"] == "queued"),
                    key=lambda s: s["position"])
    running = [s for s in sessions
               if s["display_section"] == "running"]
    running.sort(key=lambda s: s.get("launched_at") or "")
    # Failed sits above Finished. Failed records stay listed
    # regardless of any reviewed_at mark: nothing auto-hides
    # them; they leave only when closed or retried (both close
    # the record, which then displays as a finished round).
    failed = [s for s in sessions if _in_section(s, "failed")]
    failed.sort(key=lambda s: s.get("finished_at") or "",
                reverse=True)
    finished = [s for s in sessions if _in_section(s, "finished")]
    finished.sort(key=lambda s: s.get("finished_at") or "",
                  reverse=True)
    # Reviewed is the operator's manual layer on finished records: a
    # reviewed_at mark set here. Since 2026-11-28 the mark is also
    # the daemon's close trigger: on its next poll the daemon
    # closes a state-finished reviewed record and wakes the owning
    # chat to settle and archive the thread, so a reviewed record
    # shows here only until that poll lands. Newest review first.
    reviewed = [s for s in sessions if _in_section(s, "reviewed")]
    reviewed.sort(key=lambda s: s.get("reviewed_at") or "",
                  reverse=True)
    reset = queuelib.token_reset(sessions)
    # The gauge rides along with every refresh trigger (page load,
    # poll, Refresh button, post-action reload); the Refresh button
    # sends fresh=1 so a manual refresh bypasses the quota cache.
    quota = _quota_state(fresh=request.args.get("fresh") == "1")
    return jsonify({
        "envs": sorted(cfg.get("envs") or []),
        "target": cfg.get("target", 3),
        "native_target": cfg.get("native_target", 10),
        "enabled": bool(cfg.get("enabled")),
        "default_model": queuelib.config_default_model(cfg),
        "models": queuelib.models_payload(),
        "queued": queued,
        "running": running,
        "failed": failed,
        "finished": finished,
        "reviewed": reviewed,
        "token_reset": queuelib.format_token_reset(reset)
                       if reset else None,
        "quota": quota,
    })


@bp.route("/api/models", methods=["GET"])
@require_api_key
def models():
    return jsonify({"models": queuelib.models_payload()})


@bp.route("/api/projects", methods=["GET"])
@require_api_key
def projects():
    db = _db()
    cfg = db.get("config") or {}
    return jsonify({"projects": queuelib.project_names(
        cfg.get("projects"))})


@bp.route("/api/enqueue", methods=["POST"])
@bp.route("/api/create", methods=["POST"])
@require_api_key
def enqueue():
    body = request.get_json(force=True, silent=True) or {}
    if "provider" in body:
        return jsonify({"error": "provider is not accepted: it is "
                                 "derived from the model; send model only"}), 400
    title = (body.get("title") or "").strip()
    brief = body.get("brief") or body.get("brief_text") or ""
    branch_slug = (body.get("branch_slug") or body.get("slug") or "").strip()
    if not title or not brief or not branch_slug:
        return jsonify({"error": "title, brief and branch_slug "
                                 "are required"}), 400
    # The builder resolves the model word (and applies the
    # default when none was sent); an unknown word comes back
    # as the builder's ValueError, handled below.
    model = body.get("model")
    scopes = body.get("scopes") or []
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.split(",") if s.strip()]
    db = _db()
    cfg = db.get("config") or {}
    # The project registry lives on the config doc; seed it there
    # if this write path reaches a doc that has none yet.
    seeded = not cfg.get("projects") or not cfg.get("default_model")
    projects = queuelib.ensure_projects(cfg)
    try:
        default_model = queuelib.ensure_default_model(cfg)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if seeded and cfg.get("_id"):
        db.update(cfg)
    sessions = _sessions(db)
    # Retry of a failed record: the failed predecessor holding
    # this slug is closed (superseded) in the same operation, so
    # the enqueue no longer rejects against its own predecessor
    # (sess-83221f6f454d, 2026-12-13). Its finishes log is
    # preserved on the closed record.
    project_name = (body.get("project")
                    or body.get("project_key")
                    or (next(iter(projects)) if projects else None))
    # Enqueue-time registration (2026-12-15): a project_path in
    # the payload registers the named project in the live
    # registry (the config doc's projects map, persisted here)
    # in the same operation, so a first session for a new repo
    # needs no registration step of its own. A known name with
    # the same path is a no-op; with a different path it is a
    # 400. An unknown project WITHOUT project_path still fails
    # in the builder below, as before.
    if body.get("project_path"):
        try:
            _entry, reg_changed = queuelib.register_project(
                projects, project_name, body.get("project_path"),
                body.get("project_remote_url"))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        if reg_changed:
            db.update(cfg)
    failed_dups = queuelib.supersede_failed_duplicates(
        sessions, branch_slug=branch_slug, project=project_name,
        projects=projects)
    try:
        record = queuelib.build_enqueue_record(
            sessions, title=title, brief=brief,
            branch_slug=branch_slug,
            env=body.get("env") or "host-a",
            project=project_name,
            scopes=scopes,
            owning_chat_id=(body.get("owning_chat_id")
                            or body.get("owning_chat")
                            or body.get("chat_id")),
            model=model, urgent=bool(body.get("urgent")),
            parked=bool(body.get("parked")),
            exclusive=bool(body.get("exclusive")),
            backend=body.get("backend"),
            enablement=cfg.get("provider_enablement"),
            projects=projects, default_model=default_model,
            android_build_hosts=cfg.get("android_build_hosts"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    db.update(record)
    for dup in failed_dups:
        db.update(dup)
    return jsonify(queuelib.clean(record, projects=projects)), 201


@bp.route("/api/config", methods=["POST"])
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
    if "native_target" in body:
        native_target = int(body["native_target"])
        if native_target < 1 or native_target > 50:
            return jsonify({"error": "native_target must be 1..50"}), 400
        cfg["native_target"] = native_target
    if "enabled" in body:
        cfg["enabled"] = bool(body["enabled"])
    if "default_model" in body:
        try:
            cfg["default_model"] = queuelib.validate_default_model(
                body["default_model"])
        except (ValueError, TypeError) as e:
            return jsonify({"error": str(e)}), 400
    db.update(cfg)
    return jsonify({"target": cfg.get("target"),
                    "native_target": cfg.get("native_target"),
                    "enabled": bool(cfg.get("enabled")),
                    "default_model": cfg.get("default_model")})


PUSH_ENDPOINTS_DOC = "push_endpoints"


def _push_devices(db):
    doc = db.get(PUSH_ENDPOINTS_DOC) or {}
    return doc, dict(doc.get("devices") or {})


@bp.route("/api/push/register", methods=["POST"])
@require_api_key
def push_register():
    """Store a device's UnifiedPush endpoint (upsert by device id).

    The Dev Queue Manager app registers its ntfy endpoint here; the
    daemon POSTs session-event payloads to every registered
    endpoint. Only https endpoints are accepted: UnifiedPush
    endpoints are always https, and the daemon must never be aimed
    at an internal http service.
    """
    body = request.get_json(force=True, silent=True) or {}
    device_id = (body.get("device_id") or "").strip()
    endpoint = (body.get("endpoint") or "").strip()
    if not device_id or not endpoint:
        return jsonify({"error": "device_id and endpoint are "
                                 "required"}), 400
    if not endpoint.startswith("https://"):
        return jsonify({"error": "endpoint must be an https URL"}), 400
    db = _db()
    doc, devices = _push_devices(db)
    devices[device_id] = endpoint
    doc.update({"_id": PUSH_ENDPOINTS_DOC, "type": "push_endpoints",
                "devices": devices})
    db.update(doc)
    return jsonify({"devices": len(devices)})


@bp.route("/api/push/unregister", methods=["POST"])
@require_api_key
def push_unregister():
    body = request.get_json(force=True, silent=True) or {}
    device_id = (body.get("device_id") or "").strip()
    if not device_id:
        return jsonify({"error": "device_id is required"}), 400
    db = _db()
    doc, devices = _push_devices(db)
    if device_id in devices:
        del devices[device_id]
        doc.update({"_id": PUSH_ENDPOINTS_DOC, "type": "push_endpoints",
                    "devices": devices})
        db.update(doc)
    return jsonify({"devices": len(devices)})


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
    cfg = db.get("config") or {}
    return jsonify(queuelib.clean(doc, projects=cfg.get("projects")))


@bp.route("/api/sessions/clear", methods=["POST"])
@require_api_key
def clear_section():
    """Bulk clear: one call closes every record the display rules
    show in a named section.

    Body: {"section": "finished" | "reviewed" | "failed"}. The
    server selects the records itself from the same display rules
    /api/state uses (the client sends no id list), then applies the
    existing close semantics per record: the can_close guard and
    apply_close from queuelib. A record the guard refuses (a closed
    record that is the only tracker of a live thread, say) is
    skipped, never closed out from under live work. This route only
    writes records — apply_close stamps thread_settled, so every
    closed record leaves /api/state on the very next read — and it
    never waits for any daemon settle. One request covers a
    section of a few hundred records in seconds.
    """
    body = request.get_json(force=True, silent=True) or {}
    section = body.get("section")
    if section not in CLEAR_SECTIONS:
        return jsonify({"error": "section must be one of: "
                                 + ", ".join(CLEAR_SECTIONS)}), 400
    db = _db()
    raw = _sessions(db)
    taken = _open_threads(raw)
    cfg = db.get("config") or {}
    projects = cfg.get("projects")
    selected = []
    for doc in raw:
        view = queuelib.clean(doc, thread_taken=doc.get("thread_id")
                              in taken, projects=projects)
        if _in_section(view, section):
            selected.append(doc)
    closed = 0
    skip_reasons = {}
    for doc in selected:
        thread_taken = doc.get("thread_id") in taken
        if not queuelib.can_close(doc, thread_taken=thread_taken):
            shows_as = queuelib.display_status(
                doc, thread_taken=thread_taken)[0]
            reason = f"guard refused: displays as {shows_as}"
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
            continue
        queuelib.apply_close(doc)
        db.update(doc)
        closed += 1
    return jsonify({"section": section, "closed": closed,
                    "skipped": sum(skip_reasons.values()),
                    "skip_reasons": skip_reasons})


@bp.route("/api/sessions/<path:session_id>/park", methods=["POST"])
@require_api_key
def park(session_id):
    # Park only edits the record. Settling the thread and, on
    # resume, restarting it are the daemon's job (it owns T3).
    return _action(session_id, queuelib.can_park,
                   queuelib.apply_park, "park")


@bp.route("/api/sessions/<path:session_id>/resume", methods=["POST"])
@require_api_key
def resume(session_id):
    return _action(session_id, queuelib.can_resume,
                   queuelib.apply_resume, "resume")


@bp.route("/api/sessions/<path:session_id>/cancel", methods=["POST"])
@require_api_key
def cancel(session_id):
    return _action(session_id, queuelib.can_cancel,
                   lambda d: d.update(state="cancelled"), "cancel")


@bp.route("/api/sessions/<path:session_id>/model", methods=["POST"])
@require_api_key
def set_model(session_id):
    body = request.get_json(force=True, silent=True) or {}
    if "provider" in body:
        return jsonify({"error": "provider is not accepted: it is "
                                 "derived from the model; send model only"}), 400
    try:
        model = queuelib.resolve_model(body.get("model"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return _action(session_id, queuelib.can_set_model,
                   lambda d: d.update(
                       model=model,
                       # Connor's explicit model choice: the
                       # record never falls over on quota like
                       # a defaulted one.
                       model_defaulted=False,
                       provider=queuelib.record_provider(
                           model, d.get("engine"))),
                   "set model on")


@bp.route("/api/sessions/<path:session_id>/start", methods=["POST"])
@require_api_key
def start(session_id):
    return _action(session_id, queuelib.can_start,
                   queuelib.apply_start, "start")


@bp.route("/api/sessions/<path:session_id>/answer", methods=["POST"])
@require_api_key
def answer(session_id):
    # The shared answer write: the app, the web manager, and the
    # manager recording a chat-given answer all land here. Writing
    # the answer clears the pending question (queuelib.apply_answer).
    body = request.get_json(force=True, silent=True) or {}
    text = (body.get("answer") or "").strip()
    if not text:
        return jsonify({"error": "answer must be a non-empty string"}), 400
    return _action(session_id, queuelib.can_answer,
                   lambda d: queuelib.apply_answer(d, text), "answer")


@bp.route("/api/sessions/<path:session_id>/review", methods=["POST"])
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


@bp.route("/api/sessions/<path:session_id>/close", methods=["POST"])
@require_api_key
def close(session_id):
    # Close a record shown in the Failed, Finished, or Reviewed
    # section with settle semantics. The daemon does the actual
    # T3 settle + archive on its next poll (see
    # queuelib.apply_close); this route only writes the record,
    # so a thread that is already gone still closes.
    def guard(d):
        taken = _open_threads(_sessions(_db()))
        return queuelib.can_close(
            d, thread_taken=d.get("thread_id") in taken)
    return _action(session_id, guard, queuelib.apply_close, "close")


@bp.route("/api/sessions/<path:session_id>/unreview", methods=["POST"])
@require_api_key
def unreview(session_id):
    return _action(session_id, queuelib.can_unreview,
                   lambda d: d.pop("reviewed_at", None), "unreview")


@bp.route("/api/sessions/<path:session_id>/move", methods=["POST"])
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


@bp.route("/api/reorder", methods=["POST"])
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
