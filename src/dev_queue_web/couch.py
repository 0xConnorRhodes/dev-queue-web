"""CouchDB client for the dev session queue web package.

A thin wrapper over CouchDB's REST API, carrying exactly the surface
the blueprint uses (a session with credentials, the database URL
builder, _all_docs, get, and update). One deliberate rule: there are
no credential defaults here. The shared helper this was derived from
defaulted the user to the CouchDB admin, which let a test
authenticate to a production CouchDB as the admin. This client reads
its credentials from the environment the host provides and refuses
to construct without them:

- DEV_QUEUE_COUCH_URL (default: the local CouchDB address)
- DEV_QUEUE_COUCH_USER (required)
- DEV_QUEUE_COUCH_PASSWORD (required)

The production user is scoped: a database member of the queue
database only, never a server admin. The host passes the values
through its environment; see env.example for the shape.
"""

import os

import requests


def _get_url():
    return os.environ.get("DEV_QUEUE_COUCH_URL",
                          "http://127.0.0.1:5984").rstrip("/")


def _get_auth():
    user = os.environ.get("DEV_QUEUE_COUCH_USER")
    password = os.environ.get("DEV_QUEUE_COUCH_PASSWORD")
    if not user or password is None:
        raise RuntimeError(
            "DEV_QUEUE_COUCH_USER and DEV_QUEUE_COUCH_PASSWORD "
            "must be set in the environment; this package has no "
            "credential defaults")
    return (user, password)


class CouchDB:
    """Minimal CouchDB client with a familiar query/update interface."""

    def __init__(self, db_name, url=None, auth=None):
        self.db_name = db_name
        self.url = (url or _get_url()).rstrip("/")
        self.auth = auth or _get_auth()
        self.session = requests.Session()
        self.session.auth = self.auth

    def _db_url(self, path=""):
        return f"{self.url}/{self.db_name}/{path}".rstrip("/")

    def all_docs(self, limit=10000):
        resp = self.session.get(
            self._db_url("_all_docs"),
            params={"include_docs": "true", "limit": limit},
        )
        resp.raise_for_status()
        return [
            row["doc"]
            for row in resp.json()["rows"]
            if "doc" in row and not row["doc"].get("_id", "").startswith("_design")
        ]

    def get(self, doc_id):
        resp = self.session.get(self._db_url(doc_id))
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def update(self, doc):
        """Update an existing document (requires _id and _rev)."""
        resp = self.session.put(self._db_url(doc["_id"]), json=doc)
        resp.raise_for_status()
        result = resp.json()
        doc["_rev"] = result["rev"]
        return doc
