# SPDX-License-Identifier: GPL-3.0-or-later
"""The Kobo storefront scaffold is inert unless an operator enables it.

The scaffold (``cps/kobo_store.py``, design in ``docs/kobo-store-opds.md``)
answers storefront calls with empty placeholders. These drive the real Kobo
blueprint behind ``requires_kobo_auth`` (``kobo_pairing_world``) and the
production hook ``cps.main.register_blueprints``.
"""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

import cps
from tests.unit.test_application_factory import _stub_real_bootstrap

from .kobo_pairing_world import HEADERS, kobo_app  # noqa: F401

pytestmark = pytest.mark.unit

ENV = "CWNG_KOBO_STORE_CATALOG_STUB"
ACK = "I_UNDERSTAND_THESE_STORE_RESPONSES_ARE_UNVERIFIED"
BASE = "/kobo/reader-token"

# Calls Nickel queues with a library sync, and CWNG's own sync routes. The
# scaffold must never take any of them, however it is enabled.
NOT_SCAFFOLD_ROUTES = [
    ("/v1/initialization", "GET", "kobo.HandleInitRequest"),
    ("/v1/library/sync", "GET", "kobo.HandleSyncRequest"),
    ("/v1/library/some-uuid/metadata", "GET", "kobo.HandleMetadataRequest"),
    ("/v1/library/some-uuid/state", "PUT", "kobo.HandleStateRequest"),
    ("/v1/library/some-uuid", "DELETE", "kobo.HandleBookDeletionRequest"),
    ("/v1/library/some-uuid/preview", "POST", "kobo.HandleUnimplementedRequest"),
    ("/v1/library/tags", "POST", "kobo.HandleTagCreate"),
    ("/v1/user/profile", "GET", "kobo.HandleStoreCallBeforeSync"),
    ("/v1/deals", "GET", "kobo.HandleStoreCallBeforeSync"),
    ("/v1/assets", "GET", "kobo.HandleStoreCallBeforeSync"),
    ("/v1/products/some-id/nextread", "GET", "kobo.HandleStoreCallBeforeSync"),
    ("/v1/products/books/subscriptions", "GET", "kobo.HandleStoreCallBeforeSync"),
    ("/v1/user/loyalty/benefits", "GET", "kobo.handle_benefits"),
    ("/v1/analytics/gettests", "POST", "kobo.handle_getests"),
    ("/v1/analytics/event", "POST", "kobo.HandleUserRequest"),
    ("/v1/affiliate", "GET", "kobo.HandleProductsRequest"),
    ("/v1/auth/device", "POST", "kobo.HandleAuthRequest"),
    ("/v1/user/add-device", "POST", "kobo.HandleAuthRequest"),
    ("/v1/products/some-uuid/rating/3", "PUT", "kobo.HandleRatingRequest"),
]


def _route_surface(app):
    return sorted(
        (rule.rule, rule.endpoint, tuple(sorted(rule.methods)))
        for rule in app.url_map.iter_rules()
    )


def _scaffold_first_app(kobo_app, monkeypatch):
    """A second app over the same reader, with the scaffold offered before kobo."""
    from cps import kobo_store
    from cps.cw_login import LoginManager
    from cps.usermanagement import load_user

    # flask-limiter is not initialised in this world, for the kobo blueprint
    # either (kobo_pairing_world stubs kobo_auth.limiter the same way).
    monkeypatch.setattr(
        kobo_store, "limiter",
        SimpleNamespace(limit=lambda *_args, **_kwargs: (lambda _blueprint: None)),
    )
    monkeypatch.setattr(kobo_store, "_rate_limit_registered", False)
    monkeypatch.setenv(ENV, ACK)
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="synthetic-session-secret")
    LoginManager(app).user_loader(load_user)
    assert kobo_store.register_if_enabled(app) is True
    app.register_blueprint(kobo_app.kobo.kobo)
    return app


# The gate


def test_the_gate_is_off_by_default(monkeypatch):
    from cps import kobo_store

    monkeypatch.delenv(ENV, raising=False)

    assert kobo_store.enabled() is False


@pytest.mark.parametrize("value", [
    "", "0", "1", "true", "TRUE", "yes", "on",
    ACK.lower(), ACK.upper() + " ", " " + ACK, ACK[:-1],
])
def test_an_ordinary_boolean_or_a_near_miss_does_not_enable_it(monkeypatch, value):
    from cps import kobo_store

    monkeypatch.setenv(ENV, value)

    assert kobo_store.enabled() is False


