# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
The NetBox cache only asks NetBox for objects changed since the newest cached one. After the
NetBox database was restored from an older backup (or the cache belongs to another NetBox), the
objects NetBox returns are older than the cache, so a stale cached copy must not be used.
"""

import pickle
import types
from unittest.mock import Mock

import pytest

from module.netbox.connection import NetBoxHandler
from module.netbox.object_classes import NBCustomField, NBTag, NBVM

OLDER = "2026-11-12T08:00:00.000000Z"
NEWER = "2026-12-07T08:19:00.000000Z"


def tag(object_id, description, last_updated):
    return {"id": object_id, "name": f"tag{object_id}", "slug": f"tag{object_id}",
            "description": description, "last_updated": last_updated}


def make_handler(tmp_path, cached, netbox_objects, changed_since):
    """cached: objects in the cache file; netbox_objects: what NetBox holds now;
    changed_since: what NetBox returns for last_updated__gte"""
    handler = object.__new__(NetBoxHandler)
    handler.settings = types.SimpleNamespace(use_caching=True)
    handler.cache_directory = str(tmp_path)
    handler.testing_cache = False
    handler.resolved_dependencies = set()
    handler.inventory = types.SimpleNamespace(netbox_api_version="4.7", load_from_netbox=Mock())
    (tmp_path / "cached_version").write_text("4.7")
    with open(tmp_path / f"{NBTag.__name__}.cache", "wb") as cache_file:
        pickle.dump(cached, cache_file)

    def request(object_class, req_type="GET", data=None, params=None, nb_id=None):
        params = params or dict()
        if "last_updated__gte" in params:
            return {"results": changed_since}
        if params.get("brief"):
            fields = params.get("fields", "id").split(",")
            return {"results": [{k: v for k, v in x.items() if k in fields} for x in netbox_objects]}
        return {"results": netbox_objects}

    handler.request = Mock(side_effect=request)
    return handler


def loaded(handler):
    return {x["id"]: x for x in handler.inventory.load_from_netbox.call_args.args[1]}


def full_requests(handler):
    return [c for c in handler.request.call_args_list if not c.kwargs.get("params")]


def test_restored_database_replaces_newer_cached_objects(tmp_path):
    # the cache saw tag 1 changed to "offline"; the restored NetBox has the older "active"
    handler = make_handler(tmp_path, cached=[tag(1, "offline", NEWER)],
                           netbox_objects=[tag(1, "active", OLDER)], changed_since=[])
    handler.query_current_data([NBTag])
    assert loaded(handler)[1]["description"] == "active"


def test_object_missing_from_cache_is_not_dropped(tmp_path):
    # tag 2 exists in the restored NetBox, older than the cache, but is not in the cache
    handler = make_handler(tmp_path, cached=[tag(1, "a", NEWER)],
                           netbox_objects=[tag(1, "a", NEWER), tag(2, "b", OLDER)], changed_since=[tag(1, "a", NEWER)])
    handler.query_current_data([NBTag])
    assert set(loaded(handler)) == {1, 2}


@pytest.mark.parametrize("changed", [[], [tag(2, "changed", "2026-12-07T09:00:00.000000Z")]],
                         ids=["unchanged", "one-changed"])
def test_matching_cache_is_used_without_a_full_request(tmp_path, changed):
    netbox_objects = [tag(1, "a", OLDER), changed[0] if changed else tag(2, "b", NEWER)]
    handler = make_handler(tmp_path, cached=[tag(1, "a", OLDER), tag(2, "b", NEWER)],
                           netbox_objects=netbox_objects, changed_since=changed)
    handler.query_current_data([NBTag])
    assert full_requests(handler) == []
    assert loaded(handler)[2]["description"] == ("changed" if changed else "b")


@pytest.mark.parametrize("cached_name, refreshed", [("built_with", True), ("Built_With", False)])
def test_cached_custom_field_name_respects_current_case(tmp_path, inventory, cached_name, refreshed):
    handler = object.__new__(NetBoxHandler)
    handler.settings = types.SimpleNamespace(use_caching=True)
    handler.cache_directory = str(tmp_path)
    handler.testing_cache = False
    handler.resolved_dependencies = set()
    handler.inventory = inventory
    inventory.netbox_api_version = "4.7"
    (tmp_path / "cached_version").write_text("4.7")
    cached = {"id": 1, "name": "vm", "last_updated": OLDER, "custom_fields": {cached_name: "Terraform"}}
    with open(tmp_path / f"{NBVM.__name__}.cache", "wb") as cache_file:
        pickle.dump([cached], cache_file)

    field = {"id": 1, "name": "Built_With", "type": {"value": "text"},
             "object_types": [NBVM.object_type]}
    environment = {"id": 2, "name": "Environment", "type": {"value": "text"},
                   "object_types": [NBVM.object_type]}
    current = {**cached, "custom_fields": {"Built_With": "Terraform"}}

    def request(object_class, params=None):
        if object_class is NBCustomField:
            return {"results": [field, environment]}
        if params and params.get("brief"):
            return {"results": [{"id": 1, "last_updated": OLDER}]}
        if params:
            return {"results": []}
        return {"results": [current]}

    handler.request = Mock(side_effect=request)
    handler.query_current_data([NBVM, NBCustomField])

    vm, = inventory.get_all_items(NBVM)
    assert vm.data["custom_fields"] == {"Built_With": "Terraform"}
    vm_requests = [call for call in full_requests(handler) if call.args[0] is NBVM]
    assert bool(vm_requests) is refreshed
    vm.update({"custom_fields": {"Environment": "Dev"}})
    assert vm.data["custom_fields"] == {"Built_With": "Terraform", "Environment": "Dev"}
