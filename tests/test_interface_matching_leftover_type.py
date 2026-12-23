# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""Leftover 1:1 interface pairing keeps virtual and physical interfaces apart.

Interfaces matching neither by name nor by MAC were paired by sorted name, whatever their
type. A host whose physical ports were added to NetBox by hand (e.g. blade ports 'MEL-1' and
'MEL-2' with a cable) had them handed to the ESXi vmk0 and vmk1: the update to type 'virtual'
was refused with "Virtual interfaces cannot have a cable attached." in every run, and the vmk
interfaces were never created.
"""

from module.netbox.object_classes import NBInterface


def add_interface(context, name, int_type, mac=None):
    return context.inventory.add_object(
        NBInterface, data={"name": name, "device": context.device, "type": int_type, "mac_address": mac},
        source=context.source)


def discovered(*interfaces):
    return {name: {"name": name, "type": int_type, "mac_address": mac} for name, int_type, mac in interfaces}


def test_a_virtual_interface_does_not_take_over_a_physical_port(check_redfish_source):
    context = check_redfish_source()
    add_interface(context, "MEL-1", "25gbase-x-sfp28")
    add_interface(context, "MEL-2", "25gbase-x-sfp28")

    data = context.source.map_object_interfaces_to_current_interfaces(context.device, discovered(
        ("vmk0", "virtual", "00:50:56:67:39:DA"), ("vmk1", "virtual", "00:50:56:67:39:DB")))

    assert data == {"vmk0": None, "vmk1": None}


def test_leftovers_of_the_same_type_are_still_paired(check_redfish_source):
    context = check_redfish_source()
    old_port = add_interface(context, "eth0", "10gbase-t")
    old_virtual = add_interface(context, "mgmt0", "virtual")

    data = context.source.map_object_interfaces_to_current_interfaces(context.device, discovered(
        ("vmk0", "virtual", "00:50:56:67:39:DA"), ("vmnic0", "10gbase-t", "7C:8A:E1:D6:D6:28")))

    assert data == {"vmk0": old_virtual, "vmnic0": old_port}


def test_a_physical_port_left_over_goes_to_a_physical_interface_only(check_redfish_source):
    context = check_redfish_source()
    port = add_interface(context, "MEL-1", "25gbase-x-sfp28")

    data = context.source.map_object_interfaces_to_current_interfaces(context.device, discovered(
        ("vmk0", "virtual", "00:50:56:67:39:DA"), ("vmnic2", "25gbase-x-sfp28", "10:70:FD:24:61:64")))

    assert data == {"vmk0": None, "vmnic2": port}


def test_a_lag_or_bridge_left_over_is_paired_like_a_virtual_interface(check_redfish_source):
    # oVirt reports bonds and bridges as 'virtual', NetBox may have them as 'lag' or 'bridge'
    context = check_redfish_source()
    bond = context.inventory.add_object(NBInterface, data={
        "name": "bond0", "device": context.device, "type": {"value": "lag", "label": "Link Aggregation Group (LAG)"}},
        read_from_netbox=True)
    port = context.inventory.add_object(NBInterface, data={
        "name": "eth0", "device": context.device, "type": {"value": "10gbase-t", "label": "10GBASE-T (10GE)"}},
        read_from_netbox=True)

    data = context.source.map_object_interfaces_to_current_interfaces(context.device, discovered(
        ("bond1", "virtual", "00:11:22:33:44:01"), ("eno1", "10gbase-t", "00:11:22:33:44:02")))

    assert data == {"bond1": bond, "eno1": port}
