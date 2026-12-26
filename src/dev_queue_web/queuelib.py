"""Shared rules for the dev session queue tool.

The queue itself lives in the CouchDB database `dev-session-queue`, written by
the manager's queue script and the dev-queue daemon. This module holds the
pure logic the web tool needs: display shaping, per-entry action
guards, and reorder math. The daemon and the script implement the same
rules on their side.
"""

QUEUED = "queued"
ACTIVE_STATES = ("launching", "running", "quota_paused")

# The model registry: this package's copy (model_registry.py). The
# queue daemon carries its own copy of the same file. queuelib
# re-exports the registry's names, so `queuelib.MODEL_OPTIONS`,
# `queuelib.provider_for` and friends keep working for existing
# callers.
import copy
import os as _os
from . import model_registry as _registry
GLM_MODEL = _registry.GLM_MODEL
GLM_MODELS = _registry.GLM_MODELS
MUSE_MODEL = _registry.MUSE_MODEL
MODEL_OPTIONS = _registry.MODEL_OPTIONS
MODELS = _registry.MODELS
MODEL_PROVIDERS = _registry.MODEL_PROVIDERS
CLAUDE_MODELS = _registry.CLAUDE_MODELS
DEFAULT_PROVIDER_ENABLEMENT = _registry.DEFAULT_PROVIDER_ENABLEMENT
provider_enabled = _registry.provider_enabled
disabled_reason = _registry.disabled_reason
validate_model = _registry.validate_model
resolve_model = _registry.resolve_model
models_payload = _registry.models_payload
config_default_model = _registry.config_default_model
paseo_provider_model = _registry.paseo_provider_model
validate_default_model = _registry.validate_default_model
DEFAULT_MODEL_SEED = _registry.DEFAULT_MODEL_SEED
ANDROID_BUILD_HOSTS = _registry.ANDROID_BUILD_HOSTS
work_is_android = _registry.work_is_android
android_env_refusal = _registry.android_env_refusal


def is_quota_gated_model(model):
    """Only GLM models wait on the Z.ai token reset. A missing
    model counts as gated (safe default, matching the daemon's
    is_glm_model for external/discovered records). Any explicit
    non-GLM model, notably muse/muse-coding, is exempt: it can
    never be waiting for a GLM token reset."""
    return not model or model in GLM_MODELS


def is_quota_gated(doc):
    return is_quota_gated_model((doc or {}).get("model"))


provider_for = _registry.provider_for
record_provider = _registry.record_provider
engine_for = _registry.engine_for


# Named-project registry: data, not code (2026-12-02). The live
# registry is the "projects" map on the queue config doc in
# CouchDB, the same doc the daemon reads; callers pass it in.
# DEFAULT_PROJECTS (defined once in the daemon's model_registry)
# is only the seed the doc is populated from when it has none.
DEFAULT_PROJECTS = _registry.DEFAULT_PROJECTS
mint_project_id = _registry.mint_project_id
validate_project_name = _registry.validate_project_name
build_project_entry = _registry.build_project_entry
register_project = _registry.register_project
backfill_release_targets = _registry.backfill_release_targets


def ensure_projects(cfg):
    """The config doc's project registry, seeding the doc dict
    from DEFAULT_PROJECTS when it has none and backfilling the
    release fields onto android-* entries that lack them
    (2026-12-24, the same rule the daemon's load applies).
    Returns the registry; the caller persists the doc when it
    seeds or backfills on a write path."""
    if not (cfg or {}).get("projects"):
        cfg["projects"] = copy.deepcopy(DEFAULT_PROJECTS)
    backfill_release_targets(cfg.get("projects"))
    return cfg["projects"]


def ensure_default_model(cfg):
    """The config doc's default model, seeding the doc dict from
    DEFAULT_MODEL_SEED when it has none. Returns the effective
    value; config_default_model raises ValueError on a stored
    value that is not a registry model, so a bad setting fails
    loudly instead of being silently ignored. The caller persists
    the doc when it seeds on a write path."""
    if not (cfg or {}).get("default_model"):
        cfg["default_model"] = DEFAULT_MODEL_SEED
    return config_default_model(cfg)


