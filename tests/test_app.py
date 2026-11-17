import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

os.environ["DEV_QUEUE_API_KEY"] = "test-api-key-for-testing"

import queuelib  # noqa: E402
import app as app_module  # noqa: E402


def sess(_id, state="queued", position=10, paused=False, **kw):
    doc = {"_id": _id, "type": "session", "title": _id, "env": "host-b",
           "state": state, "position": position, "paused": paused,
           "branch_slug": _id, "scopes": [], "_rev": "1-x"}
    doc.update(kw)
    return doc


# ------------------------------------------------------------ queuelib

def test_guards():
    assert queuelib.can_pause(sess("a"))
    assert not queuelib.can_pause(sess("a", paused=True))
    assert not queuelib.can_pause(sess("a", state="running"))
    assert queuelib.can_resume(sess("a", paused=True))
    assert queuelib.can_cancel(sess("a"))
    assert not queuelib.can_cancel(sess("a", state="running"))


def test_reorder_rewrites_positions():
    sessions = [sess("a", position=10), sess("b", position=20),
                sess("c", position=30)]
    changes = queuelib.apply_reorder(sessions, ["c", "a", "b"])
    assert changes == {"c": 10, "a": 20, "b": 30}


def test_move_swaps_neighbours():
    sessions = [sess("a", position=10), sess("b", position=20),
                sess("c", position=30)]
    changes = queuelib.move(sessions, "c", "up")
    assert changes == {"c": 20, "b": 30}
    assert queuelib.move(sessions, "a", "up") == {}


# ------------------------------------------------------------ API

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
         "enabled": False, "_rev": "1-x"},
        sess("a", position=10),
        sess("b", position=20, paused=True),
        sess("c", state="running", position=0, thread_id="t-c"),
        sess("d", state="finished", position=0, thread_id="t-d"),
    ]
    fake = FakeDB(docs)
    monkeypatch.setattr(app_module, "_db", lambda: fake)
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        c.fake = fake
        yield c


KEY = {"x-api-key": "test-api-key-for-testing"}


def test_state_requires_key(client):
    assert client.get("/api/state").status_code == 401


def test_state_shape(client):
    body = client.get("/api/state", headers=KEY).get_json()
    assert body["target"] == 3
    assert [s["id"] for s in body["queued"]] == ["a", "b"]
    assert [s["id"] for s in body["running"]] == ["c"]
    assert [s["id"] for s in body["finished"]] == ["d"]


def test_display_status_standard():
    # the owner's standard: one current status per session; a session
    # failed on the token wall is still running; settled is hidden.
    base = {"thread_id": "t", "state": "running"}
    assert queuelib.display_status(
        {**base, "thread_settled": True}) == ("hidden", "")
    assert queuelib.display_status(
        {"state": "cancelled", "thread_id": "t"}) == ("hidden", "")
    assert queuelib.display_status(
        {"state": "queued"}) == ("queued", "")
    assert queuelib.display_status(
        {**base, "thread_status": "failed"}) == (
            "running", "waiting for token reset")
    assert queuelib.display_status(
        {**base, "thread_status": "running"}) == ("running", "working")
    assert queuelib.display_status(
        {**base, "thread_status": "completed"}) == ("finished", "")
    # A closed record follows its thread: failed thread, still
    # running; completed thread, finished.
    assert queuelib.display_status(
        {"state": "closed", "thread_id": "t",
         "thread_status": "failed"}) == (
             "running", "waiting for token reset")
    assert queuelib.display_status(
        {"state": "closed", "thread_id": "t",
         "thread_status": "completed"}) == ("finished", "")
    assert queuelib.display_status(
        {"state": "quota_paused", "thread_id": "t",
         "thread_status": "failed"}) == (
             "running", "waiting for token reset")


def test_pause_resume_cancel(client):
    r = client.post("/api/sessions/a/pause", headers=KEY, json={})
    assert r.status_code == 200 and r.get_json()["paused"] is True
    r = client.post("/api/sessions/a/pause", headers=KEY, json={})
    assert r.status_code == 409
    r = client.post("/api/sessions/a/resume", headers=KEY, json={})
    assert r.status_code == 200 and r.get_json()["paused"] is False
    r = client.post("/api/sessions/c/cancel", headers=KEY, json={})
    assert r.status_code == 409  # running sessions are never cancelled
    r = client.post("/api/sessions/b/cancel", headers=KEY, json={})
    assert r.status_code == 200
    assert client.fake.docs["b"]["state"] == "cancelled"


def test_move_and_reorder(client):
    r = client.post("/api/sessions/b/move", headers=KEY,
                    json={"direction": "up"})
    assert r.status_code == 200
    body = client.get("/api/state", headers=KEY).get_json()
    assert [s["id"] for s in body["queued"]] == ["b", "a"]


def test_set_target(client):
    r = client.post("/api/config", headers=KEY, json={"target": 5})
    assert r.status_code == 200 and r.get_json()["target"] == 5
    r = client.post("/api/config", headers=KEY, json={"target": 99})
    assert r.status_code == 400


def test_state_failed_thread_shows_running(client):
    # A session whose thread failed on the token wall shows under
    # Running with the waiting-for-reset label, even after its
    # record was closed, until the thread settles.
    client.fake.docs["e"] = sess(
        "e", state="closed", position=0, thread_id="t-e",
        thread_status="failed", thread_settled=False)
    body = client.get("/api/state", headers=KEY).get_json()
    running = {s["id"]: s for s in body["running"]}
    assert running["e"]["display_label"] == "waiting for token reset"
    client.fake.docs["e"]["thread_settled"] = True
    body = client.get("/api/state", headers=KEY).get_json()
    assert all(s["id"] != "e" for s in body["running"])
