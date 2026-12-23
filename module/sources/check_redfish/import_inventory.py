# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

import os
import glob
import hashlib
import json
import re
from ipaddress import ip_interface

from packaging import version

from module.sources.common.source_base import SourceBase
from module.sources.check_redfish.config import CheckRedfishConfig
from module.common.logging import get_logger
from module.common.misc import grab, get_string_or_none
from module.common.support import normalize_mac_address
from module.netbox.inventory import NetBoxInventory
from module.netbox.manufacturer_mapping import sanitize_manufacturer_name
from module.netbox import *

# NetBox stores dcim.modulebay.name at 64 chars. A longer name is shortened to a prefix plus a
# short digest of the full name, so two long slots sharing a prefix stay distinct bays.
MODULE_BAY_NAME_MAX_LENGTH = 64
MODULE_BAY_NAME_HASH_LENGTH = 8

# names of power supply bays as device type templates define them, e.g. "PSU1", "PSU-1", "PSU 1",
# "PS1" or "Power Supply 1". The number is the slot.
PSU_BAY_NAME_PATTERN = re.compile(r"^(?:psu|ps|power[\s_-]*supply)(?:[\s_-]*bay)?[\s_-]*(\d+)\b", re.IGNORECASE)

log = get_logger()


def is_syncable_ip_address(value) -> bool:
    """True if value parses as an IP address, with or without a prefix length, and is not
    link-local or loopback: PermittedSubnets drops those whatever permitted_subnets says."""
    try:
        address = ip_interface(value).ip
    except ValueError:
        return False
    return not (address.is_link_local or address.is_loopback)