def project_names(projects):
    """Project names in a registry map, in registry order."""
    return list((projects or {}).keys())


def project_name_for(doc, projects=None):
    registry = projects or {}
    doc = doc or {}
    name = doc.get("project") or doc.get("project_name")
    if name in registry:
        return name
    pid = (doc.get("project_id") or "").removeprefix("mcp:")
    for entry in registry.values():
        if pid and entry["project_id"].removeprefix("mcp:") == pid:
            return entry["name"]
        if doc.get("project_path") == entry["project_path"]:
            return entry["name"]
    return name or "unknown"


def build_enqueue_record(sessions, *, title, brief, branch_slug,
                         env="host-a", project=None, scopes=None,
                         owning_chat_id=None, model=None,
                         urgent=False, parked=False, exclusive=False,
                         enablement=None, projects=None,
                         default_model=None, backend=None,
                         android_build_hosts=None):
    """A new queued session record for the enqueue form, or raise
    ValueError. Same rules as the daemon CLI's builder: the
    duplicate branch-slug guard is per project, and the record
    stores the project's resolved values. The project is resolved
    against `projects`, the config doc's registry map.

    Android build capability (2026-12-23): the same rule the
    daemon's builder enforces — Android work pinned to a host
    outside the deployment's android_build_hosts (the config doc's
    list, passed in by the caller) is refused here, before
    anything is written. An absent list fails open: no fleet
    knowledge, no refusal.
    """
    import uuid
    from datetime import datetime, timezone
    refusal = android_env_refusal(env, project, scopes,
                                  supported_hosts=android_build_hosts)
    if refusal:
        raise ValueError(refusal)
    registry = projects or {}
    entry = registry.get(
        project or (next(iter(registry)) if registry else None))
    if entry is None:
        raise ValueError(f"unknown project: {project!r} (known: "
                         + ", ".join(sorted(registry)) + ")")
    if model:
        model = resolve_model(model)
        model_defaulted = False
    elif default_model is not None:
        # The caller read the queue config doc: its default_model
        # is the default for a model-less enqueue (an enqueue with
        # no model field at all stamps the config default). A
        # stored value that is not a registry model raises loudly.
        model = config_default_model({"default_model": default_model})
        model_defaulted = True
    else:
        model = MUSE_MODEL
        model_defaulted = True
    # Model is the only input: an unknown model, or one whose
    # derived provider is disabled for (env, project), is refused
    # here, before anything is written.
    validate_model(model, env, entry["name"], enablement)
    engine = engine_for(model)
    if backend is not None and backend not in ("t3", "paseo"):
        raise ValueError(f"unknown backend: {backend!r} "
                         "(known: t3, paseo)")
    if engine == "muse-native":
        if backend is not None:
            raise ValueError("muse-native sessions have no backend")
        backend = None
    else:
        backend = backend or "paseo"
        if backend == "paseo":
            # Same enqueue-time mapping check as the daemon's
            # builder: an unmappable model can never run there.
            paseo_provider_model(model)
    for s in sessions:
        if s.get("state") in ("closed", "cancelled"):
            continue
        if s.get("branch_slug") == branch_slug and \
                project_name_for(s, registry) == entry["name"]:
            raise ValueError(
                f"an open entry already has branch slug "
                f"{branch_slug!r} in project {entry['name']}: "
                f"{s.get('_id')}")
    queued_positions = [s.get("position", 0) for s in sessions
                        if s.get("state") == QUEUED]
    if urgent:
        position = (min(queued_positions) - 10) if queued_positions else 10
    else:
        position = (max(queued_positions) + 10) if queued_positions else 10
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "_id": "sess-" + uuid.uuid4().hex[:12],
        "type": "session",
        "title": title,
        "brief": brief,
        "env": env,
        "project": entry["name"],
        "project_name": entry["name"],
        "project_id": entry["project_id"],
        "project_path": entry["project_path"],
        "repo_path": entry["project_path"],
        "branch_slug": branch_slug,
        "scopes": list(scopes or []),
        "owning_chat_id": owning_chat_id,
        "provider": record_provider(model, engine),
        "model": model,
        "model_defaulted": model_defaulted,
        "engine": engine,
        "origin": "chat",
        "backend": backend,
        "agent_id": None,
        "workspace_id": None,
        "state": QUEUED,
        "paused": False,
        "parked": bool(parked),
        "position": position,
        "external": False,
        "thread_id": None,
        "thread_status": None,
        "thread_settled": False,
        "created_at": stamp,
        "updated_at": stamp,
        "launched_at": None,
        "finished_at": None,
        "finishes": [],
        "wake_sent": False,
        "launch_attempts": 0,
        "quota_blocked": False,
        "quota_reset_at": None,
        "resume_requested": False,
        "start_requested": bool(urgent),
        "exclusive": bool(exclusive),
        "fail_reason": None,
    }


