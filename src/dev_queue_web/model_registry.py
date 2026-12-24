"""Single model registry for the dev session queue.

The only place in the package that defines which models exist and
which provider instance (harness) serves each one. The model
is the only input anywhere: every create / set-model path stores
record_provider(model, engine), and a launcher derives the provider
from the record, never a stored provider field.

Provider is a harness concept: the Muse model runs natively
(engine muse-native) and has NO provider (None here). A Muse
record created for the Pi engine (the pi-muse-bridge era) is
the one exception, and record_provider resolves it from the
record's engine, never from the model alone.

Consumers: the queue daemon (it carries its own copy of this
registry) and queuelib in this package, which re-exports the names
so `import queuelib` callers keep working. Claude slugs are the
non-legacy entries in the claudeAgent harness's model manifest:
opus 5-5, sonnet 5-5, fable 5-2, haiku 5-5.
"""

import re
import secrets

ENGINE_PI = "pi"
ENGINE_NATIVE = "muse-native"

GLM_MODEL = "zai/glm-5.3-flash"
GLM_MODELS = {"zai/glm-5.3-flash", "zai/glm-5.3", "zai/glm-5.4"}
MUSE_MODEL = "muse/muse-coding"
CLAUDE_AGENT = "claudeAgent"
PI = "pi"

# Ordered registry: (model, label, provider). The Muse entry's
# provider is None: it runs natively, on no T3 harness.
MODEL_OPTIONS = [
    (MUSE_MODEL, "Muse", None),
    (GLM_MODEL, "GLM-5.3-Flash", PI),
    ("zai/glm-5.3", "GLM-5.3", PI),
    ("zai/glm-5.4", "GLM-5.4", PI),
    ("claude-opus-5-5", "Claude Opus 5.5", CLAUDE_AGENT),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5", CLAUDE_AGENT),
    ("claude-fable-5-2", "Claude Fable 5.2", CLAUDE_AGENT),
    ("claude-haiku-5-5", "Claude Haiku 5.5", CLAUDE_AGENT),
]
MODELS = {m: label for m, label, _ in MODEL_OPTIONS}
MODEL_PROVIDERS = {m: prov for m, _, prov in MODEL_OPTIONS}
CLAUDE_MODELS = {m for m, _, p in MODEL_OPTIONS if p == CLAUDE_AGENT}

# The words the operator uses for each model. Callers pass the
# word through unchanged; resolution to the canonical slug happens
# here, in code, never by judgment at enqueue time. Matching is
# case-insensitive and treats hyphens, underscores and spaces as
# equivalent, and also accepts the squashed form, so "glm-5.4",
# "GLM 5.4" and "glm54" all land on the same model. Full slugs
# are always accepted as themselves.
MODEL_ALIASES = {
    MUSE_MODEL: ["muse", "muse coding", "muse code"],
    GLM_MODEL: ["glm 5.3 flash", "glm flash", "flash"],
    "zai/glm-5.3": ["glm 5.3"],
    "zai/glm-5.4": ["glm 5.4"],
    "claude-opus-5-5": ["opus", "opus 5.5", "claude opus"],
    "claude-sonnet-5-5": ["sonnet", "sonnet 5.5", "claude sonnet"],
    "claude-fable-5-2": ["fable", "fable 5.2", "claude fable"],
    "claude-haiku-5-5": ["haiku", "haiku 5.5", "claude haiku"],
}


def _word_key(word):
    return " ".join(
        (word or "").lower().replace("-", " ").replace("_", " ").split())


def _build_word_index():
    index = {}
    for model, _label, _prov in MODEL_OPTIONS:
        index[_word_key(model)] = model
        index[_word_key(model.split("/")[-1])] = model
        for alias in MODEL_ALIASES.get(model, []):
            index[_word_key(alias)] = model
            index[_squash(_word_key(alias))] = model
    return index


def _squash(key):
    return key.replace(" ", "").replace(".", "")


_MODEL_WORDS = _build_word_index()


def accepted_words():
    """Every spoken word that resolves to a model, sorted."""
    return sorted({a for aliases in MODEL_ALIASES.values()
                   for a in aliases})


