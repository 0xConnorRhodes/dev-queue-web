# Dev session queue web

A web dashboard for a dev session queue backed by CouchDB: the queue
in its single order plus running and finished sessions, with
reorder, park, resume, cancel, set-model, answer, review and close,
enqueue, the queue's config targets, and a GLM token gauge. The page
is a control surface only: it writes queue records and never
launches or stops a session; the queue daemon is the only actor.

It ships as a Flask blueprint package for a shared web-tools host:
the host calls `dev_queue_web.register(app, url_prefix)` and serves
the tool at that prefix behind its own SSO. The browser never sees
CouchDB; all database access is server-side, and every API route
requires the dedicated viewer key the page embeds (never a master
server key).

## Configuration

Everything site-specific comes from the environment the host
provides; the package has no built-in addresses, users, credentials,
or paths, and it refuses to construct without its required
configuration. `env.example` shows the shape:

- `DEV_QUEUE_API_KEY` (required): the viewer key. API routes check
  the `x-api-key` header against it; the index page embeds it so the
  browser can call the API.
- `DEV_QUEUE_COUCH_USER`, `DEV_QUEUE_COUCH_PASSWORD` (required):
  CouchDB credentials. Use a scoped user that is a member of the
  queue database only, never a server admin.
- `DEV_QUEUE_COUCH_URL` (optional, default the local CouchDB
  address).
- `DEV_QUEUE_DB` (optional, default `dev-session-queue`).
- `QUEUE_TZ` (optional, default UTC): the IANA timezone the token
  reset times render in.
- `ZAI_API_KEY` (optional): the key for Z.ai's quota monitor, used
  server-side only for the GLM token gauge; the browser sees the
  percentage, never the key.
- `ZAI_QUOTA_URL` (optional, default Z.ai's quota monitor endpoint).
- `PASEO_WEB_URL` (optional, default `https://app.paseo.sh`):
  base URL for "open in Paseo" deep links.
- `PASEO_SERVER_IDS` (optional): `host=serverId` map (comma- or
  space-separated) used to build those deep links. ServerIds are
  public identifiers (`paseo daemon status`), never credentials;
  the link never carries a pairing offer or daemon secret.

The queue's data lives in three places on the config document
(`config` in the queue database), all edited on the document, not in
code:

- `projects`: the named-project registry the enqueue form and record
  display resolve against (name, project id, repo path per entry).
  A fresh install seeds the document from `DEFAULT_PROJECTS` in
  `model_registry.py`, which ships synthetic examples only.
- `envs`: the host names the enqueue form offers. The form renders
  whatever this list carries, or a text input when it is empty.
- `provider_enablement` and `default_model`: per (env, project)
  provider enablement and the queue-wide default model, seeded from
  the same registry module and overridden on the document.

## Tests

Hermetic: a fake CouchDB, stubbed quota fetches, no real service.
`scripts/bin/run-checks` runs the suite plus the pre-push gate.
