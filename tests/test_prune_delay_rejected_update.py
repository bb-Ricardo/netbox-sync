# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
The prune delay starts when an object is tagged orphaned.

prune_data() counts the days since the object's last_updated, which the update that adds
the orphaned tag moves to the time of this run. If NetBox refuses that update (any invalid
value in it, e.g. a status NetBox doesn't know), last_updated keeps the date of the last
change that went through. The object was then deleted in the run that orphaned it, without
waiting 'prune_delay_in_days', although NetBox never carried the orphaned tag.

A run is driven against the in-memory NetBoxInventory: tag_all_the_things(),
update_object() and prune_data(), with a NetBox API that accepts or refuses updates.
"""

import types
from datetime import datetime

from module.netbox.connection import NetBoxHandler
from module.netbox.object_classes import NetBoxObject, NBCluster, NBClusterType, NBTag, NBVM
from module.sources.common.source_base import SourceBase

LONG_AGO = "2020-01-01T00:00:00.000000Z"
SOURCE_TAG = "Source: test"


def make_netbox_handler(inventory, netbox_accepts_updates, prune_delay_in_days=30):
    """A NetBoxHandler with the settings a run reads, requests are recorded."""

    handler = object.__new__(NetBoxHandler)
    handler.settings = types.SimpleNamespace(
        prune_enabled=True,
        prune_delay_in_days=prune_delay_in_days,
        ignore_unknown_source_object_pruning=False,
        orphaned_device_status=None,
        orphaned_vm_status=None,
    )
    handler.inventory = inventory
    handler.resolved_dependencies = set(NetBoxObject.__subclasses__())
    handler.requests = list()

    def request(object_class, req_type="GET", data=None, params=None, nb_id=None):
        handler.requests.append((req_type, nb_id))
        if req_type == "DELETE":
            return True
        if req_type == "PATCH" and netbox_accepts_updates is True:
            # NetBox returns the whole object, last_updated set to the time of the update
            returned_object = dict(inventory.get_by_id(object_class, nb_id=nb_id).data)
            returned_object["last_updated"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            return returned_object
        # NetBox answered 400, request() logged it and returns None
        return None

    handler.request = request
    return handler


def vanished_vm(inventory, orphaned_in_netbox=False):
    """A VM a previous run synced and no source reports anymore, unchanged in NetBox since long ago."""

    source = SourceBase()
    source.inventory = inventory
    source.name = "test"
    source.source_tag = SOURCE_TAG
    source.settings = types.SimpleNamespace(enabled=True)
    inventory.source_list.append(source)

    # tags known to NetBox, so an update can reference them
    for nb_id, name in enumerate([NetBoxHandler.primary_tag, NetBoxHandler.orphaned_tag, SOURCE_TAG], start=1):
        inventory.add_object(NBTag, data={"id": nb_id, "name": name}, read_from_netbox=True)

    cluster_type = inventory.add_object(NBClusterType, data={"id": 1, "name": "vmware"}, read_from_netbox=True)
    cluster = inventory.add_object(NBCluster, data={"id": 1, "name": "cluster1", "type": cluster_type},
                                   read_from_netbox=True)

    vm = inventory.add_object(NBVM, data={
        "id": 30,
        "name": "vm01",
        "cluster": cluster,
        "last_updated": LONG_AGO,
    }, read_from_netbox=True)
    if orphaned_in_netbox is True:
        vm.add_tags([NetBoxHandler.primary_tag, NetBoxHandler.orphaned_tag])
    else:
        vm.add_tags([NetBoxHandler.primary_tag, SOURCE_TAG])
    vm.source = None
    vm.updated_items = list()
    return vm


def run(inventory, handler):
    """The NetBox part of a run: tag, update, prune."""

    inventory.tag_all_the_things(handler)
    handler.update_object(NBVM)
    handler.prune_data()


def test_a_vm_netbox_refused_to_tag_orphaned_waits_for_the_prune_delay(inventory):
    vm = vanished_vm(inventory)
    handler = make_netbox_handler(inventory, netbox_accepts_updates=False)

    run(inventory, handler)

    assert ("PATCH", vm.nb_id) in handler.requests, "the update adding the orphaned tag wasn't sent"
    assert ("DELETE", vm.nb_id) not in handler.requests, \
        "deleted in the run that orphaned it, although NetBox refused to tag it"


def test_a_vm_tagged_orphaned_waits_for_the_prune_delay(inventory):
    vm = vanished_vm(inventory)
    handler = make_netbox_handler(inventory, netbox_accepts_updates=True)

    run(inventory, handler)

    assert ("PATCH", vm.nb_id) in handler.requests
    assert ("DELETE", vm.nb_id) not in handler.requests


def test_a_vm_orphaned_for_longer_than_the_prune_delay_is_deleted(inventory):
    vm = vanished_vm(inventory, orphaned_in_netbox=True)
    handler = make_netbox_handler(inventory, netbox_accepts_updates=False)

    run(inventory, handler)

    assert ("DELETE", vm.nb_id) in handler.requests


def test_without_a_prune_delay_a_vm_is_deleted_in_the_run_that_orphans_it(inventory):
    vm = vanished_vm(inventory)
    handler = make_netbox_handler(inventory, netbox_accepts_updates=False, prune_delay_in_days=0)

    run(inventory, handler)

    assert ("DELETE", vm.nb_id) in handler.requests
