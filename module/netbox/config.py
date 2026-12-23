# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

from module.config.option import ConfigOption
from module.config.base import ConfigBase
from module.config import netbox_config_section_name
from module.common.logging import get_logger

log = get_logger()


class NetBoxConfig(ConfigBase):
    """Controls the connection parameters to your netBox instance
    """

    section_name = netbox_config_section_name

    def __init__(self):
        self.options = [
            ConfigOption("api_token",
                         str,
                         description="""Requires an NetBox API token with full permissions on all objects except
                         'auth', 'secrets' and 'users'.
                         Both v1 (legacy) and v2 (NetBox 4.5+, nbt_ prefix) tokens are supported.
                         """,
                         config_example="XYZ",
                         mandatory=True,
                         sensitive=True),

            ConfigOption("host_fqdn",
                         str,
                         description="Requires a hostname or IP which points to your NetBox instance",
                         config_example="netbox.example.com",
                         mandatory=True),

            ConfigOption("port",
                         int,
                         description="""Define the port your NetBox instance is listening on.
                         If 'disable_tls' is set to "true" this option might be set to 80
                         """,
                         default_value=443),

            ConfigOption("disable_tls",
                         bool,
                         description="Whether TLS encryption is enabled or disabled",
                         default_value=False),

            ConfigOption("validate_tls_certs",
                         bool,
                         description="""Enforces TLS certificate validation. If this system doesn't trust the NetBox
                         web server certificate then this option needs to be changed
                         """,
                         default_value=True),

            ConfigOption("proxy",
                         str,
                         description="""Defines a proxy which will be used to connect to NetBox.
                         Proxy setting needs to include the schema.
                         Proxy basic auth example: http://user:pass@10.10.1.10:312
                         """,
                         config_example="http://example.com:3128"),

            ConfigOption("client_cert",
                         str,
                         description="Specify a client certificate which can be used to authenticate to NetBox",
                         config_example="client.pem"),

            ConfigOption("client_cert_key",
                         str,
                         description="Specify the client certificate private key belonging to the client cert",
                         config_example="client.key"),

            ConfigOption("branch_schema_id",
                         str,
                         description="""Schema ID of a NetBox Branching branch (requires the NetBox
                         Branching plugin). If set, the header 'X-NetBox-Branch: <schema_id>' is sent
                         with every NetBox API request, so reads and writes are performed inside
                         this branch. The value is the branch's 8-character schema ID shown on the
                         branch detail page in NetBox. Branch selection is stateless, hence the header
                         is required on every request. The branch is looked up via the plugin API at
                         startup and must exist with status 'ready'. Mutually exclusive with
                         'branch_name' and 'branch_id'. If none of the three is set, no branch header
                         is sent and requests target the main schema. Note: the plugin does not
                         branch custom fields, so custom fields created during a branch run are
                         written to the main schema immediately.
                         """,
                         config_example="td5smq0f"),

            ConfigOption("branch_name",
                         str,
                         description="""Name of a NetBox Branching branch (requires the NetBox Branching
                         plugin). Alternative to 'branch_schema_id': the name is resolved to the
                         branch's schema ID via the plugin API at startup and then sent as
                         'X-NetBox-Branch' header with every NetBox API request. The branch must
                         exist with status 'ready'. Mutually exclusive with 'branch_schema_id' and
                         'branch_id'. Note: the plugin does not branch custom fields, so custom
                         fields created during a branch run are written to the main schema
                         immediately.
                         """,
                         config_example="my-feature-branch"),

            ConfigOption("branch_id",
                         int,
                         description="""NetBox ID of a NetBox Branching branch (requires the NetBox
                         Branching plugin). Alternative to 'branch_schema_id': the ID is resolved to
                         the branch's schema ID via the plugin API at startup and then sent as
                         'X-NetBox-Branch' header with every NetBox API request. The branch must
                         exist with status 'ready'. Mutually exclusive with 'branch_schema_id' and
                         'branch_name'. Note: the plugin does not branch custom fields, so custom
                         fields created during a branch run are written to the main schema
                         immediately.
                         """,
                         config_example=1),

            ConfigOption("prune_enabled",
                         bool,
                         description="""Whether items which were created by this program but
                         can't be found in any source anymore will be deleted or not.
                         With pruning disabled no DELETE request is sent to NetBox at all,
                         i.e. virtual disks which are gone from the source stay in NetBox
                         """,
                         default_value=False),

            ConfigOption("prune_delay_in_days",
                         int,
                         description="""Orphaned objects will first be tagged before they get deleted.
                         Once the amount of days passed the object will actually be deleted
                         """,
                         default_value=30),

            ConfigOption("prune_devices",
                         bool,
                         description="""Whether orphaned devices are pruned as well. If false, orphaned
                         devices and everything attached to them (interfaces, their IP and MAC
                         addresses, inventory items, power ports, module bays, modules and cables) are
                         tagged as orphaned but never deleted, while orphaned virtual machines are still
                         pruned. A VM which is gone from its source is gone; a device can still exist
                         (removed from a vCenter, BMC unreachable). Stale parts of a device a source
                         still reports (a removed NIC, a replaced DIMM) are pruned as before
                         """,
                         default_value=True),

            ConfigOption("ignore_unknown_source_object_pruning",
                         bool,
                         description="""This will tell netbox-sync to ignore objects in NetBox
                         with tag 'NetBox-synced' from pruning if the source is not defined in
                         this config file (https://github.com/bb-Ricardo/netbox-sync/issues/176)
                         """,
                         default_value=False),

            ConfigOption("orphaned_device_status",
                         str,
                         description="""Set the status of orphaned devices to this value. If undefined
                         the status of a device is never changed by this program. Needs to be a valid
                         device status in NetBox (i.e: 'decommissioning', 'offline', 'planned', or one
                         added with NetBox's FIELD_CHOICES setting) and
                         requires 'prune_enabled' to be true, as pruning is switched off whenever a
                         source was unavailable. Once a device is reported by a source again its
                         status is set back to 'active', but only if it still carries the status
                         defined here
                         """,
                         config_example="decommissioning"),

            ConfigOption("orphaned_vm_status",
                         str,
                         description="""Set the status of orphaned virtual machines to this value. If
                         undefined the status of a virtual machine is never changed by this program.
                         Needs to be a valid virtual machine status in NetBox (i.e: 'decommissioning',
                         'offline', 'planned', or one added with NetBox's FIELD_CHOICES setting) and requires 'prune_enabled' to be true, as pruning is
                         switched off whenever a source was unavailable. Once a virtual machine is
                         reported by a source again its status is set back to 'active', but only if it
                         still carries the status defined here
                         """,
                         config_example="decommissioning"),

            ConfigOption("default_netbox_result_limit",
                         int,
                         description="""The maximum number of objects returned in a single request.
                         If a NetBox instance is very quick responding the value should be raised
                         """,
                         default_value=200),

            ConfigOption("timeout",
                         int,
                         description="""The maximum time a query is allowed to execute before being
                         killed and considered failed
                         """,
                         default_value=30),

            ConfigOption("max_retry_attempts",
                         int,
                         description="""The amount of times a failed request will be reissued.
                         Once the maximum is reached the syncing process will be stopped completely.
                         """,
                         default_value=4),

            ConfigOption("use_caching",
                         bool,
                         description="""Defines if caching of NetBox objects is used or not.
                         If problems with unresolved dependencies occur, switching off caching might help.
                         """,
                         default_value=True),

            ConfigOption("cache_directory_location",
                         str,
                         description="The location of the directory where the cache files should be stored",
                         default_value="cache")
        ]

        super().__init__()

    def validate_options(self):

        branch_options_set = [option.key for option in self.options
                              if option.key in ("branch_schema_id", "branch_name", "branch_id")
                              and option.value is not None]
        if len(branch_options_set) > 1:
            log.error(f"Config options {branch_options_set} in '{NetBoxConfig.section_name}' are mutually "
                      f"exclusive. Set only one of 'branch_schema_id', 'branch_name' or 'branch_id'")
            self.set_validation_failed()

        for option in self.options:

            if option.key == "proxy" and option.value is not None:
                if "://" not in option.value or \
                        (not option.value.startswith("http") and not option.value.startswith("socks5")):
                    log.error(f"Config option 'proxy' in '{NetBoxConfig.section_name}' must contain the schema "
                              f"http, https, socks5 or socks5h")
                    self.set_validation_failed()
