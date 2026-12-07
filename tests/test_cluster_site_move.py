# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""Moving a cluster to another site (issue #642).

NetBox validates the site of a cluster against its hosts, and the site of every host and VM
against their cluster. When a cluster which already has a site moves to another one, each
single request is rejected because the other objects still refer to the old site:

    {'scope': ['2 devices are assigned as hosts for this cluster but are not in site Site Other']}
    {'cluster': ['The assigned cluster belongs to a different site (Site Moved)']}
    {'cluster': ['The selected cluster (cluster-hvr) is not assigned to this site (Site Other).']}

FakeNetBox keeps the NetBox record of every object, answers requests like NetBox does and
rejects exactly these cases (plus a scope type without a scope id). The tests show that the
order of requests netbox-sync sends converges. They do not prove that NetBox enforces nothing
else; that part was checked against NetBox 4.7.6.
"""

import types
from unittest.mock import Mock

import pytest

from module.netbox.connection import NetBoxHandler
from module.netbox.object_classes import (
    NBCluster, NBClusterGroup, NBClusterType, NBDevice, NBIPAddress, NBObjectList, NBSite, NBVM, NetBoxObject,
)
from module.sources.openstack.connection import OpenStackHandler

# the fixture "cloud" of the OpenStack source tests
# noinspection PyUnresolvedReferences
from tests.test_openstack_source import cloud  # noqa: F401


def as_record(value):
    """A value the way NetBox reports it: references as ids."""

    if isinstance(value, NBObjectList):
        return [{"id": item.nb_id} for item in value]
    if isinstance(value, NetBoxObject):
        return value.nb_id or None
    if isinstance(value, list):
        return [{"id": item} if isinstance(item, int) else item for item in value]
    return value


class FakeNetBox:
    """The NetBox records of all objects and the validation of the sites of clusters, hosts and VMs."""

    def __init__(self, inventory):
        self.records = dict()
        self.requests = list()
        self.rejected = list()
        self.next_id = 1000
        for object_class in NetBoxObject.__subclasses__():
            for nb_object in inventory.get_all_items(object_class):
                if nb_object.nb_id:
                    self.records[(object_class, nb_object.nb_id)] = \
                        {key: as_record(value) for key, value in nb_object.data.items()}

    def cluster_site(self, cluster_id):
        record = self.records.get((NBCluster, cluster_id)) or dict()
        if "site" in record and record.get("site") is not None:
            return record["site"]
        if record.get("scope_type") == "dcim.site":
            return record.get("scope_id")
        return None

    def check(self, object_class, nb_id, record):
        """Returns the error NetBox reports for this record, or None."""

        if object_class is NBCluster:
            if bool(record.get("scope_type")) != bool(record.get("scope_id")):
                return "scope type and scope id go together"
            site = record.get("site") if record.get("site") is not None else \
                record.get("scope_id") if record.get("scope_type") == "dcim.site" else None
            if nb_id is not None and site is not None:
                hosts = [r for (c, i), r in self.records.items()
                         if c is NBDevice and r.get("cluster") == nb_id and r.get("site") != site]
                if hosts:
                    return f"{len(hosts)} devices are assigned as hosts for this cluster but are not in site {site}"

        if object_class in (NBDevice, NBVM) and record.get("cluster") is not None:
            cluster_site = self.cluster_site(record.get("cluster"))
            if cluster_site is not None and record.get("site") is not None and record.get("site") != cluster_site:
                return f"the cluster belongs to a different site ({cluster_site})"

        return None

    def request(self, object_class, req_type="GET", data=None, params=None, nb_id=None):
        data = {key: as_record(value) for key, value in (data or dict()).items()}
        self.requests.append((object_class, req_type, nb_id, data))

        if req_type == "DELETE":
            self.records.pop((object_class, nb_id), None)
            return True

        if req_type == "POST":
            record = dict(data)
        else:
            record = {**self.records.get((object_class, nb_id), dict()), **data}

        error = self.check(object_class, nb_id if req_type != "POST" else None, record)
        if error is not None:
            self.rejected.append((object_class.name, nb_id, data, error))
            return None

        if req_type == "POST":
            self.next_id += 1
            nb_id = self.next_id
        record["id"] = nb_id
        self.records[(object_class, nb_id)] = record

        return dict(record)

    def site_of(self, object_class, nb_id):
        if object_class is NBCluster:
            return self.cluster_site(nb_id)
        return self.records[(object_class, nb_id)].get("site")


def make_handler(inventory, netbox):
    handler = object.__new__(NetBoxHandler)
    handler.inventory = inventory
    handler.settings = types.SimpleNamespace(prune_enabled=True)
    handler.resolved_dependencies = set()
    handler.query_current_data = Mock()
    handler.request = netbox.request
    return handler


SITE_MOVED, SITE_OTHER = 1, 2
CLUSTER = 10
HOSTS = {20: "host01", 21: "host02"}
VMS = {30: "vm01", 31: "vm02", 32: "vm03"}


def read_from_netbox(inventory, scoped, cluster_site):
    """The objects as the run reads them from NetBox before the source parses vCenter."""

    sites = {nb_id: inventory.add_object(NBSite, data={"id": nb_id, "name": name}, read_from_netbox=True)
             for nb_id, name in [(SITE_MOVED, "Site Moved"), (SITE_OTHER, "Site Other")]}
    inventory.add_object(NBClusterType, data={"id": 1, "name": "VMware ESXi"}, read_from_netbox=True)
    cluster_data = {"id": CLUSTER, "name": "cluster-hvr", "type": {"id": 1}}
    if scoped:
        cluster_data.update(scope_type="dcim.site" if cluster_site else None, scope_id=cluster_site)
    else:
        cluster_data["site"] = {"id": cluster_site} if cluster_site else None
    cluster = inventory.add_object(NBCluster, data=cluster_data, read_from_netbox=True)
    hosts = [inventory.add_object(NBDevice, data={"id": nb_id, "name": name, "site": {"id": SITE_MOVED},
                                                  "cluster": {"id": CLUSTER}}, read_from_netbox=True)
             for nb_id, name in HOSTS.items()]
    vms = [inventory.add_object(NBVM, data={"id": nb_id, "name": name, "site": {"id": SITE_MOVED},
                                            "cluster": {"id": CLUSTER}}, read_from_netbox=True)
           for nb_id, name in VMS.items()]
    for nb_object in [cluster, *hosts, *vms]:
        nb_object.resolve_relations()
    return sites, cluster, hosts, vms


def source_moves_everything_to(site, cluster, hosts, vms, scoped):
    """What the vmware source does with cluster_site_relation pointing at another site."""

    if scoped:
        cluster.update(data={"name": "cluster-hvr", "scope_type": "dcim.site", "scope_id": site})
    else:
        cluster.update(data={"name": "cluster-hvr", "site": site})
    for host in hosts:
        host.update(data={"name": host.data["name"], "site": site, "cluster": cluster})
    for vm in vms:
        vm.update(data={"name": vm.data["name"], "site": site, "cluster": cluster})


@pytest.mark.parametrize("api_version, scoped", [("4.3.0", True), ("4.1.0", False)], ids=["scope", "site"])
def test_cluster_moves_to_another_site_with_its_hosts_and_vms(inventory, api_version, scoped):
    inventory.netbox_api_version = api_version
    sites, cluster, hosts, vms = read_from_netbox(inventory, scoped, cluster_site=SITE_MOVED)
    netbox = FakeNetBox(inventory)

    source_moves_everything_to(sites[SITE_OTHER], cluster, hosts, vms, scoped)
    make_handler(inventory, netbox).update_instance()

    assert netbox.rejected == []
    assert netbox.site_of(NBCluster, CLUSTER) == SITE_OTHER
    assert {netbox.site_of(NBDevice, nb_id) for nb_id in HOSTS} == {SITE_OTHER}
    assert {netbox.site_of(NBVM, nb_id) for nb_id in VMS} == {SITE_OTHER}


@pytest.mark.parametrize("api_version, scoped", [("4.3.0", True), ("4.1.0", False)], ids=["scope", "site"])
def test_cluster_gets_its_first_site_without_a_rejected_request(inventory, api_version, scoped):
    inventory.netbox_api_version = api_version
    sites, cluster, hosts, vms = read_from_netbox(inventory, scoped, cluster_site=None)
    netbox = FakeNetBox(inventory)

    source_moves_everything_to(sites[SITE_OTHER], cluster, hosts, vms, scoped)
    make_handler(inventory, netbox).update_instance()

    assert netbox.rejected == []
    assert netbox.site_of(NBCluster, CLUSTER) == SITE_OTHER
    assert {netbox.site_of(NBDevice, nb_id) for nb_id in HOSTS} == {SITE_OTHER}


def test_cluster_which_stays_in_its_site_is_not_touched(inventory):
    sites, cluster, hosts, vms = read_from_netbox(inventory, scoped=True, cluster_site=SITE_MOVED)
    netbox = FakeNetBox(inventory)

    source_moves_everything_to(sites[SITE_MOVED], cluster, hosts, vms, scoped=True)
    make_handler(inventory, netbox).update_instance()

    assert netbox.requests == []


def test_updating_a_moving_cluster_twice_clears_its_scope_once(inventory, caplog):
    caplog.set_level("INFO", logger="NetBox-Sync")
    sites, cluster, hosts, vms = read_from_netbox(inventory, scoped=True, cluster_site=SITE_MOVED)
    new_scope = {"name": "cluster-hvr", "scope_type": "dcim.site", "scope_id": sites[SITE_OTHER]}

    cluster.update(data=new_scope)
    assert cluster.unset_items == ["scope_type", "scope_id"]
    cluster.unset_items.clear()
    cluster.update(data=new_scope)

    assert cluster.unset_items == []
    assert caplog.text.count("moves from 'Site Moved' to 'Site Other'") == 1
    assert sorted(cluster.deferred_items) == ["scope_id", "scope_type"]


def test_cluster_without_a_scope_in_netbox_is_never_cleared(inventory, caplog):
    """The site is created by this run, like a cluster_site_relation which names a new site."""

    caplog.set_level("INFO", logger="NetBox-Sync")
    sites, cluster, hosts, vms = read_from_netbox(inventory, scoped=True, cluster_site=None)
    new_site = inventory.add_update_object(NBSite, data={"name": "Site New"})
    new_scope = {"name": "cluster-hvr", "scope_type": "dcim.site", "scope_id": new_site}

    cluster.update(data=new_scope)
    cluster.update(data=new_scope)

    assert cluster.unset_items == []
    assert "moves from" not in caplog.text
    assert sorted(cluster.deferred_items) == ["scope_id", "scope_type"]


def test_cluster_keeps_its_scope_while_a_host_stays_in_the_old_site(inventory, caplog):
    """A host this run doesn't move (e.g. one the source no longer reports) blocks the move in NetBox."""

    sites, cluster, hosts, vms = read_from_netbox(inventory, scoped=True, cluster_site=SITE_MOVED)
    netbox = FakeNetBox(inventory)

    source_moves_everything_to(sites[SITE_OTHER], cluster, hosts[:1], vms, scoped=True)
    make_handler(inventory, netbox).update_instance()

    scope_cleared = [data for object_class, _, _, data in netbox.requests
                     if object_class is NBCluster and "scope_id" in data and data["scope_id"] is None]
    assert scope_cleared == []
    assert netbox.site_of(NBCluster, CLUSTER) == SITE_MOVED
    assert "can't move to 'Site Other' while its hosts host02 stay in another site" in caplog.text


