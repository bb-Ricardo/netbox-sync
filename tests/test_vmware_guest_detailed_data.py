# -*- coding: utf-8 -*-
#  Copyright (c) 2020 - 2026 netbox-sync team. All rights reserved.
#
#  netbox-sync.py
#
#  This work is licensed under the terms of the MIT license.
#  For a copy, see file LICENSE.txt included in this
#  repository or visit: <https://opensource.org/licenses/MIT>.

"""
Regression tests for issue #663 (platform from the VMware Tools detailed data).

VMware Tools which can't parse the OS release report a literal 'NAME=' as prettyName. The
second '=' aborted the whole run with a ValueError.
"""
from types import SimpleNamespace

import pytest

from module.netbox.object_classes import NBVM
from module.sources.vmware import connection as vmware_connection

UNPARSED = "bitness='64' distroName='n/a' distroVersion='n/a' familyName='Linux' prettyName='NAME='"


def sync_platforms(source, inventory, monkeypatch, detailed_data):
    """Run the source with every VM reporting detailed_data, return the platform name of each VM."""
    real_grab = vmware_connection.grab

    def grab(structure=None, path=None, *args, **kwargs):
        if path == "extraConfig":
            return [SimpleNamespace(key="guestInfo.detailed.data", value=detailed_data)]
        return real_grab(structure, path, *args, **kwargs)

    monkeypatch.setattr(vmware_connection, "grab", grab)
    source.apply()

    platforms = [real_grab(vm, "data.platform.data.name") for vm in inventory.get_all_items(NBVM)]
    assert len(platforms) > 0
    return platforms


def test_unparsed_os_release_falls_back_to_guest_full_name(vmware_source, inventory, monkeypatch):
    unusable = sync_platforms(vmware_source, inventory, monkeypatch, UNPARSED)

    assert None not in unusable
    assert not [x for x in unusable if "NAME=" in x or "n/a" in x]


@pytest.mark.parametrize("detailed_data, expected", [
    ("distroVersion='1' familyName='Linux' prettyName='Example Linux'", "Example Linux 1"),
    ("distroVersion='1' familyName='Linux' prettyName='Example Linux 1'", "Example Linux 1"),
    ("distroVersion='n/a' familyName='Linux' prettyName='Example Linux'", "Example Linux"),
    ("distroVersion='1' familyName='Linux' prettyName='Example a=b Linux'", "Example a=b Linux 1"),
], ids=["version-appended", "version-in-name", "version-unknown", "equal-sign-in-value"])
def test_platform_from_detailed_data(vmware_source, inventory, monkeypatch, detailed_data, expected):
    assert set(sync_platforms(vmware_source, inventory, monkeypatch, detailed_data)) == {expected}
