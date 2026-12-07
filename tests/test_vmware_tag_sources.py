# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
The 'parent_folder_1' and 'parent_folder_2' tag sources: the tags of the folder an object is
organized in (1 level up) and of the folder that folder is organized in (2 levels up).

The 'cluster' tag source: the tags of the cluster a host is part of, or of the cluster of the host
a VM runs on. A VM is organized in folders and never has a cluster as a parent.

vcsim serves no tag API usable by the vcf-sdk, so the tag session is faked.
"""
from types import SimpleNamespace

import pytest
from pyVmomi import vim

from module.netbox.object_classes import NBDevice, NBVM
from module.sources.vmware import connection as vmware_connection
from module.sources.vmware.connection import VMWareHandler


@pytest.fixture(autouse=True)
def dynamic_id(monkeypatch):
    """The vSphere automation SDK is optional, the tag call only needs type and id."""
    monkeypatch.setattr(vmware_connection, "DynamicID",
                        lambda **kwargs: SimpleNamespace(**kwargs), raising=False)


class _Datacenter(vim.Datacenter):
    """vim.Datacenter with a plain name and no vCenter connection behind it."""

    def __init__(self, mo_id, name):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)

    name = property(lambda self: self._name)
    parent = property(lambda self: None)


class _Folder(vim.Folder):
    """vim.Folder with a plain name and parent."""

    def __init__(self, mo_id, name, parent):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_parent", parent)

    name = property(lambda self: self._name)
    parent = property(lambda self: self._parent)


class _ClusterComputeResource(vim.ClusterComputeResource):
    """vim.ClusterComputeResource with a plain name and parent."""

    def __init__(self, mo_id, name, parent):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_parent", parent)

    name = property(lambda self: self._name)
    parent = property(lambda self: self._parent)


class _ComputeResource(vim.ComputeResource):
    """vim.ComputeResource (the single host 'cluster' of a standalone host) with a plain name and parent."""

    def __init__(self, mo_id, name, parent):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_parent", parent)

    name = property(lambda self: self._name)
    parent = property(lambda self: self._parent)


class _HostSystem(vim.HostSystem):
    """vim.HostSystem with a plain name and parent."""

    def __init__(self, mo_id, name, parent):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_parent", parent)

    name = property(lambda self: self._name)
    parent = property(lambda self: self._parent)


class _VirtualMachine(vim.VirtualMachine):
    """vim.VirtualMachine with a plain name, folder and the host it runs on."""

    def __init__(self, mo_id, name, parent, host=None):
        super().__init__(mo_id)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_parent", parent)
        object.__setattr__(self, "_runtime", SimpleNamespace(host=host))

    name = property(lambda self: self._name)
    parent = property(lambda self: self._parent)
    runtime = property(lambda self: self._runtime)


# datacenter "DC" / its VM folder "vm" / "Dept" / "Prod"; every folder and the datacenter carry one tag
DATACENTER = _Datacenter("datacenter-1", "DC")
VM_ROOT = _Folder("group-v1", "vm", DATACENTER)
DEPT = _Folder("group-v2", "Dept", VM_ROOT)
PROD = _Folder("group-v3", "Prod", DEPT)
# the host folder "host" of the datacenter holds the cluster "Cluster1" with the host "esx01", and the
# standalone host "esx02", which is part of its single host compute resource
HOST_ROOT = _Folder("group-h1", "host", DATACENTER)
CLUSTER = _ClusterComputeResource("domain-c1", "Cluster1", HOST_ROOT)
CLUSTER_HOST = _HostSystem("host-1", "esx01", CLUSTER)
STANDALONE = _ComputeResource("domain-s1", "esx02", HOST_ROOT)
STANDALONE_HOST = _HostSystem("host-2", "esx02", STANDALONE)
# the datacenter is tagged too, its tag must never show up as a folder tag
TAGS_BY_OBJECT = {"datacenter-1": ["dc"], "group-v1": ["root"], "group-v2": ["dept"], "group-v3": ["prod"],
                  "group-h1": ["host-root"], "domain-c1": ["cluster"], "domain-s1": ["standalone"],
                  "host-1": ["esx01"], "host-2": ["esx02"], "vm-3": ["app01"]}


class _Tagging:
    """The parts of the vSphere tagging API get_vmware_object_tags() uses."""

    def __init__(self):

        class _Tag:
            @staticmethod
            def get(tag_id):
                return SimpleNamespace(name=tag_id, description="", category_id="cat-1")

        class _TagAssociation:
            @staticmethod
            def list_attached_tags(dynamic_id):
                return TAGS_BY_OBJECT.get(dynamic_id.id, [])

        self.Tag, self.TagAssociation = _Tag, _TagAssociation


def _object_tags(inventory, obj, vm_tag_source=None, host_tag_source=None):
    handler = object.__new__(VMWareHandler)
    handler.inventory = inventory
    handler.name = "test"
    handler.source_tag = "Source: test"
    handler.tag_session = SimpleNamespace(tagging=_Tagging())
    handler.settings = SimpleNamespace(tag_name_include_category=False, vm_tag_source=vm_tag_source,
                                       host_tag_source=host_tag_source)
    return [tag.get_display_name() for tag in handler.collect_object_tags(obj)]


def _vm_tags(inventory, vm, tag_source):
    return _object_tags(inventory, vm, vm_tag_source=tag_source)


@pytest.mark.parametrize("tag_source, expected", [
    (["parent_folder_1"], ["prod"]),
    (["parent_folder_2"], ["dept"]),
    (["parent_folder_1", "parent_folder_2"], ["prod", "dept"]),
])
def test_parent_folder_tags_come_from_one_and_two_levels_up(inventory, tag_source, expected):
    vm = _VirtualMachine("vm-1", "web01", PROD)

    assert _vm_tags(inventory, vm, tag_source) == expected


def test_no_second_folder_above_the_top_folder_of_a_datacenter(inventory):
    # the VM sits in the datacenter's VM folder itself, the next level up is the datacenter
    vm = _VirtualMachine("vm-2", "db01", VM_ROOT)

    assert _vm_tags(inventory, vm, ["parent_folder_1", "parent_folder_2"]) == ["root"]


def test_vm_gets_the_tags_of_the_cluster_of_its_host(inventory):
    vm = _VirtualMachine("vm-3", "app01", PROD, host=CLUSTER_HOST)

    assert _vm_tags(inventory, vm, ["cluster"]) == ["cluster"]


def test_vm_on_a_standalone_host_gets_the_tags_of_its_compute_resource(inventory):
    vm = _VirtualMachine("vm-4", "app02", PROD, host=STANDALONE_HOST)

    assert _vm_tags(inventory, vm, ["cluster"]) == ["standalone"]


def test_vm_without_a_host_gets_no_cluster_tags(inventory):
    vm = _VirtualMachine("vm-5", "app03", PROD)

    assert _vm_tags(inventory, vm, ["cluster"]) == []


def test_cluster_tags_next_to_the_other_vm_tag_sources(inventory):
    vm = _VirtualMachine("vm-3", "app01", PROD, host=CLUSTER_HOST)

    assert _vm_tags(inventory, vm, ["object", "parent_folder_1", "cluster", "datacenter"]) == \
        ["app01", "prod", "cluster", "dc"]


def test_a_failed_cluster_tag_lookup_makes_the_tags_of_a_vm_unknown(inventory, monkeypatch):
    vm = _VirtualMachine("vm-3", "app01", PROD, host=CLUSTER_HOST)

    def list_attached_tags(dynamic_id):
        if dynamic_id.id == "domain-c1":
            raise ConnectionError("tagging service unavailable")
        return TAGS_BY_OBJECT.get(dynamic_id.id, [])

    tagging = _Tagging()
    monkeypatch.setattr(tagging.TagAssociation, "list_attached_tags", staticmethod(list_attached_tags))
    handler = object.__new__(VMWareHandler)
    handler.inventory = inventory
    handler.name = "test"
    handler.source_tag = "Source: test"
    handler.tag_session = SimpleNamespace(tagging=tagging)
    handler.settings = SimpleNamespace(tag_name_include_category=False, vm_tag_source=["object", "cluster"])

    assert handler.collect_object_tags(vm) is None


def test_host_gets_the_tags_of_its_cluster_once(inventory):
    # a ClusterComputeResource is a ComputeResource too, it must not be found a second time
    assert _object_tags(inventory, CLUSTER_HOST, host_tag_source=["cluster"]) == ["cluster"]


def test_standalone_host_gets_the_tags_of_its_compute_resource(inventory):
    assert _object_tags(inventory, STANDALONE_HOST, host_tag_source=["cluster"]) == ["standalone"]


def test_host_cluster_tags_next_to_the_other_host_tag_sources(inventory):
    assert _object_tags(inventory, CLUSTER_HOST, host_tag_source=["object", "cluster", "datacenter"]) == \
        ["esx01", "cluster", "dc"]


class _ClusterTagging:
    """A tagging API where only clusters carry a tag, 'cluster-tag', whatever their id is."""

    def __init__(self):

        class _Tag:
            @staticmethod
            def get(tag_id):
                return SimpleNamespace(name=tag_id, description="", category_id="cat-1")

        class _TagAssociation:
            @staticmethod
            def list_attached_tags(dynamic_id):
                return ["cluster-tag"] if dynamic_id.type == "ClusterComputeResource" else []

        self.Tag, self.TagAssociation = _Tag, _TagAssociation


def _sdk_objects(sdk, object_type):
    view = sdk.viewManager.CreateContainerView(sdk.rootFolder, [object_type], True)
    try:
        return {obj.name: obj for obj in view.view}
    finally:
        view.Destroy()


def _in_a_cluster(host):
    return isinstance(getattr(host, "parent", None), vim.ClusterComputeResource)


def test_vms_and_hosts_get_the_tags_of_their_cluster_from_vcsim(vmware_source, inventory, sdk):
    vmware_source.settings.vm_tag_source = ["cluster"]
    vmware_source.settings.host_tag_source = ["cluster"]
    vmware_source.settings.tag_name_include_category = False
    vmware_source.tag_session = SimpleNamespace(tagging=_ClusterTagging())

    vmware_source.apply()

    sdk_vms = _sdk_objects(sdk, vim.VirtualMachine)
    vms = inventory.get_all_items(NBVM)
    assert any(_in_a_cluster(sdk_vms[vm.get_display_name()].runtime.host) for vm in vms)
    for vm in vms:
        expected = _in_a_cluster(sdk_vms[vm.get_display_name()].runtime.host)
        assert ("cluster-tag" in vm.get_tags()) is expected, vm.get_display_name()

    sdk_hosts = _sdk_objects(sdk, vim.HostSystem)
    for host in inventory.get_all_items(NBDevice):
        expected = _in_a_cluster(sdk_hosts[host.get_display_name()])
        assert ("cluster-tag" in host.get_tags()) is expected, host.get_display_name()
