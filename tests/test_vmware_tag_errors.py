# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
A failed vCenter tag lookup must not end the sync, and it must not count as "no tags":
the object's tags are unknown for this run.

* get_vmware_object_tags() and collect_object_tags() return None for unknown tags and a
  list otherwise, so callers can't mistake one for the other.
* the tags synced to a host or VM in previous runs stay when its tags are unknown.
* a VM whose tags are unknown is skipped if 'vm_exclude_by_tag_filter' is set: it might be
  excluded.

vcsim serves no tag API usable by the vcf-sdk, so the tag session is faked.
"""
from types import SimpleNamespace

import pytest
from pyVmomi import vim

from module.common.misc import grab
from module.netbox import primary_tag_name
from module.netbox.object_classes import NBCluster, NBClusterType, NBSite, NBTag, NBVM
from module.sources import instantiate_sources
from module.sources.vmware import connection as vmware_connection
from module.sources.vmware.connection import VMWareHandler


@pytest.fixture(autouse=True)
def dynamic_id(monkeypatch):
    """The vSphere automation SDK is optional, the tag call only needs type and id."""
    monkeypatch.setattr(vmware_connection, "DynamicID",
                        lambda **kwargs: SimpleNamespace(**kwargs), raising=False)


class _Folder(vim.Folder):
    """vim.Folder with a plain name and no vCenter connection behind it."""

    def __init__(self, mo_id, name):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)

    name = property(lambda self: self._name)
    parent = property(lambda self: None)


class _VirtualMachine(vim.VirtualMachine):
    """vim.VirtualMachine with a plain name and folder."""

    def __init__(self, mo_id, name, parent):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_parent", parent)

    name = property(lambda self: self._name)
    parent = property(lambda self: self._parent)


class _Tagging:
    """The parts of the vSphere tagging API get_vmware_object_tags() uses. A request for one of
    the listed objects, tags or categories raises, as a vCenter error or timeout would."""

    def __init__(self, failing_objects=(), failing_tags=(), failing_categories=()):
        tags = {"tag-1": SimpleNamespace(name="prod", description="", category_id="cat-1")}

        class _Tag:
            @staticmethod
            def get(tag_id):
                if tag_id in failing_tags:
                    raise RuntimeError("simulated vCenter error")
                return tags[tag_id]

        class _Category:
            @staticmethod
            def get(category_id):
                if category_id in failing_categories:
                    raise RuntimeError("simulated vCenter error")
                return SimpleNamespace(name="env")

        class _TagAssociation:
            @staticmethod
            def list_attached_tags(dynamic_id):
                if dynamic_id.id in failing_objects:
                    raise RuntimeError("simulated vCenter error")
                return ["tag-1"]

        self.Tag, self.Category, self.TagAssociation = _Tag, _Category, _TagAssociation


def _handler(inventory, tagging, include_category=False):
    handler = object.__new__(VMWareHandler)
    handler.inventory = inventory
    handler.name = "test"
    handler.source_tag = "Source: test"
    handler.tag_session = SimpleNamespace(tagging=tagging)
    handler.settings = SimpleNamespace(tag_name_include_category=include_category,
                                       vm_tag_source=["object", "parent_folder_1"])
    return handler


FOLDER = _Folder("group-v1", "Prod")
VM = _VirtualMachine("vm-1", "web01", FOLDER)


def _names(tags):
    return [tag.get_display_name() for tag in tags]


def test_tags_are_collected_from_all_tag_sources(inventory):
    handler = _handler(inventory, _Tagging())

    assert _names(handler.collect_object_tags(VM)) == ["prod", "prod"]


@pytest.mark.parametrize("failing", ["vm-1", "group-v1"], ids=["own tags", "folder tags"])
def test_a_failed_tag_lookup_makes_the_tags_unknown(inventory, failing):
    handler = _handler(inventory, _Tagging(failing_objects={failing}))

    assert handler.collect_object_tags(VM) is None


def test_a_failed_tag_definition_lookup_makes_the_tags_unknown(inventory):
    handler = _handler(inventory, _Tagging(failing_tags={"tag-1"}))

    assert handler.get_vmware_object_tags(VM) is None


def test_a_failed_category_lookup_makes_the_tags_unknown(inventory):
    # without its category the tag would be synced under another name
    handler = _handler(inventory, _Tagging(failing_categories={"cat-1"}), include_category=True)

    assert handler.get_vmware_object_tags(VM) is None


def test_no_object_has_no_tags(inventory):
    handler = _handler(inventory, _Tagging())

    assert handler.get_vmware_object_tags(None) == []
    assert handler.collect_object_tags(None) == []


def _source_for_device_vm_sync(inventory):
    src = object.__new__(VMWareHandler)
    src.inventory = inventory
    src.name = "test"
    src.source_tag = "Source: test"
    src.object_cache = dict()
    src.settings = SimpleNamespace(
        match_vm_by_serial=True,
        match_vm_by_mac_address=True,
        match_vm_by_ip_address=True,
        overwrite_vm_platform=False,
        overwrite_vm_tenant=True,
        vm_role_relation=[],
        vm_interface_exclude_filter=None,
        set_primary_ip="when-undefined",
        vm_exclude_disk_sync=None,
        vm_exclude_disk_sync_by_tag=None,
        vm_status_on_create=None,
        vm_status_preserve=None,
    )
    return src


@pytest.mark.parametrize("tags_unknown, kept", [(True, True), (False, False)],
                         ids=["tags unknown: kept", "tags read: removed"])
def test_synced_tags_stay_while_the_tags_are_unknown(inventory, tags_unknown, kept):
    site = inventory.add_object(NBSite, data={"name": "site1"}, read_from_netbox=True)
    cluster_type = inventory.add_object(NBClusterType, data={"name": "vmware"}, read_from_netbox=True)
    cluster = inventory.add_object(NBCluster, data={"name": "c1", "type": cluster_type, "scope": site},
                                   read_from_netbox=True)
    synced_tag = inventory.add_object(NBTag, data={"name": "prod", "description": primary_tag_name},
                                      read_from_netbox=True)
    vm = inventory.add_object(NBVM, data={"name": "web01", "cluster": cluster, "status": "active"},
                              read_from_netbox=True)
    vm.add_tags([synced_tag])

    # no vCenter tags in the data, as when they couldn't be read
    _source_for_device_vm_sync(inventory).add_device_vm_to_inventory(
        NBVM, object_data={"name": "web01", "cluster": cluster, "status": "active"},
        pnic_data=dict(), vnic_data=dict(), vcenter_tags_unknown=tags_unknown)

    assert ("prod" in _names(grab(vm, "data.tags", fallback=list()))) is kept


def _vcsim_source(load_config, vmware_settings, monkeypatch, extra_settings=""):
    load_config(vmware_settings + extra_settings)
    source = instantiate_sources()[0]
    assert source.init_successful
    # every tag lookup fails
    monkeypatch.setattr(source, "collect_object_tags", lambda _obj: None)
    return source


def test_vms_with_unknown_tags_are_skipped_with_an_exclude_filter(vcsim, inventory, load_config,
                                                                   vmware_settings, monkeypatch):
    source = _vcsim_source(load_config, vmware_settings, monkeypatch, "vm_exclude_by_tag_filter = no-sync\n")

    inventory.resolve_relations()
    source.apply()

    assert list(inventory.get_all_items(NBVM)) == [], "VMs with unknown tags were synced"
    assert len(source.objects_skipped_with_unknown_tags) > 0


def test_vms_with_unknown_tags_are_synced_without_an_exclude_filter(vcsim, inventory, load_config,
                                                                     vmware_settings, monkeypatch):
    source = _vcsim_source(load_config, vmware_settings, monkeypatch)

    inventory.resolve_relations()
    source.apply()

    assert len(list(inventory.get_all_items(NBVM))) > 0
    assert source.objects_skipped_with_unknown_tags == []
