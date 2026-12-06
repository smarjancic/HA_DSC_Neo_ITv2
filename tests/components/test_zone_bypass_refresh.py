"""Zone bypass flags are re-read from the panel after a disarm.

The panel clears zone bypasses itself on disarm without pushing a per-zone
update, so HA kept showing the zone as bypassed until the next reconnect.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant

from custom_components.dsc_neo_itv2 import coordinator as coord_mod
from custom_components.dsc_neo_itv2.coordinator import DscNeoCoordinator
from custom_components.dsc_neo_itv2.dsc_itv2.enums import ZoneStatusFlags
from custom_components.dsc_neo_itv2.dsc_itv2.messages import (
    CommandRequestMessage,
    ModulePartitionStatus,
    ModuleZoneStatus,
)

ARMED_NIGHT = bytes([0x09, 0x04])   # status1 NightArmed, status2 Bypass
DISARMED = bytes([0x02, 0x00])      # ready, no bypass flag


def _coordinator(hass: HomeAssistant) -> tuple[DscNeoCoordinator, MagicMock]:
    coord = DscNeoCoordinator(hass, "entry", MagicMock(), "0.0.0.0", 3072)
    conn = MagicMock()
    conn.is_open = True
    conn.send_message = AsyncMock()
    coord._active_conn = conn
    coord.max_zones = 8
    return coord, conn


def _zone_requests(conn: MagicMock) -> list[CommandRequestMessage]:
    return [
        c.args[0] for c in conn.send_message.call_args_list
        if isinstance(c.args[0], CommandRequestMessage)
        and isinstance(c.args[0].request, ModuleZoneStatus)
    ]


async def test_disarm_rereads_zone_status_and_clears_bypass(hass: HomeAssistant) -> None:
    coord, conn = _coordinator(hass)
    with patch.object(coord_mod, "ZONE_REFRESH_DELAY", 0):
        coord._update_partition_status(ModulePartitionStatus(1, ARMED_NIGHT))
        await hass.async_block_till_done(wait_background_tasks=True)
        conn.send_message.reset_mock()
        coord._touch_zone(3).is_bypassed = True

        coord._update_partition_status(ModulePartitionStatus(1, DISARMED))
        await hass.async_block_till_done(wait_background_tasks=True)

    requests = _zone_requests(conn)
    assert len(requests) == 1
    assert requests[0].request.zone_start == 1
    assert requests[0].request.zone_count == 8

    # The panel's answer is authoritative: zone 3 no longer bypassed.
    coord._update_zones(ModuleZoneStatus(1, 8, 1, bytes(8)))
    assert coord.zones[3].is_bypassed is False


async def test_still_bypassed_zone_stays_bypassed(hass: HomeAssistant) -> None:
    coord, _conn = _coordinator(hass)
    status = bytearray(8)
    status[2] = int(ZoneStatusFlags.Bypass)
    coord._update_zones(ModuleZoneStatus(1, 8, 1, bytes(status)))
    assert coord.zones[3].is_bypassed is True


async def test_unchanged_status_does_not_reread(hass: HomeAssistant) -> None:
    coord, conn = _coordinator(hass)
    with patch.object(coord_mod, "ZONE_REFRESH_DELAY", 0):
        coord._update_partition_status(ModulePartitionStatus(1, DISARMED))
        await hass.async_block_till_done(wait_background_tasks=True)
        conn.send_message.reset_mock()
        coord._update_partition_status(ModulePartitionStatus(1, DISARMED))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _zone_requests(conn) == []


async def test_refresh_skipped_when_disconnected(hass: HomeAssistant) -> None:
    coord, conn = _coordinator(hass)
    conn.is_open = False
    with patch.object(coord_mod, "ZONE_REFRESH_DELAY", 0):
        coord._schedule_zone_status_refresh("test")
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _zone_requests(conn) == []
