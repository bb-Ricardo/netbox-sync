# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
A VM whose VMware Tools are not running, or report no interface at all, says nothing about
its addresses. The assignments were already kept, but nothing claimed them, so the run
tagged them orphaned and they were deleted after prune_delay_in_days (#643, analysis by
@berlikm in #643/#644).

Drives the real SourceBase.add_update_interface() and the real tag_all_the_things() against
the real NetBoxInventory.
"""
from types import SimpleNamespace

import pytest

from module.netbox.connection import NetBoxHandler
from module.netbox.inventory import NetBoxInventory
from module.netbox.object_classes import (
    NBCluster, NBClusterType, NBIPAddress, NBSite, NBVM, NBVMInterface,
)
from module.sources.common.source_base import SourceBase

PRIMARY = NetBoxHandler.primary_tag
ORPHANED = NetBoxHandler.orphaned_tag
SOURCE_TAG = "Source: test"

TOOLS_NOT_RUNNING = SimpleNamespace(
    guest=SimpleNamespace(toolsRunningStatus="guestToolsNotRunning", net=None))
TOOLS_RUNNING_NO_NICS = SimpleNamespace(
    guest=SimpleNamespace(toolsRunningStatus="guestToolsRunning", net=[]))
TOOLS_RUNNING_EMPTY_NIC = SimpleNamespace(
    guest=SimpleNamespace(toolsRunningStatus="guestToolsRunning",
                          net=[SimpleNamespace(ipAddress=[])]))


@pytest.fixture
def inventory():
    def _reset():
        inv = NetBoxInventory()
        inv.base_structure = {}
        inv.source_list = []
        inv.init()
        inv.netbox_api_version = "4.0.0"
        return inv
    inv = _reset()
    yield inv
    _reset()


def make_source(inventory, name="test", tag=SOURCE_TAG):
    src = SourceBase()
    src.inventory = inventory
    src.name = name
    src.source_tag = tag
    src.settings = SimpleNamespace(
        enabled=True, skip_fhrp_group_ips=False, preserve_primary_ips=False,
        ip_tenant_inheritance_order=["disabled"], disable_vlan_sync=True,
        vlan_group_relation_by_id=None, vlan_group_relation_by_name=None,
        vlan_sync_exclude_by_id=None, vlan_sync_exclude_by_name=None,
    )
    src.return_longest_matching_prefix_for_ip = lambda *a, **k: None
    inventory.source_list.append(src)
    return src


def make_netbox_handler():
    handler = object.__new__(NetBoxHandler)
    handler.settings = SimpleNamespace(ignore_unknown_source_object_pruning=False, prune_enabled=True)
    return handler


def vm_with_ip(inv, ip_tags=(PRIMARY, SOURCE_TAG)):
    """A VM, its NIC and an address as read from NetBox at the start of a run: tagged, unclaimed."""
    site = inv.add_object(NBSite, data={"name": "site1"}, read_from_netbox=True)
    ctype = inv.add_object(NBClusterType, data={"name": "vmware"}, read_from_netbox=True)
    cluster = inv.add_object(NBCluster, data={"name": "c1", "type": ctype, "scope": site},
                             read_from_netbox=True)
    vm = inv.add_object(NBVM, data={"name": "vm1", "cluster": cluster, "status": "active"},
                        read_from_netbox=True)
    nic = inv.add_object(NBVMInterface, data={"name": "eth0", "virtual_machine": vm, "enabled": True},
                         read_from_netbox=True)
    ip = inv.add_object(NBIPAddress, data={
        "address": "10.0.0.5/24",
        "assigned_object_type": "virtualization.vminterface",
        "assigned_object_id": nic,
    }, read_from_netbox=True)
    if ip_tags:
        ip.add_tags(list(ip_tags))
    ip.source = None
    ip.updated_items = list()
    return vm, nic, ip


def sync_nic(source, vm, nic, vmware_object, ips=()):
    source.add_update_interface(interface_object=nic, device_object=vm, interface_data={"name": "eth0"},
                                interface_ips=list(ips), vmware_object=vmware_object)


@pytest.mark.parametrize("guest", [TOOLS_NOT_RUNNING, TOOLS_RUNNING_NO_NICS],
                         ids=["tools-not-running", "tools-report-no-interface"])
def test_ips_of_a_vm_with_unknown_guest_data_are_not_orphaned(inventory, guest):
    source = make_source(inventory)
    vm, nic, ip = vm_with_ip(inventory)

    sync_nic(source, vm, nic, guest)

    assert "assigned_object_id" not in ip.unset_items, "the assignment must be kept"
    assert ip.source is source, "the kept address must be claimed by the run, or it is tagged orphaned"

    inventory.tag_all_the_things(make_netbox_handler())
    assert ORPHANED not in ip.get_tags(), "the address would be pruned after prune_delay_in_days"
    assert SOURCE_TAG in ip.get_tags()


def test_an_ip_orphaned_by_an_earlier_run_is_taken_back(inventory):
    # an address orphaned by the old behaviour has lost its source tag and carries the orphan tag
    source = make_source(inventory)
    vm, nic, ip = vm_with_ip(inventory, ip_tags=(PRIMARY, ORPHANED))

    sync_nic(source, vm, nic, TOOLS_NOT_RUNNING)

    inventory.tag_all_the_things(make_netbox_handler())
    assert ORPHANED not in ip.get_tags()
    assert SOURCE_TAG in ip.get_tags()


def test_an_ip_of_another_source_is_left_to_that_source(inventory):
    source = make_source(inventory)
    make_source(inventory, name="redfish", tag="Source: redfish")
    vm, nic, ip = vm_with_ip(inventory, ip_tags=(PRIMARY, "Source: redfish"))

    sync_nic(source, vm, nic, TOOLS_NOT_RUNNING)

    assert ip.source is None, "an address another source synced is that source's to keep or orphan"


def test_a_manually_created_ip_is_not_taken_over(inventory):
    source = make_source(inventory)
    vm, nic, ip = vm_with_ip(inventory, ip_tags=())

    sync_nic(source, vm, nic, TOOLS_NOT_RUNNING)

    assert ip.source is None, "an address never synced by netbox-sync must not get the synced tags"
    inventory.tag_all_the_things(make_netbox_handler())
    assert ip.get_tags() == []


def test_once_tools_report_again_a_removed_ip_is_removed(inventory):
    source = make_source(inventory)
    vm, nic, ip = vm_with_ip(inventory)

    # run 1: Tools down, the address is kept
    sync_nic(source, vm, nic, TOOLS_NOT_RUNNING)
    assert "assigned_object_id" not in ip.unset_items

    # run 2: Tools report the NIC without an address, that is a real removal
    ip.source = None
    sync_nic(source, vm, nic, TOOLS_RUNNING_EMPTY_NIC)
    assert "assigned_object_id" in ip.unset_items, "normal reconciliation must resume with Tools back"


def test_ips_of_a_vm_gone_from_vcenter_are_still_orphaned(inventory):
    # the VM is not in the listing, so none of its NICs is synced in this run
    make_source(inventory)
    vm, nic, ip = vm_with_ip(inventory)

    inventory.tag_all_the_things(make_netbox_handler())
    assert ORPHANED in ip.get_tags()