class CheckRedfish(SourceBase):
    """
    Source class to import check_redfish inventory files
    """

    # minimum check_redfish inventory version
    minimum_check_redfish_version = "2.0.0"

    # values a BMC reports in place of an asset tag which was never set
    unset_asset_tags = ["Default string", "NA", "N/A", "None", "Null", "Unknown", "Not Specified",
                        "To be filled by O.E.M."]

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
        NBCluster,
        NBDevice,
        NBInterface,
        NBMACAddress,
        NBIPAddress,
        NBPrefix,
        NBTenant,
        NBVRF,
        NBVLAN,
        NBVLANGroup,
        NBPowerPort,
        NBInventoryItem,
        NBCustomField,
        # modules are always read back so that interfaces and power ports which reference a
        # module can resolve that relation, even on a run where the option is off (e.g. after
        # a user turns it off again). The option only gates whether we *create* components as
        # modules, not whether we can read existing ones.
        NBModuleBay,
        NBModuleType,
        NBModule
    ]

    source_type = "check_redfish"

    device_object = None
    inventory_file_content = None
    manager_name = None

    def __init__(self, name=None):

        if name is None:
            raise ValueError(f"Invalid value for attribute 'name': '{name}'.")

        self.inventory = NetBoxInventory()
        self.name = name

        # parse settings
        settings_handler = CheckRedfishConfig()
        settings_handler.source_name = self.name
        self.settings = settings_handler.parse()

        self.set_source_tag()

        if self.settings.enabled is False:
            log.info(f"Source '{name}' is currently disabled. Skipping")
            return

        self.init_successful = True

        self.interface_adapter_type_dict = dict()

        # maps a network adapter id to the module bay name of its NIC module, so discovered
        # ports can be attached to their parent module
        self.nic_module_bay_by_adapter_id = dict()

    def apply(self):
        """
        Main source handler method. This method is called for each source from "main" program
        to retrieve data from it source and apply it to the NetBox inventory.

        Every update of new/existing objects fot this source has to happen here.

        First try to find and iterate over each inventory file.
        Then parse the system data first and then all components.
        """

        # first add all custom fields we need for this source
        self.add_necessary_base_objects()

        for filename in glob.glob(f"{self.settings.inventory_file_path}/*.json"):

            self.reset_inventory_state()

            if self.read_inventory_file_content(filename) is False:
                continue

            if self.find_device_object(filename) is False:
                continue

            # parse all components
            self.update_device()
            self.update_power_supply()
            self.update_fan()
            self.update_memory()
            self.update_proc()
            self.update_manager()               # reads manager name to set it via update_network_interface for BMC
            self.update_physical_drive()
            self.update_storage_controller()
            self.update_storage_enclosure()
            self.update_network_adapter()
            self.update_network_interface()

    def find_device_object(self, filename):
        """
        Match the current inventory file to a NetBox device and store it in self.device_object.
        Tried in order: meta.inventory_id, the system serial, then the Dell Service Tag.

        Parameters
        ----------
        filename: str
            inventory file name, used for logging only

        Returns
        -------
        bool: True if a matching device was found
        """

        supplied_id = grab(self.inventory_file_content, "meta.inventory_id")
        inventory_id = None

        # bool is a subclass of int and float truncates, so int() would turn both `true` and
        # `1.9` into the id of a real but unrelated device
        if isinstance(supplied_id, bool) or not isinstance(supplied_id, (int, str)):
            parsed_id = None
        else:
            try:
                parsed_id = int(str(supplied_id).strip())
            except ValueError:
                parsed_id = None

        if parsed_id is not None and parsed_id > 0:
            inventory_id = parsed_id
        elif supplied_id is not None:
            # an absent id is the normal case, so only warn about a supplied one which is unusable
            log.warning(f"Value for meta.inventory_id '{supplied_id}' must be a positive integer. "
                        f"Cannot use inventory_id to match device in NetBox.")

        self.device_object = None
        if inventory_id is not None:
            self.device_object = self.inventory.get_by_id(NBDevice, inventory_id)

        if self.device_object is not None:
            log.debug2("Found a matching %s object '%s' based on inventory id '%d'" %
                       (self.device_object.name,
                        self.device_object.get_display_name(including_second_key=True),
                        inventory_id))
            return True

        # normalize as update_device() stores it, and never probe serial=None: get_by_data()
        # compares dicts exactly, so it would match a device which has no serial at all
        device_serial = get_string_or_none(grab(self.inventory_file_content, "inventory.system.0.serial"))
        if device_serial is not None:
            self.device_object = self.inventory.get_by_data(NBDevice, data={"serial": device_serial})

        # unconditional, so disabling the option cannot strand a device already persisted
        # with its Service Tag as the serial. get_service_tag() self-gates on the vendor.
        if self.device_object is None:
            service_tag = self.get_service_tag()
            if service_tag is not None:
                self.device_object = self.inventory.get_by_data(NBDevice, data={"serial": service_tag})
                if self.device_object is not None:
                    device_serial = service_tag

        if self.device_object is None:
            log.error(f"Unable to find {NBDevice.name} with id '{inventory_id}' or "
                      f"serial '{device_serial}' in NetBox inventory from inventory file {filename}")
            return False

        log.debug2("Found a matching %s object '%s' based on serial '%s'" %
                   (self.device_object.name,
                    self.device_object.get_display_name(including_second_key=True),
                    device_serial))
        return True

    def reset_inventory_state(self):
        """
        reset attributes to make sure not using data from a previous inventory file
        """

        self.inventory_file_content = None
        self.device_object = None
        self.manager_name = None

        # reset interface types
        self.interface_adapter_type_dict = dict()
        self.nic_module_bay_by_adapter_id = dict()

    def read_inventory_file_content(self, filename: str) -> bool:
        """
        open an inventory file, parse content to json and compare layout version.

        Parameters
        ----------
        filename: str
            path ot the file to parse

        Returns
        -------
        success: bool
            True if reading file content was successful otherwise False
        """

        if not os.path.isfile(filename):
            log.error(f"Inventory file {filename} seems to be not a regular file")
            return False

        with open(filename) as json_file:
            try:
                file_content = json.load(json_file)
            except json.decoder.JSONDecodeError as e:
                log.error(f"Inventory file {filename} contains invalid json: {e}")
                return False

        log.debug(f"Parsing inventory file {filename}")

        # get inventory_layout_version
        inventory_layout_version = grab(file_content, "meta.inventory_layout_version", fallback=0)

        if version.parse(inventory_layout_version) < version.parse(self.minimum_check_redfish_version):
            log.error(f"Inventory layout version '{inventory_layout_version}' of file {filename} not supported. "
                      f"Minimum layout version {self.minimum_check_redfish_version} required.")

            return False

        self.inventory_file_content = file_content

        return True

    def get_service_tag(self):
        """
        Return the Dell Service Tag (the chassis SKU), or None when this is not a Dell or no
        Service Tag is reported. Shared so matching and updating agree on the value.

        Returns
        -------
        (str, None): the Dell Service Tag
        """

        manufacturer = get_string_or_none(grab(self.inventory_file_content, "inventory.system.0.manufacturer"))
        if manufacturer is None or "dell" not in manufacturer.lower():
            return None

        return get_string_or_none(grab(self.inventory_file_content, "inventory.chassis.0.sku"))

    def get_asset_tag(self):
        """
        Return the asset tag of the system, falling back to the one of the chassis. Placeholder
        values which a BMC reports for an asset tag that was never set are ignored.

        Returns
        -------
        (str, None): the asset tag
        """

        unset_asset_tags = [x.lower() for x in self.unset_asset_tags]

        for path in ["inventory.system.0.asset_tag", "inventory.chassis.0.asset_tag"]:
            asset_tag = get_string_or_none(grab(self.inventory_file_content, path))
            if asset_tag is not None and asset_tag.lower() not in unset_asset_tags:
                return asset_tag

        return None

    def update_device(self):

        system = grab(self.inventory_file_content, "inventory.system.0")

        if system is None:
            log.error(f"No system data found for '{self.device_object.get_display_name()}' in inventory file.")
            return

        system_serial = get_string_or_none(grab(system, "serial"))
        name = get_string_or_none(grab(system, "host_name"))
        manufacturer = get_string_or_none(grab(system, "manufacturer"))

        device_data = {
            "device_type": {
                "model": get_string_or_none(grab(system, "model")),
                "manufacturer": {
                    "name": manufacturer
                },
            },
            "custom_fields": {
                "health": get_string_or_none(grab(system, "health_status")),
                "power_state": get_string_or_none(grab(system, "power_state"))
            }
        }

        serial = system_serial

        if name is not None and self.settings.overwrite_host_name is True:
            device_data["name"] = name
        if "dell" in str(manufacturer).lower():
            service_tag = self.get_service_tag()
            if service_tag is not None:

                # add ServiceTag
                self.add_update_custom_field({
                    "name": "service_tag",
                    "label": "Service Tag",
                    "object_types": [
                        "dcim.device"
                    ],
                    "type": "text",
                    "description": "Dell Service Tag"
                })

                device_data["custom_fields"]["service_tag"] = service_tag

                if grab(self.settings, "dell_serial_from_service_tag", fallback=False) is True:
                    serial = service_tag

                    # custom fields are merged, not None-skipped, so a missing value would clear it
                    if system_serial is not None:
                        self.add_update_custom_field({
                            "name": "system_serial",
                            "label": "System Serial Number",
                            "object_types": [
                                "dcim.device"
                            ],
                            "type": "text",
                            "description": "System serial number reported by the BMC (Dell PPID)"
                        })

                        device_data["custom_fields"]["system_serial"] = system_serial
            else:
                log.warning(f"No chassis or sku data found for "
                            f"'{self.device_object.get_display_name()}' in inventory file.")

        if serial is not None:
            device_data["serial"] = serial

        if self.settings.collect_hardware_asset_tag is True:
            asset_tag = self.get_asset_tag()
            if asset_tag is not None:
                # compare what NBDevice.update() will send, it cuts the value to the length NetBox allows
                asset_tag = asset_tag[:self.device_object.data_model["asset_tag"]]
                # NetBox rejects an asset tag which another device already has, and with it the whole update
                other_device = self.inventory.get_by_data(NBDevice, data={"asset_tag": asset_tag})
                if other_device is not None and other_device is not self.device_object:
                    log.warning(f"Asset tag '{asset_tag}' of '{self.device_object.get_display_name()}' is already "
                                f"used by device '{other_device.get_display_name()}'. Not setting the asset tag.")
                else:
                    device_data["asset_tag"] = asset_tag

        self.device_object.update(data=device_data, source=self)

    @staticmethod
    def power_supply_slot_name(ps: dict) -> str:
        """
        Return the slot based name of a reported power supply, e.g. "PSU1 Slot 1" for a Lenovo
        supply named "PSU1" in location "Slot 1". It names the power port and, unless a bay of the
        device matches the slot (see 'resolve_power_supply_bay_name'), the module bay.
        """

        ps_name = get_string_or_none(grab(ps, "name"))
        bay = get_string_or_none(grab(ps, "bay"))

        if ps_name.lower().startswith("hp"):
            ps_name = "Power Supply"

        if bay is not None and f"{bay}" not in ps_name:
            ps_name += f" {bay}"

        return ps_name

    @staticmethod
    def power_supply_slot_number(ps: dict):
        """
        Return the slot number of a reported power supply, or None if it is not clear.

        The number comes from the reported bay (Lenovo "Slot 1", HPE bay number 1) and, without
        a bay, from the name. It is only clear if exactly one number is found.
        """

        for value in [grab(ps, "bay"), grab(ps, "name")]:
            value = get_string_or_none(value)
            if value is None:
                continue
            numbers = re.findall(r"\d+", value)
            if len(numbers) == 1:
                return int(numbers[0])
            if len(numbers) > 1:
                return None

        return None

    def resolve_power_supply_bay_name(self, slot_name: str, slot_number, reserved_names: set,
                                      claimed_bays: list) -> str:
        """
        Return the name of the module bay a power supply belongs in.

        A bay named like the supply's slot name wins, so bays created by earlier runs keep their
        module. Otherwise an existing bay of the device for the same slot number is used, e.g. the
        bay "PSU1" or "PSU-1" a device type template created. NetBox device type templates name
        their bays in many ways and the reported names never match them exactly. Without such a
        bay the slot name is used and a new bay is created.

        Templates that number their supplies from 0 (e.g. "PSU0" and "PSU1") are shifted by one,
        since the reported slot numbers start at 1.

        Parameters
        ----------
        slot_name: str
            the slot based name of the supply, see 'power_supply_slot_name'
        slot_number: int, None
            the slot number of the supply, see 'power_supply_slot_number'
        reserved_names: set
            the slot names of all supplies of this run; such a bay belongs to its own supply
        claimed_bays: list
            bays already picked for another supply in this run, extended by the picked bay
        """

        bay_name = self.module_bay_name({"bay_name": slot_name})

        device_bays = [x for x in self.inventory.get_all_items(NBModuleBay)
                       if grab(x, "data.device") == self.device_object]

        for module_bay in device_bays:
            if grab(module_bay, "data.name") == bay_name:
                claimed_bays.append(module_bay)
                return bay_name

        if slot_number is None:
            return bay_name

        # template bays for power supplies, with their slot number
        psu_bays = list()
        for module_bay in device_bays:
            match = PSU_BAY_NAME_PATTERN.match(grab(module_bay, "data.name") or "")
            if match is not None:
                psu_bays.append((int(match.group(1)), module_bay))

        # decided on all bays of the device, so a bay claimed earlier in the run still counts
        if 0 in [number for number, _ in psu_bays]:
            slot_number -= 1

        candidates = [(number, module_bay) for number, module_bay in psu_bays
                      if grab(module_bay, "data.name") not in reserved_names and module_bay not in claimed_bays]

        matching_bays = list()
        for number, module_bay in candidates:
            if number != slot_number:
                continue
            # never install a supply into a bay that holds something else
            installed = [x for x in self.inventory.get_all_items(NBModule)
                         if grab(x, "data.module_bay") == module_bay]
            if any(grab(x, "data.custom_fields.inventory_type") != "Power Supply" for x in installed):
                continue
            matching_bays.append(module_bay)

        if len(matching_bays) != 1:
            return bay_name

        claimed_bays.append(matching_bays[0])
        log.debug(f"Power supply '{slot_name}' of '{self.device_object.get_display_name()}' "
                  f"uses existing module bay '{grab(matching_bays[0], 'data.name')}'")

        return grab(matching_bays[0], "data.name")

    def update_power_supply(self):

        # get power supplies
        current_ps = list()
        for ps in self.inventory.get_all_items(NBPowerPort):
            if grab(ps, "data.device") == self.device_object:
                current_ps.append(ps)

        current_ps.sort(key=lambda x: grab(x, "data.name") or "")

        present_ps = [x for x in grab(self.inventory_file_content, "inventory.power_supply", fallback=list())
                      if grab(x, "operation_status") not in ["NotPresent", "Absent"]]

        # the bay of a supply that names it exactly is never taken for another one
        reserved_bay_names = {self.module_bay_name({"bay_name": self.power_supply_slot_name(x)})
                              for x in present_ps}
        claimed_bays = list()

        ps_index = 1
        ps_items = list()
        # each power port with the bay name of its supply, linked after update_all_items creates
        # the modules further down
        power_port_links = list()
        for ps in present_ps:

            ps_name = self.power_supply_slot_name(ps)
            ps_type = get_string_or_none(grab(ps, "type"))
            capacity_in_watt = grab(ps, "capacity_in_watt")
            firmware = get_string_or_none(grab(ps, "firmware"))
            health_status = get_string_or_none(grab(ps, "health_status"))
            model = get_string_or_none(grab(ps, "model"))

            # the slot, not the AC/DC bearing display name, so a swap reuses the bay
            bay_name = ps_name
            if self.use_modules() is True:
                bay_name = self.resolve_power_supply_bay_name(
                    ps_name, self.power_supply_slot_number(ps),
                    reserved_bay_names - {self.module_bay_name({"bay_name": ps_name})}, claimed_bays)

            name_details = list()
            if ps_type is not None:
                name_details.append(f"{ps_type}")

            name = ps_name
            if len(name_details) > 0:
                name += f" ({' '.join(name_details)})"

            # set description
            description = list()
            if model is not None:
                description.append(f"Model: {model}")

            size = None
            if capacity_in_watt is not None:
                size = f"{capacity_in_watt}W"

            # compile inventory item data
            ps_items.append({
                "health": health_status,
                "description": description,
                "bay_name": bay_name,
                "full_name": name,
                "model": model,
                "serial": get_string_or_none(grab(ps, "serial")),
                "manufacturer": get_string_or_none(grab(ps, "vendor")),
                "part_number": get_string_or_none(grab(ps, "part_number")),
                "firmware": firmware,
                "size": size
            })

            # compile power supply data
            ps_data = {
                "name": name,
                "device": self.device_object,
                "description": ", ".join(description)
            }

            if capacity_in_watt is not None:
                ps_data["maximum_draw"] = capacity_in_watt
            if firmware is not None:
                ps_data["custom_fields"] = {"firmware": firmware, "health": health_status}

            # add/update power supply data
            ps_object = None

            # a port of the supply module in this bay is the supply's port, whatever its name;
            # NetBox names it after the bay position when it installs a module type's ports
            for current_ps_item in current_ps:
                if self.use_modules() is True and \
                        grab(current_ps_item, "data.module.data.module_bay.data.name") == bay_name:
                    ps_object = current_ps_item
                    break

            for current_ps_item in current_ps:
                if ps_object is not None:
                    break
                current_ps_item_name = grab(current_ps_item, "data.name", fallback="")
                if ps_name.lower() in current_ps_item_name.lower():
                    ps_object = current_ps_item
                    break

                if str(ps_index) in current_ps_item_name.split(" "):
                    ps_object = current_ps_item
                    break

            if ps_object is None:
                ps_object = self.inventory.add_object(NBPowerPort, data=ps_data, source=self)
            else:
                if self.settings.overwrite_power_supply_name is False:
                    del (ps_data["name"])

                data_to_update = self.patch_data(ps_object, ps_data, self.settings.overwrite_power_supply_attributes)
                ps_object.update(data=data_to_update, source=self)
                current_ps.remove(ps_object)

            power_port_links.append((ps_object, bay_name))

            ps_index += 1

        self.update_all_items(ps_items, "Power Supply")

        # NetBox cascade-deletes a module's components, so the port must follow its PSU module;
        # detach a stale link when modules are off or no module resolves
        for power_port, bay_name in power_port_links:
            psu_module = self.find_device_module_by_bay_name(bay_name) if self.use_modules() is True else None
            if psu_module is not None:
                power_port.update(data={"module": psu_module}, source=self)
            else:
                power_port.unset_attribute("module")

    def update_fan(self):

        items = list()
        for fan in grab(self.inventory_file_content, "inventory.fan", fallback=list()):

            if grab(fan, "operation_status") in ["NotPresent", "Absent"]:
                continue

            fan_name = get_string_or_none(grab(fan, "name"))
            health_status = get_string_or_none(grab(fan, "health_status"))
            physical_context = get_string_or_none(grab(fan, "physical_context"))
            fan_id = get_string_or_none(grab(fan, "id"))
            description = list()
            if physical_context is not None:
                description.append(f"Context: {physical_context}")

            # a fan's reading is a live measurement, not something the inventory describes.
            # Writing it would update this object in NetBox on every single run
            items.append({
                "description": description,
                "full_name": f"{fan_name} (ID: {fan_id})",
                "health": health_status
            })

        self.update_all_items(items, "Fan")

    def update_memory(self):

        items = list()
        memory_size_total = 0
        for memory in grab(self.inventory_file_content, "inventory.memory", fallback=list()):

            if grab(memory, "operation_status") in ["NotPresent", "Absent"]:
                continue

            name = get_string_or_none(grab(memory, "name"))
            health_status = get_string_or_none(grab(memory, "health_status"))
            size_in_mb = grab(memory, "size_in_mb", fallback=0)
            channel = get_string_or_none(grab(memory, "channel"))
            slot = get_string_or_none(grab(memory, "slot"))
            socket = get_string_or_none(grab(memory, "socket"))
            speed = get_string_or_none(grab(memory, "speed"))
            dimm_type = get_string_or_none(grab(memory, "type"))

            if size_in_mb == 0 or (health_status is None and grab(memory, "operation_status") != "GoodInUse"):
                continue

            memory_size_total += size_in_mb

            # the slot label is the stable bay identity, captured before the DIMM type is appended
            dimm_bay = name

            name_details = list()
            if dimm_type is not None:
                name_details.append(f"{dimm_type}")

            if len(name_details) > 0:
                name += f" ({' '.join(name_details)})"

            description = list()
            if socket is not None:
                description.append(f"Socket: {socket}")
            if channel is not None:
                description.append(f"Channel: {channel}")
            if slot is not None:
                description.append(f"Slot: {slot}")

            if speed is not None:
                speed = f"{speed}MHz"

            items.append({
                "description": description,
                "bay_name": dimm_bay or "None",
                "full_name": name or "None",
                "serial": get_string_or_none(grab(memory, "serial")),
                "manufacturer": get_string_or_none(grab(memory, "manufacturer")),
                "part_number": get_string_or_none(grab(memory, "part_number")),
                "health": health_status,
                "size": f"{size_in_mb / 1024}GB",
                "speed": speed,
            })

        self.update_all_items(items, "DIMM")

        if memory_size_total > 0:
            memory_size_total = memory_size_total / 1024
            memory_size_unit = "GB"
            if memory_size_total >= 1024:
                memory_size_total = memory_size_total / 1024
                memory_size_unit = "TB"

            custom_fields_data = {"custom_fields": {"host_memory": f"{memory_size_total} {memory_size_unit}"}}
            self.device_object.update(data=custom_fields_data, source=self)

    def update_proc(self):

        items = list()
        num_cores = 0
        cpu_name = ""
        for processor in grab(self.inventory_file_content, "inventory.processor", fallback=list()):

            if grab(processor, "operation_status") in ["NotPresent", "Absent"]:
                continue

            instruction_set = get_string_or_none(grab(processor, "instruction_set"))
            current_speed = grab(processor, "current_speed")
            model = get_string_or_none(grab(processor, "model"))
            cores = get_string_or_none(grab(processor, "cores"))
            threads = get_string_or_none(grab(processor, "threads"))
            socket = get_string_or_none(grab(processor, "socket"))
            health_status = get_string_or_none(grab(processor, "health_status"))

            name = f"{socket} ({model})"
            cpu_name = model

            if current_speed is not None:
                current_speed = f"{current_speed / 1000}GHz"
            size = None
            if cores is not None and threads is not None:
                size = f"{cores}/{threads}"

            description = list()
            if instruction_set is not None:
                description.append(f"{instruction_set}")
            if cores is not None:
                description.append(f"Cores: {cores}")
                num_cores += int(cores)
            if threads is not None:
                description.append(f"Threads: {threads}")

            items.append({
                "description": description,
                "manufacturer": get_string_or_none(grab(processor, "manufacturer")),
                # the socket is the stable bay identity, independent of the installed model
                "bay_name": socket,
                "full_name": name,
                "model": model,
                "serial": get_string_or_none(grab(processor, "serial")),
                "health": health_status,
                "size": size,
                "speed": current_speed
            })

        self.update_all_items(items, "CPU")

        if num_cores > 0:
            custom_fields_data = {"custom_fields": {"host_cpu_cores": f"{num_cores} {cpu_name}"}}
            self.device_object.update(data=custom_fields_data, source=self)

    def update_physical_drive(self):

        items = list()
        for pd in grab(self.inventory_file_content, "inventory.physical_drive", fallback=list()):

            if grab(pd, "operation_status") in ["NotPresent", "Absent"]:
                continue

            pd_name = get_string_or_none(grab(pd, "name"))
            firmware = get_string_or_none(grab(pd, "firmware"))
            interface_type = get_string_or_none(grab(pd, "interface_type"))
            health_status = get_string_or_none(grab(pd, "health_status"))
            size_in_byte = grab(pd, "size_in_byte", fallback=0)
            model = get_string_or_none(grab(pd, "model"))
            speed_in_rpm = grab(pd, "speed_in_rpm")
            location = get_string_or_none(grab(pd, "location"))
            bay = get_string_or_none(grab(pd, "bay"))
            pd_type = get_string_or_none(grab(pd, "type"))
            serial = get_string_or_none(grab(pd, "serial"))
            pd_id = get_string_or_none(grab(pd, "id"))

            if serial is not None and serial in [x.get("serial") for x in items]:
                continue

            if pd_name.lower().startswith("hp"):
                pd_name = "Physical Drive"

            if location is not None and location not in pd_name:
                pd_name += f" {location}"
            elif bay is not None and bay not in pd_name:
                pd_name += f" {bay}"
            else:
                pd_name += f" {pd_id}"

            name = pd_name

            # the drive slot is the stable bay identity, captured before type/model is appended
            drive_bay = pd_name

            name_details = list()
            if pd_type is not None:
                name_details.append(pd_type)
            if model is not None and model not in name:
                name_details.append(model)

            name += f" ({' '.join(name_details)})"

            description = list()
            if interface_type is not None:
                description.append(f"Interface: {interface_type}")

            size = None
            speed = None
            if size_in_byte is not None and size_in_byte != 0:
                size = "%dGB" % (size_in_byte / 1000 ** 3)
            if speed_in_rpm is not None and speed_in_rpm != 0:
                speed = f"{speed_in_rpm}RPM"

            items.append({
                "description": description,
                "manufacturer": get_string_or_none(grab(pd, "manufacturer")),
                "model": model,
                "bay_name": drive_bay or "None",
                "full_name": name or "None",
                "serial": serial,
                "part_number": get_string_or_none(grab(pd, "part_number")),
                "firmware": firmware,
                "health": health_status,
                "size": size,
                "speed": speed
            })

        self.update_all_items(items, "Physical Drive")

    def update_storage_controller(self):

        items = list()
        for sc in grab(self.inventory_file_content, "inventory.storage_controller", fallback=list()):

            if grab(sc, "operation_status") in ["NotPresent", "Absent"]:
                continue

            name = get_string_or_none(grab(sc, "name"))
            # the name as reported, name is changed further down
            product_name = name
            model = get_string_or_none(grab(sc, "model"))
            location = get_string_or_none(grab(sc, "location"))
            logical_drive_ids = grab(sc, "logical_drive_ids", fallback=list())
            physical_drive_ids = grab(sc, "physical_drive_ids", fallback=list())
            cache_size_in_mb = grab(sc, "cache_size_in_mb")

            if name.lower().startswith("hp") and model is not None:
                name = model

            if location is not None and location not in name:
                name += f" {location}"

            description = list()
            if len(logical_drive_ids) > 0:
                description.append(f"LDs: {len(logical_drive_ids)}")
            if len(physical_drive_ids) > 0:
                description.append(f"PDs: {len(physical_drive_ids)}")

            size = None
            if cache_size_in_mb is not None and cache_size_in_mb != 0:
                size = f"{cache_size_in_mb}MB"

            items.append({
                "description": description,
                "manufacturer": get_string_or_none(grab(sc, "manufacturer")),
                "model": model,
                "full_name": name or "None",
                "product_name": product_name,
                "serial": get_string_or_none(grab(sc, "serial")),
                "firmware": get_string_or_none(grab(sc, "firmware")),
                "health": get_string_or_none(grab(sc, "health_status")),
                "size": size
            })

        self.update_all_items(items, "Storage Controller")

    def update_storage_enclosure(self):

        items = list()
        for se in grab(self.inventory_file_content, "inventory.storage_enclosure", fallback=list()):

            if grab(se, "operation_status") in ["NotPresent", "Absent"]:
                continue

            name = get_string_or_none(grab(se, "name"))
            model = get_string_or_none(grab(se, "model"))
            location = get_string_or_none(grab(se, "location"))
            num_bays = get_string_or_none(grab(se, "num_bays"))

            if name.lower().startswith("hp") and model is not None:
                name = model

            if location is not None and location not in name:
                name += f" {location}"

            size = None
            if num_bays is not None:
                size = f"Bays: {num_bays}"

            items.append({
                "manufacturer": get_string_or_none(grab(se, "manufacturer")),
                "model": model,
                "full_name": name or "None",
                "serial": get_string_or_none(grab(se, "serial")),
                "firmware": get_string_or_none(grab(se, "firmware")),
                "health": get_string_or_none(grab(se, "health_status")),
                "size": size
            })

        self.update_all_items(items, "Storage Enclosure")

    def update_network_adapter(self):

        items = list()
        for adapter in grab(self.inventory_file_content, "inventory.network_adapter", fallback=list()):

            if grab(adapter, "operation_status") in ["NotPresent", "Absent"]:
                continue

            adapter_name = get_string_or_none(grab(adapter, "name"))
            # the name as reported, adapter_name is changed further down
            product_name = adapter_name
            adapter_id = get_string_or_none(grab(adapter, "id"))
            model = get_string_or_none(grab(adapter, "model"))
            firmware = get_string_or_none(grab(adapter, "firmware"))
            health_status = get_string_or_none(grab(adapter, "health_status"))
            serial = get_string_or_none(grab(adapter, "serial"))
            num_ports = get_string_or_none(grab(adapter, "num_ports"))
            manufacturer = get_string_or_none(grab(adapter, "manufacturer"))

            if adapter_name.startswith("Network Adapter View"):
                adapter_name = adapter_name.replace("Network Adapter View", "")
            if adapter_name.startswith("Network Adapter"):
                adapter_name = adapter_name.replace("Network Adapter", "")
            if adapter_name is not None:
                adapter_name = adapter_name.strip()

            if adapter_id != adapter_name:
                if len(adapter_name) == 0:
                    adapter_name = adapter_id
                else:
                    adapter_name = f"{adapter_name} ({adapter_id})"

            if manufacturer is None:
                if adapter_name.startswith("HPE"):
                    manufacturer = "HPE"
                elif adapter_name.startswith("HP"):
                    manufacturer = "HP"

            name = adapter_name or "None"
            size = None
            if model is not None:
                name += f" - {model}"
            if num_ports is not None:
                size = f"{num_ports} Ports"

            nic_type = NetBoxInterfaceType(name)

            # the adapter id is the stable slot identity; adapter_name embeds a mutable label
            stable_bay_name = adapter_id or adapter_name or "None"

            if adapter_id is not None:
                self.interface_adapter_type_dict[adapter_id] = nic_type
                self.nic_module_bay_by_adapter_id[adapter_id] = stable_bay_name

            items.append({
                "manufacturer": manufacturer,
                "bay_name": stable_bay_name,
                "full_name": name,
                "product_name": product_name,
                "model": model,
                "serial": serial,
                "part_number": get_string_or_none(grab(adapter, "part_number")),
                "firmware": firmware,
                "health": health_status,
                "size": size,
                "speed": nic_type.get_speed_human()
            })

        self.update_all_items(items, "NIC")

    def find_device_module_by_bay_name(self, bay_name: str) -> NBModule:
        """Return the module installed in the named bay on the current device, or None."""

        if bay_name is None:
            return None

        for module in self.inventory.get_all_items(NBModule):
            if grab(module, "data.device") == self.device_object and \
                    grab(module, "data.module_bay.data.name") == bay_name:
                return module

        return None

    def interface_parent_module(self, adapter_id, mgmt_only: bool) -> NBModule:
        """
        Determine the module a discovered interface belongs to: a management interface belongs to
        the BMC/manager module, a regular NIC port to its network adapter's module. Returns None
        when components are not modeled as modules or no matching module exists.
        """

        if self.use_modules() is not True:
            return None

        if mgmt_only is True and self.manager_name is not None:
            bay_name = self.manager_name
        elif adapter_id is not None:
            bay_name = self.nic_module_bay_by_adapter_id.get(adapter_id)
        else:
            bay_name = None

        return self.find_device_module_by_bay_name(bay_name)

    def update_network_interface(self):

        port_data_dict = dict()
        nic_ips = dict()
        # addresses redfish reported per port, counted before permitted_subnets filtering
        nic_ips_reported = dict()
        discovered_int_list = list()

        for nic_port in grab(self.inventory_file_content, "inventory.network_port", fallback=list()):

            if grab(nic_port, "operation_status") in ["Disabled"]:
                continue

            port_name = get_string_or_none(grab(nic_port, "name"))
            port_id = get_string_or_none(grab(nic_port, "id"))
            interface_addresses = grab(nic_port, "addresses", fallback=list())
            link_status = get_string_or_none(grab(nic_port, "link_status"))
            manager_ids = grab(nic_port, "manager_ids", fallback=list())
            hostname = get_string_or_none(grab(nic_port, "hostname"))
            health_status = get_string_or_none(grab(nic_port, "health_status"))
            adapter_id = get_string_or_none(grab(nic_port, "adapter_id"))
            link_speed = grab(nic_port, "capable_speed") or grab(nic_port, "current_speed") or 0
            link_duplex = grab(nic_port, "full_duplex")

            mac_address = None
            wwn = None
            if isinstance(interface_addresses, list):
                for interface_address in interface_addresses:
                    interface_address = normalize_mac_address(interface_address)

                    # get 1. mac address
                    if mac_address is None and len(interface_address.split(":")) == 6:
                        mac_address = interface_address

                    if wwn is None and len(interface_address.split(":")) == 8:
                        wwn = interface_address

            if mac_address in discovered_int_list or wwn in discovered_int_list:
                continue

            if mac_address is not None:
                discovered_int_list.append(mac_address)

            if wwn is not None:
                discovered_int_list.append(wwn)

            # a port belonging to a manager is a BMC port
            mgmt_only = len(manager_ids) > 0

            friendly_name = port_name
            name_from_stable_id = False

            if self.use_modules() and mgmt_only is False and port_id is not None:
                # the redfish id (e.g. NIC.Integrated.1-1) is stable; the long label moves to
                # the description
                port_name = port_id
                name_from_stable_id = True
            elif port_name is not None:
                port_name += f" ({port_id})"
            else:
                port_name = port_id

            if link_speed == 0 and adapter_id is not None:
                link_type = self.interface_adapter_type_dict.get(adapter_id)
            else:
                link_type = NetBoxInterfaceType(link_speed)

            description = list()
            if name_from_stable_id is True and friendly_name is not None and friendly_name != port_name:
                description.append(friendly_name)
            if hostname is not None:
                description.append(f"Hostname: {hostname}")

            # get enabled state
            enabled = False

            # assume that a mgmt_only interface is always enabled as we retrieved data via redfish
            if "up" in f"{link_status}".lower() or mgmt_only is True:
                enabled = True

            # set BMC interface to manager name
            if mgmt_only is True and self.manager_name is not None:
                port_name = f"{self.manager_name} ({port_id})"

            port_data_dict[port_name] = {
                "inventory_type": "NIC Port",
                "name": port_name,
                "mac_address": mac_address,
                "wwn": wwn,
                "enabled": enabled,
                "type": link_type.get_this_netbox_type(),
                "mgmt_only": mgmt_only,
                "health": health_status
            }

            parent_module = self.interface_parent_module(adapter_id, mgmt_only)
            if parent_module is not None:
                port_data_dict[port_name]["module"] = parent_module

            if len(description) > 0:
                port_data_dict[port_name]["description"] = ", ".join(description)
            if mgmt_only is True:
                port_data_dict[port_name]["mode"] = "access"

            # add link speed and duplex attributes
            if version.parse(self.inventory.netbox_api_version) >= version.parse("3.2.0"):
                if link_speed > 0:
                    port_data_dict[port_name]["speed"] = link_speed * 1000
                if link_duplex is not None:
                    port_data_dict[port_name]["duplex"] = "full" if link_duplex is True else "half"

            # collect ip addresses
            nic_ips[port_name] = list()
            if self.settings.skip_os_reported_ips is True and mgmt_only is False:
                continue
            nic_ips_reported[port_name] = len([
                address for address in [*grab(nic_port, "ipv4_addresses", fallback=list()),
                                        *grab(nic_port, "ipv6_addresses", fallback=list())]
                if is_syncable_ip_address(address)])

            for ipv4_address in grab(nic_port, "ipv4_addresses", fallback=list()):
                if self.settings.permitted_subnets.permitted(ipv4_address, interface_name=port_name) is False:
                    continue

                nic_ips[port_name].append(ipv4_address)

            for ipv6_address in grab(nic_port, "ipv6_addresses", fallback=list()):
                if self.settings.permitted_subnets.permitted(ipv6_address, interface_name=port_name) is False:
                    continue

                nic_ips[port_name].append(ipv6_address)

        data = self.map_object_interfaces_to_current_interfaces(self.device_object, port_data_dict, True)

        for port_name, port_data in port_data_dict.items():

            # get current object for this interface if it exists
            nic_object = data.get(port_name)

            # clear a stale link when no parent module resolves, so a module prune cannot
            # cascade-delete a port this source still manages
            if nic_object is not None and "module" not in port_data:
                nic_object.unset_attribute("module")

            # unset "illegal" attributes
            for attribute in ["inventory_type", "health"]:
                if attribute in port_data:
                    del (port_data[attribute])

            # del empty mac address attribute
            if port_data.get("mac_address") is None:
                del (port_data["mac_address"])

            # del empty wwn attribute
            if port_data.get("wwn") is None:
                del (port_data["wwn"])

            # create or update interface with data
            if nic_object is not None:
                if self.settings.overwrite_interface_name is False and port_data.get("name") is not None:
                    del (port_data["name"])

                this_link_type = port_data.get("type")
                mgmt_only = port_data.get("mgmt_only")
                mac_address = port_data.get("mac_address")
                data_to_update = self.patch_data(nic_object, port_data, self.settings.overwrite_interface_attributes)

                # always overwrite nic type if discovered
                if port_data.get("type") != "other":
                    data_to_update["type"] = this_link_type

                data_to_update["mgmt_only"] = mgmt_only

                if mac_address is not None:
                    data_to_update["mac_address"] = mac_address

                port_data = data_to_update

            # redfish reports no host NIC / bond / bridge address, so an interface it said
            # nothing about keeps the IPs it has. An address it did report but the operator
            # excluded still counts as having seen the interface.
            self.add_update_interface(nic_object, self.device_object, port_data,
                                      nic_ips.get(port_name, list()),
                                      keep_undiscovered_ips=nic_ips_reported.get(port_name, 0) == 0)

    def update_manager(self):

        items = list()
        for manager in grab(self.inventory_file_content, "inventory.manager", fallback=list()):

            name = get_string_or_none(grab(manager, "name"))
            model = get_string_or_none(grab(manager, "model"))
            licenses = grab(manager, "licenses", fallback=list())

            if name == "Manager" and model is not None:
                name = model

            if model is not None and model not in name:
                name += f" {model}"

            if self.manager_name is None:
                self.manager_name = name

            description = None
            if len(licenses) > 0:
                description = f"Licenses: %s" % (", ".join(licenses))

            items.append({
                "description": description,
                "full_name": name,
                "model": model,
                "manufacturer": grab(self.device_object, "data.device_type.data.manufacturer.data.name"),
                "firmware": get_string_or_none(grab(manager, "firmware")),
                "health": get_string_or_none(grab(manager, "health_status"))
            })

        self.update_all_items(items, "Manager")

    def use_modules(self) -> bool:
        """
        Decide if discovered hardware components should be modeled as NetBox modules
        instead of the deprecated inventory items.

        Modules are only used if explicitly enabled via config AND the connected NetBox
        instance is recent enough to support the modules data model (>= 4.3).

        Returns
        -------
        bool: True if components should be modeled as modules
        """

        if grab(self.settings, "model_components_as_modules", fallback=False) is not True:
            return False

        return version.parse(self.inventory.netbox_api_version) >= version.parse("4.3")

    def update_all_items(self, items, inventory_type):
        """
        Updates all inventory items of a certain type. Both (current and supplied list of items) will
        be sorted by name and matched 1:1.

        Parameters
        ----------
        items: list
            a list of items to update
        inventory_type: str
            the component type this batch is about (CPU, DIMM, Fan, ...), stated by the caller
            so an empty batch still says which components are gone

        Returns
        -------
        None
        """

        if not isinstance(items, list):
            raise ValueError(f"Value for 'items' must be type 'list' got: {items}")

        # stamp the type so the lookup value and the stored value cannot drift apart
        for item in items:
            item["inventory_type"] = inventory_type

        # model components as NetBox modules instead of the deprecated inventory items
        if self.use_modules() is True:
            return self.update_all_modules(items, inventory_type)

        # get current inventory items for this device and type
        current_inventory_items = dict()
        for item in self.inventory.get_all_items(NBInventoryItem):
            if grab(item, "data.device") == self.device_object and \
                    grab(item, "data.custom_fields.inventory_type") == inventory_type:

                current_inventory_items[grab(item, "data.name")] = item

        # sort items by display name
        current_inventory_items = dict(sorted(current_inventory_items.items()))

        # dict
        #   key: NB inventory object
        #   value: parsed data matching the exact name
        matched_inventory = dict()
        unmatched_inventory_items = list()

        # try to match names to existing inventory
        for item in items:

            current_item = current_inventory_items.get(item.get("full_name"))
            if current_item is not None:
                # log.debug2(f"Found 1:1 name match for inventory item '{item.get('full_name')}'")
                matched_inventory[current_item] = item
            else:
                # log.debug2(f"No current NetBox inventory item found for '{item.get('full_name')}'")
                unmatched_inventory_items.append(item)

        # sort unmatched items by full_name
        unmatched_inventory_items.sort(key=lambda x: x.get("full_name") or "")

        # iterate over current NetBox inventory items
        # if name did not match try to assign unmatched items in alphabetical order
        for nb_inventory_item in current_inventory_items.values():

            if nb_inventory_item not in matched_inventory.keys():
                if len(unmatched_inventory_items) > 0:
                    matched_inventory[nb_inventory_item] = unmatched_inventory_items.pop(0)

                # unconditional: an object a run does not touch is tagged orphaned
                else:
                    nb_inventory_item.update(data={"custom_fields": {"health": "Absent"}}, source=self)

        # update items with matching NetBox inventory item
        for inventory_object, inventory_data in matched_inventory.items():
            self.update_item(inventory_data, inventory_object)

        # create new inventory item in NetBox
        for unmatched_inventory_item in unmatched_inventory_items:
            self.update_item(unmatched_inventory_item)

    def update_item(self, item_data: dict, inventory_object: NBInventoryItem = None):
        """
        Updates a single inventory item with the supplied data.
        If no item is provided a new one will be created.

        Parameters
        ----------
        item_data: dict
            a dict with data for item to update
        inventory_object: NBInventoryItem, None
            the NetBox inventory item to update.

        Returns
        -------
        None
        """

        full_name = item_data.get("full_name")
        label = item_data.get("label")
        manufacturer = item_data.get("manufacturer")
        part_number = item_data.get("part_number")
        serial = item_data.get("serial")
        description = item_data.get("description")

        # compile inventory item data
        inventory_data = {
            "device": self.device_object,
            "discovered": True,
            "custom_fields": {
                "firmware": item_data.get("firmware"),
                "health": item_data.get("health"),
                "inventory_type": item_data.get("inventory_type"),
                "inventory_size": item_data.get("size"),
                "inventory_speed": item_data.get("speed")
            }
        }

        if isinstance(description, list):
            description = ", ".join(description)

        if full_name is not None:
            inventory_data["name"] = full_name
        if description is not None and len(description) > 0:
            inventory_data["description"] = description
        if serial is not None:
            inventory_data["serial"] = serial
        if manufacturer is not None:
            inventory_data["manufacturer"] = {"name": manufacturer}
        if part_number is not None:
            inventory_data["part_id"] = part_number
        if label is not None:
            inventory_data["label"] = label

        if inventory_object is None:
            self.inventory.add_object(NBInventoryItem, data=inventory_data, source=self)
        else:
            inventory_object.update(data=inventory_data, source=self)

        return

    def get_current_modules_by_bay_name(self, inventory_type: str) -> dict:
        """
        Collect all currently known modules of a certain component type for the current device,
        keyed by the name of the module bay they are installed in.

        Parameters
        ----------
        inventory_type: str
            the component type to filter for (CPU, DIMM, Fan, ...)

        Returns
        -------
        dict: module bay name -> NBModule, sorted by module bay name
        """

        current_modules = dict()
        for module in self.inventory.get_all_items(NBModule):
            if grab(module, "data.device") != self.device_object:
                continue
            if grab(module, "data.custom_fields.inventory_type") != inventory_type:
                continue

            bay_name = grab(module, "data.module_bay.data.name")
            if bay_name is not None:
                current_modules[bay_name] = module

        return dict(sorted(current_modules.items()))

    def update_all_modules(self, items, inventory_type):
        """
        Module based counterpart of 'update_all_items'. Updates all modules of a certain type.
        Each component is represented by a module bay (the slot) holding a single module which is
        typed by a module type (the catalog entry, e.g. the exact CPU/DIMM/NIC model).

        Both (current and supplied list of items) will be sorted by the module bay name and
        matched 1:1, exactly like 'update_all_items' does for inventory items.

        Parameters
        ----------
        items: list
            a list of items to update
        inventory_type: str
            the component type this batch describes (CPU, DIMM, Fan, ...)

        Returns
        -------
        None
        """

        # get current modules for this device and type, keyed by their module bay name
        current_modules = self.get_current_modules_by_bay_name(inventory_type)

        # NB module object -> parsed data matching its module bay name
        matched_modules = dict()
        unmatched_module_items = list()

        # try to match items to existing modules by their stable module bay identity
        for item in items:

            current_module = current_modules.get(self.module_bay_name(item))
            if current_module is not None:
                matched_modules[current_module] = item
            else:
                unmatched_module_items.append(item)

        # sort unmatched items by module bay name for deterministic new-module creation order
        unmatched_module_items.sort(key=lambda x: self.module_bay_name(x) or "")

        # strict by bay: update_module never moves a module, so an unmatched current module is a
        # removed component, not a target to remap another component onto
        for nb_module in current_modules.values():

            if nb_module in matched_modules:
                continue

            # unconditional: an object a run does not touch is tagged orphaned
            nb_module.update(data={"custom_fields": {"health": "Absent"}}, source=self)
            self.mark_module_bay_seen(nb_module)

        # update modules with matching NetBox module
        for module_object, module_data in matched_modules.items():
            self.update_module(module_data, module_object)

        # create new module in NetBox
        for unmatched_module_item in unmatched_module_items:
            self.update_module(unmatched_module_item)

    def module_bay_name(self, item_data: dict) -> str:
        """
        Return the stable module bay identity (the physical slot) for a component.

        The bay represents the slot, so it must be keyed on a stable identifier (CPU socket,
        NIC slot, ...) that does not change when the installed part's model changes - otherwise
        a model swap would rename the bay and churn it. Parsers provide it via 'bay_name'; we
        fall back to the display name for components whose name is already slot based and does
        not embed a model.

        The name is shortened to the module bay's max length (NetBox limits dcim.modulebay.name to
        64 chars). NetBox stores the shortened name, so the key used to match an existing bay must
        be shortened the same way - otherwise a name longer than the limit never matches its stored
        counterpart and the bay + module churn on every sync (the module path matches strictly, with
        no alphabetical fallback like the inventory-item path has). Shortening keeps a prefix and
        appends a deterministic hash of the full name so two distinct slots that happen to share the
        first 64 chars (e.g. long drive/enclosure location strings) do not collapse onto one bay.
        """

        name = item_data.get("bay_name") or item_data.get("full_name")
        if name is not None and len(name) > MODULE_BAY_NAME_MAX_LENGTH:
            digest = hashlib.blake2s(name.encode("utf-8"),
                                     digest_size=MODULE_BAY_NAME_HASH_LENGTH // 2).hexdigest()
            prefix_length = MODULE_BAY_NAME_MAX_LENGTH - MODULE_BAY_NAME_HASH_LENGTH - 1
            name = f"{name[:prefix_length]}-{digest}"
        return name

    def device_manufacturer_name(self) -> str:
        """
        NetBox requires a manufacturer on every module type. Components like fans, PCIe extenders
        or storage enclosures don't report one, so fall back to the device's own manufacturer
        (the server vendor), or a generic placeholder when even that is unavailable.
        """

        device_manufacturer = grab(self.device_object, "data.device_type.data.manufacturer")
        if isinstance(device_manufacturer, NetBoxObject):
            return device_manufacturer.get_display_name()

        return "Unknown"

    def resolve_module_type(self, item_data: dict) -> NBModuleType:
        """
        Find or create the module type (catalog entry) describing the installed part, e.g. the
        exact CPU/DIMM/NIC model. Shared by create and update so a replaced part re-points to the
        correct module type instead of keeping a stale reference.
        """

        part_number = item_data.get("part_number")

        # the module type model is the catalog identifier of the part (e.g. the exact CPU model)
        # a type is a catalog entry shared by identical parts. Without a model or part number
        # the component class is the closest thing to one; the instance name would create a new
        # type for every fan and drive in the fleet
        reported_model = item_data.get("model")
        model = reported_model or part_number or item_data.get("inventory_type") or item_data.get("full_name")

        # a type found by part number or product name exists already, e.g. from the device type
        # library. It was not created by this source, so it is used as it is and never updated.
        # A fallback model like 'NIC' or a part number is not a reported model, so a type with
        # that model existing must not stop the lookup for a part that does have a product name
        if reported_model is None or self.inventory.get_by_data(NBModuleType, data={"model": model}) is None:
            existing_module_type = self.find_existing_module_type(item_data)
            if existing_module_type is not None:
                return existing_module_type

        module_type_data = {"model": model}
        if part_number is not None:
            module_type_data["part_number"] = part_number

        # NetBox requires a manufacturer: redfish, then the existing type's own value, then
        # the device vendor
        manufacturer = item_data.get("manufacturer")
        if manufacturer is None:
            existing_module_type = self.inventory.get_by_data(NBModuleType, data={"model": model})
            if existing_module_type is None or grab(existing_module_type, "data.manufacturer") is None:
                manufacturer = self.device_manufacturer_name()

        if manufacturer is not None:
            module_type_data["manufacturer"] = {"name": manufacturer}

        return self.inventory.add_update_object(NBModuleType, data=module_type_data, source=self)

    def find_existing_module_type(self, item_data: dict) -> NBModuleType | None:
        """
        Find a module type this source did not create, which describes the reported part.

        Looked up in this order, each step only if the previous one found nothing:
          1. exactly one module type with the reported part number. If there are several, only
             the ones of the reported manufacturer count
          2. exactly one module type whose model is the product name Redfish reports

        Only exact matches count. The fallbacks resolve_module_type() uses for the model (the
        inventory type like 'NIC', the display name) are never looked up.

        A module of such a type must be created without replicating the type's template
        components, which NetBox only supports from 4.6 on. On older versions nothing is looked
        up and the source keeps using its own module types.

        Parameters
        ----------
        item_data: dict
            the data of the discovered component

        Returns
        -------
        NBModuleType, None: the matching module type or None
        """

        if self.inventory.can_disable_module_replication() is False:
            if getattr(self, "_logged_module_type_lookup_skipped", False) is False:
                log.debug(f"NetBox {self.inventory.netbox_api_version} can't create modules without replicating "
                          f"the template components of their module type. Existing module types are only "
                          f"reused with NetBox {self.inventory.module_replication_control_min_version} or newer")
                self._logged_module_type_lookup_skipped = True
            return None

        # only types read from NetBox which netbox-sync doesn't manage. A type netbox-sync created,
        # in this or an earlier run, would otherwise catch every later part with the same part
        # number or name, depending on the order and on which parts were reported before
        module_types = [x for x in self.inventory.get_all_items(NBModuleType)
                        if x.is_new is False and primary_tag_name not in x.get_tags()]

        part_number = item_data.get("part_number")
        if part_number is not None:
            candidates = [x for x in module_types if grab(x, "data.part_number") == part_number]

            manufacturer = sanitize_manufacturer_name(item_data.get("manufacturer"))
            if len(candidates) > 1 and manufacturer is not None:
                candidates = [x for x in candidates
                              if sanitize_manufacturer_name(grab(x, "data.manufacturer.data.name")) == manufacturer]

            if len(candidates) == 1:
                return self.log_existing_module_type_match(candidates[0], "part number", part_number)

        product_name = item_data.get("product_name")
        if product_name is not None:
            candidates = [x for x in module_types if grab(x, "data.model") == product_name]

            if len(candidates) == 1:
                return self.log_existing_module_type_match(candidates[0], "name", product_name)

        return None

    def log_existing_module_type_match(self, module_type: NBModuleType, match_by: str, value: str) -> NBModuleType:
        """
        Log once per run which existing module type a reported part was matched to, and how.
        """

        logged_matches = getattr(self, "_logged_module_type_matches", None)
        if logged_matches is None:
            logged_matches = self._logged_module_type_matches = set()

        if (module_type, match_by, value) not in logged_matches:
            log.info(f"Using existing module type '{module_type.get_display_name()}' for parts with "
                     f"{match_by} '{value}'")
            logged_matches.add((module_type, match_by, value))

        # the type is used, not managed: installing a module of it must not tag it as synced
        module_type.claimed_by_reference = False

        return module_type

    def update_module(self, item_data: dict, module_object: NBModule = None):
        """
        Updates a single module with the supplied data. If no module is provided a new module bay,
        module type and module will be created (see 'create_module').

        Parameters
        ----------
        item_data: dict
            a dict with data for the component to update
        module_object: NBModule, None
            the NetBox module to update.

        Returns
        -------
        None
        """

        description = item_data.get("description")
        if isinstance(description, list):
            description = ", ".join(description)

        # custom fields tracked on the module itself
        module_custom_fields = {
            "firmware": item_data.get("firmware"),
            "health": item_data.get("health"),
            "inventory_type": item_data.get("inventory_type"),
            "inventory_size": item_data.get("size"),
            "inventory_speed": item_data.get("speed")
        }

        # create a new module (incl. its module bay and module type)
        if module_object is None:
            self.create_module(item_data, description, module_custom_fields)
            return

        # the bay is the slot the module sits in and is still present, so mark it seen too
        self.upsert_module_bay(item_data, description)

        # update an existing module; re-point the module type in case the installed part was
        # replaced with a different model in the same bay
        module_data = {
            "custom_fields": module_custom_fields,
            "module_type": self.resolve_module_type(item_data)
        }
        if item_data.get("serial") is not None:
            module_data["serial"] = item_data.get("serial")
        if description is not None and len(description) > 0:
            module_data["description"] = description

        module_object.update(data=module_data, source=self)

    def upsert_module_bay(self, item_data: dict, description: str) -> NBModuleBay:
        """
        Add or update the module bay (the physical slot) of a component and mark it as seen by
        this source.

        Both the create and the update path go through here. tag_all_the_things() adds the
        orphaned tag to every object carrying the primary tag whose source is unset after a run,
        so a bay that a run never touches is tagged orphaned even while the module installed in
        it stays healthy.
        """

        module_bay_data = {
            "device": self.device_object,
            "name": self.module_bay_name(item_data)
        }
        if item_data.get("label") is not None:
            module_bay_data["label"] = item_data.get("label")
        if description is not None and len(description) > 0:
            module_bay_data["description"] = description

        return self.inventory.add_update_object(NBModuleBay, data=module_bay_data, source=self)

    def mark_module_bay_seen(self, module_object: NBModule) -> None:
        """
        Register the bay a module sits in with this source without changing it. The slot outlives
        the component installed in it, so it must not be orphan tagged once that component is gone.
        """

        module_bay = grab(module_object, "data.module_bay")
        if module_bay is None:
            return

        module_bay.update(data={"name": grab(module_bay, "data.name")}, source=self)

    def create_module(self, item_data: dict, description: str, module_custom_fields: dict):
        """
        Create a new module for a discovered component. This creates (or reuses) the module type
        (catalog entry), the module bay (the physical slot) and the module installed in that bay.

        Parameters
        ----------
        item_data: dict
            a dict with data for the component to create
        description: str
            the already compiled description string for this component
        module_custom_fields: dict
            the custom fields to store on the module
        """

        serial = item_data.get("serial")
        has_description = description is not None and len(description) > 0

        module_type = self.resolve_module_type(item_data)

        # the module bay represents the physical slot the component lives in; it is keyed on a
        # stable slot identifier so a later model swap reuses the same bay instead of churning it
        module_bay = self.upsert_module_bay(item_data, description)

        # the module is the actual installed component
        module_data = {
            "device": self.device_object,
            "module_bay": module_bay,
            "module_type": module_type,
            "status": "active",
            "custom_fields": module_custom_fields
        }
        if serial is not None:
            module_data["serial"] = serial
        if has_description is True:
            module_data["description"] = description

        self.inventory.add_object(NBModule, data=module_data, source=self)

    def add_necessary_base_objects(self):
        """
        Adds/updates source tag and all custom fields necessary for this source.
        """

        # add source identification tag
        self.inventory.add_update_object(NBTag, data={
            "name": self.source_tag,
            "description": f"Marks objects synced from check_redfish inventory '{self.name}' to this NetBox Instance."
        })

        # components are stored as modules (NetBox >= 4.3) or as the deprecated inventory items,
        # so their custom fields must follow that choice
        component_object_type = "dcim.module" if self.use_modules() is True else "dcim.inventoryitem"

        self.add_update_custom_field({
            "name": "host_cpu_cores",
            "label": "Physical CPU Cores",
            "object_types": [
                "dcim.device"
            ],
            "type": "text",
            "description": f"Reported Host CPU cores"
        })

        self.add_update_custom_field({
            "name": "host_memory",
            "label": "Memory",
            "object_types": [
                "dcim.device"
            ],
            "type": "text",
            "description": f"Reported size of Memory"
        })

        self.add_update_custom_field({
            "name": "power_state",
            "label": "Power State",
            "object_types": [
                "dcim.device"
            ],
            "type": "text",
            "description": "Device power state"
        })

        # add Firmware
        self.add_update_custom_field({
            "name": "firmware",
            "label": "Firmware",
            "object_types": [
                component_object_type,
                "dcim.powerport"
            ],
            "type": "text",
            "description": "Item firmware version"
        })

        # add inventory item type
        self.add_update_custom_field({
            "name": "inventory_type",
            "label": "Type",
            "object_types": [component_object_type],
            "type": "text",
            "description": "Describes the type of inventory item"
        })

        # add inventory item size
        self.add_update_custom_field({
            "name": "inventory_size",
            "label": "Size",
            "object_types": [component_object_type],
            "type": "text",
            "description": "Describes the size of the inventory item if applicable"
        })

        # add inventory item speed
        self.add_update_custom_field({
            "name": "inventory_speed",
            "label": "Speed",
            "object_types": [component_object_type],
            "type": "text",
            "description": "Describes the speed of the inventory item if applicable"
        })

        # add health status
        self.add_update_custom_field({
            "name": "health",
            "label": "Health",
            "object_types": [
                component_object_type,
                "dcim.powerport",
                "dcim.device"
            ],
            "type": "text",
            "description": "Shows the currently discovered health status"
        })

# EOF