def resolve_model(word):
    """Resolve a model word (a spoken alias or a full slug) to
    its canonical slug. Raises ValueError naming the accepted
    words for anything unrecognized."""
    if word in MODELS:
        return word
    key = _word_key(word)
    model = _MODEL_WORDS.get(key) or _MODEL_WORDS.get(_squash(key))
    if model is None:
        raise ValueError("unknown model " + repr(word)
                         + "; accepted words: "
                         + ", ".join(accepted_words())
                         + " (or a full model slug)")
    return model


def engine_for(model):
    """Session engine a NEW record for this model is created with.
    The Muse model is worked natively (no harness session, since
    2026-12-02); every other model launches on Pi (or the
    claudeAgent harness) as before. Records already written keep
    the engine they were created with: a muse record created as a
    Pi session still finishes on Pi."""
    return ENGINE_NATIVE if model == MUSE_MODEL else ENGINE_PI


def provider_for(model):
    """Provider instance serving a model, or None for the Muse
    model: Muse runs natively (engine muse-native) and no harness
    serves it. Unknown or missing models resolve to pi,
    the historical default: the read path derives a provider for
    records that have none, and old records must keep displaying
    and launching. Create paths reject unknown models before this
    is ever consulted for storage. Per-record resolution (a
    Pi-engine Muse record launches on pi) is record_provider."""
    if model in MODEL_PROVIDERS:
        return MODEL_PROVIDERS[model]
    return PI


def paseo_provider_model(model):
    """(provider, model) for launching this registry model on a
    Paseo daemon. Paseo's Pi provider serves the GLM models under
    their registry slugs unchanged (verified against
    `paseo provider models pi`, 2026-12-11); Paseo's Claude Code
    provider ("claude") serves the claudeAgent models under the
    same slugs (`paseo provider models claude`). The Muse model
    has no Paseo mapping: muse-native records never launch on a
    backend. Raises ValueError for anything else."""
    if model in GLM_MODELS:
        return ("pi", model)
    if model in CLAUDE_MODELS:
        return ("claude", model)
    raise ValueError(f"no Paseo provider mapping for model {model!r}")


def record_provider(model, engine):
    """Provider instance serving a RECORD, from its model and
    engine together. A muse-native record has no provider, full
    stop, whatever a stale stored field says. A Muse record on
    the pi engine (pi-muse-bridge era; a missing engine means pi)
    launches on the pi instance. Every other model defers to
    provider_for."""
    if engine == ENGINE_NATIVE:
        return None
    if model == MUSE_MODEL:
        return PI
    return provider_for(model)


# The value the queue config doc's default_model field is seeded
# with when it has none: the default in force when the setting
# moved into the config doc. A seed only, never a second live
# source: once the doc carries a value, the doc wins.
DEFAULT_MODEL_SEED = GLM_MODEL


# Hosts that support Android dev-session builds. In a deployment
# the build-capable hosts are data: the queue config doc's
# android_build_hosts list, seeded by the daemon from its own
# authoritative capability set, so this sanitized copy names no
# hosts and defaults to empty. An empty set fails the check open
# (no refusal) until the deployment provides the list.
ANDROID_BUILD_HOSTS = frozenset()


def packet_e2e_apps_for_scopes(scopes):
    """Android apps a record's scopes put under the e2e gate.

    An app is named by an apps/android/<app> scope (the app
    itself) or a scripts/android-e2e/<app> scope (its suite).
    Shared folders under apps/android (learnings) are not apps.
    Lives here so the Android-work classification below and every
    copy of it parses scopes one way."""
    apps = set()
    for scope in scopes or []:
        parts = [p for p in str(scope).split("/") if p]
        if len(parts) >= 3 and parts[:2] == ["apps", "android"]:
            apps.add(parts[2])
        elif len(parts) >= 3 and parts[:2] == ["scripts",
                                              "android-e2e"]:
            apps.add(parts[2])
    return sorted(a for a in apps if a != "learnings")


def work_is_android(project, scopes):
    """True when a piece of queue work is Android app work: its
    project names an Android repo (the Android repos are named
    android-*) or its scopes name an app under apps/android/ or
    an e2e suite under scripts/android-e2e/."""
    if project and str(project).startswith("android-"):
        return True
    return bool(packet_e2e_apps_for_scopes(scopes))


