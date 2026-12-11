# do not pre-load
"""Presence and its deployment endpoint without a running docassemble webapp."""

import ast
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import islice
import json
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace

import pytest
from flask import Flask, jsonify, request, session
from flask_login import LoginManager, UserMixin, current_user, login_user
from ruamel.yaml import YAML

PACKAGE = Path(__file__).resolve().parents[1]
PREFIX = "da:session:uid:"
FILENAME = "docassemble.example:data/questions/intake.yml"


class RedisError(Exception):
    """Stand-in for redis.exceptions.RedisError in a webapp-free test run."""


class PresenceRedis:
    def __init__(self, keys=(), html=None, expired=()):
        self.keys = keys
        self.html = html or {}
        self.expired = set(expired)
        self.now = 1_800_000_000
        self.scan_count = 0
        self.cache = {}
        self.locked = False

    def get(self, key):
        entry = self.cache.get(key)
        return entry[0] if entry and self.now < entry[1] else None

    def set(self, key, value, *, ex, nx):
        assert self.locked and nx
        if self.get(key) is None:
            self.cache[key] = (value, self.now + ex)

    @contextmanager
    def lock(self, key, *, timeout, blocking_timeout):
        assert key.endswith(":lock") and 0 < blocking_timeout < timeout
        if self.locked:
            raise RedisError("another worker is scanning")
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def scan_iter(self, match, **kwargs):
        assert match == PREFIX + "*"
        self.scan_count += 1
        yield from self.keys

    def pipeline(self, transaction):
        return PresencePipeline(self)


class PresencePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.results = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def mget(self, keys):
        assert all(key.startswith("da:html:") for key in keys)
        self.results.append([self.redis.html.get(key) for key in keys])

    def exists(self, key):
        self.results.append(key not in self.redis.expired)

    def execute(self):
        return self.results


def load_function(filename, name, namespace):
    path = PACKAGE / filename
    tree = ast.parse(path.read_text(encoding="utf-8"))
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    exec(
        compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"),
        namespace,
    )


@pytest.fixture
def dashboard():
    module = ModuleType("docassemble.ALDashboard.aldashboard")
    module.__dict__.update(
        _presence_redis=PresenceRedis(),
        RedisError=RedisError,
        SQLAlchemyError=type("SQLAlchemyError", (Exception,), {}),
        re=re,
        islice=islice,
        json=json,
        timezone=timezone,
        Any=object,
        time=SimpleNamespace(time=lambda: module._presence_redis.now),
        _PRESENCE_SNAPSHOT_KEY="da:aldashboard:live-presence:v1",
        _PRESENCE_SNAPSHOT_TTL=30,
        get_config=lambda key, default: default,
        log=lambda message: None,
    )
    for name in ("live_presence", "browser_presence_snapshot"):
        load_function("aldashboard.py", name, module.__dict__)
    return module


@pytest.fixture
def saved_sessions(dashboard):
    sa = pytest.importorskip("sqlalchemy")
    from sqlalchemy.orm import Session

    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    userdict = sa.Table(
        "prefixed_userdict",
        metadata,
        sa.Column("key", sa.String),
        sa.Column("filename", sa.String),
        sa.Column("modtime", sa.DateTime),
    )
    metadata.create_all(engine)
    dashboard.__dict__.update(
        UserDict=userdict.c,
        select=sa.select,
        func=sa.func,
        tuple_=sa.tuple_,
        _get_db_session=lambda: Session(engine),
        SQLAlchemyError=sa.exc.SQLAlchemyError,
    )
    with engine.begin() as conn:
        yield lambda *rows: conn.execute(userdict.insert(), list(rows))
    engine.dispose()