def test_new_cluster_is_created_with_its_scope(inventory):
    site = inventory.add_object(NBSite, data={"id": SITE_OTHER, "name": "Site Other"}, read_from_netbox=True)
    inventory.add_object(NBClusterType, data={"id": 1, "name": "VMware ESXi"}, read_from_netbox=True)
    cluster = inventory.add_update_object(NBCluster, data={"name": "cluster-new", "type": {"name": "VMware ESXi"},
                                                           "scope_type": "dcim.site", "scope_id": site})
    netbox = FakeNetBox(inventory)

    make_handler(inventory, netbox).update_instance()

    posts = [data for object_class, req_type, _, data in netbox.requests if req_type == "POST"]
    assert posts == [{"name": "cluster-new", "type": 1, "scope_type": "dcim.site", "scope_id": SITE_OTHER}]
    assert netbox.site_of(NBCluster, cluster.nb_id) == SITE_OTHER


def test_openstack_zone_moves_to_another_site(cloud):  # noqa: F811
    """cluster_site_relation of an OpenStack source changes for a zone which NetBox already holds."""

    inventory = cloud.inventory
    old_site = inventory.add_object(NBSite, data={"id": 1, "name": "Old Site"}, read_from_netbox=True)
    inventory.add_object(NBClusterGroup, data={"id": 2, "name": "Openstack"}, read_from_netbox=True)
    inventory.add_object(NBClusterType, data={"id": 3, "name": "Openstack"}, read_from_netbox=True)
    zone = inventory.add_object(NBCluster, data={"id": 4, "name": "zone.example", "group": {"id": 2},
                                                 "type": {"id": 3}, "scope_type": "dcim.site", "scope_id": 1},
                                read_from_netbox=True)
    # a hypervisor synced before carries its host_ip as primary IP, that's how the source finds it in a new site
    host_ip = inventory.add_object(NBIPAddress, data={"id": 7, "address": "10.0.0.2/32"}, read_from_netbox=True)
    host = inventory.add_object(NBDevice, data={"id": 5, "name": "compute1.example", "site": {"id": 1},
                                                "cluster": {"id": 4}, "primary_ip4": {"id": 7}},
                                read_from_netbox=True)
    vm = inventory.add_object(NBVM, data={"id": 6, "name": "app.example.org", "site": {"id": 1},
                                          "cluster": {"id": 4}}, read_from_netbox=True)
    for nb_object in (zone, host_ip, host, vm):
        nb_object.resolve_relations()
    netbox = FakeNetBox(inventory)

    OpenStackHandler("cloud").apply()
    assert [device.nb_id for device in inventory.get_all_items(NBDevice)] == [host.nb_id]
    make_handler(inventory, netbox).update_instance()

    assert netbox.rejected == []
    new_site = netbox.site_of(NBCluster, zone.nb_id)
    assert new_site not in (None, old_site.nb_id)
    assert inventory.get_by_id(NBSite, nb_id=new_site).get_display_name() == "Cloud"
    assert netbox.site_of(NBDevice, host.nb_id) == new_site
    assert netbox.site_of(NBVM, vm.nb_id) == new_site