def android_env_refusal(env, project, scopes, supported_hosts=None):
    """The refusal for Android work pinned to a host without the
    Android build capability, or None when the placement is fine.
    supported_hosts is the deployment's list (the queue config
    doc's android_build_hosts, seeded by the daemon); None falls
    back to this module's set, which is empty here, so the check
    fails open until the deployment provides the list."""
    if not work_is_android(project, scopes):
        return None
    # None means "use this module's set"; an explicit empty list
    # means the deployment named no Android hosts at all, so the
    # caller has no fleet knowledge and the check fails open.
    hosts = (ANDROID_BUILD_HOSTS if supported_hosts is None
             else frozenset(supported_hosts))
    if not hosts:
        return None
    if env in hosts:
        return None
    return (f"Android builds are not supported on env {env!r}: "
            "Android dev sessions run on "
            + ", ".join(sorted(hosts))
            + " only; enqueue pinned to a supported host instead")


def validate_default_model(model):
    """Canonical slug for a value proposed as the config default
    model. Accepts the same words and slugs as resolve_model;
    raises ValueError naming the accepted words for anything the
    registry does not know. Provider enablement is NOT checked
    here: the default is global, and each enqueue validates the
    resolved model against its own (env, project) as before."""
    return resolve_model(model)


def config_default_model(cfg):
    """The queue's default model, from the config doc.

    Absent (or empty) on the doc: the seed value. Present but not
    a registry model: ValueError. A stored default must fail
    loudly, never fall back silently, or the operator's setting could
    be quietly ignored."""
    stored = (cfg or {}).get("default_model")
    if not stored:
        return DEFAULT_MODEL_SEED
    if stored not in MODELS:
        raise ValueError("config default_model must be one of: "
                         + ", ".join(sorted(MODELS))
                         + f"; got {stored!r}")
    return stored


def models_payload():
    return [{"model": m, "label": label, "provider": prov,
             "engine": engine_for(m),
             "aliases": MODEL_ALIASES.get(m, [])}
            for m, label, prov in MODEL_OPTIONS]


# Provider enablement per (env, project). Stored on the queue
# config doc as provider_enablement: {"<env>:<project>": [providers]},
# which overrides these seeded defaults per key. The seeds below
# are synthetic examples showing the shape: an install replaces
# them on the config doc, and the doc wins over the seed wherever
# both exist.
DEFAULT_PROVIDER_ENABLEMENT = {
    "host-a:example-project": [PI, CLAUDE_AGENT],
    "host-a:project-b": [PI, CLAUDE_AGENT],
    "host-b:example-project": [PI],
    "host-c:example-project": [PI],
}


def _enablement_table(enablement=None):
    table = {k: list(v) for k, v in DEFAULT_PROVIDER_ENABLEMENT.items()}
    if enablement:
        for key, providers in enablement.items():
            table[key] = list(providers)
    return table


def provider_enabled(env, project, provider, enablement=None):
    table = _enablement_table(enablement)
    key = f"{env}:{project}"
    if key in table:
        return provider in table[key]
    # No seeded or stored entry: pi is the generic instance every
    # host has served historically; anything else is not assumed.
    return provider == PI


def disabled_reason(env, project, provider):
    return (f"provider {provider} is disabled for env {env} "
            f"project {project}")


def validate_model(model, env, project, enablement=None):
    """Raise ValueError for an unknown model (naming the valid
    models) or a model whose derived provider is disabled for
    (env, project) (naming provider, env and project)."""
    if model not in MODELS:
        raise ValueError("model must be one of: "
                         + ", ".join(sorted(MODELS))
                         + f"; got {model!r}")
    provider = provider_for(model)
    if provider is None:
        # Native model: no T3 provider exists for it, so provider
        # enablement neither applies nor may reject it.
        return None
    if not provider_enabled(env, project, provider, enablement):
        raise ValueError(disabled_reason(env, project, provider))
    return provider


def is_provider_disabled_error(error_text, provider=None):
    """Whether a launch error says a provider instance is disabled."""
    text = (error_text or "").lower()
    if "disabled" not in text:
        return False
    if provider and provider.lower() not in text and "provider" not in text and "instance" not in text:
        return False
    return "provider" in text or "instance" in text or (provider and provider.lower() in text)


def disable_provider(enablement, env, project, provider):
    """A copy of the enablement table (seeded defaults merged with
    any stored overrides) with provider removed for (env, project)."""
    table = _enablement_table(enablement)
    key = f"{env}:{project}"
    current = table.get(key)
    if current is None:
        current = [PI, CLAUDE_AGENT]
    table[key] = [p for p in current if p != provider]
    return table


