# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
Tests for the 'prune_devices' option.

A VM that is gone from its source is gone. A device (an ESXi host, a server a BMC reported)
that is gone from its source can still exist: it was removed from a vCenter, its BMC is
unreachable. 'prune_devices = False' keeps orphaned devices and everything attached to them
(interfaces, the IP and MAC addresses on those interfaces, inventory items, power ports,
module bays, modules and cables) while orphaned VMs are still pruned. The orphaned tag is
added as before.

prune_data() is driven directly against the in-memory NetBoxInventory; the NetBox API is a
recorder of DELETE requests.
"""

import types

import pytest

from module.netbox.connection import NetBoxHandler
from module.netbox.object_classes import (
    NBCable, NBCluster, NBClusterType, NBDevice, NBInterface, NBInventoryItem, NBIPAddress,
    NBMACAddress, NBModule, NBModuleBay, NBPowerPort, NBSite, NBVirtualDisk, NBVM, NBVMInterface,
)
from module.sources.common.source_base import SourceBase

LONG_AGO = "2020-01-01T00:00:00.000000Z"


def make_netbox_handler(inventory, **settings):
    """A NetBoxHandler carrying only what prune_data() reads, DELETE requests recorded."""

    handler = object.__new__(NetBoxHandler)
    handler.settings = types.SimpleNamespace(**{
        "prune_enabled": True,
        "prune_delay_in_days": 30,
        **settings,
    })
    handler.inventory = inventory
    handler.deleted = list()

    def request(object_class, req_type="GET", nb_id=None, **_kwargs):
        assert req_type == "DELETE"
        handler.deleted.append((object_class, nb_id))
        return True

    handler.request = request
    return handler


def make_source(inventory):
    source = SourceBase()
    source.inventory = inventory
    source.name = "test"
    source.source_tag = "Source: test"
    source.settings = types.SimpleNamespace(enabled=True)
    inventory.source_list.append(source)
    return source


def orphaned(inventory, object_class, nb_id, **data):
    """An object a previous run synced, tagged orphaned long ago, not reported by this run."""

    this_object = inventory.add_object(object_class, data={
        "id": nb_id,
        "last_updated": LONG_AGO,
        **data,
    }, read_from_netbox=True)
    this_object.add_tags([NetBoxHandler.primary_tag, NetBoxHandler.orphaned_tag])
    this_object.source = None
    this_object.updated_items = list()
    return this_object


@pytest.fixture
def orphans(inventory):
    """An orphaned host with its parts, and an orphaned VM with its parts."""

    make_source(inventory)
    site = inventory.add_object(NBSite, data={"id": 1, "name": "site1"}, read_from_netbox=True)
    cluster_type = inventory.add_object(NBClusterType, data={"id": 1, "name": "vmware"},
                                        read_from_netbox=True)
    cluster = inventory.add_object(NBCluster, data={"id": 1, "name": "cluster1", "type": cluster_type},
                                   read_from_netbox=True)

    device = orphaned(inventory, NBDevice, 10, name="esxi01", site=site)
    interface = orphaned(inventory, NBInterface, 11, name="vmnic0", device=device)
    other_device = orphaned(inventory, NBDevice, 20, name="switch01", site=site)
    other_interface = orphaned(inventory, NBInterface, 21, name="eth1", device=other_device)
    bay = orphaned(inventory, NBModuleBay, 15, name="PCIe 1", device=device)
    parts = {
        "device": device,
        "interface": interface,
        "device ip": orphaned(inventory, NBIPAddress, 12, address="10.0.0.1/24",
                              assigned_object_type="dcim.interface", assigned_object_id=interface),
        "device mac": orphaned(inventory, NBMACAddress, 13, mac_address="00:00:00:00:00:01",
                               assigned_object_type="dcim.interface", assigned_object_id=interface),
        "inventory item": orphaned(inventory, NBInventoryItem, 14, name="CPU 1", device=device),
        "module bay": bay,
        "module": orphaned(inventory, NBModule, 16, device=device, module_bay=bay),
        "power port": orphaned(inventory, NBPowerPort, 17, name="PSU 1", device=device),
        "cable": orphaned(inventory, NBCable, 18, label="esxi01 vmnic0",
                          a_terminations=[{"object_type": "dcim.interface", "object_id": 11}],
                          b_terminations=[{"object_type": "dcim.interface", "object_id": 21}]),
        "other device": other_device,
        "other interface": other_interface,
    }

    vm = orphaned(inventory, NBVM, 30, name="vm01", cluster=cluster)
    vm_interface = orphaned(inventory, NBVMInterface, 31, name="vNIC 1", virtual_machine=vm)
    vm_parts = {
        "vm": vm,
        "vm interface": vm_interface,
        "vm ip": orphaned(inventory, NBIPAddress, 32, address="10.0.1.1/24",
                          assigned_object_type="virtualization.vminterface", assigned_object_id=vm_interface),
        "vm mac": orphaned(inventory, NBMACAddress, 33, mac_address="00:00:00:00:00:02",
                           assigned_object_type="virtualization.vminterface", assigned_object_id=vm_interface),
        "vm disk": orphaned(inventory, NBVirtualDisk, 34, name="Hard disk 1", virtual_machine=vm),
        "unassigned ip": orphaned(inventory, NBIPAddress, 40, address="10.0.2.1/24"),
    }
    return parts, vm_parts


@pytest.fixture
def stale_parts_of_a_reported_host(inventory):
    """
    A host a source still reports, with parts this run didn't report anymore: a NIC that was
    removed, the old address and MAC of a vmk, a replaced DIMM, a removed power supply and the
    cable to a switch port the NIC isn't connected to anymore.
    """

    source = make_source(inventory)
    site = inventory.add_object(NBSite, data={"id": 2, "name": "site2"}, read_from_netbox=True)

    host = inventory.add_object(NBDevice, data={"id": 50, "name": "esxi02", "site": site,
                                                "last_updated": LONG_AGO}, read_from_netbox=True)
    host.add_tags([NetBoxHandler.primary_tag, source.source_tag])
    host.source = source
    vmk = inventory.add_object(NBInterface, data={"id": 51, "name": "vmk0", "device": host},
                               read_from_netbox=True)
    vmk.add_tags([NetBoxHandler.primary_tag, source.source_tag])
    vmk.source = source

    # a switch this program doesn't sync
    switch = inventory.add_object(NBDevice, data={"id": 60, "name": "switch02", "site": site},
                                  read_from_netbox=True)
    inventory.add_object(NBInterface, data={"id": 61, "name": "Ethernet1/1", "device": switch},
                         read_from_netbox=True)

    stale = {
        "removed NIC": orphaned(inventory, NBInterface, 52, name="vmnic3", device=host),
        "old vmk address": orphaned(inventory, NBIPAddress, 53, address="10.0.0.5/24",
                                    assigned_object_type="dcim.interface", assigned_object_id=vmk),
        "old vmk MAC": orphaned(inventory, NBMACAddress, 54, mac_address="00:00:00:00:00:05",
                                assigned_object_type="dcim.interface", assigned_object_id=vmk),
        "replaced DIMM": orphaned(inventory, NBInventoryItem, 55, name="DIMM A1", device=host),
        "removed power supply": orphaned(inventory, NBPowerPort, 56, name="PSU 2", device=host),
        "old cable": orphaned(inventory, NBCable, 57, label="esxi02 vmk0",
                              a_terminations=[{"object_type": "dcim.interface", "object_id": 51}],
                              b_terminations=[{"object_type": "dcim.interface", "object_id": 61}]),
    }
    return host, stale


def deleted_ids(handler):
    return {nb_id for _, nb_id in handler.deleted}


def test_prune_devices_false_still_prunes_stale_parts_of_a_reported_device(inventory,
                                                                         stale_parts_of_a_reported_host):
    """Only an orphaned device keeps its parts. A device a source reports loses its stale ones."""

    host, stale = stale_parts_of_a_reported_host
    handler = make_netbox_handler(inventory, prune_devices=False)

    handler.prune_data()

    pruned = {name for name, o in stale.items() if o.nb_id in deleted_ids(handler)}
    assert pruned == set(stale), f"kept: {sorted(set(stale) - pruned)}"
    assert host.nb_id not in deleted_ids(handler)


def test_by_default_orphaned_devices_are_pruned_as_before(inventory, orphans):
    parts, vm_parts = orphans
    handler = make_netbox_handler(inventory)

    handler.prune_data()

    assert {o.nb_id for o in [*parts.values(), *vm_parts.values()]} <= deleted_ids(handler)


def test_prune_devices_true_prunes_devices(inventory, orphans):
    parts, _ = orphans
    handler = make_netbox_handler(inventory, prune_devices=True)

    handler.prune_data()

    assert parts["device"].nb_id in deleted_ids(handler)


def test_prune_devices_false_keeps_devices_and_their_parts(inventory, orphans):
    parts, _ = orphans
    handler = make_netbox_handler(inventory, prune_devices=False)

    handler.prune_data()

    kept = {name for name, o in parts.items() if o.nb_id not in deleted_ids(handler)}
    assert kept == set(parts), f"pruned: {sorted(set(parts) - kept)}"
    assert not any(getattr(o, "deleted", False) for o in parts.values())


def test_prune_devices_false_still_prunes_vms_and_their_parts(inventory, orphans):
    _, vm_parts = orphans
    handler = make_netbox_handler(inventory, prune_devices=False)

    handler.prune_data()

    pruned = {name for name, o in vm_parts.items() if o.nb_id in deleted_ids(handler)}
    assert pruned == set(vm_parts), f"kept: {sorted(set(vm_parts) - pruned)}"


def test_prune_devices_false_keeps_the_orphaned_tag(inventory, orphans):
    parts, _ = orphans
    handler = make_netbox_handler(inventory, prune_devices=False)

    handler.prune_data()

    assert NetBoxHandler.orphaned_tag in parts["device"].get_tags()


def test_the_option_is_defined_and_defaults_to_true():
    from module.netbox.config import NetBoxConfig

    options = {o.key: o for o in NetBoxConfig().options if hasattr(o, "key")}

    assert "prune_devices" in options
    assert options["prune_devices"].default_value is True
