# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
'orphaned_device_status' and 'orphaned_vm_status' may name a status that NetBox's
FIELD_CHOICES setting added (e.g. 'deleted'). The status the user configured is accepted for
that object type; any other status outside NetBox's built-in choices is still rejected.
"""

import pytest

from module.netbox.connection import NetBoxHandler
from module.netbox.object_classes import NBDevice, NBVM

from tests.test_orphaned_object_status import (
    existing_device, existing_vm, make_netbox_handler, make_source, netbox_status, reappeared, vanished,
)


@pytest.fixture(autouse=True)
def builtin_status_choices(monkeypatch):
    """Each test starts with NetBox's built-in choices and leaves them as it found them."""

    monkeypatch.setattr(NBDevice, "status_choices", list(NBDevice.status_choices))
    monkeypatch.setattr(NBVM, "status_choices", list(NBVM.status_choices))


def configured_handler(**settings):
    handler = make_netbox_handler(**settings)
    handler.allow_orphaned_statuses()
    return handler


def test_orphaned_vm_gets_a_custom_status(inventory):
    source = make_source(inventory)
    vm = vanished(existing_vm(inventory, "active"), source)

    inventory.tag_all_the_things(configured_handler(orphaned_vm_status="deleted"))

    assert vm.data.get("status") == "deleted"
    assert "status" in vm.updated_items


def test_orphaned_device_gets_a_custom_status(inventory):
    source = make_source(inventory)
    device = vanished(existing_device(inventory, "active"), source)

    inventory.tag_all_the_things(configured_handler(orphaned_device_status="missing"))

    assert device.data.get("status") == "missing"


def test_reappearing_vm_with_the_custom_status_is_reset_to_active(inventory):
    source = make_source(inventory)
    vm = reappeared(existing_vm(inventory, "deleted"), source)

    inventory.tag_all_the_things(configured_handler(orphaned_vm_status="deleted"))

    assert vm.data.get("status") == "active"
    assert NetBoxHandler.orphaned_tag not in vm.get_tags()


def test_the_vm_status_is_not_accepted_for_devices(inventory):
    source = make_source(inventory)
    device = vanished(existing_device(inventory, "active"), source)

    inventory.tag_all_the_things(configured_handler(orphaned_vm_status="deleted"))
    device.update(data={"status": "deleted"})

    assert device.data.get("status") == netbox_status("active")


def test_an_unconfigured_status_is_still_rejected(inventory):
    source = make_source(inventory)
    vm = vanished(existing_vm(inventory, "active"), source)
    configured_handler(orphaned_vm_status="deleted")

    vm.update(data={"status": "retired"})

    assert vm.data.get("status") == netbox_status("active")