# "Open in Paseo" links point at the Paseo web app
# (app.paseo.sh), whose browser client reaches the host daemon
# through Paseo's relay — so the link works from machines off the
# tailnet (the a phone). Each host daemon publishes a stable
# serverId (`paseo daemon status`); the web app's route for one
# agent on one host is /h/<serverId>/agent/<agentId>. The
# host→serverId map comes from PASEO_SERVER_IDS (plain config in
# the host service config: "host=srv_x,host2=srv_y" — serverIds are public
# identifiers, carried by every pairing link, not credentials).
# Comma-separated on purpose: a systemd Environment= item splits
# on spaces, so a space-separated value silently truncates at the
# first host.
# The link itself must never carry a pairing offer, daemon
# password, or any other secret: pairing is a one-time,
# browser-side step.
PASEO_WEB_URL = _os.environ.get("PASEO_WEB_URL", "https://app.paseo.sh")


def _parse_paseo_server_ids(value):
    """"host=srv_x,host2=srv_y" (commas or whitespace) → dict."""
    return dict(pair.split("=", 1) for pair in
                (value or "").replace(",", " ").split()
                if "=" in pair)


PASEO_SERVER_IDS = _parse_paseo_server_ids(
    _os.environ.get("PASEO_SERVER_IDS", ""))


def paseo_web_url(env_name, agent_id):
    """Deep link to one agent on one host via the Paseo web app,
    or None when the host has no configured serverId or the
    record has no agent yet (nothing to land on)."""
    server_id = PASEO_SERVER_IDS.get(env_name or "")
    if server_id and agent_id:
        return (f"{PASEO_WEB_URL}/h/{server_id}/agent/{agent_id}")
    return None


def model_label(model):
    """Display label for a model id. A missing model is Muse
    (the default since 2026-11-25); an unknown id shows
    as itself."""
    model = model or MUSE_MODEL
    return MODELS.get(model, model)


