"""The site through the proxy in the application shell's menu registry.

nginx runs in a container of its own, so the entry is an address, the
server name and the HTTP host port the product configured, and not an
endpoint, and it opens in a new tab. An address has no screen whose roles it
could take, so the entry names its role, and only administrators see it.
The transition hook keeps what it drew for its last minor: localhost on the
host port, for every account the signed-in sidebar is drawn for.
"""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_login import LoginManager, login_user

from splent_framework.nav.menu_registry import clear_menus, get_menu_items, menu
from splent_io.splent_feature_nginx import init_feature
from splent_io.splent_feature_nginx.config import inject_config
from splent_io.splent_feature_nginx.hooks import nginx_sidebar_link


class _Account(SimpleNamespace):
    is_authenticated = True
    is_anonymous = False

    @property
    def is_active(self):
        return self.active

    def get_id(self):
        return str(self.id)


ADMIN = _Account(id=1, role="admin", active=True)
REFUSED = [
    _Account(id=2, role="user", active=True),
    _Account(id=3, role="staff", active=True),
    _Account(id=4, role="admin", active=False),
    None,
]
REFUSED_IDS = ["user", "staff", "inactive admin", "anonymous"]


def _app(monkeypatch, **env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    app = Flask(__name__)
    app.config.update(SECRET_KEY="test", TESTING=True)
    LoginManager(app).user_loader(lambda account_id: None)
    inject_config(app)
    init_feature(app)
    return app


def _entry():
    (item,) = [item for item in get_menu_items() if item.key == "nginx"]
    return item


@pytest.fixture(autouse=True)
def _clean_menus():
    clear_menus()
    yield
    clear_menus()


@pytest.fixture
def app(monkeypatch):
    return _app(monkeypatch, NGINX_SERVER_NAME="localhost", NGINX_HTTP_HOST_PORT="92")


@contextmanager
def serving(app, account):
    with app.test_request_context("/"):
        if account is not None:
            login_user(account, force=True)
        yield


def test_the_entry_points_at_the_configured_port(app):
    item = _entry()

    assert item.href == "http://localhost:92"
    assert item.endpoint is None
    assert item.section == "admin"
    assert item.icon == "globe"
    assert item.roles == ("admin",)
    assert item.external is True


def test_the_entry_names_the_configured_server(monkeypatch):
    _app(monkeypatch, NGINX_SERVER_NAME="hub.example.org", NGINX_HTTP_HOST_PORT="80")

    assert _entry().href == "http://hub.example.org"


@pytest.mark.parametrize(
    "server_name, host",
    [
        ("hub.example.org www.hub.example.org", "hub.example.org"),
        ("*.example.org hub.example.org", "hub.example.org"),
        (".example.org", "example.org"),
        ("~^www\\d+\\.example\\.org$", "localhost"),
        ("_", "localhost"),
        ("", "localhost"),
    ],
)
def test_the_entry_takes_the_first_server_name_that_is_a_host(
    monkeypatch, server_name, host
):
    _app(monkeypatch, NGINX_SERVER_NAME=server_name, NGINX_HTTP_HOST_PORT="8080")

    assert _entry().href == f"http://{host}:8080"


def test_an_administrator_sees_it(app):
    with serving(app, ADMIN):
        (entry,) = menu("admin")
        assert entry["key"] == "nginx"
        assert entry["external"] is True


@pytest.mark.parametrize("account", REFUSED, ids=REFUSED_IDS)
def test_nobody_else_sees_it(app, account):
    with serving(app, account):
        assert menu("admin") == []


def test_the_transition_hook_draws_the_link_it_drew_before(monkeypatch):
    app = _app(
        monkeypatch, NGINX_SERVER_NAME="hub.example.org", NGINX_HTTP_HOST_PORT="92"
    )

    with serving(app, REFUSED[0]):
        assert 'href="http://localhost:92"' in nginx_sidebar_link()
