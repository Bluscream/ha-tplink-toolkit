"""Which device methods the generic services may send.

An allowlist: reads are recognised by name, writes must be listed. Methods that
erase the device, change its network, credentials or firmware, and wrappers
that could smuggle such a method inside, are never sent by the generic services.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class MethodAccess(StrEnum):
    """How a method may be used."""

    READ = "read"
    WRITE = "write"
    REFUSED = "refused"


#: Reads that do not follow the get_ naming.
_EXTRA_READS: Final = frozenset({"component_nego", "qs_component_nego"})

#: Writes allowed with allow_write; they change settings but cannot make the
#: device unreachable.
ALLOWED_WRITES: Final = frozenset(
    {
        "set_device_info",
        "set_device_time",
        "set_led_info",
        "set_auto_update_info",
        "set_on_off_gradually_info",
        "set_lighting_effect",
        "set_dynamic_light_effect_rule_enable",
        "edit_dynamic_light_effect_rule",
        "set_auto_light_info",
        "set_preset_rules",
        "edit_preset_rules",
        "apply_segment_effect_rule",
        "start_segment_effect_test",
        "stop_segment_effect_test",
        "set_device_segment",
        "set_schedule_all_enable",
        "set_antitheft_all_enable",
        "add_schedule_rule",
        "edit_schedule_rule",
        "remove_schedule_rules",
        "add_countdown_rule",
        "edit_countdown_rule",
        "remove_countdown_rules",
        "add_antitheft_rule",
        "edit_antitheft_rule",
        "remove_antitheft_rules",
    }
)

#: Never sent by the generic services, even when named like a read: batches
#: and child wrappers can carry any method inside.
_WRAPPERS: Final = frozenset({"multiplerequest", "control_child", "control_child_list"})


def method_access(method: str) -> MethodAccess:
    """Classify a method name."""
    name = method.strip()
    if name.lower() in _WRAPPERS or name != method:
        return MethodAccess.REFUSED
    if name.startswith("get_") or name in _EXTRA_READS:
        return MethodAccess.READ
    if name in ALLOWED_WRITES:
        return MethodAccess.WRITE
    return MethodAccess.REFUSED
