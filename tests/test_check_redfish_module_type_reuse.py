# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
Module types which exist in NetBox already, e.g. imported from the device type library, are
reused for a part Redfish reports by its part number or product name, instead of creating a
second catalog entry for the same part.

Such a type was not created by this source and is used as it is, never updated. Its template
components would duplicate the components check_redfish creates itself, so its modules are
created with 'replicate_components: false', which the API only accepts from NetBox 4.6 on.
Below 4.6 existing types are not looked up at all.
"""
import types
from unittest.mock import Mock

import pytest

from module.netbox.connection import NetBoxHandler
from module.netbox.object_classes import NBManufacturer, NBModule, NBModuleBay, NBModuleType, NBDevice, NBTag

NETBOX_WITH_REPLICATION_CONTROL = "4.6.0"
NETBOX_WITHOUT_REPLICATION_CONTROL = "4.5.0"

_next_id = iter(range(100, 10000))


def existing_module_type(inventory, model, part_number=None, manufacturer="HPE"):
    """A module type read from NetBox, e.g. imported from the device type library."""

    manufacturer_object = inventory.get_by_data(NBManufacturer, data={"name": manufacturer})
    if manufacturer_object is None:
        manufacturer_object = inventory.add_object(NBManufacturer, data={"id": next(_next_id), "name": manufacturer},
                                                   read_from_netbox=True)
    data = {"id": next(_next_id), "model": model, "manufacturer": manufacturer_object}
    if part_number is not None:
        data["part_number"] = part_number
    return inventory.add_object(NBModuleType, data=data, read_from_netbox=True)


@pytest.fixture
def source(check_redfish_source):
    context = check_redfish_source(model_components_as_modules=True)
    context.inventory.netbox_api_version = NETBOX_WITH_REPLICATION_CONTROL
    return context.source


def assert_untouched(module_type, model):
    assert module_type.data.get("model") == model
    assert module_type.updated_items == []
    assert module_type.source is None


# --- lookup order ---

def test_unique_part_number_reuses_the_existing_type_unchanged(source):
    library = existing_module_type(source.inventory, "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter", "854177-001")

    module_type = source.resolve_module_type({"part_number": "854177-001", "inventory_type": "NIC",
                                              "product_name": "HPE Eth 10Gb 2p 535FLR-T Adptr",
                                              "manufacturer": "HPE", "full_name": "x"})

    assert module_type is library
    assert_untouched(library, "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter")
    assert len(source.inventory.get_all_items(NBModuleType)) == 1


def test_model_match_comes_first_and_keeps_being_updated(source):
    own = existing_module_type(source.inventory, "865414-B21", None)
    library = existing_module_type(source.inventory, "HPE PSU 800W Flex Slot Power Supply", "865414-B21")

    module_type = source.resolve_module_type({"model": "865414-B21", "part_number": "865414-B21",
                                              "manufacturer": "HPE"})

    assert module_type is own
    assert own.data.get("part_number") == "865414-B21"
    assert_untouched(library, "HPE PSU 800W Flex Slot Power Supply")


def test_ambiguous_part_number_is_narrowed_by_manufacturer(source):
    existing_module_type(source.inventory, "Some Adapter", "P123", manufacturer="Broadcom")
    hpe = existing_module_type(source.inventory, "HPE Adapter", "P123", manufacturer="HPE")

    module_type = source.resolve_module_type({"part_number": "P123", "manufacturer": "HPE",
                                              "inventory_type": "NIC"})

    assert module_type is hpe


@pytest.mark.parametrize("manufacturer", [None, "Dell", "HPE"])
def test_ambiguous_part_number_falls_through_to_the_product_name(source, manufacturer):
    existing_module_type(source.inventory, "Adapter A", "P123", manufacturer="HPE")
    existing_module_type(source.inventory, "Adapter B", "P123", manufacturer="HPE")
    by_name = existing_module_type(source.inventory, "HPE Ethernet 1Gb 4-port 331i Adapter - NIC",
                                   manufacturer="HP")

    module_type = source.resolve_module_type({"part_number": "P123", "manufacturer": manufacturer,
                                              "inventory_type": "NIC",
                                              "product_name": "HPE Ethernet 1Gb 4-port 331i Adapter - NIC"})

    assert module_type is by_name


@pytest.mark.parametrize("reported_vendor", ["HP", "hpe"])
def test_manufacturer_narrowing_uses_the_normalized_vendor_name(source, reported_vendor):
    existing_module_type(source.inventory, "Some Adapter", "P123", manufacturer="Broadcom")
    hpe = existing_module_type(source.inventory, "HPE Adapter", "P123", manufacturer="HPE")

    module_type = source.resolve_module_type({"part_number": "P123", "manufacturer": reported_vendor,
                                              "inventory_type": "NIC"})

    assert module_type is hpe


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
def test_types_created_in_this_run_are_not_reused_for_other_parts(source, order):
    # two different adapters sharing a part number get their own type each, in either order
    parts = {
        "A": {"model": "Model A", "part_number": "P123", "manufacturer": "Vendor A", "inventory_type": "NIC"},
        "B": {"model": "Model B", "part_number": "P123", "manufacturer": "Vendor B", "inventory_type": "NIC"},
    }

    resolved = {name: source.resolve_module_type(parts[name]) for name in order}

    assert resolved["A"].data.get("model") == "Model A"
    assert resolved["B"].data.get("model") == "Model B"


def test_ambiguous_part_number_without_name_match_creates_an_own_type(source):
    existing_module_type(source.inventory, "Adapter A", "P123")
    existing_module_type(source.inventory, "Adapter B", "P123")

    module_type = source.resolve_module_type({"part_number": "P123", "inventory_type": "NIC"})

    assert module_type.data.get("model") == "P123"
    assert module_type.is_new is True


def test_part_numbers_must_match_exactly(source):
    existing_module_type(source.inventory, "HPE PSU 800W Flex Slot Power Supply", "865414-B21")

    module_type = source.resolve_module_type({"part_number": "866730-001", "inventory_type": "Power Supply"})

    assert module_type.data.get("model") == "866730-001"
    assert module_type.is_new is True


def test_unique_product_name_reuses_the_existing_type(source):
    library = existing_module_type(source.inventory, "HPE Ethernet 1Gb 4-port 331i Adapter - NIC")

    module_type = source.resolve_module_type({"inventory_type": "NIC", "manufacturer": "HPE",
                                              "product_name": "HPE Ethernet 1Gb 4-port 331i Adapter - NIC",
                                              "full_name": "HPE Ethernet 1Gb 4-port 331i Adapter - NIC (1)"})

    assert module_type is library
    assert_untouched(library, "HPE Ethernet 1Gb 4-port 331i Adapter - NIC")


def test_shared_fallback_type_does_not_hide_a_product_name_match(source):
    # 'NIC' is the type of every adapter without model and part number. Once it exists, an adapter
    # whose reported name matches a library type must still get the library type
    existing_module_type(source.inventory, "NIC")
    library = existing_module_type(source.inventory, "HPE Ethernet 1Gb 4-port 331i Adapter - NIC")

    module_type = source.resolve_module_type({"inventory_type": "NIC",
                                              "product_name": "HPE Ethernet 1Gb 4-port 331i Adapter - NIC"})

    assert module_type is library


@pytest.mark.parametrize("product_name", [
    "hpe ethernet 1gb 4-port 331i adapter - nic",   # case differs
    "HPE Ethernet 1Gb 4-port 331i Adapter",         # only a part of the name
])
def test_product_names_must_match_exactly(source, product_name):
    existing_module_type(source.inventory, "HPE Ethernet 1Gb 4-port 331i Adapter - NIC")

    module_type = source.resolve_module_type({"inventory_type": "NIC", "product_name": product_name})

    assert module_type.data.get("model") == "NIC"


def test_ambiguous_product_name_creates_an_own_type(source):
    existing_module_type(source.inventory, "Ethernet Adapter", manufacturer="HPE")
    existing_module_type(source.inventory, "Ethernet Adapter", manufacturer="Broadcom")

    module_type = source.resolve_module_type({"inventory_type": "NIC", "product_name": "Ethernet Adapter",
                                              "manufacturer": "HPE"})

    assert module_type.data.get("model") == "NIC"


def test_display_name_is_not_used_for_the_lookup(source):
    # for adapters the display name carries the adapter id, only the reported name is looked up
    existing_module_type(source.inventory, "HPE Ethernet 1Gb 4-port 331i Adapter - NIC (1)")

    module_type = source.resolve_module_type({"inventory_type": "NIC",
                                              "full_name": "HPE Ethernet 1Gb 4-port 331i Adapter - NIC (1)"})

    assert module_type.data.get("model") == "NIC"


def test_match_is_logged_once_at_info(source, caplog):
    existing_module_type(source.inventory, "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter", "854177-001")
    caplog.set_level("INFO")

    for _ in range(3):
        source.resolve_module_type({"part_number": "854177-001", "inventory_type": "NIC"})

    messages = [r.getMessage() for r in caplog.records if "Using existing module type" in r.getMessage()]
    assert messages == ["Using existing module type 'HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter' "
                        "for parts with part number '854177-001'"]


@pytest.mark.parametrize("item_data", [
    {"part_number": "854177-001", "inventory_type": "NIC"},
    {"inventory_type": "NIC", "product_name": "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter"},
])
def test_existing_types_are_not_looked_up_before_netbox_4_6(source, item_data):
    source.inventory.netbox_api_version = NETBOX_WITHOUT_REPLICATION_CONTROL
    library = existing_module_type(source.inventory, "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter", "854177-001")

    module_type = source.resolve_module_type(item_data)

    assert module_type is not library
    assert module_type.is_new is True
    assert_untouched(library, "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter")


# --- the reused type stays unclaimed ---

@pytest.mark.parametrize("existing_module", [False, True], ids=["create", "re-point"])
@pytest.mark.parametrize("item_data", [
    {"part_number": "854177-001"},
    {"product_name": "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter"},
], ids=["part number", "name"])
def test_installing_a_module_does_not_tag_or_update_the_reused_type(source, item_data, existing_module):
    inventory = source.inventory
    inventory.source_list.append(source)
    library = existing_module_type(inventory, "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter", "854177-001")
    item_data = {"inventory_type": "NIC", "bay_name": "1", "full_name": "Adapter (1)", **item_data}

    module = None
    if existing_module is True:
        own_type = existing_module_type(inventory, "NIC")
        bay = inventory.add_object(NBModuleBay, data={"id": 20, "name": "1", "device": source.device_object},
                                   read_from_netbox=True)
        module = inventory.add_object(NBModule, data={"id": 21, "device": source.device_object, "module_bay": bay,
                                                      "module_type": own_type, "status": "active"},
                                      read_from_netbox=True)

    source.update_module(item_data, module)
    module = module or inventory.get_all_items(NBModule)[0]
    assert module.data["module_type"] is library

    handler = make_handler(inventory)
    handler.primary_tag = NetBoxHandler.primary_tag
    handler.settings.ignore_unknown_source_object_pruning = False
    inventory.tag_all_the_things(handler)
    handler.resolved_dependencies = {NBDevice, NBModuleBay, NBManufacturer}
    handler.update_object(NBModuleType)
    handler.update_object(NBModule)

    assert library.source is None
    assert NetBoxHandler.primary_tag not in library.get_tags()
    assert [call for call in handler.request.call_args_list if call.args[0] is NBModuleType] == []
    module_request = [call.kwargs["data"] for call in handler.request.call_args_list if call.args[0] is NBModule]
    assert module_request[0]["module_type"] == library.nb_id


# --- the reported name reaches the lookup ---

def test_adapter_and_controller_pass_the_reported_name(source):
    captured = dict()
    source.update_all_items = lambda items, inventory_type: captured.setdefault(inventory_type, items)
    source.inventory_file_content = {"inventory": {
        "network_adapter": [{"name": "HPE Ethernet 1Gb 4-port 331i Adapter - NIC", "id": "1"}],
        "storage_controller": [{"name": "HPE Smart Array P408i-a SR Gen10", "location": "Slot 0"}],
    }}

    source.update_network_adapter()
    source.update_storage_controller()

    assert captured["NIC"][0]["product_name"] == "HPE Ethernet 1Gb 4-port 331i Adapter - NIC"
    assert captured["NIC"][0]["full_name"] == "HPE Ethernet 1Gb 4-port 331i Adapter - NIC (1)"
    assert captured["Storage Controller"][0]["product_name"] == "HPE Smart Array P408i-a SR Gen10"


# --- replicate_components on the module request ---

def make_handler(inventory):
    handler = object.__new__(NetBoxHandler)
    handler.inventory = inventory
    handler.settings = types.SimpleNamespace(prune_enabled=False)
    handler.resolved_dependencies = {NBDevice, NBModuleBay, NBModuleType}
    handler.query_current_data = Mock()
    handler.request = Mock(return_value=None)
    return handler


def module_requests(handler):
    return [(call.kwargs["req_type"], call.kwargs["data"]) for call in handler.request.call_args_list]


def add_module(inventory, read_from_netbox):
    device = inventory.add_object(NBDevice, data={"id": 1, "name": "server01"}, read_from_netbox=True)
    bay = inventory.add_object(NBModuleBay, data={"id": 2, "name": "1", "device": device}, read_from_netbox=True)
    module_type = existing_module_type(inventory, "HPE 10Gb 2-port 535FLR-T FlexibleLOM Adapter", "854177-001")
    data = {"device": device, "module_bay": bay, "module_type": module_type, "status": "active"}
    if read_from_netbox is True:
        module = inventory.add_object(NBModule, data={"id": 3, **data}, read_from_netbox=True)
        module.update(data={"serial": "ABC123"})
        return module
    return inventory.add_object(NBModule, data=data)


@pytest.mark.parametrize("api_version, expected", [
    (NETBOX_WITH_REPLICATION_CONTROL, {"replicate_components": False}),
    ("4.7.6", {"replicate_components": False}),
    (NETBOX_WITHOUT_REPLICATION_CONTROL, {}),
    ("4.3.0", {}),
])
def test_module_create_disables_component_replication_from_netbox_4_6(inventory, api_version, expected):
    inventory.netbox_api_version = api_version
    add_module(inventory, read_from_netbox=False)
    handler = make_handler(inventory)

    handler.update_object(NBModule)

    (req_type, data), = module_requests(handler)
    assert req_type == "POST"
    assert {k: v for k, v in data.items() if k == "replicate_components"} == expected


def test_module_update_does_not_carry_replicate_components(inventory):
    inventory.netbox_api_version = NETBOX_WITH_REPLICATION_CONTROL
    module = add_module(inventory, read_from_netbox=True)
    handler = make_handler(inventory)

    handler.update_object(NBModule)

    (req_type, data), = module_requests(handler)
    assert req_type == "PATCH"
    assert "replicate_components" not in data
    assert "replicate_components" not in module.data


# --- independent of slot order and of the types netbox-sync created before ---

def own_module_type(inventory, model, part_number=None, manufacturer="HPE"):
    """A module type netbox-sync created in an earlier run, read back from NetBox."""

    module_type = existing_module_type(inventory, model, part_number, manufacturer)
    module_type.data["tags"] = [inventory.get_by_data(NBTag, data={"name": NetBoxHandler.primary_tag})]
    return module_type


@pytest.mark.parametrize("order", [("unnamed", "named"), ("named", "unnamed")])
def test_part_number_fallback_model_does_not_hide_a_name_match(source, order):
    library = existing_module_type(source.inventory, "Lib Adapter HPE", "P123", "HPE")
    existing_module_type(source.inventory, "Lib Adapter BRCM", "P123", "Broadcom")
    parts = {
        "unnamed": {"part_number": "P123", "inventory_type": "NIC", "product_name": "Unknown"},
        "named": {"part_number": "P123", "inventory_type": "NIC", "product_name": "Lib Adapter HPE"},
    }

    resolved = {name: source.resolve_module_type(parts[name]) for name in order}

    assert resolved["named"] is library
    assert resolved["unnamed"].data.get("model") == "P123"


def test_types_created_in_an_earlier_run_are_not_reused_for_other_parts(source):
    own = own_module_type(source.inventory, "Model A", "P123", "Vendor A")

    module_type = source.resolve_module_type({"model": "Model B", "part_number": "P123",
                                              "manufacturer": "Vendor B", "inventory_type": "NIC"})

    assert module_type is not own
    assert module_type.data.get("model") == "Model B"


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
def test_part_number_added_to_an_own_type_in_this_run_is_not_reused(source, order):
    own_module_type(source.inventory, "Model A", None, "Vendor A")
    parts = {
        "A": {"model": "Model A", "part_number": "P123", "manufacturer": "Vendor A", "inventory_type": "NIC"},
        "B": {"model": "Model B", "part_number": "P123", "manufacturer": "Vendor B", "inventory_type": "NIC"},
    }

    resolved = {name: source.resolve_module_type(parts[name]) for name in order}

    assert resolved["B"].data.get("model") == "Model B"
