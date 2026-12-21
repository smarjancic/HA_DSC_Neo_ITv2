"""Exit/entry delay state and partition status reconciliation (upstream PR #16).

- A disarm clears both delays, so a cancelled exit delay does not leave the
  partition stuck in "arming".
- An entry-delay notification with a positive duration starts the entry delay
  even without the 0x80 active bit; an inactive exit delay reports 0 s.
- A partition status snapshot clears a stale countdown.
- Arming/disarming re-reads the partition status one second later.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from homeassistant.core import HomeAssistant

from custom_components.dsc_neo_itv2.const import CONN_STATE_CONNECTED
from custom_components.dsc_neo_itv2.coordinator import DscNeoCoordinator
from custom_components.dsc_neo_itv2.dsc_itv2.enums import ArmDisarmMethod, ArmingMode
from custom_components.dsc_neo_itv2.dsc_itv2.messages import (
    CommandRequestMessage,
    ModulePartitionStatus,
    NotificationArmDisarm,
    NotificationEntryDelay,
    NotificationExitDelay,
)
from custom_components.dsc_neo_itv2.dsc_itv2.session import Notification


def _coordinator(hass: HomeAssistant) -> tuple[DscNeoCoordinator, MagicMock]:
    coord = DscNeoCoordinator(hass, "entry", MagicMock(), "0.0.0.0", 3072)
    conn = MagicMock()
    conn.is_open = True
    conn.send_message = AsyncMock()
    coord._active_conn = conn
    coord.max_zones = 8
    return coord, conn


def _notify(coord: DscNeoCoordinator, msg: object) -> None:
    coord._handle_notification(Notification(0, type(msg).__name__, b"", msg))


def _arm_disarm(mode: ArmingMode) -> NotificationArmDisarm:
    return NotificationArmDisarm(1, int(mode), int(ArmDisarmMethod.AccessCode), 1)


async def test_disarm_clears_a_cancelled_exit_delay(hass: HomeAssistant) -> None:
    coord, _conn = _coordinator(hass)
    _notify(coord, _arm_disarm(ArmingMode.AwayArm))
    _notify(coord, NotificationExitDelay(1, 0x80, 30))
    part = coord.partitions[1]
    assert part.is_exit_delay is True
    assert part.exit_delay_seconds == 30

    _notify(coord, _arm_disarm(ArmingMode.Disarm))
    assert part.is_exit_delay is False
    assert part.exit_delay_seconds == 0
    assert part.is_entry_delay is False
    assert part.entry_delay_seconds == 0
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_entry_delay_without_active_bit(hass: HomeAssistant) -> None:
    coord, _conn = _coordinator(hass)
    _notify(coord, NotificationEntryDelay(1, 0x01, 30))
    part = coord.partitions[1]
    assert part.is_entry_delay is True
    assert part.entry_delay_seconds == 30

    _notify(coord, NotificationEntryDelay(1, 0x03, 0))
    assert part.is_entry_delay is False
    assert part.entry_delay_seconds == 0


async def test_inactive_exit_delay_reports_zero(hass: HomeAssistant) -> None:
    coord, _conn = _coordinator(hass)
    _notify(coord, NotificationExitDelay(1, 0x00, 12))
    part = coord.partitions[1]
    assert part.is_exit_delay is False
    assert part.exit_delay_seconds == 0


async def test_status_snapshot_clears_stale_countdowns(hass: HomeAssistant) -> None:
    coord, _conn = _coordinator(hass)
    _notify(coord, NotificationExitDelay(1, 0x80, 30))
    part = coord.partitions[1]
    part.entry_delay_seconds = 15
    # status1 armed (away) with no delay bits, status2 clear
    coord._update_partition_status(ModulePartitionStatus(1, bytes([0x01, 0x00])))
    assert part.is_exit_delay is False
    assert part.exit_delay_seconds == 0
    assert part.entry_delay_seconds == 0
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_arm_rereads_partition_status(hass: HomeAssistant) -> None:
    coord, conn = _coordinator(hass)
    coord.connection_state = CONN_STATE_CONNECTED
    conn.send_message.reset_mock()
    coord._spawn = lambda coro, *, name: hass.async_create_task(coro)  # run inline
    _notify(coord, _arm_disarm(ArmingMode.AwayArm))
    await hass.async_block_till_done(wait_background_tasks=True)
    requests = [
        c.args[0] for c in conn.send_message.call_args_list
        if isinstance(c.args[0], CommandRequestMessage)
        and isinstance(c.args[0].request, ModulePartitionStatus)
    ]
    assert [r.request.partition for r in requests] == [1]
