# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
Pairing of the virtual disks of a VM in NetBox with the discovered ones.

Both lists were sorted by name as strings and paired in that order, so "Hard disk 13" came
before "Hard disk 2". Once a VM had a disk more or a disk less than its NetBox object, e.g. a
Kubernetes VM whose CSI volumes come and go, the pairs were shifted and every disk was renamed
to the name of the next one. NetBox keeps a virtual disk name unique per VM and refused each
rename with "Virtual disk with this Virtual machine and Name already exists.", in every run.
"""
import pytest

from module.netbox.object_classes import NBCluster, NBClusterType, NBVirtualDisk, NBVM
from module.sources.vmware.connection import VMWareHandler


@pytest.fixture
def source(inventory):
    src = VMWareHandler.__new__(VMWareHandler)
    src.inventory = inventory
    src.name = "test"
    src.source_tag = "Source: test"
    return src


@pytest.fixture
def vm(inventory):
    cluster_type = inventory.add_object(NBClusterType, data={"name": "vmware"}, read_from_netbox=True)
    cluster = inventory.add_object(NBCluster, data={"name": "c1", "type": cluster_type}, read_from_netbox=True)
    return inventory.add_object(NBVM, data={"name": "vm1", "cluster": cluster}, read_from_netbox=True)


def add_disks(inventory, vm, disks):
    return {name: inventory.add_object(NBVirtualDisk, data={"name": name, "virtual_machine": vm, "description": vmdk,
                                                            "size": 1000}, read_from_netbox=True)
            for name, vmdk in disks.items()}


def discovered(disks):
    return [{"name": name, "description": vmdk, "size": 1000} for name, vmdk in disks.items()]


def renamed(disk_objects):
    return {name for name, disk in disk_objects.items() if "name" in disk.updated_items}


def test_a_disk_keeps_the_object_of_its_name(inventory, source, vm):
    in_netbox = add_disks(inventory, vm, {"Hard disk 1": "a.vmdk", "Hard disk 2": "b.vmdk", "Hard disk 3": "c.vmdk",
                                          "Hard disk 13": "x.vmdk"})
    inventory.resolve_relations()

    source.update_virtual_disks(vm, discovered({"Hard disk 1": "a.vmdk", "Hard disk 2": "b.vmdk",
                                                "Hard disk 3": "c.vmdk", "Hard disk 4": "d.vmdk"}))

    assert renamed(in_netbox) == {"Hard disk 13"}
    assert in_netbox["Hard disk 13"].data.get("name") == "Hard disk 4"
    assert [disk.data.get("name") for disk in in_netbox.values()] == \
           ["Hard disk 1", "Hard disk 2", "Hard disk 3", "Hard disk 4"]


def test_no_disk_is_renamed_to_the_name_of_another_one(inventory, source, vm):
    # a disk in the middle is gone and the ones after it moved up
    in_netbox = add_disks(inventory, vm, {f"Hard disk {i}": f"{i}.vmdk" for i in range(1, 12)})
    inventory.resolve_relations()

    source.update_virtual_disks(vm, discovered({f"Hard disk {i}": f"{i}.vmdk" for i in range(1, 11)}))

    assert renamed(in_netbox) == set()
    assert in_netbox["Hard disk 11"].deleted is True
    assert [name for name, disk in in_netbox.items() if disk.deleted] == ["Hard disk 11"]


def test_disks_left_over_are_paired_in_disk_order(inventory, source, vm):
    in_netbox = add_disks(inventory, vm, {"Hard disk 10": "j.vmdk", "Hard disk 9": "i.vmdk"})
    inventory.resolve_relations()

    source.update_virtual_disks(vm, discovered({"Hard disk 3": "c.vmdk", "Hard disk 4": "d.vmdk"}))

    assert in_netbox["Hard disk 9"].data.get("name") == "Hard disk 3"
    assert in_netbox["Hard disk 10"].data.get("name") == "Hard disk 4"


def test_a_gap_in_the_disk_names_keeps_the_others(inventory, source, vm):
    in_netbox = add_disks(inventory, vm, {f"Hard disk {i}": f"{i}.vmdk" for i in range(1, 6)})
    inventory.resolve_relations()

    source.update_virtual_disks(vm, discovered({f"Hard disk {i}": f"{i}.vmdk" for i in (1, 2, 4, 5)}))

    assert renamed(in_netbox) == set()
    assert [name for name, disk in in_netbox.items() if disk.deleted] == ["Hard disk 3"]


def test_a_new_disk_is_added(inventory, source, vm):
    add_disks(inventory, vm, {"Hard disk 1": "a.vmdk"})
    inventory.resolve_relations()

    source.update_virtual_disks(vm, discovered({"Hard disk 1": "a.vmdk", "Hard disk 2": "b.vmdk"}))

    assert sorted(disk.data.get("name") for disk in vm.get_virtual_disks()) == ["Hard disk 1", "Hard disk 2"]