def test_the_acknowledgement_enables_it_only_while_the_store_proxy_is_off():
    from cps import kobo_store

    proxy_off = SimpleNamespace(config_kobo_proxy=False)
    proxy_on = SimpleNamespace(config_kobo_proxy=True)

    assert kobo_store.enabled({ENV: ACK}, proxy_off) is True
    # With the proxy on the device is given the real store; refuse to shadow it.
    assert kobo_store.enabled({ENV: ACK}, proxy_on) is False
    assert kobo_store.enabled({}, proxy_off) is False


# Inert while off


def test_nothing_is_registered_while_the_gate_is_off(kobo_app, monkeypatch):
    from cps import kobo_store

    monkeypatch.delenv(ENV, raising=False)
    app = kobo_app.app
    before = _route_surface(app)

    assert kobo_store.register_if_enabled(app) is False

    assert _route_surface(app) == before
    assert "kobo_store" not in app.blueprints
    assert not [name for name in app.view_functions if name.startswith("kobo_store.")]


def test_while_off_the_device_still_gets_todays_answers(kobo_app, monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    kobo_store = __import__("cps.kobo_store", fromlist=["register_if_enabled"])
    kobo_store.register_if_enabled(kobo_app.app)
    client = kobo_app.app.test_client()

    for path in ("/v1/products/featured/", "/v1/categories", "/v1/products/some-id/prices",
                 "/v1/user/wishlist", "/v1/user/recommendations"):
        response = client.get(BASE + path, headers=HEADERS)

        # Every storefront call is answered 200 `{}`, whatever its real shape.
        assert response.status_code == 200, path
        assert response.get_json() == {}, path
    adapter = kobo_app.app.url_map.bind("localhost")
    assert adapter.match(BASE + "/v1/products/some-id/prices", method="GET")[0] == (
        "kobo.HandleProductsRequest")


def test_an_acknowledged_scaffold_is_still_refused_while_the_proxy_is_on(kobo_app, monkeypatch):
    from cps import kobo_store

    monkeypatch.setenv(ENV, ACK)
    monkeypatch.setattr(kobo_app.kobo.config, "config_kobo_proxy", True, raising=False)
    app = kobo_app.app
    before = _route_surface(app)

    assert kobo_store.register_if_enabled(app) is False

    assert _route_surface(app) == before


# Enabled


def test_when_enabled_the_scaffold_outranks_the_storefront_handlers(kobo_app, monkeypatch):
    from cps import kobo_store

    app = _scaffold_first_app(kobo_app, monkeypatch)
    plain, scaffolded = kobo_app.app.url_map.bind("localhost"), app.url_map.bind("localhost")
    for stub in kobo_store.STORE_STUBS:
        path = re.sub(r"<[^/]+>", "some-id", stub.rule)
        path = path.replace("some-id>/access", "some-id/access")  # no-op; keeps ids simple
        url = BASE + re.sub(r"(<[^/]*>)", "some-id", stub.rule)

        assert scaffolded.match(url, method="GET")[0] == "kobo_store." + stub.endpoint, url
        # The same request on today's surface is answered by cps/kobo.py.
        assert plain.match(url, method="GET")[0].startswith("kobo."), url
        assert scaffolded.match(url, method="GET")[0] != plain.match(url, method="GET")[0]


def test_the_enabled_answers_are_empty_placeholders(kobo_app, monkeypatch):
    app = _scaffold_first_app(kobo_app, monkeypatch)
    client = app.test_client()

    assert client.get(BASE + "/v1/products/some-id/prices", headers=HEADERS).get_json() == {"Items": []}
    assert client.get(BASE + "/v1/user/wishlist", headers=HEADERS).get_json() == {"Items": []}
    assert client.get(BASE + "/v1/user/recommendations", headers=HEADERS).get_json() == []
    assert client.get(BASE + "/v1/products/books/some-id", headers=HEADERS).get_json() == {}
    assert client.get(BASE + "/v1/categories", headers=HEADERS).get_json() == {}
    assert client.get(BASE + "/v1/library/search?query=x", headers=HEADERS).get_json() == {}


def test_no_stub_can_carry_library_data():
    """The scaffold is placeholders only: nothing here can answer with a book."""
    from cps import kobo_store

    assert [stub.payload for stub in kobo_store.STORE_STUBS
            if stub.payload not in ({}, [], {"Items": []})] == []
    assert sorted({stub.endpoint for stub in kobo_store.STORE_STUBS}) == sorted(
        stub.endpoint for stub in kobo_store.STORE_STUBS)
    assert len({stub.rule for stub in kobo_store.STORE_STUBS}) == len(kobo_store.STORE_STUBS)


@pytest.mark.parametrize("path, method, endpoint", NOT_SCAFFOLD_ROUTES)
def test_the_scaffold_never_takes_a_sync_or_bootstrap_route(
        kobo_app, monkeypatch, path, method, endpoint):
    app = _scaffold_first_app(kobo_app, monkeypatch)

    assert app.url_map.bind("localhost").match(BASE + path, method=method)[0] == endpoint


def test_the_scaffold_answers_only_the_reader_behind_the_token(kobo_app, monkeypatch):
    app = _scaffold_first_app(kobo_app, monkeypatch)
    client = app.test_client()

    unknown = client.get("/kobo/not-a-token/v1/products/featured/", headers=HEADERS)
    assert unknown.status_code == 401

    known = client.get(BASE + "/v1/products/featured/", headers=HEADERS)
    assert known.status_code == 200


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_enabling_never_turns_an_answered_request_into_a_method_error(kobo_app, monkeypatch, method):
    # `/v1/categories/<id>/products` is GET-only in cps/kobo.py; every other
    # method falls through to the generic store fallback and is answered.
    plain = kobo_app.app.test_client().open(
        BASE + "/v1/categories/some-id/products", method=method, headers=HEADERS)
    scaffolded = _scaffold_first_app(kobo_app, monkeypatch).test_client().open(
        BASE + "/v1/categories/some-id/products", method=method, headers=HEADERS)

    assert plain.status_code == 200
    assert scaffolded.status_code == 200
    assert scaffolded.get_json() == {}


# The production hook


def _production_app(monkeypatch):
    services, _, _, _ = _stub_real_bootstrap(monkeypatch)
    from cps import kobo as kobo_module

    monkeypatch.setattr(kobo_module, "get_kobo_activated", lambda: True)
    return cps.create_app(cps.config, services)


def test_the_production_hook_adds_nothing_while_off(monkeypatch):
    from cps.main import register_blueprints

    monkeypatch.delenv(ENV, raising=False)
    app = _production_app(monkeypatch)
    register_blueprints(app)

    assert "kobo_store" not in app.blueprints
    assert not [name for name in app.view_functions if name.startswith("kobo_store.")]
    assert "kobo" in app.blueprints


def test_the_production_hook_registers_the_scaffold_right_before_kobo(monkeypatch):
    from cps.main import register_blueprints

    monkeypatch.setenv(ENV, ACK)
    monkeypatch.setattr(cps.config, "config_kobo_proxy", False, raising=False)
    app = _production_app(monkeypatch)
    register_blueprints(app)

    registered = list(app.blueprints)
    assert registered.index("kobo_store") + 1 == registered.index("kobo")
    assert app.url_map.bind("localhost").match(
        "/kobo/tok/v1/products/featured/", method="GET")[0] == "kobo_store.featured_lists"
    assert app.url_map.bind("localhost").match(
        "/kobo/tok/v1/initialization", method="GET")[0] == "kobo.HandleInitRequest"


def test_the_production_hook_honours_the_proxy_refusal(monkeypatch):
    from cps.main import register_blueprints

    monkeypatch.setenv(ENV, ACK)
    monkeypatch.setattr(cps.config, "config_kobo_proxy", True, raising=False)
    app = _production_app(monkeypatch)
    register_blueprints(app)

    assert "kobo_store" not in app.blueprints


def test_the_production_hook_gates_on_the_scaffold_s_own_variable_name():
    """cps/main.py names the variable before importing, so the two must agree."""
    from cps import kobo_store

    source = Path(kobo_store.__file__).with_name("main.py").read_text(encoding="utf-8")

    assert re.search(r'os\.environ\.get\("%s"\)' % re.escape(kobo_store.ENABLE_ENV), source)