def clean(doc, thread_taken=False, projects=None):
    """Shape a session doc for the UI.

    thread_taken: another session record claims the same thread
    from an open state (see display_status). projects: the config
    doc's project registry, for resolving the doc's project name.
    """
    """Shape a session doc for the UI."""
    finishes = doc.get("finishes") or []
    last_finish = finishes[-1] if finishes else None
    if last_finish is None and doc.get("finished_at"):
        # Records written before finish history existed.
        last_finish = {"at": doc["finished_at"],
                       "outcome": doc.get("state", "")}
    section, sublabel = display_status(doc, thread_taken=thread_taken)
    # Backend (Phase 2 of the T3->Paseo migration): records
    # written before the field existed are T3 records; a
    # muse-native record has no backend. The branch prefix
    # follows the backend (paseo/<slug> on Paseo, t3/<slug> on
    # T3). paseo_url is the Paseo web app deep link for the
    # record's agent on its host (see paseo_web_url): the
    # tailnet daemon endpoint it replaced is unreachable from
    # off-tailnet machines.
    if (doc.get("engine") or "pi") == "muse-native":
        backend = None
    else:
        backend = doc.get("backend") or "t3"
    branch_prefix = "paseo/" if backend == "paseo" else "t3/"
    paseo_url = None
    if backend == "paseo":
        paseo_url = paseo_web_url(doc.get("env"), doc.get("agent_id"))
    return {
        "id": doc.get("_id"),
        "title": doc.get("title", ""),
        "project": project_name_for(doc, projects),
        "project_id": doc.get("project_id"),
        "project_path": doc.get("project_path"),
        "env": doc.get("env", ""),
        "state": doc.get("state", ""),
        "origin": doc.get("origin") or "chat",
        "parked": bool(doc.get("parked")),
        "resume_requested": bool(doc.get("resume_requested")),
        "position": doc.get("position", 0),
        "branch": (branch_prefix + doc["branch_slug"])
                  if doc.get("branch_slug") else "",
        "scopes": doc.get("scopes", []),
        "thread_id": doc.get("thread_id"),
        "backend": backend,
        "agent_id": doc.get("agent_id"),
        "workspace_id": doc.get("workspace_id"),
        "paseo_url": paseo_url,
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
        "model": doc.get("model") or MUSE_MODEL,
        "model_label": model_label(doc.get("model")),
        "worktree_ready_at": doc.get("worktree_ready_at"),
        # Provider is derived from model + engine, never read
        # from the stored field: a native record shaped from a
        # stale stored "pi" must not display as a Pi session.
        "provider": record_provider(doc.get("model") or MUSE_MODEL,
                                    doc.get("engine") or "pi"),
        "start_requested": bool(doc.get("start_requested")),
        "exclusive": bool(doc.get("exclusive")),
        "engine": doc.get("engine") or "pi",
        "brief": doc.get("brief", ""),
        "worker_status": doc.get("worker_status"),
        "health": doc.get("health"),
        "launch_started_at": doc.get("launch_started_at"),
        "status_log": doc.get("status_log") or [],
        "review_rounds": doc.get("review_rounds", 0),
        "review_log": doc.get("review_log") or [],
        "review_packet": doc.get("review_packet"),
        "needs_input": doc.get("needs_input"),
        "input_history": doc.get("input_history") or [],
        "run_log": doc.get("run_log") or [],
        "escalated_at": doc.get("escalated_at"),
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
    """Whether a failed session's token-reset resume is pending.

    Gated on quota-gated (GLM) models only: a non-GLM session
    returns False no matter what its timestamps or quota fields
    say, so display_status falls through to finished/failed."""
    if not is_quota_gated(doc):
        return False
    import time
    if now_ts is None:
        now_ts = time.time()
    reset = _parse_iso(doc.get("quota_reset_at"))
    if reset is not None:
        return now_ts <= reset + RESUME_GRACE_SECS
    if doc.get("state") == "closed":
        # A closed record's wait must come from activity after
        # the close (a follow-up run failing on the wall; the
        # daemon mirrors it into updated_at). Activity at or
        # before the close is the failure the session was closed
        # with: a thin close that left quota_blocked set would
        # otherwise promote that history to a live wait (the
        # 2026-12-05 ghost, closed and switched to another
        # provider, showing as waiting an hour later). The
        # margin covers the close write itself and the daemon's
        # first mirror save landing just after closed_at.
        closed_ts = _parse_iso(doc.get("closed_at"))
        if closed_ts is not None:
            stamps = [t for t in (_parse_iso(doc.get("finished_at")),
                                  _parse_iso(doc.get("updated_at")))
                      if t is not None]
            if stamps and max(stamps) <= closed_ts + 600:
                return False
    if doc.get("external"):
        # External (discovered) records have no daemon-managed
        # resume waiting on a reset the queue never stored: the
        # daemon did not launch them and will not relaunch them.
        # A failed external record is waiting only when it is
        # actually quota-paused; the freshness window below must
        # not promote it to "waiting for token reset" merely
        # because its failure is recent (2026-11-30: three dead
        # project-a GLM attempts, threads settled and archived,
        # rendered under Running for hours on freshness alone).
        return doc.get("state") == "quota_paused"
    if doc.get("state") == "quota_paused" or doc.get("quota_blocked"):
        # The daemon is actively managing this wait and stores the
        # reset when it processes the record.
        return True
    # No stored reset and no daemon-managed wait: a fresh failure
    # may still be inside its resume window; an old one is dead.
    # Freshness is measured from the thread's latest activity,
    # not the record's original finish: a follow-up run after
    # the finish (the daemon mirrors it, bumping updated_at)
    # restarts the window. Measuring from finished_at alone
    # showed a quota failure on a follow-up run of a long-closed
    # record as finished/failed at once.
    stamps = [t for t in (_parse_iso(doc.get("finished_at")),
                          _parse_iso(doc.get("updated_at")))
              if t is not None]
    if stamps:
        return now_ts - max(stamps) <= FAILED_UNKNOWN_HOLD_SECS
    return False


def display_status(doc, now_ts=None, thread_taken=False):
    """The one status the web UI shows for a session.

    the owner's standard: the page is a superset of what T3 shows,
    plus the queue. A session has a single current status. Running
    covers both a session actively working and a session failed on
    the token wall waiting for the reset, because its work is not
    done and it will resume. Finished means the work is complete.
    A session whose thread is settled in T3 is not shown at all.

    thread_taken: another record shares this record's thread_id
    and is open (not closed or cancelled) — a follow-up round
    adopted the thread. The app computes it from the full session
    list; callers with one doc leave it False.

    A failed thread counts as waiting for the reset only while
    that resume is genuinely pending (see resume_pending); a dead
    failed thread shows in the Failed section, sublabel "failed",
    unless its record is already closed (a finished round).

    A closed record is an archived round, but it may still be the
    live thread's ONLY tracker: a chat follow-up can resume its
    session after the manager closed it, and until an open record
    adopts the thread the mirror on the closed record is the only
    truth about that work, so it shows running. Once the thread is
    taken, the mirror belongs to the successor: the closed round
    shows finished, with its own outcome (2026-11-21 pileup: four
    closed rounds showed running off one live thread). A pending
    token wait is decided before this rule either way.

    A closed record with no thread at all is hidden (2026-12-25):
    its closeout bookkeeping (thread_settled, failed_closeout_done)
    can never complete — there is no thread for the daemon to
    settle — so unfinished bookkeeping must not pin a closed record
    in a section. The same holds for a closed record whose thread
    is already settled, whatever its closeout flags say. Only a
    closed record that still owns a thread mirror shows as a
    finished round (or, sole tracker of a live thread, as running).

    Returns (section, sublabel): section is "queued", "running",
    "failed", "finished", or "hidden". A dead failed session
    shows under "failed" (not Finished) until the operator closes it
    (state becomes "closed", which shows as its finished round)
    or retries it (the retry closes the old record and enqueues
    a fresh copy). Nothing auto-hides a failed record.
    """
    state = doc.get("state")
    if state == QUEUED and doc.get("resume_requested"):
        # Resume already requested: the daemon resumes the
        # existing thread by follow-up. Not "Parked" again, and
        # no second Resume action (a repeat resume used to 409
        # in the app even though the first had taken effect).
        return ("queued", "Resuming")
    if doc.get("parked") and state == QUEUED:
        # Parked beats settled: the hand-parked Clock record's
        # thread was settled on purpose, and the record must
        # still show in the queue as Parked, not vanish.
        return ("queued", "Parked")
    if doc.get("thread_settled"):
        return ("hidden", "")
    if state == "cancelled":
        return ("hidden", "")
    if state == "closed" and not doc.get("thread_id"):
        # Closed with no thread: the closeout can never complete
        # (nothing to settle), so the round is done. The 2026-12-25
        # pileup: 151 Finished + 24 Reviewed records sat in their
        # sections only because failed_closeout_done was still
        # False, and re-closing them changed nothing visible.
        return ("hidden", "")
    if doc.get("engine") == "muse-native":
        # Native sessions have no T3 thread: the record state is
        # the whole truth. ready_for_review is finished work
        # waiting on the manager's mark-done, so it shows under
        # Finished with its own sublabel.
        if state == "launching" and doc.get("launch_failed"):
            # The worker never attached: parked in the queue
            # with a Resume action, labelled so it is not read
            # as a normal launch.
            return ("queued", "launch failed")
        if state == "launching":
            # The pre-attach state shows in the Running section
            # (2026-12-25, mirroring the daemon's queuelib): the
            # queued listing is built from state "queued", so a
            # launching record shown as "queued" here appeared
            # in NO listing at all, and an unattached launch was
            # invisible until its record was queried by id. The
            # sublabel keeps the state name, plus the health
            # reason the daemon persisted when one exists.
            reason = (doc.get("health") or {}).get("reason")
            if reason:
                return ("running", f"launching: {reason}")
            return ("running", "launching")
        if state == "queued":
            # No native gate exists (2026-12-26): the sublabel
            # says what the record waits on — never a target or
            # a queue position.
            if not doc.get("worktree_ready_at"):
                return ("queued", "preparing worktree")
            if doc.get("origin") == "daemon":
                return ("queued", "awaiting dispatch")
            return ("queued", "worktree ready")
        if state == "running":
            return ("running", "working")
        if state == "ready_for_review":
            return ("finished", "ready for review")
        if state == "finished":
            return ("finished", "")
        if state == "failed":
            return ("failed", "failed")
        if state == "closed":
            return ("finished", "")
        return ("hidden", "")
    if doc.get("backend") == "paseo":
        # Paseo sessions have no T3 thread: like native records,
        # the record state is the whole truth (the daemon mirrors
        # the agent's status onto it). Without this branch a
        # paseo record fell into the threadless fallback below
        # and finished/running paseo sessions showed as hidden.
        if state in ("queued", "launching"):
            return ("queued", "")
        if state == "running":
            return ("running", "working")
        if state == "quota_paused":
            if resume_pending(doc, now_ts):
                return ("running", "waiting for token reset")
            return ("failed", "failed")
        if state == "finished":
            return ("finished", "")
        if state == "failed":
            return ("failed", "failed")
        if state == "closed":
            return ("finished", "")
        return ("hidden", "")
    if not doc.get("thread_id"):
        if state in ("queued", "launching"):
            return ("queued", "")
        if state == "failed":
            return ("failed", "failed")
        if state == "quota_paused" and not resume_pending(doc, now_ts):
            return ("failed", "failed")
        return ("hidden", "")
    if state == "quota_paused":
        if resume_pending(doc, now_ts):
            return ("running", "waiting for token reset")
        return ("failed", "failed")
    ts = doc.get("thread_status")
    if ts == "failed":
        if resume_pending(doc, now_ts):
            return ("running", "waiting for token reset")
        if state == "closed":
            # Already closed/dismissed: its round is finished.
            return ("finished", "failed")
        return ("failed", "failed")
    if state == "closed" and thread_taken:
        failed = bool(doc.get("fail_reason")) or (
            (doc.get("finishes") or [{}])[-1].get("outcome")
            == "failed")
        return ("finished", "failed" if failed else "")
    if ts in THREAD_WORKING:
        return ("running", "working")
    if ts in THREAD_DONE:
        return ("finished", "")
    # No mirrored thread status: fall back to the record state.
    # A failed record here is failed, never "waiting for token
    # reset": with no mirrored failed thread there is no live
    # resume to wait for. The waiting verdict belongs to the
    # mirrored-failure branch above and to records actually
    # quota-paused (state quota_paused, or a stored
    # quota_reset_at on a mirrored failure).
    if state == "failed":
        return ("failed", "failed")
    if state == "running":
        return ("running", "working")
    return ("finished", "")


QUEUE_TZ = _os.environ.get("QUEUE_TZ", "UTC")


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


PARKABLE_STATES = ("running", "failed", "closed", "quota_paused",
                   QUEUED)


def can_park(doc):
    """Park brings a record back to queued + parked. Park is
    the only hold (pause was folded into it 2026-11-25).
    Running records park too; finished records do not (their
    work is done, there is nothing to park). A record already
    parked cannot park again."""
    return (doc.get("state") in PARKABLE_STATES
            and not doc.get("parked"))


def apply_park(doc):
    """The park transition, exactly the hand-applied edit of
    2026-11-25 on sess-677aeb4aa815. Thread, branch, scopes and
    history are untouched."""
    doc.update(state=QUEUED, paused=False, parked=True,
               resume_requested=False,
               quota_blocked=False, quota_reset_at=None)


def is_launch_failed(doc):
    """A native record whose worker never attached: the daemon's
    launch sweep left it in state launching with launch_failed
    set and parked. It holds no worker and no work, so resume
    and start return it to queued for a fresh dispatch. Mirrors
    the daemon's queuelib."""
    return (doc.get("engine") == "muse-native"
            and doc.get("state") == "launching"
            and bool(doc.get("launch_failed")))


def reset_launch_failed(doc):
    """The launch_failed -> queued transition shared by resume
    and start: plainly queued again, unparked, with the failure
    and every per-dispatch field cleared, so the daemon's next
    cycle dispatches it like a new record."""
    doc.update(state=QUEUED, parked=False, paused=False,
               launch_failed=False, fail_reason=None, health=None,
               native_wake_sent=False, launch_redispatches=0,
               dispatch_wake_id=None, dispatch_delivered_at=None,
               attached_at=None, resume_requested=False)


def can_resume(doc):
    # Resume is unpark. A record whose resume is already in
    # flight (resume_requested set, daemon has not run yet)
    # accepts a repeat resume as a no-op success, not a 409.
    # A launch-failed native record resumes to queued.
    if is_launch_failed(doc):
        return True
    return (doc.get("state") == QUEUED
            and (bool(doc.get("parked"))
                 or bool(doc.get("resume_requested"))))


def apply_resume(doc):
    """Unpark. With a live session handle (a T3 thread, or a
    Paseo agent on the paseo backend), the daemon resumes it by
    follow-up, signalled by resume_requested; without one the
    record simply returns to normal queue eligibility. A
    launch-failed native record returns to queued with
    launch_failed and fail_reason cleared, and the daemon
    dispatches it again."""
    if is_launch_failed(doc):
        reset_launch_failed(doc)
        # The daemon re-dispatches: the owning turn is gone
        # (that is why the record is being resumed by hand), so
        # the dispatch wake path owns the respawn.
        doc["origin"] = "daemon"
        return
    doc["parked"] = False
    doc["paused"] = False
    if doc.get("thread_id") or doc.get("agent_id"):
        doc["resume_requested"] = True


def can_cancel(doc):
    return doc.get("state") == QUEUED


def can_set_model(doc):
    return doc.get("state") == QUEUED


def can_start(doc):
    return doc.get("state") == QUEUED or is_launch_failed(doc)


def apply_start(doc):
    """Start now: one-shot start_requested. A launch-failed
    native record first returns to queued (reset_launch_failed),
    so the daemon can dispatch it."""
    if is_launch_failed(doc):
        reset_launch_failed(doc)
    doc["start_requested"] = True


def can_answer(doc):
    """An answer can be written only while a question is pending:
    needs_input carries one (the worker blocks on it)."""
    return bool((doc.get("needs_input") or {}).get("question"))


def apply_answer(doc, answer, answered_at=None):
    """Record the operator's answer to the pending question: the pair
    moves to input_history (newest last, so the detail history
    reads chronologically) and the pending state clears, which
    stops the app badging the session. The daemon wakes the
    owning chat once per answer (answer_wake_sent)."""
    from datetime import datetime, timezone
    pending = doc.get("needs_input") or {}
    entry = {
        "question": pending.get("question"),
        "at": pending.get("at"),
        "answer": answer,
        "answered_at": answered_at or datetime.now(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "answer_wake_sent": False,
    }
    history = doc.get("input_history") or []
    history.append(entry)
    doc["input_history"] = history
    doc["needs_input"] = None
    return entry


def can_review(doc, thread_taken=False):
    """The operator's reviewed layer: a manual mark on finished records
    only. Setting reviewed_at here does not itself change the
    record's lifecycle state; the daemon reads the mark on its
    next poll and closes a state-finished record (2026-11-28).
    """
    return display_status(doc, thread_taken=thread_taken)[0] \
        == "finished" and not doc.get("reviewed_at")


def can_unreview(doc):
    return bool(doc.get("reviewed_at"))


def can_close(doc, thread_taken=False):
    """Close is for records shown in the Failed, Finished, or
    Reviewed sections, plus one repair case: a record already
    closed by a thinner write whose thread closeout was never
    arranged (see closeout_unarranged) can be closed again, and
    the second close arranges the closeout the first one
    skipped.

    Reviewed is not a separate display section: it is the
    reviewed subset of the Finished section (reviewed_at set),
    and its records may still be in state finished or may
    already be in state closed from the reviewed close. Both
    remain closable while they are shown there, even when a
    closeout is already arranged or done: this close is the
    manager clear, and apply_close stamps thread_settled so
    the record leaves the section. A record whose thread is
    settled — or which has no thread at all — is hidden instead
    of shown (its closeout can never block it anywhere), so it
    is not closable again through the section rule. A thread
    already gone still closes: nothing here reads T3."""
    return (display_status(doc, thread_taken=thread_taken)[0]
            in ("failed", "finished") or closeout_unarranged(doc))


def closeout_unarranged(doc):
    """Whether a closed record's thread closeout was never
    arranged: it has a thread, and neither closeout flag exists
    on it. The closes that arrange the closeout (this module's
    apply_close, the daemon CLI close) set failed_closeout_done
    or reviewed_closeout_done in the same write, so a record
    with neither flag was closed by a thinner write (the
    wrapper CLI, a hand edit) and its thread settle was never
    arranged (sess-a9a9b87479c2, 2026-12-05)."""
    return (doc.get("state") == "closed"
            and bool(doc.get("thread_id"))
            and doc.get("failed_closeout_done") is None
            and doc.get("reviewed_closeout_done") is None)


def apply_close(doc):
    """The per-record close the Dev Queue Manager clear uses.

    Same lifecycle as the daemon CLI close verb (state closed plus
    closed_at; branches and worktrees are untouched), plus the
    settle semantics the manager asks for: thread_settled hides
    the record from every section at once, and
    failed_closeout_done=False tells the daemon to settle and
    archive the thread itself on its next poll (it retries until
    that lands; a thread already settled, archived, or gone
    counts as done)."""
    from datetime import datetime, timezone
    doc["state"] = "closed"
    if not doc.get("closed_at"):
        doc["closed_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    # The close ends any wait the record was in: a quota wait, a
    # pending resume, or a pending wake left on a closed record
    # reads as alive. Evidence of a genuinely new post-close wait
    # (a follow-up run failing on the wall) is stored fresh by
    # the daemon, never inherited from before the close.
    doc["quota_blocked"] = False
    doc["quota_reset_at"] = None
    doc["resume_requested"] = False
    doc["wake_sent"] = False
    doc["thread_settled"] = True
    doc["failed_closeout_done"] = False


def supersede_failed_duplicates(sessions, *, branch_slug,
                                project=None, projects=None):
    """Close every failed record holding `branch_slug` in
    `project` so an enqueue can reuse the slug (the retry of a
    failed record). The duplicate guard treats a failed record as
    open, so a retry used to reject against its own predecessor
    forever (sess-83221f6f454d, 2026-12-13: enqueue 400 while the
    failed original stayed open). The enqueue paths call this
    first and persist the closed docs in the same operation as
    the new record; the builder's guard then passes because the
    predecessor's state is "closed".

    A failed record is superseded only when it displays as
    failed: a quota wait still in progress displays under Running
    (waiting for token reset) and is left alone, as is any record
    whose display section is not failed. apply_close semantics:
    state closed, live flags cleared, thread_settled, closeout
    arranged. The finishes log is untouched, so the closed
    original keeps its history. Returns the closed docs.
    """
    registry = projects or {}
    entry = registry.get(
        project or (next(iter(registry)) if registry else None))
    target = entry["name"] if entry else project
    closed = []
    for s in sessions:
        if s.get("state") != "failed" \
                or s.get("branch_slug") != branch_slug:
            continue
        if target is not None and project_name_for(s, registry) != target:
            continue
        if display_status(s)[0] != "failed":
            continue
        apply_close(s)
        closed.append(s)
    return closed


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
