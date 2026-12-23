# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

import datetime
import pprint
import re
import ssl
from ipaddress import ip_address, ip_interface
from urllib.parse import unquote
from itertools import zip_longest

import urllib3
import requests
import http
# noinspection PyUnresolvedReferences
from packaging import version
# noinspection PyUnresolvedReferences
from pyVim import connect
# noinspection PyUnresolvedReferences
from pyVmomi import vim, vmodl
# noinspection PyUnresolvedReferences
from pyVmomi.VmomiSupport import VmomiJSONEncoder

from module.sources.common.source_base import SourceBase
from module.sources.vmware.config import VMWareConfig
from module.sources.vmware.property_cache import PropertyCache
from module.common.logging import get_logger, DEBUG3
from module.common.misc import grab, dump, get_string_or_none, plural, quoted_split
from module.common.support import normalize_mac_address
from module.netbox.inventory import NetBoxInventory
from module.netbox import *
from module.netbox.object_classes import NetBoxMappings

vsphere_automation_sdk_available = True
try:
    # noinspection PyUnresolvedReferences
    from com.vmware.vapi.std_client import DynamicID
    # noinspection PyUnresolvedReferences
    from vmware.vapi.vsphere.client import create_vsphere_client
except ImportError:
    vsphere_automation_sdk_available = False

log = get_logger()


