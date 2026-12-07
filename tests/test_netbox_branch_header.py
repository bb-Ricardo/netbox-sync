# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
NetBox Branching support: a configured branch (schema ID, name or ID) is validated
against the branching plugin API at startup (it must exist and have status 'ready')
and its schema ID is then sent as 'X-NetBox-Branch' header on the shared NetBox
session (and therefore on every API request). The header only accepts the schema ID,
so name/ID are resolved first. The plugin's branches endpoint ignores '?schema_id=',
so a configured schema ID is matched client side against the full branch list.
"""
import pytest

from module.netbox.config import NetBoxConfig
from module.netbox.connection import NetBoxHandler

BRANCHES_URL = "https://netbox.example.com/api/plugins/branching/branches/"

READY_BRANCH = {"id": 7, "name": "my-feature-branch", "schema_id": "ab12cd34",
                "status": {"value": "ready", "label": "Ready"}}


class _Settings:
    def __init__(self, branch_schema_id=None, branch_name=None, branch_id=None, use_caching=True):
        self.api_token = "0123456789abcdef0123456789abcdef01234567"
        self.branch_schema_id = branch_schema_id
        self.branch_name = branch_name
        self.branch_id = branch_id
        self.use_caching = use_caching

    def __getattr__(self, name):  # any other setting create_session/setup_branch_header might look at
        return None


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, reason="OK"):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.reason = reason
        self.text = str(self._payload)

    def json(self):
        return self._payload


def _handler(settings):
    # skip __init__: it parses the config and talks to NetBox
    handler = object.__new__(NetBoxHandler)
    handler.settings = settings
    handler.url = "https://netbox.example.com/api/"
    handler.session = handler.create_session()
    return handler


def _list_response(branches, next_url=None):
    return _FakeResponse(payload={"count": len(branches), "next": next_url, "results": branches})


def test_no_branch_header_by_default():
    handler = _handler(_Settings())
    handler.setup_branch_header()
    assert "X-NetBox-Branch" not in handler.session.headers


def test_branch_schema_id_is_looked_up_client_side_and_sent_as_header():
    handler = _handler(_Settings(branch_schema_id="ab12cd34"))
    requested = []

    def _fake_get(url, params=None, **kwargs):
        requested.append({"url": url, "params": params,
                          "branch_header_sent": "X-NetBox-Branch" in handler.session.headers})
        return _list_response([READY_BRANCH])

    handler.session.get = _fake_get
    handler.setup_branch_header()

    # the branches endpoint ignores ?schema_id=, the list is queried and matched client side
    assert requested[0]["url"] == BRANCHES_URL
    assert "schema_id" not in (requested[0]["params"] or {})
    # the lookup must happen on the main schema, i.e. without any branch header set
    assert requested[0]["branch_header_sent"] is False
    assert handler.session.headers["X-NetBox-Branch"] == "ab12cd34"


def test_branch_schema_id_is_matched_on_a_later_page():
    handler = _handler(_Settings(branch_schema_id="ab12cd34"))
    calls = []

    def _fake_get(url, params=None, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            other = {"id": 1, "name": "other", "schema_id": "yyyyyyyy",
                     "status": {"value": "ready", "label": "Ready"}}
            return _list_response([other], next_url=f"{BRANCHES_URL}?page=2")
        return _list_response([READY_BRANCH])

    handler.session.get = _fake_get
    handler.setup_branch_header()

    assert len(calls) == 2  # pagination was followed
    assert handler.session.headers["X-NetBox-Branch"] == "ab12cd34"


def test_unknown_branch_schema_id_exits_without_setting_header():
    handler = _handler(_Settings(branch_schema_id="zzzzzzzz"))
    handler.session.get = lambda *a, **k: _list_response([READY_BRANCH])
    with pytest.raises(SystemExit):
        handler.setup_branch_header()
    assert "X-NetBox-Branch" not in handler.session.headers


@pytest.mark.parametrize("selector", [
    {"branch_schema_id": "ab12cd34"},
    {"branch_name": "my-feature-branch"},
    {"branch_id": 7},
])
def test_branch_which_is_not_ready_exits_without_setting_header(selector):
    merged_branch = dict(READY_BRANCH, status={"value": "merged", "label": "Merged"})
    handler = _handler(_Settings(**selector))
    if "branch_id" in selector:
        handler.session.get = lambda *a, **k: _FakeResponse(payload=merged_branch)
    else:
        handler.session.get = lambda *a, **k: _list_response([merged_branch])
    with pytest.raises(SystemExit):
        handler.setup_branch_header()
    assert "X-NetBox-Branch" not in handler.session.headers


def test_branch_name_is_resolved_to_schema_id():
    handler = _handler(_Settings(branch_name="my-feature-branch"))
    requested = {}

    def _fake_get(url, params=None, **kwargs):
        requested["url"] = url
        requested["params"] = params
        return _list_response([READY_BRANCH])

    handler.session.get = _fake_get
    handler.setup_branch_header()

    assert requested["url"] == BRANCHES_URL
    assert requested["params"] == {"name": "my-feature-branch"}
    assert handler.session.headers["X-NetBox-Branch"] == "ab12cd34"


def test_branch_id_is_resolved_to_schema_id():
    handler = _handler(_Settings(branch_id=7))
    requested = {}

    def _fake_get(url, params=None, **kwargs):
        requested["url"] = url
        return _FakeResponse(payload=READY_BRANCH)

    handler.session.get = _fake_get
    handler.setup_branch_header()

    assert requested["url"] == f"{BRANCHES_URL}7/"
    assert handler.session.headers["X-NetBox-Branch"] == "ab12cd34"


def test_unknown_branch_name_exits():
    handler = _handler(_Settings(branch_name="does-not-exist"))
    handler.session.get = lambda *a, **k: _list_response([])
    with pytest.raises(SystemExit):
        handler.setup_branch_header()


def test_missing_plugin_api_exits():
    handler = _handler(_Settings(branch_name="my-feature-branch"))
    handler.session.get = lambda *a, **k: _FakeResponse(status_code=404, reason="Not Found")
    with pytest.raises(SystemExit):
        handler.setup_branch_header()


def test_forbidden_plugin_api_exits():
    handler = _handler(_Settings(branch_id=7))
    handler.session.get = lambda *a, **k: _FakeResponse(status_code=403, reason="Forbidden")
    with pytest.raises(SystemExit):
        handler.setup_branch_header()


def test_unexpected_plugin_api_response_exits():
    handler = _handler(_Settings(branch_schema_id="ab12cd34"))
    handler.session.get = lambda *a, **k: _FakeResponse(status_code=500, reason="Server Error")
    with pytest.raises(SystemExit):
        handler.setup_branch_header()


def test_branch_data_without_schema_id_exits():
    handler = _handler(_Settings(branch_id=7))
    payload = {"id": 7, "name": "my-feature-branch", "status": {"value": "ready", "label": "Ready"}}
    handler.session.get = lambda *a, **k: _FakeResponse(payload=payload)
    with pytest.raises(SystemExit):
        handler.setup_branch_header()


def test_caching_is_disabled_when_a_branch_is_used():
    handler = _handler(_Settings(branch_schema_id="ab12cd34", use_caching=True))
    handler.session.get = lambda *a, **k: _list_response([READY_BRANCH])
    handler.setup_branch_header()
    assert handler.settings.use_caching is False


def test_branch_header_does_not_touch_other_headers():
    handler = _handler(_Settings(branch_schema_id="ab12cd34"))
    handler.session.get = lambda *a, **k: _list_response([READY_BRANCH])
    handler.setup_branch_header()
    assert handler.session.headers["Authorization"] == "Token 0123456789abcdef0123456789abcdef01234567"
    assert handler.session.headers["Content-Type"] == "application/json"


def _config_with(**values):
    config = NetBoxConfig()
    for key, value in values.items():
        config.get_option_by_name(key).set_value(value)
    config.validate_options()
    return config


def test_single_branch_option_is_valid():
    assert _config_with(branch_name="my-feature-branch")._parsing_failed is False


@pytest.mark.parametrize("values", [
    {"branch_schema_id": "td5smq0f", "branch_name": "my-feature-branch"},
    {"branch_schema_id": "td5smq0f", "branch_id": 7},
    {"branch_name": "my-feature-branch", "branch_id": 7},
    {"branch_schema_id": "td5smq0f", "branch_name": "my-feature-branch", "branch_id": 7},
])
def test_multiple_branch_options_are_rejected(values):
    assert _config_with(**values)._parsing_failed is True