# Named-project registry seed (2026-12-02). The live registry is
# data, not code: it lives on the queue config doc in CouchDB as
# "projects". The daemon seeds the doc from its own copy of this
# constant when it has none and afterwards reads only the doc; the
# web app resolves projects from the same doc. Each entry carries
# the values stamped onto a session record at enqueue time: the
# project id used by the launch harness (some installs prefix it
# with "mcp:") and the repo path. The entries below are synthetic
# examples showing the shape; a fresh install replaces them on the
# config doc.
DEFAULT_PROJECTS = {
    "example-project": {
        "name": "example-project",
        "project_id": "00000000-0000-0000-0000-000000000001",
        "project_path": "/srv/work/example-project",
    },
    "project-a": {
        "name": "project-a",
        "project_id": "mcp:00000000-0000-0000-0000-000000000003",
        "project_path": "/srv/work/project-a",
    },
    "project-b": {
        "name": "project-b",
        "project_id": "mcp:00000000-0000-0000-0000-000000000002",
        "project_path": "/srv/work/project-b",
    },
}

# Enqueue-time project registration (2026-12-15). A caller
# enqueueing the first session for a repo the queue has never
# seen registers the project as part of the same enqueue, so new
# external work enters the queue directly instead of needing a
# registration-only session first. Registration is data: it lands
# in the live registry (the config doc's projects map) through
# register_project. Registry entries are permanent: there is no
# deregistration path. (This package's DEFAULT_PROJECTS above is
# a synthetic seed for a fresh install; the daemon's registry
# carries the real entries, hecatoncheires included.)

_PROJECT_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def mint_project_id():
    """A new project id in the form recent projects carry
    (movie-player-web, android-podcasts): prj_ plus 16 hex
    characters."""
    return "prj_" + secrets.token_hex(8)


def validate_project_name(name):
    """A project name is a single lowercase kebab-case word:
    lowercase letters, digits and single hyphens, no leading or
    trailing hyphen. Raises ValueError otherwise."""
    if not name or not _PROJECT_NAME_RE.match(name):
        raise ValueError(
            f"invalid project name {name!r}: a project name is "
            "lowercase kebab-case (a-z, 0-9, single hyphens)")
    return name


def build_project_entry(name, project_path, remote_url=None):
    """A registry entry with the same shape as the seeded
    projects: name, a freshly minted project_id, the repo path on
    the session host, and the git remote URL when the caller
    supplied one (the daemon clones from it when the path does
    not exist on the host yet). A project named android-* is a
    standalone Android app repo: its entry carries release_target
    (its own name), so registering the project registers it as a
    releasable app (2026-12-24, mirroring the daemon's
    model_registry)."""
    validate_project_name(name)
    if not project_path or not project_path.startswith("/"):
        raise ValueError(
            f"invalid project path {project_path!r}: a project "
            "path is the absolute path of the repo on the host")
    entry = {"name": name,
             "project_id": mint_project_id(),
             "project_path": project_path}
    if name.startswith("android-"):
        entry["release_target"] = name
    if remote_url:
        entry["remote_url"] = remote_url
    return entry


def backfill_release_targets(registry):
    """Stamp release_target onto every android-* entry that lacks
    it (mutates the map). Returns True when anything changed.
    Same rule as the daemon's model_registry (2026-12-24): the
    release fields backfill mechanically for android-* entries on
    the first load that knows them."""
    changed = False
    for name, entry in (registry or {}).items():
        if name.startswith("android-") \
                and isinstance(entry, dict) \
                and not entry.get("release_target"):
            entry["release_target"] = name
            changed = True
    return changed


def register_project(registry, name, project_path, remote_url=None):
    """Register a project in a registry map (mutates the map).
    Returns (entry, changed).

    A name that is already registered with the SAME path is a
    no-op (changed False, the existing entry returned untouched).
    A name registered with a DIFFERENT path raises ValueError:
    one name never silently moves to another repo. Anything else
    is validated and added with a freshly minted project_id."""
    validate_project_name(name)
    existing = (registry or {}).get(name)
    if existing is not None:
        if existing.get("project_path") != project_path:
            raise ValueError(
                f"project {name!r} is already registered with "
                f"path {existing.get('project_path')!r}; cannot "
                f"re-register it with {project_path!r}")
        return existing, False
    entry = build_project_entry(name, project_path, remote_url)
    registry[name] = entry
    return entry, True