def test_presence_deduplicates_live_sessions_and_reports_latest_save(
    dashboard, saved_sessions
):
    anonymous = f"{PREFIX}same-session:i:{FILENAME}:userid:t42"
    signed_in = f"{PREFIX}same-session:i:{FILENAME}:userid:5"
    other_file = "docassemble.example:data/questions/other:language.yml"
    other = f"{PREFIX}same-session:i:{other_file}:userid:5"
    dashboard._presence_redis = PresenceRedis(
        keys=[
            signed_in.encode(),
            anonymous.encode(),
            anonymous.encode(),  # SCAN can yield the same key twice.
            other.encode(),
            f"{PREFIX}dashboard:i:docassemble.ALDashboard:menu.yml:userid:5".encode(),
            f"{PREFIX}missing-user:i:{FILENAME}:userid:wrong".encode(),
            f"{PREFIX}expired:i:{FILENAME}:userid:t12".encode(),
            b"da:session:uid:\xff",
        ],
        html={
            anonymous.replace("da:session:", "da:html:", 1): json.dumps(
                {"browser_title": "Intake", "steps": 3, "body": "Private answers"}
            ).encode(),
            other.replace("da:session:", "da:html:", 1): b"{broken json",
        },
        expired=[f"{PREFIX}expired:i:{FILENAME}:userid:t12"],
    )
    saved_sessions(
        {
            "key": "same-session",
            "filename": FILENAME,
            "modtime": datetime(2026, 12, 6, 12),
        },
        {
            "key": "same-session",
            "filename": FILENAME,
            "modtime": datetime(2026, 12, 7, 13),
        },
        {
            "key": "same-session",
            "filename": "different.yml",
            "modtime": datetime(2026, 12, 7, 14),
        },
    )

    assert dashboard.live_presence() == [
        {
            "filename": FILENAME,
            "title": "Intake",
            "steps": 3,
            "last_saved": "2026-12-07T13:00:00+00:00",
        },
        {
            "filename": other_file,
            "title": other_file,
            "steps": None,
            "last_saved": None,
        },
    ]


