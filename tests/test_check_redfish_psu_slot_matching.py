# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""Power supplies are installed in the module bays a device type template created.

Device type templates name their power supply bays in many ways ("PSU1", "PSU-1", "PSU 1",
"PSU0"), and the names built from Redfish ("PSU1 Slot 1" on Lenovo) never match them exactly.
The supply is matched to such a bay by its slot number instead of creating a second bay.
"""

import pytest

from module.common.misc import grab
from module.netbox.object_classes import NBModule, NBModuleBay, NBModuleType, NBPowerPort


@pytest.fixture
def psu_source(check_redfish_source):
    context = check_redfish_source(model_components_as_modules=True,
                                   overwrite_power_supply_name=False,
                                   overwrite_power_supply_attributes=False)
    context.inventory.netbox_api_version = "4.3.0"
    return context


def template_bay(context, name, position=None):
    """Seed a module bay the way a device type template creates it: read from NetBox, empty."""
    data = {"device": context.device, "name": name}
    if position is not None:
        data["position"] = position
    return context.inventory.add_object(NBModuleBay, data=data, read_from_netbox=True)


def lenovo_psu(number, serial=None):
    """A power supply as check_redfish reports it for a Lenovo XCC."""
    return {"name": f"PSU{number}", "bay": f"Slot {number}", "type": "AC", "vendor": "Lenovo",
            "model": "SP57A02023", "part_number": "SP57A02023", "serial": serial or f"PSU-{number}",
            "capacity_in_watt": 1100, "firmware": "1.0", "health_status": "OK",
            "operation_status": "Enabled"}


def run(context, *supplies):
    context.source.inventory_file_content = {"inventory": {"power_supply": list(supplies)}}
    context.source.update_power_supply()


def installed_bay_names(context):
    return sorted(grab(x, "data.module_bay.data.name") for x in context.inventory.get_all_items(NBModule))


@pytest.mark.parametrize("bay_names", [
    ["PSU1", "PSU2"],
    ["PSU-1", "PSU-2"],
    ["PSU 1", "PSU 2"],
    ["Power Supply 1", "Power Supply 2"],
    ["PSU Bay 1", "PSU Bay 2"],
])
def test_supplies_are_installed_in_template_bays(psu_source, bay_names):
    for name in bay_names:
        template_bay(psu_source, name)

    run(psu_source, lenovo_psu(1), lenovo_psu(2))

    # no second set of bays next to the template bays
    assert sorted(grab(x, "data.name") for x in psu_source.inventory.get_all_items(NBModuleBay)) == sorted(bay_names)
    assert installed_bay_names(psu_source) == sorted(bay_names)

    # each power port hangs off the module in the bay of its own slot
    for port in psu_source.inventory.get_all_items(NBPowerPort):
        slot = grab(port, "data.name").split(" ")[0][-1]
        assert grab(port, "data.module.data.module_bay.data.name") == \
            next(x for x in bay_names if x.endswith(slot))


def test_hpe_supplies_are_installed_in_psu_bay_template_bays(psu_source):
    # the HPE ProLiant DL360 Gen10 device type names its bays "PSU Bay 1" and "PSU Bay 2"
    for name in ["PSU Bay 1", "PSU Bay 2"]:
        template_bay(psu_source, name)

    hpe_supplies = [{"name": "HpeServerPowerSupply", "bay": f"{number}", "type": "AC", "vendor": "HPE",
                     "model": "865414-B21", "part_number": "866730-001", "serial": f"HPE-PSU-{number}",
                     "capacity_in_watt": 800, "firmware": "1.00", "health_status": "OK",
                     "operation_status": "Enabled"} for number in [1, 2]]

    run(psu_source, *hpe_supplies)

    assert sorted(grab(x, "data.name") for x in psu_source.inventory.get_all_items(NBModuleBay)) == \
        ["PSU Bay 1", "PSU Bay 2"]
    assert installed_bay_names(psu_source) == ["PSU Bay 1", "PSU Bay 2"]


def test_zero_based_template_bays_are_shifted(psu_source):
    """The SR635 template numbers its supplies PSU0 and PSU1; Redfish reports slots 1 and 2."""
    template_bay(psu_source, "PSU0")
    template_bay(psu_source, "PSU1")

    run(psu_source, lenovo_psu(1, serial="FIRST"), lenovo_psu(2, serial="SECOND"))

    modules = {grab(x, "data.module_bay.data.name"): x for x in psu_source.inventory.get_all_items(NBModule)}
    assert sorted(modules) == ["PSU0", "PSU1"]
    assert grab(modules["PSU0"], "data.serial") == "FIRST"
    assert grab(modules["PSU1"], "data.serial") == "SECOND"


def test_bay_named_after_the_slot_wins_over_template_bay(psu_source):
    """A bay an earlier run created ("PSU1 Slot 1") keeps its supply, so nothing moves."""
    template_bay(psu_source, "PSU1")
    template_bay(psu_source, "PSU1 Slot 1")

    run(psu_source, lenovo_psu(1))

    assert installed_bay_names(psu_source) == ["PSU1 Slot 1"]


def test_bay_holding_another_component_is_not_used(psu_source):
    bay = template_bay(psu_source, "PSU1")
    module_type = psu_source.inventory.add_object(NBModuleType, data={"model": "Something"},
                                                  read_from_netbox=True)
    psu_source.inventory.add_object(NBModule, data={
        "device": psu_source.device, "module_bay": bay, "module_type": module_type,
        "custom_fields": {"inventory_type": "NIC"}}, read_from_netbox=True)

    run(psu_source, lenovo_psu(1))

    assert "PSU1 Slot 1" in installed_bay_names(psu_source)


def test_without_template_bays_the_slot_name_is_used(psu_source):
    run(psu_source, lenovo_psu(1), lenovo_psu(2))

    assert installed_bay_names(psu_source) == ["PSU1 Slot 1", "PSU2 Slot 2"]


def test_second_run_keeps_the_supplies_in_the_template_bays(psu_source):
    template_bay(psu_source, "PSU1")
    template_bay(psu_source, "PSU2")

    run(psu_source, lenovo_psu(1), lenovo_psu(2))
    run(psu_source, lenovo_psu(1), lenovo_psu(2))

    assert installed_bay_names(psu_source) == ["PSU1", "PSU2"]
    assert len(psu_source.inventory.get_all_items(NBModuleBay)) == 2
    assert len(psu_source.inventory.get_all_items(NBPowerPort)) == 2


def test_port_of_the_module_in_the_bay_is_reused(psu_source):
    """NetBox names a module type's power port after the bay position ("PSU1") when it installs
    the module. That port belongs to the supply, even though its name does not match."""
    bay = template_bay(psu_source, "PSU1", position="PSU1")
    module_type = psu_source.inventory.add_object(NBModuleType, data={"model": "SP57A02023"},
                                                  read_from_netbox=True)
    module = psu_source.inventory.add_object(NBModule, data={
        "device": psu_source.device, "module_bay": bay, "module_type": module_type,
        "custom_fields": {"inventory_type": "Power Supply"}}, read_from_netbox=True)
    port = psu_source.inventory.add_object(NBPowerPort, data={
        "device": psu_source.device, "module": module, "name": "PSU1"}, read_from_netbox=True)

    run(psu_source, lenovo_psu(1))

    assert psu_source.inventory.get_all_items(NBPowerPort) == [port]
    assert grab(port, "data.module") is module
