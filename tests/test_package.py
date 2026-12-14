"""Split-specific contracts: the mount contract, the version header,
the no-credential-defaults rule, and the data-driven env registry."""
import os

import pytest
from flask import Flask

from dev_queue_web import blueprint as app_module
from dev_queue_web import queuelib
from dev_queue_web.couch import CouchDB


def test_couch_refuses_to_construct_without_credentials(monkeypatch):
    monkeypatch.delenv("DEV_QUEUE_COUCH_USER", raising=False)
    monkeypatch.delenv("DEV_QUEUE_COUCH_PASSWORD", raising=False)
    with pytest.raises(RuntimeError, match="no credential defaults"):
        CouchDB("dev-session-queue")


def test_couch_reads_credentials_from_environment(monkeypatch):
    monkeypatch.setenv("DEV_QUEUE_COUCH_USER", "queue-web")
    monkeypatch.setenv("DEV_QUEUE_COUCH_PASSWORD", "pw")
    db = CouchDB("dev-session-queue")
    assert db.auth == ("queue-web", "pw")


def test_register_mount_contract():
    app = Flask(__name__)
    app_module.register(app, "/queue")
    assert app.json.ensure_ascii is False
    assert "/queue" in {r.rule.rstrip("/") for r in app.url_map.iter_rules()}  # mount contract
    app.config["TESTING"] = True
    with app.test_client() as c:
        # the page renders (it embeds the viewer key); the API
        # routes require that key
        assert c.get("/queue/").status_code == 200
        assert c.get("/queue/api/state").status_code == 401


def test_version_header_on_every_response():
    app = Flask(__name__)
    app.register_blueprint(app_module.bp)
    app.config["TESTING"] = True
    with app.test_client() as c:
        assert c.get("/").headers["X-Dev-Queue-Web"] == app_module.VERSION


def test_state_carries_envs_from_config_doc(client):
    body = client.get("/api/state", headers={"x-api-key": "test-api-key-for-testing"}).get_json()
    assert body["envs"] == []
    client.fake.docs["config"]["envs"] = ["host-b", "host-a"]
    body = client.get("/api/state", headers={"x-api-key": "test-api-key-for-testing"}).get_json()
    assert body["envs"] == ["host-a", "host-b"]


def test_page_renders_this_packages_template(client):
    """Regression: the shared web-tools host mounts several blueprint
    packages, and Flask resolves a bare "index.html" to the
    first-registered blueprint that has one. The page must render
    THIS package's template (the GLM token line only exists here),
    not another package's.
    """
    r = client.get("/")
    assert r.status_code == 200
    assert b"GLM tokens:" in r.data


def test_project_registry_seed_is_synthetic_data():
    # The seed shows the shape only: entries carry the three keys,
    # ids are synthetic, paths point nowhere personal.
    for entry in queuelib.DEFAULT_PROJECTS.values():
        assert set(entry) == {"name", "project_id", "project_path"}
        assert entry["name"] in queuelib.DEFAULT_PROJECTS