@pytest.fixture
def activity_client(dashboard, monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-only"
    login_manager = LoginManager(app)

    class User(UserMixin):
        def __init__(self, role):
            self.id = role

        def has_role_or_permission(self, role):
            return self.id == role

    @login_manager.user_loader
    def load_user(role):
        return User(role)

    @app.get("/test-login/<role>")
    def login(role):
        login_user(User(role))
        return "", 204

    @app.after_request
    def core_session_guard(response):
        if request.endpoint and request.endpoint.startswith("api_"):
            session.modified = False
        return response

    key_records = {
        "admin": ("admin", {"permissions": []}),
        "developer": ("developer", {"permissions": []}),
        "scoped-permissions": ("admin", {"permissions": ["access_sessions"]}),
        "scoped-limits": ("admin", {"permissions": [], "limits": ["access_sessions"]}),
        "missing-record": ("admin", None),
    }

    def get_api_key():
        return request.headers.get("X-API-Key")

    def api_verify():
        key = get_api_key()
        if key == "redis-auth-down":
            raise RedisError("authentication backend unavailable")
        if key not in key_records:
            return False
        role, _ = key_records[key]
        # Simulate core verification not recognizing the stored scope field.
        login_user(User(role))
        return True

    def get_api_info(user_id, api_key):
        role, record = key_records[api_key]
        assert user_id == role
        return record

    monkeypatch.setitem(sys.modules, dashboard.__name__, dashboard)
    namespace = {
        "__package__": "docassemble.ALDashboard",
        "app": app,
        "csrf": SimpleNamespace(exempt=lambda function: function),
        "jsonify": jsonify,
        "api_verify": api_verify,
        "get_api_key": get_api_key,
        "get_api_info": get_api_info,
        "current_user": current_user,
        "RedisError": RedisError,
        "SQLAlchemyError": dashboard.SQLAlchemyError,
        "log": dashboard.log,
        "time": dashboard.time,
        "Any": object,
    }
    for name in (
        "_activity_response",
        "api_activity_json",
        "api_browser_activity_json",
    ):
        load_function("api_dashboard.py", name, namespace)
    return app.test_client()


def test_activity_json_returns_count_and_session_details(
    dashboard, saved_sessions, activity_client
):
    dashboard._presence_redis = PresenceRedis(
        keys=[f"{PREFIX}single:i:{FILENAME}:userid:t8".encode()]
    )
    response = activity_client.get("/al/activity", headers={"X-API-Key": "admin"})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json == {
        "count": 1,
        "sessions": [
            {"filename": FILENAME, "title": FILENAME, "steps": None, "last_saved": None}
        ],
    }


@pytest.mark.parametrize("interval", [0, 60000, 120000])
def test_activity_json_distinguishes_empty_from_unreliable_checkins(
    dashboard, activity_client, interval
):
    headers = {"X-API-Key": "admin"}
    empty = activity_client.get("/al/activity", headers=headers)
    assert empty.status_code == 200
    assert empty.json == {"count": 0, "sessions": []}

    dashboard.get_config = lambda key, default: str(interval)
    unreliable = activity_client.get("/al/activity", headers=headers)
    assert unreliable.status_code == 503
    assert "count" not in unreliable.json


@pytest.mark.parametrize("interval", [0, 120000])
def test_presence_reports_detected_sessions_despite_unreliable_default(
    dashboard, saved_sessions, interval
):
    dashboard.get_config = lambda key, default: interval
    dashboard._presence_redis = PresenceRedis(
        keys=[f"{PREFIX}one:i:{FILENAME}:userid:t8".encode()]
    )
    assert [row["filename"] for row in dashboard.live_presence()] == [FILENAME]


@pytest.mark.parametrize(
    "key", [None, "developer", "scoped-permissions", "scoped-limits", "missing-record"]
)
def test_activity_json_requires_unrestricted_admin_api_key(activity_client, key):
    headers = {"X-API-Key": key} if key else {}
    response = activity_client.get("/al/activity", headers=headers)
    assert response.status_code == 403
    assert "sessions" not in response.json


@pytest.mark.parametrize(
    "key, status", [("admin", 200), ("scoped-permissions", 403), ("developer", 403)]
)
def test_api_key_requests_do_not_create_or_replace_browser_login(
    activity_client, key, status
):
    headers = {"X-API-Key": key}
    api_response = activity_client.get("/al/activity", headers=headers)
    assert api_response.status_code == status
    assert not api_response.headers.getlist("Set-Cookie")
    assert activity_client.get("/al/browser/activity").status_code == 403

    activity_client.get("/test-login/advocate")
    api_response = activity_client.get("/al/activity", headers=headers)
    assert api_response.status_code == status
    assert not api_response.headers.getlist("Set-Cookie")
    with activity_client.session_transaction() as browser_session:
        assert browser_session["_user_id"] == "advocate"


def test_browser_activity_requires_admin_login_not_an_api_key(activity_client):
    assert (
        activity_client.get(
            "/al/browser/activity", headers={"X-API-Key": "admin"}
        ).status_code
        == 403
    )
    activity_client.get("/test-login/advocate")
    assert activity_client.get("/al/browser/activity").status_code == 403
    activity_client.get("/test-login/admin")
    # The deploy endpoint still requires a key with an interactive admin cookie.
    assert activity_client.get("/al/activity").status_code == 403
    response = activity_client.get("/al/browser/activity")
    assert response.status_code == 200
    assert response.json == {
        "count": 0,
        "sessions": [],
        "snapshot_at": 1_800_000_000,
        "snapshot_age_seconds": 0,
    }
    assert response.headers["Cache-Control"] == "no-store"


def test_browser_reuses_snapshot_until_expiry_but_deploy_check_scans(
    dashboard, activity_client
):
    backend = dashboard._presence_redis
    url = "/al/browser/activity"
    activity_client.get("/test-login/admin")
    first = activity_client.get(url).json
    assert backend.scan_count == 1

    backend.now += 29
    assert activity_client.get(url).json == dict(first, snapshot_age_seconds=29)
    assert backend.scan_count == 1
    deploy = activity_client.get("/al/activity", headers={"X-API-Key": "admin"})
    assert deploy.json == {"count": 0, "sessions": []}
    assert backend.scan_count == 2

    backend.now += 1
    assert activity_client.get(url).json == dict(first, snapshot_at=backend.now)
    assert backend.scan_count == 3


def test_browser_does_not_scan_during_another_workers_refresh(dashboard, activity_client):
    backend = dashboard._presence_redis
    backend.locked = True
    activity_client.get("/test-login/admin")
    response = activity_client.get("/al/browser/activity")
    assert response.status_code == 503
    assert "count" not in response.json
    assert backend.scan_count == 0


def test_activity_json_does_not_report_redis_outage_as_idle(dashboard, activity_client):
    class RedisDown(PresenceRedis):
        def scan_iter(self, match, **kwargs):
            raise RedisError("presence backend unavailable")

    dashboard._presence_redis = RedisDown()
    assert dashboard.live_presence() is None
    for key in ("admin", "redis-auth-down"):
        response = activity_client.get("/al/activity", headers={"X-API-Key": key})
        assert response.status_code == 503
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json == {"error": "Live interview presence is unavailable."}


def test_dashboard_links_to_activity_without_loading_the_reports():
    source = (PACKAGE / "data/questions/menu.yml").read_text(encoding="utf-8")
    blocks = list(YAML(typ="safe").load_all(source))
    buttons = next(
        b["data"] for b in blocks if b.get("variable name") == "dashboard_buttons"
    )
    button = next(b for b in buttons if b["name"] == "Interview activity")
    assert ":interview_activity.yml" in button["url"]
    assert set(button["privilege"]) == {"admin", "developer"}
    assert "get_recent_interview_start_rows" not in source
    assert "live_presence.js" not in source
    assert "data-live-presence" not in source


def test_activity_screen_shows_recent_starts_below_the_admin_live_panel():
    try:
        from docassemble_mako.template import Template  # type: ignore[import-untyped, import-not-found]
    except ModuleNotFoundError:
        from docassemble.base.mako.template import Template

    questions = PACKAGE / "data/questions"
    source = (questions / "interview_activity.yml").read_text(encoding="utf-8")
    blocks = list(YAML(typ="safe").load_all(source))
    assert any("nav.yml" in block.get("include", []) for block in blocks)
    nav = (questions / "nav.yml").read_text(encoding="utf-8")
    metadata = next(block["metadata"] for block in YAML(typ="safe").load_all(nav))
    assert set(metadata["required privileges"]) == {"admin", "developer"}
    assert any(
        b.get("features", {}).get("javascript") == "live_presence.js" for b in blocks
    )
    screen = next(block for block in blocks if block.get("id") == "interview activity")
    template = Template(screen["Subquestion"], strict_undefined=True)

    links = []

    def browse_url(action, **kwargs):
        links.append((action, kwargs))
        return "/interview?i=docassemble.ALDashboard:list_sessions.yml&action=encoded"

    def render(role, starts):
        # Only the historical counts are rendered on the server. Live rows
        # stay out of docassemble's API and observer markup.
        return template.render(
            user_has_privilege=lambda roles: role in roles,
            get_recent_interview_start_rows=lambda: starts,
            interview_url_action=browse_url,
        )

    developer = render("developer", [])
    assert "Live interviews" not in developer
    assert "No sessions started in the last 120 minutes" in developer
    assert "Recent interview starts are unavailable" in render("admin", None)

    row = {"filename": FILENAME, "title": "Test <Intake> [Example]", "users": 3}
    row.update({f"s_{minute}": 1 for minute in (1, 5, 10, 30, 60, 120)})
    page = render("admin", [row])
    assert "Loading live interview presence" in page
    assert page.index("Live interviews") < page.index("Recent interview starts")
    assert 'type="button"' in page and "Refresh" in page
    assert "<details" in page and "<tbody></tbody>" in page
    assert "Test &lt;Intake&gt; &#91;Example&#93;" in page
    starts = page[page.index('<section class="recent-starts') :]
    assert "table-responsive" not in starts and "<select" not in starts
    assert '<th scope="rowgroup" id="al-starts-interview-0" colspan="7"' in starts
    assert starts.count("<tr>") == 3  # Column headings, interview name, then counts.
    for minute in (1, 5, 10, 30, 60, 120):
        assert f'<th scope="col" id="al-starts-{minute}m"' in starts
        assert f'<td headers="al-starts-interview-0 al-starts-{minute}m"' in starts
    assert '<td headers="al-starts-interview-0 al-starts-users"' in starts
    assert links == [
        (
            "set_interview_to_browse",
            {
                "i": "docassemble.ALDashboard:list_sessions.yml",
                "reset": True,
                "filename": FILENAME,
            },
        )
    ]