# noinspection PyTypeChecker
class VMWareHandler(SourceBase):
    """
    Source class to import data from a vCenter instance and add/update NetBox objects based on gathered information
    """

    dependent_netbox_objects = [
        NBTag,
        NBManufacturer,
        NBDeviceType,
        NBPlatform,
        NBClusterType,
        NBClusterGroup,
        NBDeviceRole,
        NBSite,
        NBSiteGroup,
        NBLocation,
        NBRegion,
        NBCluster,
        NBDevice,
        NBVM,
        NBVMInterface,
        NBInterface,
        NBIPAddress,
        NBPrefix,
        NBTenant,
        NBVRF,
        NBVLAN,
        NBVLANGroup,
        NBCustomField,
        NBVirtualDisk,
        NBMACAddress
    ]

    # maps the long interface name a CDP/LLDP neighbor can report to the short forms which are
    # commonly used as interface name in NetBox and the other way around: Fa0/16 <> FastEthernet0/16
    # the first entry which matches a reported name wins, longer prefixes need to be listed first
    interface_name_prefixes = [
        ("HundredGigabitEthernet", ["HundredGigE", "Hu"]),
        ("FiftyGigabitEthernet", ["FiftyGigE", "Fi"]),
        ("FortyGigabitEthernet", ["FortyGigE", "Fo"]),
        ("TwentyFiveGigabitEthernet", ["TwentyFiveGigE", "25GigE", "Twe", "TF"]),
        ("TenGigabitEthernet", ["TenGigE", "Te"]),
        # Huawei style 10G
        ("XGigabitEthernet", ["XGE", "XGi"]),
        ("GigabitEthernet", ["GigE", "Gi", "GE"]),
        ("FastEthernet", ["Fa"]),
        ("Ethernet", ["Eth", "Et"])
    ]

    source_type = "vmware"

    # how many levels of resource pools or folders are walked when building an object path,
    # vCenter itself allows far fewer
    object_path_max_depth = 20

    # field lengths of the NetBox VM model (see NBVM.data_model), used to warn about
    # names and descriptions vm_name_regex derives that NetBox would cut
    vm_name_max_length = 64
    vm_description_max_length = 200

    # number of objects whose properties are requested from vCenter in one go. Bounds the memory
    # the prefetched properties take, a VM 'config' with all its devices can be a few hundred KB.
    prefetch_chunk_size = 250

    # internal vars
    session = None
    tag_session = None
    property_cache = None

    # instance UUIDs (lower case) of all VMs in this vCenter, read before the VMs are parsed. None if
    # they could not be read: then no NetBox VM object is protected as another VM's object.
    live_vm_uuids = None
    # NetBox VM objects this run has given to a vCenter VM: object -> the VM's instance UUID (or name)
    claimed_vms = None

    site_name = None

    # values a BIOS reports when the vendor left the SMBIOS fields unset, plus the dummy vendor/model
    # used for hosts where nothing better is known. None of these identify real hardware.
    unknown_hardware_identifiers = ["Default string", "NA", "N/A", "None", "Null", "oem", "o.e.m",
                                    "to be filled by o.e.m.", "Unknown", "Generic Vendor", "Generic Model"]

    # NetBox interface types for Fibre Channel HBAs, keyed by the adapter port speed in Gbit
    fc_hba_interface_types = {
        1: "1gfc-sfp",
        2: "2gfc-sfp",
        4: "4gfc-sfp",
        8: "8gfc-sfpp",
        16: "16gfc-sfpp",
        32: "32gfc-sfp28",
        64: "64gfc-qsfpp",
        128: "128gfc-qsfp28"
    }

    def __init__(self, name=None):

        if name is None:
            raise ValueError(f"Invalid value for attribute 'name': '{name}'.")

        self.inventory = NetBoxInventory()
        self.name = name

        # parse settings
        settings_handler = VMWareConfig()
        settings_handler.source_name = self.name
        self.settings = settings_handler.parse()

        self.set_source_tag()
        self.site_name = f"vCenter: {name}"

        # index of NetBox interface id to the cable terminated on it, compiled on demand
        self.cable_index = None

        # cables are only read from and written to NetBox if this source is meant to maintain them
        if self.settings.sync_host_cables is True:
            if version.parse(self.inventory.netbox_api_version) < version.parse(NBCable.min_netbox_version):
                log.warning(f"Option 'sync_host_cables' needs NetBox version {NBCable.min_netbox_version} "
                            f"or newer. Disabling it for source '{name}'.")
                self.settings.sync_host_cables = False
            else:
                self.dependent_netbox_objects = self.dependent_netbox_objects + [NBCable]

        if self.settings.enabled is False:
            log.info(f"Source '{name}' is currently disabled. Skipping")
            return

        self._sdk_instance = None
        self.create_sdk_session()

        if self.session is None:
            log.info(f"Source '{name}' is currently unavailable. Skipping")
            return

        self.create_api_session()

        self.init_successful = True

        # names of VMs skipped because their vCenter tags couldn't be read
        self.objects_skipped_with_unknown_tags = list()

        # instantiate source specific vars
        self.network_data = {
            "vswitch": dict(),
            "pswitch": dict(),
            "host_pgroup": dict(),
            "dpgroup": dict(),
            "dpgroup_ports": dict()
        }
        self.processed_host_names = dict()
        self.processed_vm_names = dict()
        self.processed_vm_uuid = list()
        self.processed_vm_object_keys = set()
        self.live_vm_uuids = None
        self.claimed_vms = dict()
        self.object_cache = dict()
        self.object_path_cache = dict()
        self.parsing_vms_the_first_time = True
        self.objects_to_reevaluate = list()
        self.parsing_objects_to_reevaluate = False

    @classmethod
    def get_interface_name_variants(cls, name):
        """
        return all spellings of an interface name a CDP/LLDP neighbor reported

        A neighbor can report the long name of a port ("FastEthernet0/16") while the very same
        interface is named with a short form in NetBox ("Fa0/16") or the other way around.
        Comparing names is done case-insensitive, that's why only one spelling per variant
        is returned.

        Parameters
        ----------
        name: str
            interface name as reported by the neighbor

        Returns
        -------
        list: of all name variants, empty if no name was reported
        """

        name = get_string_or_none(name)
        if name is None:
            return list()

        variants = [name]
        name_lower = name.lower()

        for long_prefix, short_prefixes in cls.interface_name_prefixes:

            remainder = None
            if name_lower.startswith(long_prefix.lower()):
                remainder = name[len(long_prefix):]
            else:
                for short_prefix in short_prefixes:
                    if not name_lower.startswith(short_prefix.lower()):
                        continue
                    short_remainder = name[len(short_prefix):]
                    # "Te0/1" uses the short form, "TenGigE0/1" just starts with the same letters
                    if len(short_remainder) > 0 and (short_remainder[0].isdigit() or short_remainder[0] in "/-"):
                        remainder = short_remainder
                        break

            if remainder is None:
                continue

            variants.append(f"{long_prefix}{remainder}")
            variants.extend([f"{x}{remainder}" for x in short_prefixes])
            break

        return list(dict.fromkeys(variants))

    @staticmethod
    def get_pnic_neighbor(hint):
        """
        extract the neighbor a physical host interface reported via CDP or LLDP

        CDP is preferred as it reports the name of the connected switch directly. LLDP
        reports the same information in a list of key/value parameters.

        Parameters
        ----------
        hint: vim.host.PhysicalNic.NetworkHint
            network hint of a single physical interface as returned by QueryNetworkHint()

        Returns
        -------
        (dict, None): "system_name", "port_id", "port_description" and "protocol" of the
                      reported neighbor, None if this interface reported no usable neighbor
        """

        if hint is None:
            return None

        connected_switch_port = grab(hint, "connectedSwitchPort")
        if connected_switch_port is not None:
            system_name = get_string_or_none(grab(connected_switch_port, "systemName")) or \
                          get_string_or_none(grab(connected_switch_port, "devId"))

            if system_name is not None:
                return {
                    "system_name": system_name,
                    "port_id": get_string_or_none(grab(connected_switch_port, "portId")),
                    "port_description": None,
                    "protocol": "CDP"
                }

        lldp_info = grab(hint, "lldpInfo")
        if lldp_info is not None:

            parameters = dict()
            for parameter in grab(lldp_info, "parameter", fallback=list()):
                key = get_string_or_none(grab(parameter, "key"))
                value = get_string_or_none(grab(parameter, "value"))
                if key is not None and value is not None:
                    parameters[key.lower()] = value

            system_name = parameters.get("system name") or parameters.get("systemname")

            # the port id is the interface name of the neighbor (i.e.: "XGigabitEthernet0/0/14")
            port_id = parameters.get("port id") or parameters.get("portid")
            if port_id is None:
                port_id = get_string_or_none(grab(lldp_info, "portId"))

            # the port description is maintained by the switch admin (i.e.: "MAIN-DETAIL12/Eth1")
            port_description = parameters.get("port description") or parameters.get("portdescription")

            if system_name is not None:
                return {
                    "system_name": system_name,
                    "port_id": port_id,
                    "port_description": port_description,
                    "protocol": "LLDP"
                }

        return None

    @staticmethod
    def get_cable_interface_ids(cable):
        """
        return the NetBox IDs of all interfaces a cable is terminated on

        Parameters
        ----------
        cable: NBCable
            the cable object to read the terminations from

        Returns
        -------
        list: of NetBox interface IDs
        """

        interface_ids = list()
        for side in ["a_terminations", "b_terminations"]:
            for termination in grab(cable, f"data.{side}", fallback=list()):

                if not isinstance(termination, dict):
                    continue
                if termination.get("object_type") != NBInterface.object_type:
                    continue
                if isinstance(termination.get("object_id"), int):
                    interface_ids.append(termination.get("object_id"))

        return interface_ids

    def get_cable_for_interface_id(self, interface_id):
        """
        return the cable which is terminated on a NetBox interface

        All cables are looked at only once, cables added afterwards are added to the index
        by add_cable_to_neighbor().

        Parameters
        ----------
        interface_id: int
            NetBox ID of the interface to find the cable for

        Returns
        -------
        (NBCable, None): the cable terminated on this interface, None if there is none
        """

        if self.cable_index is None:
            self.cable_index = dict()
            for cable in self.inventory.get_all_items(NBCable):
                for cable_interface_id in self.get_cable_interface_ids(cable):
                    self.cable_index.setdefault(cable_interface_id, cable)

        return self.cable_index.get(interface_id)

    def get_device_by_neighbor_name(self, name):
        """
        find the NetBox device a CDP/LLDP neighbor reported as its system name

        An exact match always wins. A neighbor can report a FQDN while the device is named
        with its short name in NetBox (or the other way around), that's why short names are
        compared as well. A short name match is only accepted if it is unambiguous and if it
        does not compare two different domains with each other.

        Parameters
        ----------
        name: str
            system name the neighbor reported

        Returns
        -------
        (NBDevice, None): the matching device, None if there was no or no unique match
        """

        name = get_string_or_none(name)
        if name is None:
            return None

        name = name.lower()
        short_name = name.split(".")[0]

        short_name_matches = list()
        for device in self.inventory.get_all_items(NBDevice):

            device_name = get_string_or_none(grab(device, "data.name"))
            if device_name is None:
                continue

            device_name = device_name.lower()
            if device_name == name:
                return device

            # "sw01.dc1.example.com" and "sw01.dc2.example.com" are not the same device
            if "." in name and "." in device_name:
                continue

            if device_name.split(".")[0] == short_name:
                short_name_matches.append(device)

        if len(short_name_matches) == 1:
            return short_name_matches[0]

        if len(short_name_matches) > 1:
            log.debug(f"Neighbor '{name}' matches more than one {NBDevice.name} in NetBox: "
                      f"{[grab(x, 'data.name') for x in short_name_matches]}")

        return None

    def get_interface_by_neighbor_port(self, device, port_names):
        """
        find the interface of a device which matches one of the port names a neighbor reported

        Parameters
        ----------
        device: NBDevice
            the device to look for the interface on
        port_names: list
            port names reported by the neighbor, in the order they should be tried

        Returns
        -------
        (NBInterface, None): the matching interface, None if none of the names matched
        """

        if device is None:
            return None

        wanted_names = list()
        for port_name in port_names:
            wanted_names.extend([x.lower() for x in self.get_interface_name_variants(port_name)])

        if len(wanted_names) == 0:
            return None

        device_interfaces = dict()
        for interface in self.inventory.get_all_interfaces(device):
            interface_name = get_string_or_none(grab(interface, "data.name"))
            if interface_name is not None:
                device_interfaces.setdefault(interface_name.lower(), interface)

        for wanted_name in dict.fromkeys(wanted_names):
            if device_interfaces.get(wanted_name) is not None:
                return device_interfaces.get(wanted_name)

        return None

    def add_cable_to_neighbor(self, host_interface, neighbor, host_name, pnic_name):
        """
        add a cable between a physical host interface and the switch port its CDP/LLDP neighbor reported

        A cable is only added if the reported switch and switch port were both found in NetBox and
        if neither of the two interfaces is connected with a cable already. Cables which were created
        by this source before are claimed again so they don't end up being marked as orphaned.

        Parameters
        ----------
        host_interface: NBInterface
            interface object of the physical host interface
        neighbor: dict
            neighbor data as returned by get_pnic_neighbor()
        host_name: str
            name of the host this interface belongs to, used for logging
        pnic_name: str
            name of the physical interface, used for logging
        """

        if host_interface is None or neighbor is None:
            return

        log_name = f"Neighbor of interface '{pnic_name}' on host '{host_name}'"

        switch_object = self.get_device_by_neighbor_name(neighbor.get("system_name"))
        if switch_object is None:
            log.debug2(f"{log_name}: {NBDevice.name} '{neighbor.get('system_name')}' not found in NetBox. "
                       f"Not adding a cable.")
            return

        port_names = [neighbor.get("port_id"), neighbor.get("port_description")]
        switch_interface = self.get_interface_by_neighbor_port(switch_object, port_names)
        if switch_interface is None:
            log.debug2(f"{log_name}: no interface matching {[x for x in port_names if x is not None]} found on "
                       f"{NBDevice.name} '{grab(switch_object, 'data.name')}'. Not adding a cable.")
            return

        host_interface_id = getattr(host_interface, "nb_id", 0)
        switch_interface_id = getattr(switch_interface, "nb_id", 0)

        # a cable can only reference interfaces which exist in NetBox.
        # an interface which was just discovered gets its cable during the next run
        if host_interface_id == 0 or switch_interface_id == 0:
            log.debug2(f"{log_name}: {NBInterface.name} '{host_interface.get_display_name()}' or "
                       f"'{switch_interface.get_display_name()}' does not exist in NetBox yet. "
                       f"A cable can be added during the next run.")
            return

        existing_cable = self.get_cable_for_interface_id(host_interface_id) or \
            self.get_cable_for_interface_id(switch_interface_id)

        if existing_cable is not None:

            existing_interface_ids = self.get_cable_interface_ids(existing_cable)

            if host_interface_id in existing_interface_ids and switch_interface_id in existing_interface_ids:
                log.debug2(f"{log_name}: cable '{existing_cable.get_display_name()}' already exists")

                # a cable this source added before is still valid and must not be marked as orphaned.
                # a cable which somebody else created stays untouched and unmanaged
                if self.source_tag in existing_cable.get_tags():
                    existing_cable.set_source(self)
            else:
                log.debug(f"{log_name}: {NBInterface.name} '{host_interface.get_display_name()}' or "
                          f"'{switch_interface.get_display_name()}' is already connected with cable "
                          f"'{existing_cable.get_display_name()}'. Not adding a cable.")

            return

        log.debug2(f"{log_name}: reported via {neighbor.get('protocol')} as "
                   f"'{neighbor.get('system_name')}' port '{neighbor.get('port_id')}'")

        cable_object = self.inventory.add_object(NBCable, source=self, data={
            # a label is not mandatory in NetBox and stays empty, the terminations name this cable
            "label": "",
            "a_terminations": [{"object_type": NBInterface.object_type, "object_id": host_interface_id}],
            "b_terminations": [{"object_type": NBInterface.object_type, "object_id": switch_interface_id}],
            "status": "connected"
        })

        for interface_id in [host_interface_id, switch_interface_id]:
            self.cable_index[interface_id] = cable_object

    def create_sdk_session(self):
        """
        Initialize SDK session with vCenter

        Returns
        -------
        bool: if initialization was successful or not
        """

        if self.session is not None:
            return True

        log.debug(f"Starting vCenter SDK connection to '{self.settings.host_fqdn}'")

        ssl_context = ssl.create_default_context()
        if self.settings.validate_tls_certs is False:
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE

        connection_params = dict(
            host=self.settings.host_fqdn,
            port=self.settings.port,
            sslContext=ssl_context
        )

        # uses connect.SmartStubAdapter
        if self.settings.proxy_host is not None and self.settings.proxy_port is not None:
            connection_params.update(
                httpProxyHost=self.settings.proxy_host,
                httpProxyPort=self.settings.proxy_port,
            )

        # uses connect.SmartConnect
        else:
            connection_params.update(
                user=self.settings.username,
                pwd=self.settings.password,
            )

        def_exception_text = f"Unable to connect to vCenter instance " \
                             f"'{self.settings.host_fqdn}' on port {self.settings.port}."

        try:
            if self.settings.proxy_host is not None and self.settings.proxy_port is not None:
                smart_stub = connect.SmartStubAdapter(**connection_params)
                self._sdk_instance = vim.ServiceInstance('ServiceInstance', smart_stub)
                content = self._sdk_instance.RetrieveContent()
                content.sessionManager.Login(self.settings.username, self.settings.password, None)
            else:

                self._sdk_instance = connect.SmartConnect(**connection_params)

            self.session = self._sdk_instance.RetrieveContent()

        except vim.fault.InvalidLogin as e:
            log.error(f"{def_exception_text} {e.msg}")
            return False
        except vim.fault.NoPermission as e:
            log.error(f"{def_exception_text} User {self.settings.username} does not have required permission. {e.msg}")
            return False
        except Exception as e:
            log.error(f"{def_exception_text} Reason: {e}")
            return False

        log.info(f"Successfully connected to vCenter SDK '{self.settings.host_fqdn}'")

        return True

    def create_api_session(self):
        """
        Initialize API session with vCenter

        Returns
        -------
        bool: if initialization was successful or not
        """

        if self.tag_session is not None:
            return True

        source_tag_settings_list = [
            self.settings.cluster_tag_source,
            self.settings.host_tag_source,
            self.settings.vm_tag_source
        ]

        # check if vm tag syncing is configured
        if source_tag_settings_list.count(None) == len(source_tag_settings_list):
            return False

        if vsphere_automation_sdk_available is False:
            log.warning("Unable to import the Python 'vcf-sdk' package (successor of the archived "
                        "'vsphere-automation-sdk', which no longer imports on Python 3.12+ with "
                        "setuptools >= 82), run 'pip install --upgrade vcf-sdk'. Tag syncing will be disabled.")
            return False

        log.debug(f"Starting vCenter API connection to '{self.settings.host_fqdn}'")

        # create a requests session to enable/disable TLS verification
        session = requests.session()
        session.verify = self.settings.validate_tls_certs

        # disable TLS insecure warnings if user explicitly switched off validation
        if self.settings.validate_tls_certs is False:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        # adds proxy to the session
        if self.settings.proxy_host is not None and self.settings.proxy_port is not None:
            session.proxies.update({
                "http": f"http://{self.settings.proxy_host}:{self.settings.proxy_port}",
                "https": f"http://{self.settings.proxy_host}:{self.settings.proxy_port}",
            })

        try:
            self.tag_session = create_vsphere_client(
                server=f"{self.settings.host_fqdn}:{self.settings.port}",
                username=self.settings.username,
                password=self.settings.password,
                session=session)

        except Exception as e:
            log.warning(f"Unable to connect to vCenter API instance "
                        f"'{self.settings.host_fqdn}' on port {self.settings.port}: {e}")
            log.warning("Tag syncing will be disabled.")
            return False

        log.info(f"Successfully connected to vCenter API '{self.settings.host_fqdn}'")

        return True

    def finish(self):

        # closing tag session
        if self._sdk_instance is not None:
            try:
                connect.Disconnect(self._sdk_instance)
            except Exception as e:
                log.error(f"unable to close vCenter SDK connection: {e}")

        # closing SDK session
        if self.tag_session is not None:
            try:
                del self.tag_session
            except Exception as e:
                log.error(f"unable to close vCenter API instance connection: {e}")

    def apply(self):
        """
        Main source handler method. This method is called for each source from "main" program
        to retrieve data from it source and apply it to the NetBox inventory.

        Every update of new/existing objects fot this source has to happen here.
        """

        log.info(f"Query data from vCenter: '{self.settings.host_fqdn}'")

        """
        Mapping of object type keywords to view types and handlers

        iterate over all VMs twice.

        To handle VMs with the same name in a cluster we first
        iterate over all VMs and look only at the active ones
        and sync these first.
        Then we iterate a second time to catch the rest.

        This has been implemented to support migration scenarios
        where you create the same machines with a different setup
        like a new version or something. This way NetBox will be
        updated primarily with the actual active VM data.

        # disabled, no useful information at this moment
            "virtual switch": {
                "view_type": vim.DistributedVirtualSwitch,
                "view_handler": self.add_virtual_switch
            },

        """
        object_mapping = {
            # nothing is synced from folders, their names, parents and tags are retrieved in one
            # go here instead of one by one while walking up the inventory tree
            "folder": {
                "view_type": vim.Folder,
                "view_handler": None
            },
            # the same for resource pools (and vApps), walked for VM resource pool paths
            "resource pool": {
                "view_type": vim.ResourcePool,
                "view_handler": None
            },
            "datacenter": {
                "view_type": vim.Datacenter,
                "view_handler": self.add_datacenter
            },
            "cluster": {
                "view_type": vim.ClusterComputeResource,
                "view_handler": self.add_cluster
            },
            "single host cluster": {
                "view_type": vim.ComputeResource,
                "view_handler": self.add_cluster
            },
            "network": {
                "view_type": vim.dvs.DistributedVirtualPortgroup,
                "view_handler": self.add_port_group
            },
            "host": {
                "view_type": vim.HostSystem,
                "view_handler": self.add_host
            },
            "virtual machine": {
                "view_type": vim.VirtualMachine,
                "view_handler": self.add_virtual_machine
            },
            "offline virtual machine": {
                "view_type": vim.VirtualMachine,
                "view_handler": self.add_virtual_machine
            }
        }

        # skip virtual machines which are reported offline
        if self.settings.skip_offline_vms is True:
            log.info("Skipping offline VMs")
            del object_mapping["offline virtual machine"]

        for view_name, view_details in object_mapping.items():

            # test if session is still alive
            try:
                self.session.sessionManager.currentSession.key
            except (vim.fault.NotAuthenticated, AttributeError, http.client.RemoteDisconnected):
                log.info("No existing vCenter session found.")
                self.session = None
                self.tag_session = None
                self.create_sdk_session()
                self.create_api_session()

            if self.session is None:
                log.error("Recreating session failed")
                break

            if self.property_cache is None or self.property_cache.stub is not self._sdk_instance._stub:
                self.property_cache = PropertyCache.for_stub(self._sdk_instance._stub)

            view_data = {
                "container": self.session.rootFolder,
                "type": [view_details.get("view_type")],
                "recursive": True
            }

            try:
                container_view = self.session.viewManager.CreateContainerView(**view_data)
            except Exception as e:
                log.error(f"Problem creating vCenter view for '{view_name}s': {e}")
                continue

            view_objects = grab(container_view, "view")

            if view_objects is None:
                log.error(f"Creating vCenter view for '{view_name}s' failed!")
                continue

            if view_name != "offline virtual machine":
                log.debug("vCenter returned '%d' %s%s" % (len(view_objects), view_name, plural(len(view_objects))))
            else:
                self.parsing_vms_the_first_time = False
                log.debug("Iterating over all virtual machines a second time ")

                # VMs parsed in the first run are skipped by add_virtual_machine() anyway,
                # don't request their properties again
                view_objects = [x for x in view_objects
                                if self.get_vmware_object_key(x) not in self.processed_vm_object_keys]

            if view_name == "virtual machine":
                self.live_vm_uuids = self.collect_vm_instance_uuids(container_view)

            view_handler = view_details.get("view_handler")

            for obj in self.iterate_prefetched(view_objects, view_details.get("view_type")):

                if view_handler is None:
                    continue

                if log.level == DEBUG3:
                    try:
                        dump(obj)
                    except Exception as e:
                        log.error(e)

                # noinspection PyArgumentList
                view_handler(obj)

            container_view.Destroy()

        self.parsing_objects_to_reevaluate = True
        log.info("Parsing objects which were marked to be reevaluated")

        # request the properties of all objects to reevaluate in one go as well
        prefetched_objects_to_reevaluate = dict()
        for object_type in [vim.HostSystem, vim.VirtualMachine]:
            objects = [x for x in self.objects_to_reevaluate if isinstance(x, object_type)]
            for prefetched_obj in self.prefetch_properties(objects, object_type):
                prefetched_objects_to_reevaluate[self.get_vmware_object_key(prefetched_obj)] = prefetched_obj

        for obj in self.objects_to_reevaluate:

            obj = prefetched_objects_to_reevaluate.get(self.get_vmware_object_key(obj), obj)

            if isinstance(obj, vim.HostSystem):
                self.add_host(obj)
            elif isinstance(obj, vim.VirtualMachine):
                self.add_virtual_machine(obj)
            else:
                log.error(f"Unable to handle reevaluation of {obj} (type: {type(obj)})")

        if self.property_cache is not None:
            self.property_cache.evict(list(prefetched_objects_to_reevaluate.values()))

        self.update_basic_data()

    @staticmethod
    def passes_filter(name, include_filter, exclude_filter):
        """
        checks if object name passes a defined object filter.

        Parameters
        ----------
        name: str
            name of the object to check
        include_filter: regex object
            A regex object of include filter
        exclude_filter: regex object
            A regex object of exclude filter

        Returns
        -------
        bool: True if all filter passed, otherwise False
        """

        # first includes
        if include_filter is not None and not include_filter.match(name):
            log.debug(f"Object '{name}' did not match include filter '{include_filter.pattern}'. Skipping")
            return False

        # second excludes
        if exclude_filter is not None and exclude_filter.match(name):
            log.debug(f"Object '{name}' matched exclude filter '{exclude_filter.pattern}'. Skipping")
            return False

        return True

    @staticmethod
    def hardware_identifier_is_unknown(value):
        """
        checks if a hardware identifier (vendor, model, asset tag) reported for a host
        is a placeholder rather than a real value.

        Parameters
        ----------
        value: str
            identifier to check

        Returns
        -------
        bool: True if value is unset or one of the known placeholders, otherwise False
        """

        if value is None:
            return True

        return value.lower() in [x.lower() for x in VMWareHandler.unknown_hardware_identifiers]

    @staticmethod
    def fc_hba_interface_type(speed, model=None):
        """
        Determine a NetBox interface type for a Fibre Channel host bus adapter.

        The adapter model string is used first: the first "<n>G"/"<n>Gb" capability in
        the model is taken, i.e. "QLE2700/QLE2800 32/64G SP/DP Fibre Channel Adapter"
        yields 32. This keeps the NetBox type stable even when a port loses link and
        reports speed 0. Only when the model gives no speed the live port speed reported
        by vCenter is used (1, 2, 4, 8, 16, 32, 64 or 128 Gbit). If no speed can be
        determined the type "other" is returned.

        Parameters
        ----------
        speed: int, str
            port speed in Gbit as reported by vCenter
        model: str
            adapter model string used to derive the speed

        Returns
        -------
        str: a NetBox interface type
        """

        if isinstance(model, str):
            speed_match = re.search(r"(\d+)(?:/\d+)*Gb?", model)
            if speed_match is not None:
                model_speed = int(speed_match.group(1))
                if model_speed in VMWareHandler.fc_hba_interface_types:
                    return VMWareHandler.fc_hba_interface_types[model_speed]

        try:
            speed = int(speed)
        except (TypeError, ValueError):
            speed = None

        if speed in VMWareHandler.fc_hba_interface_types:
            return VMWareHandler.fc_hba_interface_types[speed]

        return "other"

    @staticmethod
    def fc_hba_wwn(port_wwn):
        """
        Convert a port WWN from the decimal notation vCenter reports to the colon
        separated 16 hex digit notation NetBox expects.

        Parameters
        ----------
        port_wwn: int, str
            port world wide name in decimal notation

        Returns
        -------
        str, None: "xx:xx:xx:xx:xx:xx:xx:xx" or None if no WWN was provided
        """

        if port_wwn is None:
            return None

        try:
            port_wwn = int(port_wwn)
        except (TypeError, ValueError):
            return None

        # pyVmomi reads an unset WWN as 0, which is no valid WWN
        if port_wwn <= 0:
            return None

        hex_wwn = f"{port_wwn:016x}"

        return ":".join(hex_wwn[i:i + 2] for i in range(0, 16, 2)).upper()

    @classmethod
    def fc_hba_ports(cls, host_bus_adapters, host_name=None):
        """
        Return the Fibre Channel HBAs of a host, one per port.

        With FC-NVMe enabled ESXi lists every FC port twice: as a SCSI adapter and as an
        NVMe adapter (storageProtocol "nvme") with the same PCI address and port WWN.
        Of such a pair only the SCSI adapter is returned. An NVMe adapter without a SCSI
        counterpart is kept.

        Parameters
        ----------
        host_bus_adapters: list
            the host's config.storageDevice.hostBusAdapter
        host_name: str
            name of the host, only used for logging

        Returns
        -------
        list: Fibre Channel HBAs in the order vCenter reports them
        """

        ports = dict()
        for hba in host_bus_adapters or list():

            if not isinstance(hba, vim.host.FibreChannelHba):
                continue

            port_wwn = cls.fc_hba_wwn(grab(hba, "portWorldWideName"))

            # adapters without a WWN are passed on as they are, the caller skips them
            if port_wwn is None:
                ports[id(hba)] = hba
                continue

            # both adapters of an FC-NVMe port share the PCI address and the port WWN
            port = (port_wwn, grab(hba, "pci"))

            current = ports.get(port)
            if current is None:
                ports[port] = hba
                continue

            if grab(current, "storageProtocol") == "nvme" and grab(hba, "storageProtocol") != "nvme":
                ports[port], dropped = hba, current
            else:
                dropped = hba

            log.debug2(f"FC HBA '{grab(dropped, 'device')}' of host '{host_name}' lists the same port "
                       f"as '{grab(ports[port], 'device')}' (WWN {port_wwn}). Skipping")

        return list(ports.values())

    def get_site_name(self, object_type, object_name, cluster_name=""):
        """
        Return a site name for a NBCluster or NBDevice depending on config options
        host_site_relation and cluster_site_relation

        Parameters
        ----------
        object_type: (NBCluster, NBDevice)
            object type to check site relation for
        object_name: str
            object name to check site relation for
        cluster_name: str
            cluster name of NBDevice to check for site name

        Returns
        -------
        str: site name if a relation was found
        """

        if object_type not in [NBCluster, NBDevice]:
            raise ValueError(f"Object must be a '{NBCluster.name}' or '{NBDevice.name}'.")

        log.debug2(f"Trying to find site name for {object_type.name} '{object_name}'")

        # check if site was provided in config
        relation_name = "host_site_relation" if object_type == NBDevice else "cluster_site_relation"

        site_name = self.get_object_relation(object_name, relation_name)

        # check if cluster is in a different site than the host and override the site name if so
        if object_type == NBDevice:
            site_name = self.get_site_name(NBCluster, cluster_name)
            if site_name is not None:
                log.debug2(f"Found a matching cluster site for {object_name}, using site '{site_name}'. Overriding host site relation '{relation_name}'")
            else:
                site_name = self.get_object_relation(object_name, relation_name)
                # set deault site name if no relation was found
                if site_name is None:
                    site_name = self.site_name
                    log.debug2(f"No site relation for {type(object_name)}: '{object_name}' found, using default site '{site_name}'")

        # set default site name for devices
        if site_name is None and object_type == NBDevice:
            site_name = self.site_name
            log.debug(f"No site relation for '{object_name}' found, using default site '{site_name}'")

        # set the site for cluster to None if None-keyword ("<NONE>") is set via cluster_site_relation
        if object_type == NBCluster and site_name == "<NONE>":
            site_name = None
            log.debug2(f"Site relation for '{object_name}' set to None")

        log.debug2(f"Returning site name '{site_name}' for {object_type.name} '{object_name}'.")

        return site_name

    def get_scope_type(self, object_type, object_name):
        """
        Retrieve the scope_type for a NBCluster instance by object name or from the config option
        cluster_scope_type_relation

        Note: Only NBCluster is supported as the object_type.

        Parameters
        ----------
        object_type: object type
            The NetBox object type (must be NBCluster).
        object_name: str
            The name of the object to look up.

        Returns
        -------
        str or None: scope type if one is found, otherwise None
        """

        # Validate object type
        if object_type != NBCluster:
            raise ValueError(f"Object type must be '{NBCluster.name}'.")

        # get scope type from relation config
        relation_name = "cluster_scope_type_relation"
        scope_type = self.get_object_relation(object_name, relation_name)
        log.debug(f"Retrieved scope type '{scope_type}' for {object_type.name} '{object_name}' from relation '{relation_name}'.")

        # if the scope_type is a list, use the first element
        if scope_type is not None and type(scope_type) is list:
            scope_type_list = scope_type
            scope_type = scope_type_list[0] if len(scope_type_list) > 0 else None
            log.debug(f"Scope type for {object_type.name} '{object_name}' is a list, using first element: '{scope_type}'")

        # if scope_type is not a str, return None
        if type(scope_type) is not str:
            log.debug(f"scope_type is type: {type(scope_type)}, not str")
            return None

        # set scope_type to None if it is configured as "<NONE>"
        if scope_type == "<NONE>":
            log.debug(f"Scope type for {object_type.name} '{object_name}' is set to None")
            return None

        log.debug2(f"Returning scope type '{scope_type}' for {object_type.name} '{object_name}'.")
        return scope_type

    def get_scope_id(self, object_type, object_name):
        """
        Retrieve the scope_id for a NBCluster instance by object name or from the config option
        cluster_scope_id_relation

        Note: Only NBCluster is supported as the object_type.

        Parameters
        ----------
        object_type: type
            The NetBox object type (must be NBCluster).
        object_name: str
            The name of the object to look up.

        Returns
        -------
        str or None: scope id if one is found, otherwise None
        """
        # Validate object type
        if object_type != NBCluster:
            raise ValueError(f"Object type must be '{NBCluster.name}'.")

        # get scope id from relation config
        relation_name = "cluster_scope_id_relation"
        scope_id = self.get_object_relation(object_name, relation_name)

        # return None if scope_id is None or not a string
        if scope_id is None:
            log.debug(f"No scope id found for {object_name}.")
            return None
        if type(scope_id) is not str:
            log.debug(f"scope_id is type: {type(scope_id)}, not str")
            return None

        log.debug2(f"Retrieved scope id '{scope_id}' for {object_type.name} '{object_name}' from relation '{relation_name}'. End of method.")

        return scope_id

    def get_object_based_on_macs(self, object_type, mac_list=None):
        """
        Try to find a NetBox object based on list of MAC addresses.

        Iterate over all interfaces of this object type and compare MAC address with list of desired MAC
        addresses. If match was found store related machine object and count every correct match.

        If exactly one machine with matching interfaces was found then this one will be returned.

        If two or more machines with matching MACs are found compare the two machines with
        the highest amount of matching interfaces. If the ration of matching interfaces
        exceeds 2.0 then the top matching machine is chosen as desired object.

        If the ration is below 2.0 then None will be returned. The probability is too low that
        this one is the correct one.

        None will also be returned if no machine was found at all.

        Parameters
        ----------
        object_type: (NBDevice, NBVM)
            type of NetBox device to find in inventory
        mac_list: list
            a list of MAC addresses to compare against NetBox interface objects

        Returns
        -------
        (NBDevice, NBVM, None): object instance of found device, otherwise None
        """

        object_to_return = None

        if object_type not in [NBDevice, NBVM]:
            raise ValueError(f"Object must be a '{NBVM.name}' or '{NBDevice.name}'.")

        if mac_list is None or not isinstance(mac_list, list) or len(mac_list) == 0:
            return

        interface_typ = NBInterface if object_type == NBDevice else NBVMInterface

        objects_with_matching_macs = dict()
        matching_object = None

        for interface in self.inventory.get_index_candidates(interface_typ, "mac_address", mac_list):

            if grab(interface, "data.mac_address") in mac_list:

                matching_object = grab(interface, f"data.{interface.secondary_key}")
                if not isinstance(matching_object, (NBDevice, NBVM)):
                    continue

                log.debug2("Found matching MAC '%s' on %s '%s'" %
                           (grab(interface, "data.mac_address"), object_type.name,
                            matching_object.get_display_name(including_second_key=True)))

                if objects_with_matching_macs.get(matching_object) is None:
                    objects_with_matching_macs[matching_object] = 1
                else:
                    objects_with_matching_macs[matching_object] += 1

        # try to find object based on amount of matching MAC addresses
        num_devices_witch_matching_macs = len(objects_with_matching_macs.keys())

        if num_devices_witch_matching_macs == 1 and isinstance(matching_object, (NBDevice, NBVM)):

            log.debug2("Found one %s '%s' based on MAC addresses and using it" %
                       (object_type.name, matching_object.get_display_name(including_second_key=True)))

            object_to_return = list(objects_with_matching_macs.keys())[0]

        elif num_devices_witch_matching_macs > 1:

            log.debug2(f"Found {num_devices_witch_matching_macs} {object_type.name}s with matching MAC addresses")

            # now select the two top matches
            first_choice, second_choice = \
                sorted(objects_with_matching_macs, key=objects_with_matching_macs.get, reverse=True)[0:2]

            first_choice_matches = objects_with_matching_macs.get(first_choice)
            second_choice_matches = objects_with_matching_macs.get(second_choice)

            log.debug2(f"The top candidate {first_choice.get_display_name()} with {first_choice_matches} matches")
            log.debug2(f"The second candidate {second_choice.get_display_name()} with {second_choice_matches} matches")

            # get ratio between
            matching_ration = first_choice_matches / second_choice_matches

            # only pick the first one if the ration exceeds 2
            if matching_ration >= 2.0:
                log.debug2(f"The matching ratio of {matching_ration} is high enough "
                           f"to select {first_choice.get_display_name()} as desired {object_type.name}")
                object_to_return = first_choice
            else:
                log.debug2("Both candidates have a similar amount of "
                           "matching interface MAC addresses. Using NONE of them!")

        return object_to_return

    def get_object_based_on_primary_ip(self, object_type, primary_ip4=None, primary_ip6=None):
        """
        Try to find a NBDevice or NBVM based on the primary IP address. If an exact
        match was found the device/vm object will be returned immediately without
        checking of the other primary IP address (if defined).

        Parameters
        ----------
        object_type: (NBDevice, NBVM)
            object type to look for
        primary_ip4: str
            primary IPv4 address of object to find
        primary_ip6: str
            primary IPv6 address of object to find

        Returns
        -------

        """

        def _matches_device_primary_ip(device_primary_ip, ip_needle):

            ip = None
            if device_primary_ip is not None and ip_needle is not None:
                if isinstance(device_primary_ip, NBIPAddress):
                    ip = grab(device_primary_ip, "data.address")

                elif isinstance(device_primary_ip, dict):
                    ip = grab(device_primary_ip, "address")

                elif isinstance(device_primary_ip, int):
                    ip = self.inventory.get_by_id(NBIPAddress, nb_id=device_primary_ip)
                    ip = grab(ip, "data.address")

                if ip is not None and ip.split("/")[0] == ip_needle:
                    return True

            return False

        if object_type not in [NBDevice, NBVM]:
            raise ValueError(f"Object must be a '{NBVM.name}' or '{NBDevice.name}'.")

        if primary_ip4 is None and primary_ip6 is None:
            return

        if primary_ip4 is not None:
            primary_ip4 = str(primary_ip4).split("/")[0]

        if primary_ip6 is not None:
            primary_ip6 = str(primary_ip6).split("/")[0]

        for device in self.inventory.get_primary_ip_candidates(object_type, [primary_ip4, primary_ip6]):

            if _matches_device_primary_ip(grab(device, "data.primary_ip4"), primary_ip4) is True:
                log.debug2(f"Found existing host '{device.get_display_name()}' "
                           f"based on the primary IPv4 '{primary_ip4}'")
                return device

            if _matches_device_primary_ip(grab(device, "data.primary_ip6"), primary_ip6) is True:
                log.debug2(f"Found existing host '{device.get_display_name()}' "
                           f"based on the primary IPv6 '{primary_ip6}'")
                return device

    def get_vmware_object_tags(self, obj):
        """
        Get tags from vCenter for submitted object.

        Parameters
        ----------
        obj
            pyvmomi object to retrieve tags for

        Returns
        -------
        tag_list: list, None
            list of NBTag objets retrieved from vCenter for this object, None if the tags
            couldn't be read: the object's tags are unknown, which is not the same as no tags
        """
        if obj is None:
            return list()

        tag_list = list()
        if self.tag_session is not None:

            # the tags of parent objects (folders, clusters, datacenters) are requested for each
            # VM and host, ask vCenter only once per object
            attached_tags_cache = self.get_run_cache("attached_tags")
            object_key = (grab(obj, "_wsdlName"), grab(obj, "_moId"))

            object_tag_ids = attached_tags_cache.get(object_key)
            if object_tag_ids is None:
                # noinspection PyBroadException
                try:
                    object_tag_ids = self.tag_session.tagging.TagAssociation.list_attached_tags(
                        DynamicID(type=object_key[0], id=object_key[1]))
                except Exception as e:
                    log.error(f"Unable to retrieve vCenter tags for '{obj.name}': {e}")
                    return None

                attached_tags_cache[object_key] = object_tag_ids

            # vCenter tags and categories by id: most objects share a few hundred tags, so each
            # is fetched once per run (per source) instead of once per object it's attached to
            tag_cache = self.__dict__.setdefault("_tag_cache", dict())
            tag_category_name_cache = self.__dict__.setdefault("_tag_category_name_cache", dict())

            for tag_id in object_tag_ids:

                # noinspection PyBroadException
                try:
                    tag = tag_cache.get(tag_id)
                    if tag is None:
                        tag = self.tag_session.tagging.Tag.get(tag_id)  # store the object
                        tag_cache[tag_id] = tag
                    tag_name = tag.name
                    tag_description = tag.description
                except Exception as e:
                    log.error(f"Unable to retrieve vCenter tag '{tag_id}' for '{obj.name}': {e}")
                    return None

                category_name = None
                if bool(self.settings.tag_name_include_category) is True:
                    # noinspection PyBroadException
                    try:
                        category_name = tag_category_name_cache.get(tag.category_id)
                        if category_name is None:
                            category_name = self.tag_session.tagging.Category.get(tag.category_id).name
                            tag_category_name_cache[tag.category_id] = category_name
                    except Exception as e:
                        # without its category the tag would get another name in NetBox
                        log.error(f"Unable to retrieve category of vCenter tag '{tag_name}' for '{obj.name}': {e}")
                        return None

                if tag_name is not None:
                    if tag_description is not None and len(f"{tag_description}") > 0:
                        tag_description = f"{primary_tag_name}: {tag_description}"
                    else:
                        tag_description = primary_tag_name

                    if category_name is not None:
                        tag_name = f"{category_name}:{tag_name}"

                    tag_list.append(self.inventory.add_update_object(NBTag, data={
                        "name": tag_name,
                        "description": tag_description
                    }))

        return tag_list

    def collect_object_tags(self, obj):
        """
        collect tags from object based on the config settings

        Parameters
        ----------
        obj
            pyvmomi object to retrieve tags for

        Returns
        -------
        tag_list: list, None
            a list of NBTag objets retrieved from vCenter for this object, None if one of the
            tag lookups failed: the object's tags are unknown for this run
        """

        if obj is None:
            return list()

        # the object itself and/or its parents, depending on the tag source setting
        tag_objects = list()

        if isinstance(obj, (vim.ClusterComputeResource, vim.ComputeResource)):
            tag_source = self.settings.cluster_tag_source
        elif isinstance(obj, vim.HostSystem):
            tag_source = self.settings.host_tag_source
        elif isinstance(obj, vim.VirtualMachine):
            tag_source = self.settings.vm_tag_source
        else:
            raise ValueError(f"Tags for '{grab(obj, '_wsdlName')}' are not supported")

        if tag_source is None or self.tag_session is None:
            return list()

        log.debug2(f"Collecting tags for {self.get_object_name(obj)}")

        if "object" in tag_source:
            tag_objects.append(obj)
        if "parent_folder_1" in tag_source or "parent_folder_2" in tag_source:
            parent_folder_1 = self.get_parent_object_by_class(obj, vim.Folder)
            if parent_folder_1 is not None:
                if "parent_folder_1" in tag_source:
                    tag_objects.append(parent_folder_1)
                if "parent_folder_2" in tag_source:
                    # the folder parent_folder_1 is organized in. Above the top folder of a datacenter
                    # is the datacenter itself, which is not a folder
                    parent_folder_2 = self.get_cached_property(parent_folder_1, "parent")
                    if isinstance(parent_folder_2, vim.Folder):
                        tag_objects.append(parent_folder_2)
        if not isinstance(obj, (vim.ClusterComputeResource, vim.ComputeResource)) and "cluster" in tag_source:
            # a VM is organized in folders, its cluster is the one of the host it runs on
            cluster_member = grab(obj, "runtime.host") if isinstance(obj, vim.VirtualMachine) else obj
            cluster = self.get_parent_object_by_class(cluster_member, vim.ClusterComputeResource)
            # a ClusterComputeResource is a ComputeResource too, so the single host 'cluster' of a
            # standalone host is only looked up if the host is not part of a cluster
            if cluster is None:
                cluster = self.get_parent_object_by_class(cluster_member, vim.ComputeResource)
            if cluster is not None:
                tag_objects.append(cluster)
        if "datacenter" in tag_source:
            datacenter = self.get_parent_object_by_class(obj, vim.Datacenter)
            if datacenter is not None:
                tag_objects.append(datacenter)

        tag_list = list()
        for tag_object in tag_objects:
            object_tags = self.get_vmware_object_tags(tag_object)
            if object_tags is None:
                return None
            tag_list.extend(object_tags)

        return tag_list

    def get_object_custom_fields(self, obj):
        """
        Get custom attributes from vCenter for submitted object and as NetBox custom fields

        Parameters
        ----------
        obj
            pyvmomi object to retrieve custom attributes from

        Returns
        -------
        custom_fields: dict
            dictionary with assigned custom fields
        """

        return_custom_fields = dict()

        custom_value = list()
        if self.settings.sync_custom_attributes is True:
            custom_value = grab(obj, "customValue", fallback=list())

        if grab(obj, "_wsdlName") == "VirtualMachine":
            object_type = "virtualization.virtualmachine"
            custom_object_attributes = self.settings.vm_custom_object_attributes or list()
            object_attribute_prefix = "vm"
        else:
            object_type = "dcim.device"
            custom_object_attributes = self.settings.host_custom_object_attributes or list()
            object_attribute_prefix = "host"

        # add basic host data to device
        if object_type == "dcim.device":
            host_hardware = grab(obj, "summary.hardware")
            num_cpu_cores = grab(host_hardware, "numCpuCores")
            cpu_model = grab(host_hardware, "cpuModel")
            memory_size = grab(host_hardware, "memorySize")

            if num_cpu_cores is not None:
                custom_field = self.add_update_custom_field({
                    "name": "host_cpu_cores",
                    "label": "Physical CPU Cores",
                    "object_types": [object_type],
                    "type": "text",
                    "description": f"Reported Host CPU cores"
                })

                return_custom_fields[grab(custom_field, "data.name")] = f"{num_cpu_cores} {cpu_model}"

            if isinstance(memory_size, int):
                custom_field = self.add_update_custom_field({
                    "name": "host_memory",
                    "label": "Memory",
                    "object_types": [object_type],
                    "type": "text",
                    "description": f"Reported size of Memory"
                })

                memory_size = round(memory_size / 1024 ** 3)
                memory_unit = "GB"

                if memory_size >= 1024:
                    memory_size = memory_size / 1024
                    memory_unit = "TB"

                return_custom_fields[grab(custom_field, "data.name")] = f"{memory_size} {memory_unit}"

        # add VMware Tools guest hostname to VM
        if object_type == "virtualization.virtualmachine" and self.settings.vm_guest_hostname_custom_field:

            guest_hostname_field_name = self.settings.vm_guest_hostname_custom_field
            guest_hostname = get_string_or_none(grab(obj, "guest.hostName"))

            if guest_hostname is not None:
                custom_field = self.add_update_custom_field({
                    "name": guest_hostname_field_name,
                    "label": "VMware Guest Hostname",
                    "object_types": [object_type],
                    "type": "text",
                    "description": "Hostname reported by VMware Tools from inside the guest OS"
                })

                return_custom_fields[grab(custom_field, "data.name")] = guest_hostname

            else:
                log.debug2(f"VM '{self.get_object_name(obj)}' guest hostname not reported by VMware Tools "
                           "(not installed, not running or no data available yet). Keeping current "
                           f"value of custom field '{guest_hostname_field_name}' untouched.")

        # the custom attribute definitions are the same for all objects of a type,
        # request them only once per type and only if there are custom values to label
        field_definition = dict()
        if len(custom_value) > 0:
            field_definition_cache = self.get_run_cache("custom_field_definitions")
            object_wsdl_name = grab(obj, "_wsdlName")
            field_definition = field_definition_cache.get(object_wsdl_name)
            if field_definition is None:
                field_definition = {grab(k, "key"): grab(k, "name")
                                    for k in grab(obj, "availableField", fallback=list())}
                if object_wsdl_name is not None:
                    field_definition_cache[object_wsdl_name] = field_definition

        for obj_custom_field in custom_value:
            key = grab(obj_custom_field, "key")
            value = grab(obj_custom_field, "value")

            if key is None or value is None:
                continue

            label = field_definition.get(key)

            if label is None:
                continue

            label = label.strip('"')

            if self.settings.custom_attribute_exclude is not None and \
                    label in self.settings.custom_attribute_exclude:
                log.debug(f"Custom attribute '{label}' excluded from sync. Skipping")
                continue

            custom_field = self.add_update_custom_field({
                "name": f"vcsa_{label}",
                "label": label,
                "object_types": [object_type],
                "type": "text",
                "description": f"vCenter '{self.name}' synced custom attribute '{label}'"
            })

            return_custom_fields[grab(custom_field, "data.name")] = value

        for custom_object_attribute in custom_object_attributes:

            # read with grab(), which walks list indexes and managed objects like guest.net.0.ipAddress,
            # on top of the properties retrieved in bulk
            attribute_data = grab(obj, custom_object_attribute, fallback="NOT FOUND")

            if attribute_data == "NOT FOUND":
                log.warning(f"This object has no attribute '{custom_object_attribute}' or attribute is undefined.")
                continue

            if isinstance(attribute_data, datetime.datetime):
                custom_field_type = "text"
                attribute_data = attribute_data.strftime("%Y-%m-%dT%H:%M:%S%z")
            elif isinstance(attribute_data, bool):
                custom_field_type = "boolean"
            elif isinstance(attribute_data, int):
                custom_field_type = "integer"
            elif isinstance(attribute_data, str):
                custom_field_type = "text"
            else:
                import json
                # noinspection PyBroadException
                try:
                    attribute_data = json.loads(json.dumps(attribute_data, cls=VmomiJSONEncoder, sort_keys=True))
                except Exception:
                    attribute_data = json.loads(json.dumps(str(attribute_data)))

                custom_field_type = "json"

            custom_field = self.add_update_custom_field({
                "name": f"vcsa_{object_attribute_prefix}_{custom_object_attribute}",
                "label": custom_object_attribute,
                "object_types": [object_type],
                "type": custom_field_type,
                "description": f"vCenter '{self.name}' synced object attribute '{custom_object_attribute}'"
            })

            return_custom_fields[grab(custom_field, "data.name")] = attribute_data

        return return_custom_fields

    def get_object_relation(self, name, relation, fallback=None):
        """

        Parameters
        ----------
        name: str
            name of the object to find a relation for
        relation: str
            name of the config variable relation (i.e: vm_tag_relation)
        fallback: str
            fallback string if no relation matched

        Returns
        -------
        data: str, list, None
            string of matching relation or list of matching tags
        """

        resolved_list = list()
        for single_relation in grab(self.settings, relation, fallback=list()):
            object_regex = single_relation.get("object_regex")
            match_found = False
            if object_regex.match(name):
                resolved_name = single_relation.get("assigned_name")
                log.debug2(f"Found a matching {relation} '{resolved_name}' ({object_regex.pattern}) for {name}")
                resolved_list.append(resolved_name)
                match_found = True

            # special cluster condition
            if match_found is False and grab(f"{relation}".split("_"), "0") == "cluster":

                stripped_name = "/".join(name.split("/")[1:])
                if object_regex.match(stripped_name):

                    resolved_name = single_relation.get("assigned_name")
                    log.debug2(f"Found a matching {relation} '{resolved_name}' ({object_regex.pattern}) "
                               f"for {stripped_name}")
                    resolved_list.append(resolved_name)

        if grab(f"{relation}".split("_"), "1") == "tag":
            return resolved_list

        else:
            resolved_name = fallback
            if len(resolved_list) >= 1:
                resolved_name = resolved_list[0]
                if len(resolved_list) > 1:
                    log.debug(f"Found {len(resolved_list)} matches for {name} in {relation}."
                              f" Using first on: {resolved_name}")

            return resolved_name

    def collect_vm_instance_uuids(self, container_view):
        """
        Read the instance UUIDs of all VMs in a vCenter view with one property collector request.

        Parameters
        ----------
        container_view: vim.view.ContainerView
            a view of all virtual machines

        Returns
        -------
        set, None: the instance UUIDs in lower case, None if vCenter's answer could not be read
        """

        collector_class = vmodl.query.PropertyCollector
        filter_spec = collector_class.FilterSpec(
            objectSet=[collector_class.ObjectSpec(
                obj=container_view, skip=True,
                selectSet=[collector_class.TraversalSpec(name="traverseView", path="view", skip=False,
                                                         type=vim.view.ContainerView)])],
            propSet=[collector_class.PropertySpec(type=vim.VirtualMachine, pathSet=["config.instanceUuid"],
                                                  all=False)])

        vm_uuids = set()
        try:
            collector = self.session.propertyCollector
            result = collector.RetrievePropertiesEx([filter_spec], collector_class.RetrieveOptions())
            while result is not None:
                for vm_properties in result.objects or list():
                    for vm_property in vm_properties.propSet or list():
                        if get_string_or_none(vm_property.val) is not None:
                            vm_uuids.add(str(vm_property.val).lower())
                if not result.token:
                    break
                result = collector.ContinueRetrievePropertiesEx(result.token)
        except Exception as e:
            log.warning(f"Unable to read the instance UUIDs of all VMs: {e}. VMs will be matched to "
                        f"NetBox objects without them, a VM can take another VM's object.")
            return None

        log.debug2(f"vCenter reported {len(vm_uuids)} VM instance UUIDs")

        return vm_uuids

    def vm_object_belongs_to_another_vm(self, vm_object, object_data, matched_by):
        """
        Check if a NetBox VM object found by MAC or primary IP address belongs to another VM.

        It does if its serial is the instance UUID of another VM which still exists in this vCenter
        (e.g. a replacement VM got the IP address of the VM it replaces, and the old VM was renamed),
        or if this run has already given the object to another VM. The second check also covers
        objects without a serial and runs in which the instance UUIDs couldn't be read.

        A match by name and cluster is not checked: refusing it would only make the VM a second
        object with the same name in the cluster, which NetBox rejects.

        Parameters
        ----------
        vm_object: NBVM, None
            the NetBox VM object which was found
        object_data: dict
            data of the vCenter VM, 'serial' is its instance UUID
        matched_by: str
            how the object was found, for the log

        Returns
        -------
        bool: True if the object must not be used for this VM
        """

        if vm_object is None:
            return False

        vm_uuid = get_string_or_none(object_data.get("serial"))
        vm_uuid = vm_uuid.lower() if vm_uuid is not None else None
        object_serial = get_string_or_none(grab(vm_object, "data.serial"))
        object_serial = object_serial.lower() if object_serial is not None else None

        vm_name = object_data.get("name")
        object_name = vm_object.get_display_name(including_second_key=True)

        if self.live_vm_uuids is not None and object_serial is not None and object_serial != vm_uuid and \
                object_serial in self.live_vm_uuids:
            log.warning(f"VM '{vm_name}' matches {vm_object.name} '{object_name}' by {matched_by}, but that "
                        f"object belongs to another VM in this vCenter (instance UUID {object_serial}). "
                        f"Not using it for '{vm_name}'.")
            return True

        claimed_by = (self.claimed_vms or dict()).get(vm_object)
        if claimed_by is not None and claimed_by != (vm_uuid or vm_name):
            log.warning(f"VM '{vm_name}' matches {vm_object.name} '{object_name}' by {matched_by}, but that "
                        f"object was already used for another VM in this run ({claimed_by}). "
                        f"Not using it for '{vm_name}'.")
            return True

        return False

    def update_virtual_disks(self, device_vm_object, disk_data):
        """
        Pair the virtual disks of a VM in NetBox with the discovered ones and update them.

        A disk keeps the NetBox object of the same name. The remaining ones are paired
        in disk order and the NetBox object is renamed. A virtual disk name is unique
        per VM in NetBox: as every name on both sides is paired first, the leftovers are
        only renamed to names no disk of the VM has in NetBox.

        Parameters
        ----------
        device_vm_object: NBVM
            the VM the disks belong to
        disk_data: list
            data of the discovered disks
        """

        def disk_order(name):
            # "Hard disk 2" before "Hard disk 10"
            return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", str(name))]

        existing_disks = {grab(disk, "data.name"): disk for disk in device_vm_object.get_virtual_disks()}

        unmatched_discovered = list()
        for discovered in disk_data:
            existing = existing_disks.pop(discovered.get("name"), None)
            if existing is None:
                unmatched_discovered.append(discovered)
            else:
                existing.update(data=discovered, source=self)

        disk_zip_list = zip_longest(
            sorted(existing_disks.values(), key=lambda x: disk_order(grab(x, "data.name"))),
            sorted(unmatched_discovered, key=lambda x: disk_order(x.get("name"))),
            fillvalue="X")

        for existing, discovered in disk_zip_list:
            if existing == "X":
                self.inventory.add_object(NBVirtualDisk, source=self,
                                          data={**discovered, **{"virtual_machine": device_vm_object}}, )
            elif discovered == "X":
                log.info(f"{existing.name} '{existing.get_display_name(including_second_key=True)}' has been deleted")
                existing.deleted = True
            else:
                existing.update(data=discovered, source=self)

    def add_device_vm_to_inventory(self, object_type, object_data, pnic_data=None, vnic_data=None,
                                   nic_ips=None, p_ipv4=None, p_ipv6=None, vmware_object=None, disk_data=None,
                                   fc_hba_data=None, vcenter_tags_unknown=False):
        """
        Add/update device/VM object in inventory based on gathered data.

        Try to find object first based on the object data, interface MAC addresses and primary IPs.
            1. try to find by name and cluster/site
            2. try to find by mac addresses interfaces (ESXi host: unless 'disable_host_mac_matching' is set)
            3. try to find by serial number (1st) or asset tag (2nd) (ESXi host)
            4. try to find by primary IP

        A VM doesn't take a NetBox object by MAC or primary IP address if it belongs to another VM:
        its serial is the instance UUID of another VM in this vCenter, or another VM got it earlier
        in this run.

        IP addresses for each interface are added here as well. First they will be checked and added
        if all checks pass. For each IP address a matching IP prefix will be searched for. First we
        look for longest matching IP Prefix in the same site. If this failed we try to find the longest
        matching global IP Prefix.

        If an IP Prefix was found then we try to get the VRF and VLAN for this prefix. Now we compare
        if interface VLAN and prefix VLAN match up and warn if they don't. Then we try to add data to
        the IP address if not already set:

            add prefix VRF if VRF for this IP is undefined
            add tenant if tenant for this IP is undefined
                1. try prefix tenant
                2. if prefix tenant is undefined try VLAN tenant

        And we also set primary IP4/6 for this object depending on the "set_primary_ip" setting.

        If an IP address is set as primary IP for another device then using this IP on another
        device will be rejected by NetBox.

        Setting "always":
            check all NBDevice and NBVM objects if this IP address is set as primary IP to any
            other object then this one. If we found another object, then we unset the primary_ip*
            for the found object and assign it to this object.

            This setting will also reset the primary IP if it has been changed in NetBox

        Setting "when-undefined":
            Will set the primary IP for this object if primary_ip4/6 is undefined. Will cause a
            NetBox error if IP has been assigned to a different object as well

        Setting "never":
            Well, the attribute primary_ip4/6 will never be touched/changed.

        Parameters
        ----------
        object_type: (NBDevice, NBVM)
            NetBoxObject subclass of object to add
        object_data: dict
            data of object to add/update
        pnic_data: dict
            data of physical interfaces of this object, interface name as key
        vnic_data: dict
            data of virtual interfaces of this object, interface name as key
        nic_ips: dict
            a dict of ips per interface of this object, interface name as key
        p_ipv4: str
            primary IPv4 as string including netmask/prefix
        p_ipv6: str
            primary IPv6 as string including netmask/prefix
        vmware_object: (vim.HostSystem, vim.VirtualMachine)
            vmware object to pass on to 'add_update_interface' method to set up reevaluation
        disk_data: list
            data of discs which belong to a VM
        fc_hba_data: dict
            data of Fibre Channel host bus adapter interfaces, interface name as key

        Returns
        -------
        tuple: the added/updated (NBDevice, NBVM) object and a dict of all interface objects
               which were added/updated for it, discovered interface name as key
        """

        if object_type not in [NBDevice, NBVM]:
            raise ValueError(f"Object must be a '{NBVM.name}' or '{NBDevice.name}'.")

        if log.level == DEBUG3:

            log.debug3("function: add_device_vm_to_inventory")
            log.debug3(f"Object type {object_type}")
            pprint.pprint(object_data)
            pprint.pprint(pnic_data)
            pprint.pprint(vnic_data)
            pprint.pprint(nic_ips)
            pprint.pprint(p_ipv4)
            pprint.pprint(p_ipv6)
            pprint.pprint(disk_data)

        # check existing Devices for matches
        log.debug2(f"Trying to find a {object_type.name} based on the collected name, cluster, IP and MAC addresses")

        device_vm_object = self.inventory.get_by_data(object_type, data=object_data)

        if device_vm_object is not None:
            log.debug2("Found a exact matching %s object: %s" %
                       (object_type.name, device_vm_object.get_display_name(including_second_key=True)))

        # keep searching if no exact match was found
        elif object_type == NBVM and self.settings.match_vm_by_mac_address is False:

            log.debug2("Matching VMs by MAC address is disabled via 'match_vm_by_mac_address'. Skipping.")

        elif object_type == NBDevice and self.settings.disable_host_mac_matching is True:

            log.debug2("Matching hosts by MAC address is disabled via 'disable_host_mac_matching'. Skipping.")

        else:

            log.debug2(f"No exact match found. Trying to find {object_type.name} based on MAC addresses")

            # on VMs vnic data is used, on physical devices pnic data is used
            mac_source_data = vnic_data if object_type == NBVM else pnic_data

            nic_macs = [x.get("mac_address") for x in mac_source_data.values()]

            device_vm_object = self.get_object_based_on_macs(object_type, nic_macs)

            if object_type == NBVM and \
                    self.vm_object_belongs_to_another_vm(device_vm_object, object_data, "MAC address"):
                device_vm_object = None

        # look for devices with same serial or asset tag
        if object_type == NBDevice:

            if device_vm_object is None and object_data.get("serial") is not None and \
                    self.settings.match_host_by_serial is True:
                log.debug2(f"No match found. Trying to find {object_type.name} based on serial number")

                device_vm_object = self.inventory.get_by_data(object_type, data={"serial": object_data.get("serial")})

            if device_vm_object is None and object_data.get("asset_tag") is not None:
                log.debug2(f"No match found. Trying to find {object_type.name} based on asset tag")

                device_vm_object = self.inventory.get_by_data(object_type,
                                                              data={"asset_tag": object_data.get("asset_tag")})

        # look for VMs with same serial
        if object_type == NBVM and device_vm_object is None and object_data.get("serial") is not None and \
                self.settings.match_vm_by_serial is True:
            log.debug2(f"No match found. Trying to find {object_type.name} based on serial number")
            device_vm_object = self.inventory.get_by_data(object_type, data={"serial": object_data.get("serial")})

        if device_vm_object is not None:
            log.debug2("Found a matching %s object: %s" %
                       (object_type.name, device_vm_object.get_display_name(including_second_key=True)))

        # keep looking for devices with the same primary IP
        elif object_type == NBVM and self.settings.match_vm_by_ip_address is False:

            log.debug2("Matching VMs by primary IP address is disabled via 'match_vm_by_ip_address'. Skipping.")

        else:

            log.debug2(f"No match found. Trying to find {object_type.name} based on primary IP addresses")

            device_vm_object = self.get_object_based_on_primary_ip(object_type, p_ipv4, p_ipv6)

            if object_type == NBVM and \
                    self.vm_object_belongs_to_another_vm(device_vm_object, object_data, "primary IP address"):
                device_vm_object = None

        if device_vm_object is None:
            object_name = object_data.get(object_type.primary_key)
            log.debug(f"No existing {object_type.name} object for {object_name}. Creating a new {object_type.name}.")

            if object_type == NBVM and self.settings.vm_status_on_create is not None and \
                    object_data.get("status") is not None:
                object_data["status"] = self.settings.vm_status_on_create

            device_vm_object = self.inventory.add_object(object_type, data=object_data, source=self)
        else:

            if object_type == NBVM and self.settings.overwrite_vm_platform is False and \
                    object_data.get("platform") is not None:
                del object_data["platform"]

            # keep the tenant which is already set on the existing NetBox VM. When it is the
            # resolved one anyway the reference stays, so the tenant object keeps its source.
            existing_tenant = grab(device_vm_object, "data.tenant")
            if isinstance(existing_tenant, dict):
                existing_tenant_name = existing_tenant.get("name")
            else:
                existing_tenant_name = grab(existing_tenant, "data.name")

            if object_type == NBVM and self.settings.overwrite_vm_tenant is False and \
                    object_data.get("tenant") is not None and existing_tenant is not None and \
                    existing_tenant_name != object_data["tenant"].get("name"):
                del object_data["tenant"]

            if object_type == NBDevice and self.settings.overwrite_device_platform is False and \
                    object_data.get("platform") is not None:
                del object_data["platform"]

            # a device type made up from a BIOS placeholder carries no information. Keep the one
            # already set in NetBox instead of replacing it on every run (issue #460)
            if object_type == NBDevice and object_data.get("device_type") is not None and \
                    self.hardware_identifier_is_unknown(grab(object_data, "device_type.model")):
                del object_data["device_type"]

            if object_type == NBVM and object_data.get("status") is not None:
                current_status = grab(device_vm_object, "data.status")
                if isinstance(current_status, dict):
                    current_status = current_status.get("value")
                if current_status in (self.settings.vm_status_preserve or list()):
                    log.debug2(f"Current status '{current_status}' of "
                               f"'{device_vm_object.get_display_name()}' is in 'vm_status_preserve' list. "
                               f"Not updating VM status.")
                    del object_data["status"]

            device_vm_object.update(data=object_data, source=self)

        # no other VM can have this object in this run
        if object_type == NBVM and self.claimed_vms is not None:
            vm_uuid = get_string_or_none(object_data.get("serial"))
            self.claimed_vms[device_vm_object] = vm_uuid.lower() if vm_uuid is not None else object_data.get("name")

        # add object to cache
        self.add_object_to_cache(vmware_object, device_vm_object)

        # update role according to config settings
        object_name = object_data.get(object_type.primary_key)
        role_name = self.get_object_relation(object_name,
                                             "host_role_relation" if object_type == NBDevice else "vm_role_relation")

        # take care of object role in NetBox
        if object_type == NBDevice:
            if role_name is None:
                role_name = "Server"
            device_vm_object.update(data={"device_role": {"name": role_name}})
        if object_type == NBVM and role_name is not None:
            device_vm_object.update(data={"role": {"name": role_name}})

        # verify if source tags have been removed from object.
        new_object_tags = list(map(NetBoxObject.extract_tag_name, object_data.get("tags", list())))

        # the vCenter tags couldn't be read in this run, keep the tags synced in previous runs
        for object_tag in [] if vcenter_tags_unknown is True else device_vm_object.data.get("tags", list()):

            if not f'{object_tag.data.get("description")}'.startswith(primary_tag_name):
                continue

            if NetBoxObject.extract_tag_name(object_tag) not in new_object_tags:
                device_vm_object.remove_tags(object_tag)

        # update VM disk data information
        if version.parse(self.inventory.netbox_api_version) >= version.parse("3.7.0") and \
                object_type == NBVM and disk_data is not None and len(disk_data) > 0:

            # Skip disk updates for VMs that match exclusion filters
            skip_disk_sync = False
            
            # Check if VM name matches vm_exclude_disk_sync filter
            if hasattr(self.settings, 'vm_exclude_disk_sync') and self.settings.vm_exclude_disk_sync is not None:
                if self.settings.vm_exclude_disk_sync.match(object_data.get("name")):
                    log.debug(f"VM '{object_data.get('name')}' matches vm_exclude_disk_sync filter. "
                              f"Skipping disk synchronization.")
                    skip_disk_sync = True
            
            # Check if VM has any tags that match vm_exclude_disk_sync_by_tag filter
            if not skip_disk_sync and hasattr(self.settings, 'vm_exclude_disk_sync_by_tag') and \
                    self.settings.vm_exclude_disk_sync_by_tag is not None:
                vm_tags = [NetBoxObject.extract_tag_name(tag) for tag in device_vm_object.data.get("tags", list())]
                for exclude_tag in self.settings.vm_exclude_disk_sync_by_tag:
                    if exclude_tag in vm_tags:
                        log.debug(f"VM '{object_data.get('name')}' has tag '{exclude_tag}' which matches "
                                  f"vm_exclude_disk_sync_by_tag filter. Skipping disk synchronization.")
                        skip_disk_sync = True
                        break
            
            if not skip_disk_sync:
                self.update_virtual_disks(device_vm_object, disk_data)

        # compile all nic data into one dictionary
        if object_type == NBVM:
            nic_data = vnic_data
            interface_exclude_filter = self.settings.vm_interface_exclude_filter
        else:
            nic_data = {**pnic_data, **vnic_data}
            if fc_hba_data:
                nic_data = {**nic_data, **fc_hba_data}
            interface_exclude_filter = self.settings.host_interface_exclude_filter

        # exclude discovered interfaces which match the exclude filter
        if interface_exclude_filter is not None:
            for int_name in list(nic_data.keys()):
                if interface_exclude_filter.match(int_name):
                    log.debug(f"Discovered interface '{int_name}' matches interface_exclude_filter. "
                              f"Excluding it from sync")
                    del nic_data[int_name]
                    if nic_ips is not None:
                        nic_ips.pop(int_name, None)

        # map interfaces of existing object with discovered interfaces
        nic_object_dict = self.map_object_interfaces_to_current_interfaces(device_vm_object, nic_data)

        if object_data.get("status", "") == "active" and (nic_ips is None or len(nic_ips.keys()) == 0):
            log.debug(f"No IP addresses for '{object_name}' found!")

        primary_ipv4_object = None
        primary_ipv6_object = None

        if p_ipv4 is not None:
            try:
                primary_ipv4_object = ip_interface(p_ipv4)
            except ValueError:
                log.error(f"Primary IPv4 ({p_ipv4}) does not appear to be a valid IP address (needs included suffix).")

        if p_ipv6 is not None:
            try:
                primary_ipv6_object = ip_interface(p_ipv6)
            except ValueError:
                log.error(f"Primary IPv6 ({p_ipv6}) does not appear to be a valid IP address (needs included suffix).")

        interface_objects = dict()

        for int_name, int_data in nic_data.items():

            if nic_object_dict.get(int_name) is not None:
                if object_type == NBDevice and self.settings.overwrite_device_interface_name is False:
                    del int_data["name"]
                if object_type == NBVM and self.settings.overwrite_vm_interface_name is False:
                    del int_data["name"]

                # vCenter derives the pNIC type from the current link speed only. Keep a physical type
                # set by a source which knows the hardware (i.e. check_redfish) if configured.
                if object_type == NBDevice and self.settings.overwrite_host_interface_type is False:
                    current_type = grab(nic_object_dict.get(int_name), "data.type")
                    # NetBox returns choice fields as {"value": ..., "label": ...}
                    if isinstance(current_type, dict):
                        current_type = current_type.get("value")
                    if current_type not in [None, "virtual", "bridge", "lag", "other"]:
                        int_data.pop("type", None)

            # add/update interface with retrieved data
            nic_object, ip_address_objects = self.add_update_interface(nic_object_dict.get(int_name), device_vm_object,
                                                                       int_data, nic_ips.get(int_name, list()),
                                                                       vmware_object=vmware_object)

            interface_objects[int_name] = nic_object

            # add all interface IPs
            for ip_object in ip_address_objects:

                if ip_object is None:
                    continue

                ip_interface_object = ip_interface(grab(ip_object, "data.address"))

                # continue if address is not a primary IP
                if ip_interface_object not in [primary_ipv4_object, primary_ipv6_object]:
                    continue

                # set/update/remove primary IP addresses
                set_this_primary_ip = False
                ip_version = ip_interface_object.ip.version
                if self.settings.set_primary_ip == "always":

                    for object_type in [NBDevice, NBVM]:

                        # new IPs don't need to be removed from other devices/VMs
                        if ip_object.is_new is True:
                            break

                        for devices_vms in self.inventory.get_all_items(object_type):

                            # device has no primary IP of this version
                            this_primary_ip = grab(devices_vms, f"data.primary_ip{ip_version}")

                            # we found this exact object
                            if devices_vms == device_vm_object:
                                continue

                            # device has the same object assigned
                            if this_primary_ip == ip_object:
                                devices_vms.unset_attribute(f"primary_ip{ip_version}")

                    set_this_primary_ip = True

                elif self.settings.set_primary_ip != "never" and \
                        grab(device_vm_object, f"data.primary_ip{ip_version}") is None:
                    set_this_primary_ip = True

                if set_this_primary_ip is True:

                    log.debug(f"Setting IP '{grab(ip_object, 'data.address')}' as primary IPv{ip_version} for "
                              f"'{device_vm_object.get_display_name()}'")
                    device_vm_object.update(data={f"primary_ip{ip_version}": ip_object})

        return device_vm_object, interface_objects

    def get_run_cache(self, name):
        """
        Return a dict which caches vCenter data for the duration of this run. Reading a property of a
        pyVmomi managed object is a round trip to vCenter, the caches avoid asking for the same data
        again and again (parents and names of clusters, folders and datacenters, tag definitions, ...).

        The caches are created on first use, handlers which were built without running __init__
        (as the unit tests do) get them as well.

        Parameters
        ----------
        name: str
            name of the cache

        Returns
        -------
        dict: the cache
        """

        caches = self.__dict__.setdefault("_run_caches", dict())

        return caches.setdefault(name, dict())

    @staticmethod
    def get_vmware_object_key(obj):
        """
        Return a key which identifies a vCenter managed object without a round trip to vCenter

        Parameters
        ----------
        obj: pyVmomi managed object

        Returns
        -------
        tuple, None: type name and managed object id or None if obj is not a managed object
        """

        object_id = getattr(obj, "_moId", None)

        if object_id is None:
            return None

        return obj.__class__.__name__, object_id

    def get_object_name(self, obj):
        """
        Return the name of a vCenter managed object. The name is only requested once per object and run.

        Parameters
        ----------
        obj: pyVmomi managed object

        Returns
        -------
        str, None: name of the object
        """

        return self.get_cached_property(obj, "name")

    def get_cached_property(self, obj, property_name):
        """
        Return a top level property of a vCenter managed object which doesn't change during a run, like
        its name, parent or resource pool. It is only requested once per object and run.

        Parameters
        ----------
        obj: pyVmomi managed object
        property_name: str
            name of the property

        Returns
        -------
        the value of the property, None if it can't be read
        """

        object_key = self.get_vmware_object_key(obj)

        if object_key is None:
            return grab(obj, property_name)

        property_cache = self.get_run_cache(f"property:{property_name}")

        if object_key not in property_cache:
            property_cache[object_key] = grab(obj, property_name)

        return property_cache[object_key]

    def get_prefetch_paths(self, object_type):
        """
        Return the property paths which are retrieved in bulk for objects of a type. These have to
        cover what the add_* handlers read, anything else is requested object by object. Custom object
        attribute paths are not part of it, they are read with grab() from these properties.

        Parameters
        ----------
        object_type: type
            pyVmomi type of the objects

        Returns
        -------
        list: the paths the handlers need
        """

        if object_type is vim.VirtualMachine:
            paths = ["name", "parent", "config", "runtime", "guest", "resourcePool"]
        elif object_type is vim.HostSystem:
            # the whole 'config' of a host is about 1 MB, only its network part is needed
            paths = ["name", "parent", "summary", "configManager", "config.network"]
            if self.settings.sync_host_fc_adapters is True:
                paths.append("config.storageDevice.hostBusAdapter")
        elif object_type is vim.dvs.DistributedVirtualPortgroup:
            paths = ["key", "name", "config"]
        else:
            paths = ["name", "parent"]

        if object_type in [vim.VirtualMachine, vim.HostSystem] and self.settings.sync_custom_attributes is True:
            paths.append("customValue")

        return paths

    def prefetch_properties(self, objects, object_type):
        """
        Retrieve the properties of objects from vCenter in bulk, see get_prefetch_paths()

        Parameters
        ----------
        objects: list
            managed objects of type 'object_type'
        object_type: type
            pyVmomi type of the objects

        Returns
        -------
        list: the objects in the same order, bound to the property cache. If the properties could not be
              retrieved the objects are returned as they are and read their properties one by one.
        """

        if self.property_cache is None or len(objects) == 0:
            return objects

        paths = self.get_prefetch_paths(object_type)

        prefetched_objects = list()
        for start in range(0, len(objects), self.prefetch_chunk_size):
            chunk = objects[start:start + self.prefetch_chunk_size]

            try:
                prefetched_objects.extend(self.property_cache.prefetch(self.session, chunk, object_type, paths))
            except Exception as e:
                log.warning(f"Unable to retrieve properties of {len(chunk)} {object_type.__name__} "
                            f"objects in bulk, requesting them one by one: {e}")
                prefetched_objects.extend(chunk)

        return prefetched_objects

    def iterate_prefetched(self, objects, object_type):
        """
        Yield the objects in order after their properties (and tags) were retrieved in bulk, a chunk of
        prefetch_chunk_size objects at a time. The properties of a chunk are dropped once the next chunk
        is requested.

        Parameters
        ----------
        objects: list
            managed objects of type 'object_type'
        object_type: type
            pyVmomi type of the objects
        """

        for start in range(0, len(objects), self.prefetch_chunk_size):
            chunk = self.prefetch_properties(objects[start:start + self.prefetch_chunk_size], object_type)

            if self.vmware_object_tags_needed(object_type):
                self.prefetch_vmware_object_tags(chunk)

            yield from chunk

            if self.property_cache is not None:
                self.property_cache.evict(chunk)

    def get_prefetched_value(self, obj, path, fallback=None):
        """
        Return a property of an object by its property path. Uses the prefetched value if the path was
        retrieved in bulk, otherwise reads the property from vCenter.

        Parameters
        ----------
        obj: pyVmomi managed object
            object to read the property of
        path: str
            '.' separated property path
        fallback:
            returned if the property has no value

        Returns
        -------
        the value of the property or fallback
        """

        if self.property_cache is not None:
            found, value = self.property_cache.get(obj, path)
            if found is True:
                return value if value is not None else fallback

        return grab(obj, path, fallback=fallback)

    def vmware_object_tags_needed(self, object_type):
        """
        Check if vCenter tags of objects of this type are needed with the configured tag sources

        Parameters
        ----------
        object_type: type
            pyVmomi type of the objects

        Returns
        -------
        bool: True if tags of this object type are synced
        """

        if self.tag_session is None:
            return False

        tag_sources = {
            "cluster": self.settings.cluster_tag_source or list(),
            "host": self.settings.host_tag_source or list(),
            "vm": self.settings.vm_tag_source or list()
        }

        if object_type is vim.VirtualMachine:
            return "object" in tag_sources["vm"]
        if object_type is vim.HostSystem:
            return "object" in tag_sources["host"]
        if object_type in [vim.ClusterComputeResource, vim.ComputeResource]:
            return "object" in tag_sources["cluster"] or \
                any("cluster" in x for x in [tag_sources["host"], tag_sources["vm"]])
        if object_type is vim.Datacenter:
            return any("datacenter" in x for x in tag_sources.values())
        if object_type is vim.Folder:
            return any("parent_folder_1" in x or "parent_folder_2" in x for x in tag_sources.values())

        return False

    def prefetch_vmware_object_tags(self, objects):
        """
        Retrieve the tags attached to a list of objects with one request and store them in the cache
        get_vmware_object_tags() reads from. Objects stay uncached if the request fails, their tags are
        then requested one by one.

        Parameters
        ----------
        objects: list
            pyVmomi managed objects
        """

        if self.tag_session is None or len(objects) == 0:
            return

        attached_tags_cache = self.get_run_cache("attached_tags")

        object_keys = list()
        for obj in objects:
            object_key = (grab(obj, "_wsdlName"), grab(obj, "_moId"))
            if None not in object_key and object_key not in attached_tags_cache:
                object_keys.append(object_key)

        if len(object_keys) == 0:
            return

        # noinspection PyBroadException
        try:
            attached_tags = self.tag_session.tagging.TagAssociation.list_attached_tags_on_objects(
                [DynamicID(type=object_type, id=object_id) for object_type, object_id in object_keys])
        except Exception as e:
            log.debug(f"Unable to retrieve vCenter tags of {len(object_keys)} objects at once, "
                      f"requesting them object by object: {e}")
            return

        # objects without tags are not part of the answer
        requested_tags = {object_key: list() for object_key in object_keys}

        for object_tags in attached_tags or list():
            object_key = (grab(object_tags, "object_id.type"), grab(object_tags, "object_id.id"))
            if object_key in requested_tags:
                requested_tags[object_key] = list(grab(object_tags, "tag_ids", fallback=list()))

        attached_tags_cache.update(requested_tags)

    def get_vmware_guest_info(self, vmware_object):
        """
        Return the guest info of the VM which is currently parsed by add_virtual_machine() without
        asking vCenter again, other objects are passed on to SourceBase.get_vmware_guest_info().
        """

        object_key = self.get_vmware_object_key(vmware_object)
        guest_info_cache = self.get_run_cache("vm_guest")

        if object_key is not None and object_key in guest_info_cache:
            return guest_info_cache[object_key]

        return super().get_vmware_guest_info(vmware_object)

    def get_parent_object_by_class(self, obj, object_class_to_find):
        """
        Walk up the vCenter inventory tree until an object of the requested class is found.
        The parent of each object is only requested once per run.

        Parameters
        ----------
        obj: pyVmomi managed object
            object to start with, returned itself if it is of the requested class
        object_class_to_find: type
            the pyVmomi class to find

        Returns
        -------
        pyVmomi managed object, None: the found object or None if there is none
        """

        if obj is None or object_class_to_find is None:
            return

        max_recursion = 20
        for _ in range(max_recursion + 1):

            if isinstance(obj, object_class_to_find):
                return obj

            obj = self.get_cached_property(obj, "parent")

            if obj is None:
                return None

        return None

    def add_object_to_cache(self, vm_object, netbox_object):

        if None in [vm_object, netbox_object]:
            return

        # noinspection PyBroadException
        try:
            vm_class_name = vm_object.__class__.__name__
            # noinspection PyProtectedMember
            vm_object_id = vm_object._GetMoId()
        except Exception:
            return

        if self.object_cache.get(vm_class_name) is None:
            self.object_cache[vm_class_name] = dict()

        self.object_cache[vm_class_name][vm_object_id] = netbox_object

    def get_object_from_cache(self, vm_object):

        if vm_object is None:
            return

        # noinspection PyBroadException
        try:
            vm_class_name = vm_object.__class__.__name__
            # noinspection PyProtectedMember
            vm_object_id = vm_object._GetMoId()
        except Exception:
            return

        if self.object_cache.get(vm_class_name) is None:
            return

        return self.object_cache[vm_class_name].get(vm_object_id)

    def add_object_paths_to_cache(self, vm_object, path_data):
        """
        Store computed vCenter inventory paths for a managed object so repeated
        lookups don't have to walk the inventory tree again.

        Parameters
        ----------
        vm_object: vim.ManagedEntity
            vCenter object the paths belong to
        path_data: dict
            path name as key and the path itself as value
        """

        if vm_object is None or not isinstance(path_data, dict):
            return

        # noinspection PyBroadException
        try:
            vm_class_name = vm_object.__class__.__name__
            # noinspection PyProtectedMember
            vm_object_id = vm_object._GetMoId()
        except Exception:
            return

        if self.object_path_cache.get(vm_class_name) is None:
            self.object_path_cache[vm_class_name] = dict()

        if self.object_path_cache[vm_class_name].get(vm_object_id) is None:
            self.object_path_cache[vm_class_name][vm_object_id] = dict()

        self.object_path_cache[vm_class_name][vm_object_id].update(path_data)

    def get_object_path_from_cache(self, vm_object, path_name):
        """
        Return a cached vCenter inventory path of a managed object.

        Parameters
        ----------
        vm_object: vim.ManagedEntity
            vCenter object to look the path up for
        path_name: str
            name of the path to look up

        Returns
        -------
        str, None: the cached path if present, otherwise None
        """

        if vm_object is None or path_name is None:
            return

        # noinspection PyBroadException
        try:
            vm_class_name = vm_object.__class__.__name__
            # noinspection PyProtectedMember
            vm_object_id = vm_object._GetMoId()
        except Exception:
            return

        if self.object_path_cache.get(vm_class_name) is None:
            return

        object_paths = self.object_path_cache[vm_class_name].get(vm_object_id)

        if object_paths is None:
            return

        return object_paths.get(path_name)

    def get_resource_pool_path(self, vm):
        """
        Return the resource pool path of a VM as "Parent/Child".

        The pool hierarchy is walked up starting at the VM's resource pool until the
        cluster root resource pool is reached, the pool whose parent is the cluster
        itself (vCenter names it "Resources"). The root pool itself is excluded from
        the path. A VM placed directly in the
        cluster root pool therefore gets an empty path.

        Parameters
        ----------
        vm: vim.VirtualMachine
            virtual machine object to get the resource pool path for

        Returns
        -------
        str, None: resource pool path if the VM has a resource pool assigned,
                   otherwise None (i.e. for template VMs)
        """

        if self.get_cached_property(vm, "resourcePool") is None:
            return None

        cached_path = self.get_object_path_from_cache(vm, "resource_pool_path")
        if cached_path is not None:
            return cached_path

        path_parts = list()
        pool = self.get_cached_property(vm, "resourcePool")

        # walk up the pool hierarchy, the cluster root pool ends the walk: it is the pool whose
        # parent is the cluster itself rather than another pool (vCenter names it "Resources",
        # but a child pool may carry that name too)
        while pool is not None and len(path_parts) < self.object_path_max_depth:
            if not isinstance(self.get_cached_property(pool, "parent"), vim.ResourcePool):
                break

            pool_name = get_string_or_none(self.get_object_name(pool))
            if pool_name is None:
                break

            path_parts.append(pool_name)
            pool = self.get_cached_property(pool, "parent")

        if pool is not None and isinstance(self.get_cached_property(pool, "parent"), vim.ResourcePool):
            log.warning(f"Resource pool hierarchy of VM '{get_string_or_none(self.get_object_name(vm))}' is deeper "
                        f"than {self.object_path_max_depth} levels, the pool path is cut off at the top")

        path = "/".join(reversed(path_parts))
        log.debug2(f"VM '{get_string_or_none(self.get_object_name(vm))}' has resource pool path '{path}'")

        self.add_object_paths_to_cache(vm, {"resource_pool_path": path})

        return path

    def get_vm_folder_path(self, vm):
        """
        Return the VM folder path of a VM as "Dept-A/Prod".

        The folder hierarchy is walked up starting at the VM's parent folder until the
        datacenter's VM folder is reached, which is excluded from the path. A VM placed
        directly in the datacenter's VM folder therefore gets an empty path.

        Parameters
        ----------
        vm: vim.VirtualMachine
            virtual machine object to get the VM folder path for

        Returns
        -------
        str, None: VM folder path if the VM is organized in a folder, otherwise None
        """

        if not isinstance(self.get_cached_property(vm, "parent"), vim.Folder):
            return None

        cached_path = self.get_object_path_from_cache(vm, "vm_folder_path")
        if cached_path is not None:
            return cached_path

        path_parts = list()
        folder = self.get_cached_property(vm, "parent")

        # walk up the folder hierarchy, the datacenter's VM folder ends the walk
        while isinstance(folder, vim.Folder) and len(path_parts) < self.object_path_max_depth:

            # the folder directly below the datacenter is the datacenter's VM folder
            if isinstance(self.get_cached_property(folder, "parent"), vim.Datacenter):
                break

            folder_name = get_string_or_none(self.get_object_name(folder))
            if folder_name is None:
                break

            path_parts.append(folder_name)
            folder = self.get_cached_property(folder, "parent")

        if isinstance(folder, vim.Folder) and not isinstance(self.get_cached_property(folder, "parent"),
                                                             vim.Datacenter):
            log.warning(f"Folder hierarchy of VM '{get_string_or_none(self.get_object_name(vm))}' is deeper than "
                        f"{self.object_path_max_depth} levels, the folder path is cut off at the top")

        path = "/".join(reversed(path_parts))
        log.debug2(f"VM '{get_string_or_none(self.get_object_name(vm))}' has VM folder path '{path}'")

        self.add_object_paths_to_cache(vm, {"vm_folder_path": path})

        return path

    def get_vm_tenant_name(self, vm, vm_name, nb_cluster_object, cluster_full_name):
        """
        Resolve the NetBox tenant name for a VM based on the config options.

        The tenant is resolved in this order and the first match wins:
          1. 'vm_tenant_relation' matched against the VM name
          2. 'vm_tenant_resource_pool_relation' matched against the resource pool path
             and then against the plain resource pool name
          3. 'vm_tenant_folder_relation' matched against the VM folder path and then
             against the plain folder name
          4. if 'vm_tenant_inherit_from_cluster' is enabled: the tenant resolved via
             'cluster_tenant_relation' for this cluster, otherwise the tenant assigned
             to the NetBox cluster object

        Parameters
        ----------
        vm: vim.VirtualMachine
            virtual machine object to resolve the tenant for
        vm_name: str
            name of the virtual machine
        nb_cluster_object: NBCluster
            NetBox cluster object this VM belongs to
        cluster_full_name: str
            cluster name as "Datacenter-name/Cluster-name"

        Returns
        -------
        str, None: tenant name if one was resolved, otherwise None
        """

        tenant_name = self.get_object_relation(vm_name, "vm_tenant_relation")

        # resolve tenant by resource pool path
        if tenant_name is None:

            resource_pool_path = self.get_resource_pool_path(vm)
            if resource_pool_path:
                tenant_name = self.get_object_relation(resource_pool_path, "vm_tenant_resource_pool_relation")

            if tenant_name is None:
                resource_pool = self.get_cached_property(vm, "resourcePool")
                resource_pool_name = get_string_or_none(self.get_object_name(resource_pool))
                if resource_pool_name is not None:
                    tenant_name = self.get_object_relation(resource_pool_name,
                                                           "vm_tenant_resource_pool_relation")

        # resolve tenant by VM folder path
        if tenant_name is None:

            vm_folder_path = self.get_vm_folder_path(vm)
            if vm_folder_path:
                tenant_name = self.get_object_relation(vm_folder_path, "vm_tenant_folder_relation")

            if tenant_name is None:
                vm_folder_name = get_string_or_none(self.get_object_name(self.get_cached_property(vm, "parent")))
                if vm_folder_name is not None:
                    tenant_name = self.get_object_relation(vm_folder_name, "vm_tenant_folder_relation")

        # inherit the tenant from the cluster if desired
        if tenant_name is None and self.settings.vm_tenant_inherit_from_cluster is True:

            tenant_name = self.get_object_relation(cluster_full_name, "cluster_tenant_relation")

            if tenant_name is None:
                cluster_tenant = grab(nb_cluster_object, "data.tenant")
                if isinstance(cluster_tenant, dict):
                    tenant_name = cluster_tenant.get("name")
                else:
                    tenant_name = grab(cluster_tenant, "data.name")

        return tenant_name

    def vm_passes_resource_pool_filter(self, vm):
        """
        Check a VM's resource pool against the 'vm_include_by_resource_pool_filter' and
        'vm_exclude_by_resource_pool_filter' config options.

        Both filters are applied to the resource pool path and to the plain resource pool
        name of the VM. The VM passes the include filter when either of the two matches
        it, and is skipped when either of the two matches the exclude filter. An empty
        pool path is not filtered against, so a VM placed directly in the cluster root
        pool is judged by its plain pool name only. A VM without a resource pool (a
        template) passes the filters.

        Parameters
        ----------
        vm: vim.VirtualMachine
            virtual machine object to check

        Returns
        -------
        bool: True if the VM passes both filters, otherwise False
        """

        include_filter = self.settings.vm_include_by_resource_pool_filter
        exclude_filter = self.settings.vm_exclude_by_resource_pool_filter

        if include_filter is None and exclude_filter is None:
            return True

        resource_pool_path = self.get_resource_pool_path(vm)
        resource_pool_name = get_string_or_none(self.get_object_name(self.get_cached_property(vm, "resourcePool")))

        pool_identifiers = [x for x in dict.fromkeys([resource_pool_path, resource_pool_name])
                            if x not in [None, ""]]

        if len(pool_identifiers) == 0:
            return True

        # first includes, the path or the plain name has to match
        if include_filter is not None and \
                not any(include_filter.match(x) for x in pool_identifiers):
            log.debug(f"Resource pool '{pool_identifiers[0]}' did not match include filter "
                      f"'{include_filter.pattern}'. Skipping")
            return False

        # second excludes, neither may match
        if exclude_filter is not None:
            for pool_identifier in pool_identifiers:
                if exclude_filter.match(pool_identifier):
                    log.debug(f"Resource pool '{pool_identifier}' matched exclude filter "
                              f"'{exclude_filter.pattern}'. Skipping")
                    return False

        return True

    def add_datacenter(self, obj):
        """
        Add a vCenter datacenter as a NBClusterGroup to NetBox

        Parameters
        ----------
        obj: vim.Datacenter
            a datacenter object

        """
        if self.settings.set_source_name_as_cluster_group is True:
            name = self.name
        else:
            name = get_string_or_none(grab(obj, "name"))

        if name is None:
            return

        log.debug(f"Parsing vCenter datacenter: {name}")

        object_data = {"name": name}

        if self.settings.set_source_name_as_cluster_group is True:
            label = "Datacenter Name"
            custom_field = self.add_update_custom_field({
                "name": f"vcsa_{label}",
                "label": label,
                "object_types": ["virtualization.clustergroup"],
                "type": "text",
                "description": f"vCenter '{self.name}' synced custom attribute '{label}'"
            })

            object_data["custom_fields"] = {
                grab(custom_field, "data.name"): get_string_or_none(grab(obj, "name"))
            }

        self.add_object_to_cache(obj, self.inventory.add_update_object(NBClusterGroup, data=object_data, source=self))

    def add_cluster(self, obj):
        """
        Add a vCenter cluster as a NBCluster to NetBox. Cluster name is checked against
        cluster_include_filter and cluster_exclude_filter config setting.

        Parameters
        ----------
        obj: vim.ClusterComputeResource
            cluster to add
        """

        name = get_string_or_none(grab(obj, "name"))
        if self.settings.set_source_name_as_cluster_group is True:
            group = self.inventory.get_by_data(NBClusterGroup, data={"name": self.name})
        else:
            group = self.get_object_from_cache(self.get_parent_object_by_class(obj, vim.Datacenter))

        if name is None or group is None:
            return

        # if we're parsing a single host "cluster" and the hosts domain name should be stripped,
        # then the ComputeResources domain name gets stripped as well
        if isinstance(obj, vim.ComputeResource) and self.settings.strip_host_domain_name is True:
            name = name.split(".")[0]

        group_name = grab(group, "data.name")
        full_cluster_name = f"{group_name}/{name}"

        log.debug(f"Parsing vCenter cluster: {full_cluster_name}")

        # check for full name and then for cluster name only
        if self.passes_filter(full_cluster_name,
                              self.settings.cluster_include_filter,
                              self.settings.cluster_exclude_filter) is False \
                or self.passes_filter(name,
                                      self.settings.cluster_include_filter,
                                      self.settings.cluster_exclude_filter) is False:
            return
        log.debug2(f"Cluster '{name}' passes include and exclude filters. Continuing.")

        # get scope type and id, or site name
        scope_type = self.get_scope_type(NBCluster, full_cluster_name)
        if scope_type is None:
            scope_type = self.get_scope_type(NBCluster, name)

        site_name = self.get_site_name(NBCluster, full_cluster_name)

        scope_id = self.get_scope_id(NBCluster, full_cluster_name)
        if scope_id is None:
            scope_id = self.get_scope_id(NBCluster, name)
        log.debug(f"Cluster '{full_cluster_name}' has scope id '{scope_id}' of type {type(scope_id)}.")

        data = {
            "name": name,
            "type": {"name": "VMware ESXi"},
            "group": group
        }

        if version.parse(self.inventory.netbox_api_version) >= version.parse("4.2.0"):
            # set the scope type and id if they are defined
            if scope_type is not None:
                # the configured scope id is a NetBox id, the cluster needs the object it points to
                scope_object = None
                scope_classes = [NBSite, NBSiteGroup, NBLocation, NBRegion]
                scope_class = NetBoxMappings().get(scope_type)
                if scope_class not in scope_classes:
                    log.error(f"Unsupported scope type '{scope_type}' for cluster '{full_cluster_name}', must be "
                              f"one of: {', '.join(NetBoxMappings().scopes_object_types(scope_classes))}")
                elif scope_id is None or not str(scope_id).strip().isdecimal():
                    log.error(f"Invalid scope id '{scope_id}' for cluster '{full_cluster_name}', "
                              f"must be the NetBox id of a {scope_class.name}")
                else:
                    scope_object = self.inventory.get_by_id(scope_class, nb_id=int(scope_id))
                    if scope_object is None:
                        log.error(f"Unable to find {scope_class.name} with id '{scope_id}' in NetBox "
                                  f"for cluster '{full_cluster_name}'")

                if scope_object is not None:
                    data["scope_type"] = scope_type
                    data["scope_id"] = scope_object
                    log.debug(f"Cluster '{full_cluster_name}' (or {name}) has scope type '{scope_type}' "
                              f"and scope id '{scope_id}'.")
            elif site_name is not None:
                # NetBox wants the id of the scoped object, so the site has to be a real
                # object here. A plain dict is sent as is and rejected with
                # "scope_id: A valid integer is required."
                data["scope_type"] = "dcim.site"
                data["scope_id"] = self.inventory.add_update_object(NBSite, data={"name": site_name})
            else:
                log.debug(f"Cluster '{full_cluster_name}' has no scope type or scope id.")
        else:
            # set site_name in the pre-4.2.0 NetBox versions if one is found
            if site_name is not None:
                data["site"] = {"name": site_name}

        log.debug(f"Cluster '{full_cluster_name}' (or {name}) has data items '{data.items()}'.")

        tenant_name = self.get_object_relation(full_cluster_name, "cluster_tenant_relation")
        if tenant_name is not None:
            data["tenant"] = {"name": tenant_name}

        cluster_tags = self.get_object_relation(full_cluster_name, "cluster_tag_relation")
        cluster_tags.extend(self.collect_object_tags(obj) or list())
        if len(cluster_tags) > 0:
            data["tags"] = cluster_tags

        # try to find cluster including cluster group
        log.debug2("Trying to find a matching existing cluster")
        cluster_object = None
        fallback_cluster_object = None
        for cluster_candidate in self.inventory.get_all_items(NBCluster):
            if grab(cluster_candidate, "data.name") != name:
                continue

            # a cluster which a different source keeps in a different site is not this cluster.
            # NetBox refuses to move a cluster away from the site of its hosts, so adopting it
            # would fail on every run and attach this vCenter's hosts to the other cluster.
            if site_name is not None and cluster_candidate.get_site_name() not in [None, site_name] and \
                    self.object_synced_by_other_source(cluster_candidate) is True:
                log.debug2(f"Skipping cluster '{name}' in site '{cluster_candidate.get_site_name()}' "
                           f"as it is synced by a different source")
                continue

            if site_name is not None:
                # try to find a cluster with matching site
                if cluster_candidate.get_site_name() == site_name:
                    cluster_object = cluster_candidate
                    log.debug2("Found an existing cluster where 'name' and 'site' are matching")
                    break

            if grab(cluster_candidate, "data.group") is not None and \
                    grab(cluster_candidate, "data.group.data.name") == group_name:
                cluster_object = cluster_candidate
                log.debug2("Found an existing cluster where 'name' and 'cluster group' are matching")
                break

            if grab(cluster_candidate, "data.tenant") is not None and \
                    tenant_name is not None and \
                    grab(cluster_candidate, "data.tenant.data.name") == tenant_name:
                cluster_object = cluster_candidate
                log.debug2("Found an existing cluster where 'name' and 'tenant' are matching")
                break

            # if only the name matches and there are multiple cluster with the same name we choose the first
            # cluster returned from netbox. This needs to be done to not ignore possible matches in one of
            # the next iterations
            if fallback_cluster_object is None:
                fallback_cluster_object = cluster_candidate

        if cluster_object is None and fallback_cluster_object is not None:
            log.debug2(f"Found an existing cluster where 'name' "
                       f"matches (NetBox id: {fallback_cluster_object.get_nb_reference()})")
            cluster_object = fallback_cluster_object

        if cluster_object is not None:
            cluster_object.update(data=data, source=self)
        else:
            cluster_object = self.inventory.add_update_object(NBCluster, data=data, source=self)

        self.add_object_to_cache(obj, cluster_object)

    def add_virtual_switch(self, obj):
        """
        CURRENTLY UNUSED

        Parses port data of each distributed virtual switch.

        Parameters
        ----------
        obj: vim.DistributedVirtualSwitch
            dvs to retrieve port data from
        """

        uuid = get_string_or_none(grab(obj, "uuid"))
        name = get_string_or_none(grab(obj, "name"))

        if uuid is None or name is None:
            return

        log.debug(f"Parsing vCenter virtual switch: {name}")

        # add ports
        self.network_data["dpgroup_ports"][uuid] = dict()

        criteria = vim.dvs.PortCriteria()
        ports = obj.FetchDVPorts(criteria)

        log.debug2(f"Found {len(ports)} vCenter virtual switch ports")

        for port in ports:
            self.network_data["dpgroup_ports"][uuid][port.key] = port

    def add_port_group(self, obj):
        """
        Parse distributed virtual port group to extract VLAN IDs from each port group

        Parameters
        ----------
        obj: vim.dvs.DistributedVirtualPortgroup
            portgroup to parse
        """

        key = get_string_or_none(grab(obj, "key"))
        name = get_string_or_none(grab(obj, "name"))
        private = False
        vlan_ids = list()
        vlan_id_ranges = list()

        if key is None or name is None:
            return

        log.debug(f"Parsing vCenter port group: {name}")

        vlan_info = grab(obj, "config.defaultPortConfig.vlan")

        if isinstance(vlan_info, vim.dvs.VmwareDistributedVirtualSwitch.TrunkVlanSpec):
            for item in grab(vlan_info, "vlanId", fallback=list()):
                if item.start == item.end:
                    vlan_ids.append(item.start)
                    vlan_id_ranges.append(str(item.start))
                elif item.start == 0 and item.end == 4094:
                    vlan_ids.append(4095)
                    vlan_id_ranges.append(f"{item.start}-{item.end}")
                else:
                    vlan_ids.extend(range(item.start, item.end+1))
                    vlan_id_ranges.append(f"{item.start}-{item.end}")

        elif isinstance(vlan_info, vim.dvs.VmwareDistributedVirtualSwitch.PvlanSpec):
            vlan_ids.append(grab(vlan_info, "pvlanId"))
            private = True
        else:
            vlan_ids.append(grab(vlan_info, "vlanId"))

        self.network_data["dpgroup"][key] = {
            "name": name,
            "vlan_ids": vlan_ids,
            "vlan_id_ranges": vlan_id_ranges,
            "private": private
        }

    def add_host(self, obj):
        """
        Parse a vCenter host (ESXi) add to NetBox once all data is gathered.

        First host is filtered:
             host has a cluster and is it permitted
             was host with same name and site already parsed
             does the host pass the host_include_filter and host_exclude_filter

        Then all necessary host data will be collected.
            host model, manufacturer, serial, physical interfaces, virtual interfaces,
            virtual switches, proxy switches, host port groups, interface VLANs, IP addresses

        Primary IPv4/6 will be determined by
            1. if the interface port group name contains
                "management" or "mngt"
            2. interface is the default route of this host

        Parameters
        ----------
        obj: vim.HostSystem
            host object to parse
        """

        name = get_string_or_none(grab(obj, "name"))

        if name is not None and self.settings.strip_host_domain_name is True:
            name = name.split(".")[0]

        # parse data
        log.debug(f"Parsing vCenter host: {name}")

        #
        # Filtering
        #

        # manage site and cluster
        cluster_object = self.get_parent_object_by_class(obj, vim.ClusterComputeResource)

        if cluster_object is None:
            cluster_object = self.get_parent_object_by_class(obj, vim.ComputeResource)

        if cluster_object is None:
            log.error(f"Requesting cluster for host '{name}' failed. Skipping.")
            return

        if log.level == DEBUG3:
            try:
                log.info("Cluster data")
                dump(cluster_object)
            except Exception as e:
                log.error(e)

        # get cluster object
        nb_cluster_object = self.get_object_from_cache(cluster_object)

        if nb_cluster_object is None:
            log.debug(f"Host '{name}' is not part of a permitted cluster. Skipping")
            return

        cluster_name = get_string_or_none(grab(nb_cluster_object, "data.name"))

        # get a site for this host
        if self.settings.set_source_name_as_cluster_group is True:
            group = self.inventory.get_by_data(NBClusterGroup, data={"name": self.name})
        else:
            group = self.get_object_from_cache(self.get_parent_object_by_class(obj, vim.Datacenter))
        group_name = grab(group, "data.name")
        site_name = self.get_site_name(NBDevice, name, f"{group_name}/{cluster_name}")

        if name in self.processed_host_names.get(site_name, list()) and obj not in self.objects_to_reevaluate:
            log.warning(f"Host '{name}' for site '{site_name}' already parsed. "
                        "Make sure to use unique host names. Skipping")
            return

        # add host to processed list
        if self.processed_host_names.get(site_name) is None:
            self.processed_host_names[site_name] = list()

        self.processed_host_names[site_name].append(name)

        # filter hosts by name
        if self.passes_filter(name, self.settings.host_include_filter, self.settings.host_exclude_filter) is False:
            return

        #
        # Collecting data
        #

        # each read of a property of 'obj' is a round trip to vCenter which returns the whole
        # property, so 'summary' and 'config' (which is large) are requested only once
        host_summary = grab(obj, "summary")

        # collect all necessary data
        manufacturer = get_string_or_none(grab(host_summary, "hardware.vendor"))
        model = get_string_or_none(grab(host_summary, "hardware.model"))
        product_name = get_string_or_none(grab(host_summary, "config.product.name"))
        product_version = get_string_or_none(grab(host_summary, "config.product.version"))

        # collect platform
        platform = f"{product_name} {product_version}"
        platform = self.get_object_relation(platform, "host_platform_relation", fallback=platform)

        # if the device vendor/model cannot be retrieved (due to problem on the host) or the BIOS
        # only reports a placeholder, set a dummy value so the host still gets synced
        if self.hardware_identifier_is_unknown(manufacturer):
            manufacturer = "Generic Vendor"
        if self.hardware_identifier_is_unknown(model):
            model = "Generic Model"

        # get status
        status = "offline"
        if get_string_or_none(grab(host_summary, "runtime.connectionState")) == "connected":
            status = "active"

        # prepare identifiers to find asset tag and serial number
        identifiers = grab(host_summary, "hardware.otherIdentifyingInfo", fallback=list())
        identifier_dict = dict()
        for item in identifiers:
            value = grab(item, "identifierValue", fallback="")
            if len(str(value).strip()) > 0:
                identifier_dict[grab(item, "identifierType.key")] = str(value).strip()

        # try to find serial
        serial = None

        for serial_num_key in ["SerialNumberTag", "ServiceTag", "EnclosureSerialNumberTag"]:
            if serial_num_key in identifier_dict.keys() and self.settings.collect_hardware_serial is True:
                log.debug2(f"Found {serial_num_key}: {get_string_or_none(identifier_dict.get(serial_num_key))}")
                if serial is None:
                    serial = get_string_or_none(identifier_dict.get(serial_num_key))

        # add asset tag if desired and present
        asset_tag = None

        if self.settings.collect_hardware_asset_tag is True and "AssetTag" in identifier_dict.keys():

            this_asset_tag = identifier_dict.get("AssetTag")

            if not self.hardware_identifier_is_unknown(this_asset_tag):
                asset_tag = this_asset_tag

        # get host_tenant_relation
        tenant_name = self.get_object_relation(name, "host_tenant_relation")

        # get host_tag_relation
        host_tags = self.get_object_relation(name, "host_tag_relation")

        # get vCenter tags
        host_vcenter_tags = self.collect_object_tags(obj)
        host_tags.extend(host_vcenter_tags or list())

        # prepare host data model
        host_data = {
            "name": name,
            "device_type": {
                "model": model,
                "manufacturer": {
                    "name": manufacturer
                }
            },
            "site": {"name": site_name},
            "cluster": nb_cluster_object,
            "status": status
        }

        # add data if present
        if serial is not None:
            host_data["serial"] = serial
        if asset_tag is not None:
            host_data["asset_tag"] = asset_tag
        if platform is not None:
            host_data["platform"] = {"name": platform}
        if tenant_name is not None:
            host_data["tenant"] = {"name": tenant_name}
        if len(host_tags) > 0:
            host_data["tags"] = host_tags

        # add custom fields if present and configured
        host_custom_fields = self.get_object_custom_fields(obj)
        if len(host_custom_fields) > 0:
            host_data["custom_fields"] = host_custom_fields

        # only the parts of the ~1 MB 'config' of a host which are used are retrieved in bulk
        host_network = self.get_prefetched_value(obj, "config.network")

        # iterate over hosts virtual switches, needed to enrich data on physical interfaces
        self.network_data["vswitch"][name] = dict()
        for vswitch in grab(host_network, "vswitch", fallback=list()):

            vswitch_name = unquote(grab(vswitch, "name"))

            vswitch_pnics = [str(x) for x in grab(vswitch, "pnic", fallback=list())]

            if vswitch_name is not None:

                log.debug2(f"Found host vSwitch {vswitch_name}")

                self.network_data["vswitch"][name][vswitch_name] = {
                    "mtu": grab(vswitch, "mtu"),
                    "pnics": vswitch_pnics
                }

        # iterate over hosts proxy switches, needed to enrich data on physical interfaces
        # also stores data on proxy switch configured mtu which is used for VM interfaces
        self.network_data["pswitch"][name] = dict()
        for pswitch in grab(host_network, "proxySwitch", fallback=list()):

            pswitch_uuid = grab(pswitch, "dvsUuid")
            pswitch_name = unquote(grab(pswitch, "dvsName"))
            pswitch_pnics = [str(x) for x in grab(pswitch, "pnic", fallback=list())]

            if pswitch_uuid is not None:

                log.debug2(f"Found host proxySwitch {pswitch_name}")

                self.network_data["pswitch"][name][pswitch_uuid] = {
                    "name": pswitch_name,
                    "mtu": grab(pswitch, "mtu"),
                    "pnics": pswitch_pnics
                }

        # iterate over hosts port groups, needed to enrich data on physical interfaces
        self.network_data["host_pgroup"][name] = dict()
        for pgroup in grab(host_network, "portgroup", fallback=list()):

            pgroup_name = grab(pgroup, "spec.name")

            if pgroup_name is not None:

                log.debug2(f"Found host portGroup {pgroup_name}")

                nic_order = grab(pgroup, "computedPolicy.nicTeaming.nicOrder")
                pgroup_nics = list()
                if grab(nic_order, "activeNic") is not None:
                    pgroup_nics += nic_order.activeNic
                if grab(nic_order, "standbyNic") is not None:
                    pgroup_nics += nic_order.standbyNic

                self.network_data["host_pgroup"][name][pgroup_name] = {
                    "vlan_id": grab(pgroup, "spec.vlanId"),
                    "vswitch": unquote(grab(pgroup, "spec.vswitchName")),
                    "nics": pgroup_nics
                }

        # now iterate over all physical interfaces and collect data
        pnic_data_dict = dict()
        pnic_neighbors = dict()
        pnic_hints = dict()
        # noinspection PyBroadException
        try:
            for hint in obj.configManager.networkSystem.QueryNetworkHint():
                pnic_hints[hint.device] = hint
        except Exception as e:
            log.debug(f"Unable to query network hints (CDP/LLDP) of host '{name}': {e}")

        pnic_list = grab(host_network, "pnic", fallback=list())
        if self.settings.skip_host_nics is True:
            log.debug(f"Skipping physical interfaces of host '{name}' (skip_host_nics)")
            pnic_list = list()
        for pnic in pnic_list:

            pnic_name = grab(pnic, "device")
            pnic_key = grab(pnic, "key")

            log.debug2("Parsing {}: {}".format(grab(pnic, "_wsdlName"), pnic_name))

            pnic_link_speed = grab(pnic, "linkSpeed.speedMb")
            if pnic_link_speed is None:
                pnic_link_speed = grab(pnic, "spec.linkSpeed.speedMb")
            if pnic_link_speed is None:
                pnic_link_speed = grab(pnic, "validLinkSpecification.0.speedMb")

            pnic_link_duplex = grab(pnic, "linkSpeed.duplex")
            if pnic_link_duplex is None:
                pnic_link_duplex = grab(pnic, "spec.linkSpeed.duplex")
            if pnic_link_duplex is None:
                pnic_link_duplex = grab(pnic, "validLinkSpecification.0.duplex")

            # determine link speed text
            pnic_description = ""
            if pnic_link_speed is not None:
                if pnic_link_speed >= 1000:
                    pnic_description = "%iGb/s " % int(pnic_link_speed / 1000)
                else:
                    pnic_description = f"{pnic_link_speed}Mb/s "

            pnic_description = f"{pnic_description} pNIC"

            pnic_mtu = None

            pnic_mode = None

            # check virtual switches for interface data
            for vs_name, vs_data in self.network_data["vswitch"][name].items():

                if pnic_key in vs_data.get("pnics", list()):
                    pnic_description = f"{pnic_description} ({vs_name})"
                    pnic_mtu = vs_data.get("mtu")

            # check proxy switches for interface data
            for ps_uuid, ps_data in self.network_data["pswitch"][name].items():

                if pnic_key in ps_data.get("pnics", list()):
                    ps_name = ps_data.get("name")
                    pnic_description = f"{pnic_description} ({ps_name})"
                    pnic_mtu = ps_data.get("mtu")

                    pnic_mode = "tagged-all"

            # check vlans on this pnic
            pnic_vlans = list()
            for pg_name, pg_data in self.network_data["host_pgroup"][name].items():

                if pnic_name in pg_data.get("nics", list()):
                    pnic_vlans.append({
                        "name": pg_name,
                        "vid": pg_data.get("vlan_id")
                    })

            pnic_mac_address = normalize_mac_address(grab(pnic, "mac"))

            if pnic_hints.get(pnic_name) is not None:
                pnic_switch_port = grab(pnic_hints.get(pnic_name), 'connectedSwitchPort')
                if pnic_switch_port is not None:
                    pnic_sp_sys_name = grab(pnic_switch_port, 'systemName')
                    if pnic_sp_sys_name is None:
                        pnic_sp_sys_name = grab(pnic_switch_port, 'devId')
                    if pnic_sp_sys_name is not None:
                        pnic_description += f" (conn: {pnic_sp_sys_name} - {grab(pnic_switch_port, 'portId')})"

            if self.settings.host_nic_exclude_by_mac_list is not None and \
                    pnic_mac_address in self.settings.host_nic_exclude_by_mac_list:
                log.debug2(f"Host NIC with MAC '{pnic_mac_address}' excluded from sync. Skipping")
                continue

            # collect the reported neighbor to add a cable for this interface later on
            if self.settings.sync_host_cables is True:
                pnic_neighbor = self.get_pnic_neighbor(pnic_hints.get(pnic_name))

                if pnic_neighbor is not None:
                    pnic_neighbors[pnic_name] = pnic_neighbor

                    # a CDP neighbor is already part of the description
                    if pnic_neighbor.get("protocol") == "LLDP":
                        neighbor_port = pnic_neighbor.get("port_id") or pnic_neighbor.get("port_description")
                        pnic_description += f" (conn: {pnic_neighbor.get('system_name')} - {neighbor_port})"

            pnic_data = {
                "name": unquote(pnic_name),
                "device": None,     # will be set once we found the correct device
                "mac_address": pnic_mac_address,
                "enabled": bool(grab(pnic, "linkSpeed")),
                "description": unquote(pnic_description),
                "type": NetBoxInterfaceType(pnic_link_speed).get_this_netbox_type()
            }

            if pnic_mtu is not None:
                pnic_data["mtu"] = pnic_mtu
            if pnic_mode is not None:
                pnic_data["mode"] = pnic_mode

            # add link speed and duplex attributes
            if version.parse(self.inventory.netbox_api_version) >= version.parse("3.2.0"):
                if pnic_link_speed is not None:
                    pnic_data["speed"] = pnic_link_speed * 1000
                if pnic_link_duplex is not None:
                    pnic_data["duplex"] = "full" if pnic_link_duplex is True else "half"

            # determine interface mode for non VM traffic NICs
            if len(pnic_vlans) > 0:
                vlan_ids = list(set([x.get("vid") for x in pnic_vlans]))
                if len(vlan_ids) == 1 and vlan_ids[0] == 0:
                    pnic_data["mode"] = "access"
                elif 4095 in vlan_ids:
                    pnic_data["mode"] = "tagged-all"
                else:
                    pnic_data["mode"] = "tagged"

                tagged_vlan_list = list()
                for pnic_vlan in pnic_vlans:

                    # only add VLANs if port is tagged
                    if pnic_data.get("mode") != "tagged":
                        break

                    # ignore VLAN ID 0
                    if pnic_vlan.get("vid") == 0:
                        continue

                    tagged_vlan_list.append({
                        "name": pnic_vlan.get("name"),
                        "vid": pnic_vlan.get("vid"),
                        "site": {
                            "name": site_name
                        }
                    })

                if len(tagged_vlan_list) > 0:
                    pnic_data["tagged_vlans"] = tagged_vlan_list

            pnic_data_dict[pnic_name] = pnic_data

        # collect Fibre Channel host bus adapters as interfaces if enabled
        fc_hba_data_dict = dict()
        if self.settings.sync_host_fc_adapters is True:
            # only Fibre Channel adapters are synced, block and PCIe adapters are ignored
            for hba in self.fc_hba_ports(self.get_prefetched_value(obj, "config.storageDevice.hostBusAdapter",
                                                                fallback=list()), name):

                hba_device = get_string_or_none(grab(hba, "device"))
                if hba_device is None:
                    continue

                # the WWN is what tells the interface apart from a NIC during matching
                hba_wwn = self.fc_hba_wwn(grab(hba, "portWorldWideName"))
                if hba_wwn is None:
                    log.debug(f"FC HBA '{hba_device}' of host '{name}' reports no port WWN. Skipping")
                    continue

                hba_model = get_string_or_none(grab(hba, "model"))
                hba_driver = get_string_or_none(grab(hba, "driver"))

                if hba_model is not None and hba_driver is not None:
                    hba_description = f"{hba_model} ({hba_driver})"
                elif hba_model is not None:
                    hba_description = hba_model
                else:
                    hba_description = hba_driver

                fc_hba_data = {
                    "name": unquote(hba_device),
                    "device": None,     # will be set once we found the correct device
                    "type": self.fc_hba_interface_type(grab(hba, "speed"), hba_model),
                    "enabled": get_string_or_none(grab(hba, "status")) == "online",
                    "mgmt_only": False,
                    "wwn": hba_wwn
                }

                if hba_description is not None:
                    fc_hba_data["description"] = hba_description

                fc_hba_data_dict[hba_device] = fc_hba_data

        host_primary_ip4 = None
        host_primary_ip6 = None

        # now iterate over all virtual interfaces and collect data
        vnic_data_dict = dict()
        vnic_ips = dict()
        for vnic in grab(host_network, "vnic", fallback=list()):

            vnic_name = grab(vnic, "device")

            log.debug2("Parsing {}: {}".format(grab(vnic, "_wsdlName"), vnic_name))

            vnic_portgroup = grab(vnic, "portgroup")
            vnic_portgroup_data = self.network_data["host_pgroup"][name].get(vnic_portgroup)
            vnic_portgroup_vlan_id = 0

            vnic_dv_portgroup_key = grab(vnic, "spec.distributedVirtualPort.portgroupKey")
            vnic_dv_portgroup_data = self.network_data["dpgroup"].get(vnic_dv_portgroup_key)
            vnic_dv_portgroup_data_vlan_ids = list()

            vnic_description = None
            vnic_mode = None

            # get data from local port group
            if vnic_portgroup_data is not None:

                vnic_portgroup_vlan_id = vnic_portgroup_data.get("vlan_id")
                vnic_vswitch = vnic_portgroup_data.get("vswitch")
                vnic_description = f"{vnic_portgroup} ({vnic_vswitch}, vlan ID: {vnic_portgroup_vlan_id})"
                vnic_mode = "access"

            # get data from distributed port group
            elif vnic_dv_portgroup_data is not None:

                vnic_description = vnic_dv_portgroup_data.get("name")
                vnic_dv_portgroup_data_vlan_ids = vnic_dv_portgroup_data.get("vlan_ids")

                if len(vnic_dv_portgroup_data_vlan_ids) == 1 and vnic_dv_portgroup_data_vlan_ids[0] == 4095:
                    vlan_description = "all vlans"
                    vnic_mode = "tagged-all"
                else:
                    if len(vnic_dv_portgroup_data.get("vlan_id_ranges")) > 0:
                        vlan_description = "vlan IDs: %s" % ", ".join(vnic_dv_portgroup_data.get("vlan_id_ranges"))
                    else:
                        vlan_description = f"vlan ID: {vnic_dv_portgroup_data_vlan_ids[0]}"

                    if len(vnic_dv_portgroup_data_vlan_ids) == 1 and vnic_dv_portgroup_data_vlan_ids[0] == 0:
                        vnic_mode = "access"
                    else:
                        vnic_mode = "tagged"

                vnic_dv_portgroup_dswitch_uuid = grab(vnic, "spec.distributedVirtualPort.switchUuid", fallback="NONE")
                vnic_vswitch = grab(self.network_data, f"pswitch|{name}|{vnic_dv_portgroup_dswitch_uuid}|name",
                                    separator="|")

                if vnic_vswitch is not None:
                    vnic_description = f"{vnic_description} ({vnic_vswitch}, {vlan_description})"

            # add data
            vnic_data = {
                "name": unquote(vnic_name),
                "device": None,     # will be set once we found the correct device
                "mac_address": normalize_mac_address(grab(vnic, "spec.mac")),
                "enabled": True,    # ESXi vmk interface is enabled by default
                "mtu": grab(vnic, "spec.mtu"),
                "type": "virtual"
            }

            if vnic_mode is not None:
                vnic_data["mode"] = vnic_mode

            if vnic_description is not None:
                vnic_data["description"] = unquote(vnic_description)
            else:
                vnic_description = ""

            if vnic_portgroup_data is not None and vnic_portgroup_vlan_id != 0:

                vnic_data["untagged_vlan"] = {
                    "name": unquote(f"ESXi {vnic_portgroup} (ID: {vnic_portgroup_vlan_id}) ({site_name})"),
                    "vid": vnic_portgroup_vlan_id,
                    "site": {
                        "name": site_name
                    }
                }

            elif vnic_dv_portgroup_data is not None:

                tagged_vlan_list = list()
                for vnic_dv_portgroup_data_vlan_id in vnic_dv_portgroup_data_vlan_ids:

                    if vnic_mode != "tagged":
                        break

                    if vnic_dv_portgroup_data_vlan_id == 0:
                        continue

                    tagged_vlan_list.append({
                        "name": unquote(f"{vnic_dv_portgroup_data.get('name')}-{vnic_dv_portgroup_data_vlan_id}"),
                        "vid": vnic_dv_portgroup_data_vlan_id,
                        "site": {
                            "name": site_name
                        }
                    })

                if len(tagged_vlan_list) > 0:
                    vnic_data["tagged_vlans"] = tagged_vlan_list

            vnic_data_dict[vnic_name] = vnic_data

            # check if interface has the default route or is described as management interface
            vnic_is_primary = False
            for management_match in self.settings.host_management_interface_match:
                if management_match in vnic_description.lower():
                    vnic_is_primary = True

            if grab(vnic, "spec.ipRouteSpec") is not None:

                vnic_is_primary = True

            if vnic_ips.get(vnic_name) is None:
                vnic_ips[vnic_name] = list()

            vnic_ipv4 = grab(vnic, "spec.ip.ipAddress")
            int_v4 = "{}/{}".format(vnic_ipv4, grab(vnic, "spec.ip.subnetMask"))

            # a vmk without IPv4 (VxRail hosts' vmk0) reports an empty address: nothing to add
            if vnic_ipv4 and self.settings.permitted_subnets.permitted(int_v4, interface_name=vnic_name) is True:
                vnic_ips[vnic_name].append(int_v4)

                if vnic_is_primary is True and host_primary_ip4 is None:
                    host_primary_ip4 = int_v4

            for ipv6_entry in grab(vnic, "spec.ip.ipV6Config.ipV6Address", fallback=list()):

                int_v6 = "{}/{}".format(grab(ipv6_entry, "ipAddress"), grab(ipv6_entry, "prefixLength"))

                if self.settings.permitted_subnets.permitted(int_v6, interface_name=vnic_name) is True:
                    vnic_ips[vnic_name].append(int_v6)

                    # set first valid IPv6 address as primary IPv6
                    # not the best way, but maybe we can find more information in "spec.ipRouteSpec"
                    # about default route, and we could use that to determine the correct IPv6 address
                    if vnic_is_primary is True and host_primary_ip6 is None:
                        host_primary_ip6 = int_v6

        # add host to inventory
        device_object, interface_objects = \
            self.add_device_vm_to_inventory(NBDevice, object_data=host_data, pnic_data=pnic_data_dict,
                                            vnic_data=vnic_data_dict, nic_ips=vnic_ips,
                                            p_ipv4=host_primary_ip4, p_ipv6=host_primary_ip6, vmware_object=obj,
                                            fc_hba_data=fc_hba_data_dict,
                                            vcenter_tags_unknown=host_vcenter_tags is None)

        # add cables to the switch ports which were reported via CDP/LLDP
        if device_object is not None:
            for pnic_name, pnic_neighbor in pnic_neighbors.items():
                self.add_cable_to_neighbor(interface_objects.get(pnic_name), pnic_neighbor, name, pnic_name)

        return

    def get_vm_name_and_description(self, name):
        """
        Apply the configured VM name handling to a vCenter VM name and return the
        resulting NetBox name and an optional description.

        'vm_name_regex' is applied before any other name handling. Its named group
        'name' becomes the NetBox VM name and an optional named group 'description'
        sets the VM description. If the regex does not match, or its 'name' group
        takes no part in the match or matches only whitespace, the name is used
        unchanged. 'strip_vm_domain_name' runs afterwards.

        Parameters
        ----------
        name: str
            VM name as reported by vCenter

        Returns
        -------
        tuple: (name, description)
        """

        vm_description = None

        # apply vm_name_regex before any other name handling
        if name is not None and self.settings.vm_name_regex is not None:
            regex_match = self.settings.vm_name_regex.match(name)
            if regex_match is None:
                log.debug2(f"VM name '{name}' does not match vm_name_regex. Using the name unchanged.")
            else:
                regex_name = regex_match.group("name")
                vm_description = regex_match.groupdict().get("description")

                # an optional group takes no part in the match and returns None
                if regex_name is None or regex_name.strip() == "":
                    log.warning(f"The 'name' group of vm_name_regex matched nothing in VM name '{name}'. "
                                f"Using the name unchanged.")
                else:
                    name = regex_name

                if vm_description is not None and vm_description.strip() == "":
                    vm_description = None

                if len(name) > self.vm_name_max_length:
                    log.warning(f"VM name '{name}' derived by vm_name_regex is longer than "
                                f"{self.vm_name_max_length} characters and will be cut")

                if vm_description is not None and len(vm_description) > self.vm_description_max_length:
                    log.warning(f"VM description '{vm_description}' derived by vm_name_regex is longer than "
                                f"{self.vm_description_max_length} characters and will be cut")

        if name is not None and self.settings.strip_vm_domain_name is True:
            name = name.split(".")[0]

        return name, vm_description

    def add_virtual_machine(self, obj):
        """
        Parse a vCenter VM  add to NetBox once all data is gathered.

        VMs are parsed twice. First only "online" VMs are parsed and added. In the second
        round also "offline" VMs will be parsed. This helps if VMs are cloned and used
        for upgrades but then have the same name.

        First VM will be filtered:
             VM has a cluster and is it permitted
             was VM with same name and cluster already parsed
             does the VM pass the vm_include_filter and vm_exclude_filter

        Then all necessary VM data will be collected.
            platform, virtual interfaces, virtual cpu/disk/memory interface VLANs, IP addresses

        Primary IPv4/6 will be determined by interface that provides the default route for this VM

        Note:
            IP address information can only be extracted if guest tools are installed and running.

        Parameters
        ----------
        obj: vim.VirtualMachine
            virtual machine object to parse
        """

        reevaluating_this_vm = self.parsing_objects_to_reevaluate is True and obj in self.objects_to_reevaluate

        # a VM parsed in the first run over all VMs is skipped in the second one by its UUID. Skip it by
        # its managed object id before anything is requested from vCenter.
        vm_object_key = self.get_vmware_object_key(obj)
        if vm_object_key is not None and vm_object_key in self.processed_vm_object_keys and not reevaluating_this_vm:
            return

        name = get_string_or_none(self.get_object_name(obj))

        name, vm_description = self.get_vm_name_and_description(name)

        # each read of a property of 'obj' is a round trip to vCenter which returns the whole property,
        # so 'config' and 'runtime' (and 'guest' further down) are requested only once
        vm_config = grab(obj, "config")
        vm_runtime = grab(obj, "runtime")

        #
        # Filtering
        #

        # get VM UUID
        vm_uuid = grab(vm_config, "instanceUuid")

        if (vm_uuid is None or vm_uuid in self.processed_vm_uuid) and not reevaluating_this_vm:
            return

        log.debug(f"Parsing vCenter VM: {name}")

        # get VM power state
        status = "active" if get_string_or_none(grab(vm_runtime, "powerState")) == "poweredOn" else "offline"

        # check if vm is template
        template = grab(vm_config, "template")
        if bool(self.settings.skip_vm_templates) is True and template is True:
            log.debug2(f"VM '{name}' is a template. Skipping")
            return

        if bool(self.settings.skip_srm_placeholder_vms) is True \
                and f"{grab(vm_config, 'managedBy.extensionKey')}".startswith("com.vmware.vcDr"):
            log.debug2(f"VM '{name}' is a SRM placeholder VM. Skipping")
            return

        # ignore offline VMs during first run
        if self.parsing_vms_the_first_time is True and status == "offline":
            log.debug2(f"Ignoring {status} VM '{name}' on first run")
            return

        # add to processed VMs
        self.processed_vm_uuid.append(vm_uuid)
        if vm_object_key is not None:
            self.processed_vm_object_keys.add(vm_object_key)

        parent_host = self.get_parent_object_by_class(grab(vm_runtime, "host"), vim.HostSystem)
        cluster_object = self.get_parent_object_by_class(parent_host, vim.ClusterComputeResource)

        # get single host 'cluster' if VM runs on one
        if cluster_object is None:
            cluster_object = self.get_parent_object_by_class(parent_host, vim.ComputeResource)

        if self.settings.set_source_name_as_cluster_group is True:
            group = self.inventory.get_by_data(NBClusterGroup, data={"name": self.name})
        else:
            group = self.get_parent_object_by_class(cluster_object, vim.Datacenter)

        if None in [parent_host, cluster_object, group]:
            log.error(f"Requesting host or cluster for Virtual Machine '{name}' failed. Skipping.")
            return

        nb_cluster_object = self.get_object_from_cache(cluster_object)

        # check VM cluster
        if nb_cluster_object is None:
            log.debug(f"Virtual machine '{name}' is not part of a permitted cluster. Skipping")
            return

        parent_name = self.get_object_name(parent_host)
        cluster_name = grab(nb_cluster_object, "data.name")
        cluster_full_name = f"{self.get_object_name(group)}/{cluster_name}"

        if name in self.processed_vm_names.get(cluster_full_name, list()) and obj not in self.objects_to_reevaluate:
            if self.settings.vm_name_regex is not None:
                log.warning(f"Virtual machine '{name}' for cluster '{cluster_full_name}' already parsed. "
                            "'vm_name_regex' must leave the VM names unique per cluster. Skipping")
            else:
                log.warning(f"Virtual machine '{name}' for cluster '{cluster_full_name}' already parsed. "
                            "Make sure to use unique VM names. Skipping")
            return

        # add vm to processed list
        if self.processed_vm_names.get(cluster_full_name) is None:
            self.processed_vm_names[cluster_full_name] = list()

        self.processed_vm_names[cluster_full_name].append(name)

        # filter VMs by name
        if self.passes_filter(name, self.settings.vm_include_filter, self.settings.vm_exclude_filter) is False:
            return

        # filter VMs by resource pool path and resource pool name
        if self.vm_passes_resource_pool_filter(obj) is False:
            return

        #
        # Collect data
        #

        # check if cluster is a Standalone ESXi
        site_name = nb_cluster_object.get_site_name()
        if site_name is None:
            site_name = self.get_site_name(NBCluster, cluster_full_name)

        vm_guest = grab(obj, "guest")
        vm_guest_nics = grab(vm_guest, "net", fallback=list())

        # source_base.add_update_interface() checks the guest tools state for every interface of this VM
        self.get_run_cache("vm_guest").clear()
        if vm_object_key is not None:
            self.get_run_cache("vm_guest")[vm_object_key] = vm_guest

        # first check against vm_platform_relation
        platform = get_string_or_none(grab(vm_config, "guestFullName"))
        platform = get_string_or_none(grab(vm_guest, "guestFullName", fallback=platform))

        # extract prettyName from extraConfig exposed by guest tools
        extra_config = {x.key: x.value for x in grab(vm_config, "extraConfig", fallback=[])
                        if x.key in ["guestOS.detailed.data", "guestInfo.detailed.data"]}

        # first try 'guestInfo.detailed.data' and then 'guestOS.detailed.data'
        detailed_data = extra_config.get("guestInfo.detailed.data") or extra_config.get("guestOS.detailed.data")

        # if guestOS tools ar installed but are not able to determine the os-release
        # then check against this pattern to guess if a correct os string has been returned
        invalid_patterns = ["Usage:", "Error:", "command not found", "No such file", "NAME="]

        if isinstance(detailed_data, str):
            detailed_data_dict = dict()
            pretty_name = None
            for detailed_data_item in quoted_split(detailed_data.replace("' ", "', ")):
                if "=" not in detailed_data_item:
                    continue

                detailed_data_key, detailed_data_value = detailed_data_item.split("=", 1)
                detailed_data_dict[detailed_data_key] = detailed_data_value.strip("'")
            if len(detailed_data_dict.get("prettyName", "")) > 0:
                pretty_name = detailed_data_dict.get("prettyName")

            if pretty_name and not any(pretty_name.startswith(p) for p in invalid_patterns):
                platform = pretty_name
                distro_version = detailed_data_dict.get("distroVersion")
                if detailed_data_dict.get("familyName", "").lower() == "linux" and \
                        distro_version not in [None, "n/a"] and \
                        distro_version not in platform:
                    platform = f'{platform} {distro_version}'

        if platform is not None:
            platform = self.get_object_relation(platform, "vm_platform_relation", fallback=platform)

        hardware_devices = grab(vm_config, "hardware.device", fallback=list())

        annotation = None
        if self.settings.skip_vm_comments is False:
            annotation = get_string_or_none(grab(vm_config, "annotation"))

        # resolve tenant for this VM
        tenant_name = self.get_vm_tenant_name(obj, name, nb_cluster_object, cluster_full_name)

        # assign vm_tag_relation
        vm_tags = self.get_object_relation(name, "vm_tag_relation")

        # get vCenter tags
        vcenter_tags = self.collect_object_tags(obj)

        # without its tags it's unknown if the VM is excluded. Syncing an excluded VM can let it take
        # over the NetBox object of another VM (a copy with the same MAC addresses)
        if vcenter_tags is None and len(self.settings.vm_exclude_by_tag_filter or list()) > 0:
            log.warning(f"Unable to read the vCenter tags of virtual machine '{name}', it can't be checked "
                        f"against 'vm_exclude_by_tag_filter'. Skipping")
            self.objects_skipped_with_unknown_tags.append(name)
            return

        # check if VM tag excludes VM from being synced to NetBox
        vcenter_tag_names = [NetBoxObject.extract_tag_name(t) for t in vcenter_tags or list()]
        for sync_exclude_tag in self.settings.vm_exclude_by_tag_filter or list():
            if sync_exclude_tag in vcenter_tag_names:
                log.debug(f"Virtual machine vCenter tag '{sync_exclude_tag}' in matches 'vm_exclude_by_tag_filter'. "
                          f"Skipping")
                return

        vm_tags.extend(vcenter_tags or list())

        # vm memory depending on setting
        vm_memory = grab(vm_config, "hardware.memoryMB", fallback=0)

        if self.settings.vm_disk_and_ram_in_decimal is True:
            vm_memory = int(vm_memory / 1024 * 1000)

        vm_data = {
            "name": name,
            "cluster": nb_cluster_object,
            "status": status,
            "memory": vm_memory,
            "vcpus": grab(vm_config, "hardware.numCPU")
        }

        # Add adaption for change in NetBox 3.3.0 VM model
        # issue: https://github.com/netbox-community/netbox/issues/10131#issuecomment-1225783758
        if version.parse(self.inventory.netbox_api_version) >= version.parse("3.3.0"):
            vm_data["site"] = {"name": site_name}

            if self.settings.track_vm_host:
                vm_data["device"] = self.get_object_from_cache(parent_host)

        # Add adaption for added virtual disks in NetBox 3.7.0
        if version.parse(self.inventory.netbox_api_version) < version.parse("3.7.0"):
            vm_data["disk"] = int(sum([getattr(comp, "capacityInKB", 0) for comp in hardware_devices
                                       if isinstance(comp, vim.vm.device.VirtualDisk)
                                       ]) / 1024 / 1024)

        # Add adaptation for the new 'serial' field in NetBox 4.1.0 VM model
        if version.parse(self.inventory.netbox_api_version) >= version.parse("4.1.0"):
            vm_data["serial"] = vm_uuid

        if platform is not None:
            vm_data["platform"] = {"name": platform}
        if annotation is not None:
            vm_data["comments"] = annotation
        # NetBox got the VM description field with 3.4.0
        if vm_description is not None and \
                version.parse(self.inventory.netbox_api_version) >= version.parse("3.4.0"):
            vm_data["description"] = vm_description
        if tenant_name is not None:
            vm_data["tenant"] = {"name": tenant_name}
        if len(vm_tags) > 0:
            vm_data["tags"] = vm_tags

        # add custom fields if present and configured
        vm_custom_fields = self.get_object_custom_fields(obj)
        if len(vm_custom_fields) > 0:
            vm_data["custom_fields"] = vm_custom_fields

        vm_primary_ip4 = None
        vm_primary_ip6 = None
        vm_default_gateway_ip4 = None
        vm_default_gateway_ip6 = None

        # check vm routing to determine which is the default interface for each IP version
        for route in grab(vm_guest, "ipStack.0.ipRouteConfig.ipRoute", fallback=list()):

            # we found a default route
            if grab(route, "prefixLength") == 0:

                try:
                    ip_a = ip_address(grab(route, "network"))
                except ValueError:
                    continue

                try:
                    gateway_ip_address = ip_address(grab(route, "gateway.ipAddress"))
                except ValueError:
                    continue

                if ip_a.version == 4 and gateway_ip_address is not None:
                    log.debug2(f"Found default IPv4 gateway {gateway_ip_address}")
                    vm_default_gateway_ip4 = gateway_ip_address
                elif ip_a.version == 6 and gateway_ip_address is not None:
                    log.debug2(f"Found default IPv6 gateway {gateway_ip_address}")
                    vm_default_gateway_ip6 = gateway_ip_address

        nic_data = dict()
        nic_ips = dict()
        disk_data = list()

        # track MAC addresses in order add dummy guest interfaces
        processed_interface_macs = list()

        # get VM interfaces
        for vm_device in hardware_devices:

            if isinstance(vm_device, vim.vm.device.VirtualDisk):

                vm_device_backing = vm_device.backing
                while grab(vm_device_backing, "parent") is not None:
                    vm_device_backing = vm_device_backing.parent

                vm_device_description = list()
                if grab(vm_device, 'backing.diskMode') is not None:
                    vm_device_description.append(
                        str(grab(vm_device, 'backing.diskMode')).capitalize().replace("_", "-"))

                if grab(vm_device, 'backing.thinProvisioned') is True:
                    vm_device_description.append("ThinProvisioned")
                else:
                    vm_device_description.append("ThickProvisioned")

                if grab(vm_device_backing, "fileName") is not None:
                    vm_device_description.append(grab(vm_device_backing, "fileName"))

                disk_size_in_kb = grab(vm_device, "capacityInKB", fallback=0)
                if version.parse(self.inventory.netbox_api_version) < version.parse("4.1.0"):
                    disk_size = int(disk_size_in_kb / 1024 / 1024)
                    if disk_size < 1:
                        vm_device_description.append(f"Size: {int(disk_size_in_kb / 1024)} MB")
                        disk_size = 1
                # since NetBox 4.1.0 disk size is represented in MB
                else:
                    disk_size = int(disk_size_in_kb / 1024)
                    if self.settings.vm_disk_and_ram_in_decimal:
                        disk_size = int(disk_size / 1024 * 1000)

                disk_data.append({
                    "name": grab(vm_device, "deviceInfo.label"),
                    "size": disk_size,
                    "description": " / ".join(vm_device_description)
                })

                continue

            # sample: https://github.com/vmware/pyvmomi-community-samples/blob/master/samples/getvnicinfo.py

            # not a network interface
            if not isinstance(vm_device, vim.vm.device.VirtualEthernetCard):
                continue

            int_mac = normalize_mac_address(grab(vm_device, "macAddress"))

            device_class = grab(vm_device, "_wsdlName")

            log.debug2(f"Parsing device {device_class}: {int_mac}")

            device_backing = grab(vm_device, "backing")

            # set defaults
            int_mtu = None
            int_mode = None
            int_network_vlan_ids = None
            int_network_vlan_id_ranges = None
            int_network_name = None
            int_network_private = False

            processed_interface_macs.append(int_mac)

            # get info from local vSwitches
            if isinstance(device_backing, vim.vm.device.VirtualEthernetCard.NetworkBackingInfo):

                int_network_name = get_string_or_none(grab(device_backing, "deviceName"))
                int_host_pgroup = grab(self.network_data, f"host_pgroup|{parent_name}|{int_network_name}",
                                       separator="|")

                if int_host_pgroup is not None:
                    int_network_vlan_ids = [int_host_pgroup.get("vlan_id")]
                    int_network_vlan_id_ranges = [str(int_host_pgroup.get("vlan_id"))]

                    int_vswitch_name = int_host_pgroup.get("vswitch")
                    int_vswitch_data = grab(self.network_data, f"vswitch|{parent_name}|{int_vswitch_name}",
                                            separator="|")

                    if int_vswitch_data is not None:
                        int_mtu = int_vswitch_data.get("mtu")

            # get info from distributed port group
            else:

                dvs_portgroup_key = grab(device_backing, "port.portgroupKey", fallback="None")
                int_portgroup_data = grab(self.network_data, f"dpgroup|{dvs_portgroup_key}", separator="|")

                if int_portgroup_data is not None:
                    int_network_name = grab(int_portgroup_data, "name")
                    int_network_vlan_ids = grab(int_portgroup_data, "vlan_ids")
                    if len(grab(int_portgroup_data, "vlan_id_ranges")) > 0:
                        int_network_vlan_id_ranges = grab(int_portgroup_data, "vlan_id_ranges")
                    else:
                        int_network_vlan_id_ranges = [str(int_network_vlan_ids[0])]
                    int_network_private = grab(int_portgroup_data, "private")

                int_dvswitch_uuid = grab(device_backing, "port.switchUuid")
                int_dvswitch_data = grab(self.network_data, f"pswitch|{parent_name}|{int_dvswitch_uuid}", separator="|")

                if int_dvswitch_data is not None:
                    int_mtu = int_dvswitch_data.get("mtu")

            int_connected = grab(vm_device, "connectable.connected", fallback=False)
            int_label = grab(vm_device, "deviceInfo.label", fallback="")

            int_name = "vNIC {}".format(int_label.split(" ")[-1])

            int_full_name = int_name
            if int_network_name is not None:
                int_full_name = f"{int_full_name} ({int_network_name})"

            int_description = f"{int_label} ({device_class})"
            if int_network_vlan_ids is not None:

                if len(int_network_vlan_ids) == 1 and int_network_vlan_ids[0] == 4095:
                    vlan_description = "all vlans"
                    int_mode = "tagged-all"
                else:
                    vlan_description = "vlan ID: %s" % ", ".join(int_network_vlan_id_ranges)

                    if len(int_network_vlan_ids) == 1:
                        int_mode = "access"
                    else:
                        int_mode = "tagged"

                if int_network_private is True:
                    vlan_description = f"{vlan_description} (private)"

                int_description = f"{int_description} ({vlan_description})"

            # find corresponding guest NIC and get IP addresses and connected status
            for guest_nic in vm_guest_nics:

                # get matching guest NIC
                if int_mac != normalize_mac_address(grab(guest_nic, "macAddress")):
                    continue

                int_connected = grab(guest_nic, "connected", fallback=int_connected)

                if nic_ips.get(int_full_name) is None:
                    nic_ips[int_full_name] = list()

                # grab all valid interface IP addresses
                for int_ip in grab(guest_nic, "ipConfig.ipAddress", fallback=list()):

                    int_ip_address = f"{int_ip.ipAddress}/{int_ip.prefixLength}"

                    if self.settings.permitted_subnets.permitted(int_ip_address, interface_name=int_full_name) is False:
                        continue

                    nic_ips[int_full_name].append(int_ip_address)

                    # check if primary gateways are in the subnet of this IP address
                    # if it matches IP gets chosen as primary IP
                    if vm_default_gateway_ip4 is not None and \
                            vm_default_gateway_ip4 in ip_interface(int_ip_address).network and \
                            vm_primary_ip4 is None:

                        vm_primary_ip4 = int_ip_address

                    if vm_default_gateway_ip6 is not None and \
                            vm_default_gateway_ip6 in ip_interface(int_ip_address).network and \
                            vm_primary_ip6 is None:

                        vm_primary_ip6 = int_ip_address

            vm_nic_data = {
                "name": unquote(int_full_name),
                "virtual_machine": None,
                "mac_address": int_mac,
                "description": unquote(int_description),
                "enabled": int_connected,
            }

            if int_mtu is not None and self.settings.sync_vm_interface_mtu is True:
                vm_nic_data["mtu"] = int_mtu
            if int_mode is not None:
                vm_nic_data["mode"] = int_mode

            if int_network_vlan_ids is not None and int_mode != "tagged-all":

                if len(int_network_vlan_ids) == 1 and int_network_vlan_ids[0] != 0:

                    vm_nic_data["untagged_vlan"] = {
                        "name": unquote(int_network_name),
                        "vid": int_network_vlan_ids[0],
                        "site": {
                            "name": site_name
                        }
                    }
                else:
                    tagged_vlan_list = list()
                    for int_network_vlan_id in int_network_vlan_ids:

                        if int_network_vlan_id == 0:
                            continue

                        tagged_vlan_list.append({
                            "name": unquote(f"{int_network_name}-{int_network_vlan_id}"),
                            "vid": int_network_vlan_id,
                            "site": {
                                "name": site_name
                            }
                        })

                    if len(tagged_vlan_list) > 0:
                        vm_nic_data["tagged_vlans"] = tagged_vlan_list

            nic_data[int_full_name] = vm_nic_data

        # find dummy guest NIC interfaces
        dummy_interfaces_filter = self.settings.vm_dummy_interfaces_include_filter
        if self.settings.sync_vm_dummy_interfaces is True or \
                (dummy_interfaces_filter is not None and dummy_interfaces_filter.match(name)):
            for guest_nic in vm_guest_nics:

                # get matching guest NIC MAC
                guest_nic_mac = normalize_mac_address(grab(guest_nic, "macAddress"))

                # skip interfaces of MAC addresses for already known interfaces
                if guest_nic_mac is None or guest_nic_mac in processed_interface_macs:
                    continue

                processed_interface_macs.append(guest_nic_mac)

                int_full_name = "vNIC Dummy-{}".format("".join(guest_nic_mac.split(":")[-2:]))

                log.debug2(f"Parsing dummy network device: {guest_nic_mac}")

                if nic_ips.get(int_full_name) is None:
                    nic_ips[int_full_name] = list()

                # grab all valid interface IP addresses
                for int_ip in grab(guest_nic, "ipConfig.ipAddress", fallback=list()):

                    int_ip_address = f"{int_ip.ipAddress}/{int_ip.prefixLength}"

                    if self.settings.permitted_subnets.permitted(int_ip_address, interface_name=int_full_name) is True:
                        nic_ips[int_full_name].append(int_ip_address)

                vm_nic_data = {
                    "name": int_full_name,
                    "virtual_machine": None,
                    "mac_address": guest_nic_mac,
                    "enabled": grab(guest_nic, "connected", fallback=False),
                }

                if len(nic_ips.get(int_full_name, list())) == 0:
                    log.debug(f"Dummy network interface '{int_full_name}' has no IP addresses assigned. Skipping")
                    continue

                nic_data[int_full_name] = vm_nic_data

        # if VM has only one IPv4 on all interfaces, use it as primary IPv4 address
        if vm_primary_ip4 is None:
            potential_primary_ipv4_list = list()

            for ip in [y for xs in nic_ips.values() for y in xs]:
                # noinspection PyBroadException
                try:
                    ip_address_object = ip_interface(ip)
                except Exception:
                    continue

                if ip_address_object.version == 4:
                    potential_primary_ipv4_list.append(ip_address_object)

            if len(potential_primary_ipv4_list) == 1:
                log.debug(f"Found one IPv4 '{potential_primary_ipv4_list[0]}' address on all interfaces of "
                          f"VM '{name}', using it as primary IPv4.")
                vm_primary_ip4 = potential_primary_ipv4_list[0]

        # if VM has only one IPv6 on all interfaces, use it as primary IPv6 address
        if vm_primary_ip6 is None or True:
            all_ips = [y for xs in nic_ips.values() for y in xs]
            potential_primary_ipv6_list = list()

            for ip in all_ips:
                # noinspection PyBroadException
                try:
                    ip_address_object = ip_interface(ip)
                except Exception:
                    continue

                if ip_address_object.version == 6:
                    potential_primary_ipv6_list.append(ip_address_object)

            if len(potential_primary_ipv6_list) == 1:
                log.debug(f"Found one IPv6 '{potential_primary_ipv6_list[0]}' address on all interfaces of "
                          f"VM '{name}', using it as primary IPv6.")
                vm_primary_ip6 = potential_primary_ipv6_list[0]

        # add VM to inventory
        self.add_device_vm_to_inventory(NBVM, object_data=vm_data, vnic_data=nic_data,
                                        nic_ips=nic_ips, p_ipv4=vm_primary_ip4, p_ipv6=vm_primary_ip6,
                                        vmware_object=obj, disk_data=disk_data,
                                        vcenter_tags_unknown=vcenter_tags is None)

        return

    def update_basic_data(self):
        """

        Returns
        -------

        """

        # add source identification tag
        self.inventory.add_update_object(NBTag, data={
            "name": self.source_tag,
            "description": f"Marks objects synced from vCenter '{self.name}' "
                           f"({self.settings.host_fqdn}) to this NetBox Instance."
        })

        # update virtual site if present
        this_site_object = self.inventory.get_by_data(NBSite, data={"name": self.site_name})

        if this_site_object is not None:
            this_site_object.update(data={
                "name": self.site_name,
                "comments": f"A default virtual site created to house objects "
                            "that have been synced from this vCenter instance "
                            "and have no predefined site assigned."
            })

        server_role_object = self.inventory.get_by_data(NBDeviceRole, data={"name": "Server"})

        if server_role_object is not None:
            role_data = {"name": "Server", "vm_role": True}
            if server_role_object.is_new is True:
                role_data["color"] = "9e9e9e"

            server_role_object.update(data=role_data)

# EOF
