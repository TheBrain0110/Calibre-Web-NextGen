# -*- coding: utf-8 -*-
# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2018-2026 Calibre-Web contributors
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Operator-gated scaffold for answering Kobo storefront calls from CWNG.

Design and evidence live in ``docs/kobo-store-opds.md``. This module is the
inert skeleton that document proposes: it proves where a storefront catalogue
would plug in, and nothing more.

Inert unless an operator enables it
-----------------------------------
``register_if_enabled`` is the only function the application calls. It returns
``False`` without touching the app unless both of these hold:

* the environment variable ``CWNG_KOBO_STORE_CATALOG_STUB`` holds the exact
  acknowledgement string, and
* "Proxy unknown requests to Kobo Store" (``config_kobo_proxy``) is off.

With the proxy on, the device is being given the real store, and this scaffold
would silently replace real answers with empty ones. That combination is
refused rather than resolved.

Nothing here edits ``cps/kobo.py`` or its store path. When enabled, the
scaffold is registered *before* the ``kobo`` blueprint because Werkzeug gives
an exact rule tie to the rule registered first. That is how it comes to answer
the storefront paths which ``cps/kobo.py`` otherwise answers with ``{}``.

What the answers are worth
--------------------------
Every answer is an empty placeholder. Only three shapes were observed from the
real store, and that by a third party (kobors, see the design document); the
rest return the same ``{}`` the device already receives with the proxy off.
No storefront response schema is published, so none of this is a contract.
The device's behaviour against these answers has not been observed.
"""

import os
from typing import Any, NamedTuple

from flask import Blueprint, jsonify
from flask_limiter.util import get_remote_address

from . import config, csrf, kobo_auth, limiter, logger
from .kobo_auth import requires_kobo_auth

log = logger.create()

ENABLE_ENV = "CWNG_KOBO_STORE_CATALOG_STUB"
# An exact, case-sensitive value, like the private capture gate: an ordinary
# boolean must not be able to turn this on by accident.
ENABLE_ACKNOWLEDGEMENT = "I_UNDERSTAND_THESE_STORE_RESPONSES_ARE_UNVERIFIED"

# The same methods the generic store fallback accepts, so enabling the scaffold
# never turns a request that was answered into a 405.
STUB_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")

# Shape reported as captured from the real store by a third party.
OBSERVED = "observed"
# Unknown; the device already receives this answer with the proxy off.
UNVERIFIED = "unverified"


class StoreStub(NamedTuple):
    endpoint: str
    rule: str
    payload: Any
    shape: str


# Storefront browsing, search, detail and the per-product extras only. The
# calls Nickel queues with a library sync (profile, benefits, subscriptions,
# deals, assets, nextread, analytics, auth, initialization) are deliberately
# absent: cps/kobo.py and cps/main.py own those, see #2797/#2807.
STORE_STUBS = (
    # Nickel asks for the list with the trailing slash; cps/kobo.py carries the
    # same shape. A no-slash request falls through to its generic store route.
    StoreStub("featured_lists", "/v1/products/featured/", {}, UNVERIFIED),
    StoreStub("featured_list", "/v1/products/featured/<featured_list_id>", {}, UNVERIFIED),
    StoreStub("featured_for_kobo_plus", "/v1/products/featuredforkoboplus/", {}, UNVERIFIED),
    StoreStub("categories", "/v1/categories", {}, UNVERIFIED),
    StoreStub("category", "/v1/categories/<category_id>", {}, UNVERIFIED),
    StoreStub("category_products", "/v1/categories/<category_id>/products", {}, UNVERIFIED),
    StoreStub("category_featured_lists", "/v1/categories/<category_id>/featured", {}, UNVERIFIED),
    StoreStub("book", "/v1/products/books/<product_id>", {}, UNVERIFIED),
    StoreStub("content_access_book", "/v1/products/books/<product_id>/access", {}, UNVERIFIED),
    StoreStub("series", "/v1/products/books/series/<series_id>", {}, UNVERIFIED),
    StoreStub("external_book", "/v1/products/books/external/<ids>", {}, UNVERIFIED),
    StoreStub("products", "/v1/products", {}, UNVERIFIED),
    StoreStub("prices", "/v1/products/<product_ids>/prices", {"Items": []}, OBSERVED),
    StoreStub("reviews", "/v1/products/<product_id>/reviews", {}, UNVERIFIED),
    StoreStub("recommendations", "/v1/products/<product_id>/recommendations", {}, UNVERIFIED),
    StoreStub("related_items", "/v1/products/<product_id>/related", {}, UNVERIFIED),
    StoreStub("autocomplete", "/v1/products/autocomplete", {}, UNVERIFIED),
    StoreStub("library_search", "/v1/library/search", {}, UNVERIFIED),
    StoreStub("wishlist", "/v1/user/wishlist", {"Items": []}, OBSERVED),
    StoreStub("user_recommendations", "/v1/user/recommendations", [], OBSERVED),
    StoreStub("personalized_recommendations", "/v2/users/personalizedrecommendations", {}, UNVERIFIED),
)

kobo_store = Blueprint("kobo_store", __name__, url_prefix="/kobo/<auth_token>")
kobo_auth.register_url_value_preprocessor(kobo_store)

_rate_limit_registered = False


def _stub_view(payload):
    def storefront_stub(**_path_values):
        return jsonify(payload)

    return storefront_stub


for _stub in STORE_STUBS:
    kobo_store.add_url_rule(
        _stub.rule,
        endpoint=_stub.endpoint,
        # Authenticated from day one: a catalogue built from the library must
        # be scoped to the token's reader, and that invariant starts here.
        view_func=csrf.exempt(requires_kobo_auth(_stub_view(_stub.payload))),
        methods=list(STUB_METHODS),
    )


def enabled(environ=None, runtime_config=None):
    """True only for the exact acknowledgement, and only with the proxy off."""
    environ = os.environ if environ is None else environ
    if environ.get(ENABLE_ENV) != ENABLE_ACKNOWLEDGEMENT:
        return False
    if runtime_config is None:
        runtime_config = config
    return not bool(getattr(runtime_config, "config_kobo_proxy", False))


def register_if_enabled(app, environ=None, runtime_config=None):
    """Register the scaffold on ``app``. Returns whether it was registered.

    Call it before ``app.register_blueprint(kobo)``: the scaffold only
    outranks the existing storefront handlers by being registered first.
    """
    global _rate_limit_registered

    if not enabled(environ, runtime_config):
        return False

    kobo_auth.disable_failed_auth_redirect_for_blueprint(kobo_store)
    if not _rate_limit_registered:
        # The same budget the kobo blueprint is given in cps/main.py.
        limiter.limit("3/minute", key_func=get_remote_address)(kobo_store)
        _rate_limit_registered = True
    app.register_blueprint(kobo_store)
    log.info("Kobo storefront scaffold enabled: storefront calls are answered with "
             "unverified empty placeholders")
    return True
