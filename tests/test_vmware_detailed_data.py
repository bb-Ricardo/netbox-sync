"""
A value in the VMware Tools detailed data can contain "=", such as prettyName='NAME=' from a
guest whose OS release could not be parsed (#663). It must not abort the run.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from module.sources.vmware.connection import VMWareHandler


def _platform_of(detailed_data):
    src = object.__new__(VMWareHandler)
    src.name = "test"
    src.settings = MagicMock(
        skip_vm_templates=False, skip_srm_placeholder_vms=False, vm_name_regex=None,
        vm_exclude_by_tag_filter=None, set_source_name_as_cluster_group=False,
        vm_disk_and_ram_in_decimal=False, skip_vm_platform=False)
    src.inventory = MagicMock(netbox_api_version="4.1.0")
    src.parsing_vms_the_first_time = False
    src.parsing_objects_to_reevaluate = False
    src.processed_vm_uuid = list()
    src.processed_vm_object_keys = set()
    src.processed_vm_names = dict()
    src.objects_to_reevaluate = list()
    for method in ["get_parent_object_by_class", "get_object_from_cache", "get_vm_tenant_name",
                   "collect_object_tags", "get_site_name", "add_device_vm_to_inventory"]:
        setattr(src, method, MagicMock())
    src.get_object_name = MagicMock(return_value="name")
    src.get_run_cache = MagicMock(return_value=dict())
    src.get_object_relation = MagicMock(side_effect=lambda name, relation, fallback=None: fallback or [])
    src.passes_filter = MagicMock(return_value=True)
    src.vm_passes_resource_pool_filter = MagicMock(return_value=True)
    src.get_object_custom_fields = MagicMock(return_value=dict())

    config = SimpleNamespace(
        instanceUuid="50000000-0000-0000-0000-00000000000a", uuid=None, template=False, guestFullName="Other Linux",
        extraConfig=[SimpleNamespace(key="guestInfo.detailed.data", value=detailed_data)])
    vm = SimpleNamespace(
        name="vm1", config=config, runtime=SimpleNamespace(powerState="poweredOn", host=None),
        guest=None)

    src.add_virtual_machine(vm)

    return src.add_device_vm_to_inventory.call_args.kwargs["object_data"]["platform"]["name"]


@pytest.mark.parametrize("pretty_name, platform", [
    ("NAME=", "Other Linux"),
    ("Appliance (build=7)", "Appliance (build=7)"),
])
def test_detailed_data_value_with_equals_sign(pretty_name, platform):
    assert _platform_of(f"familyName='Linux' prettyName='{pretty_name}'") == platform
