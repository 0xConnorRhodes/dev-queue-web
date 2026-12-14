import os

# The package refuses to construct without its viewer key; tests set
# a fake one before the blueprint module is imported, and keep the
# quota gauge unconfigured (its error path is tested explicitly).
os.environ["DEV_QUEUE_API_KEY"] = "test-api-key-for-testing"
os.environ.pop("ZAI_API_KEY", None)
os.environ.pop("ZAI_QUOTA_URL", None)


import copy

import pytest
from flask import Flask

from dev_queue_web import blueprint as app_module
from dev_queue_web import queuelib

def sess(_id, state="queued", position=10, parked=False, **kw):
    doc = {"_id": _id, "type": "session", "title": _id, "env": "host-b",
           "state": state, "position": position, "parked": parked,
           "branch_slug": _id, "scopes": [], "_rev": "1-x"}
    doc.update(kw)
    return doc


class FakeDB:
    def __init__(self, docs):
        self.docs = {d["_id"]: copy.deepcopy(d) for d in docs}

    def all_docs(self):
        return list(self.docs.values())

    def get(self, doc_id):
        doc = self.docs.get(doc_id)
        return copy.deepcopy(doc) if doc else None

    def update(self, doc):
        self.docs[doc["_id"]] = copy.deepcopy(doc)
        return doc


@pytest.fixture
def client(monkeypatch):
    docs = [
        {"_id": "config", "type": "config", "target": 3,
         "enabled": False, "_rev": "1-x",
         "projects": copy.deepcopy(queuelib.DEFAULT_PROJECTS)},
        sess("a", position=10),
        sess("b", position=20),
        sess("c", state="running", position=0, thread_id="t-c"),
        sess("d", state="finished", position=0, thread_id="t-d"),
    ]
    fake = FakeDB(docs)
    monkeypatch.setattr(app_module, "_db", lambda: fake)
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.register_blueprint(app_module.bp)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.fake = fake
        yield c


