import asyncio
from datetime import UTC, datetime, timedelta
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import EVENT_LOGBOOK_ENTRY
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.withings_local.const import BODY_MODEL_ID, CONF_KL, CONF_MODEL_ID, DOMAIN
from custom_components.withings_local.coordinator import WithingsScaleCoordinator, has_new_data, latest_per_user
from custom_components.withings_local.withings_wpp.client import RfcommWppSession, SyncResult
from custom_components.withings_local.withings_wpp.measures import Measure, MeasureGroup

from .conftest import ADDRESS, SETUP_UUID, TEST_KL, WBS06_ADDRESS, WBS06_SETUP_UUID, WBS06_UUID, service_info

ALICE, BOB = 1001, 1002  # synthetic user IDs
WBS06_PATH = "/org/bluez/hci0/dev_" + WBS06_ADDRESS.replace(":", "_")


@pytest.fixture(autouse=True)
def no_initial_bluetooth_presence():
    """Coordinator tests supply their own advertisements, without global BlueZ state."""
    with (
        patch(
            "homeassistant.components.bluetooth.update_coordinator.async_address_present",
            return_value=False,
        ),
        patch(
            "custom_components.withings_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=None,
        ),
    ):
        yield


def test_has_new_data_only_for_installed_advert() -> None:
    assert has_new_data(service_info())
    assert not has_new_data(service_info(uuid=SETUP_UUID, mfr=b"\x00\x00\x00\x00"))


def test_has_new_data_from_manufacturer_data_alone() -> None:
    # Passive scanners may miss the scan response that carries the service UUID.
    assert has_new_data(service_info(uuid=None, mfr=b"\x12\x34\x56\x78"))
    assert not has_new_data(service_info(uuid=None, mfr=b"\x00\x00\x00\x00"))
    assert not has_new_data(service_info(uuid=None, mfr=None))


def test_wbs06_advertisement_and_setup_mode() -> None:
    from custom_components.withings_local.coordinator import is_setup_mode

    installed = service_info(name="Body 5E", address=WBS06_ADDRESS, uuid=WBS06_UUID, mfr=b"\x4b\xc2\x9d\x15")
    setup = service_info(name="Body 5E", address=WBS06_ADDRESS, uuid=WBS06_SETUP_UUID, mfr=b"\0\0\0\0")
    assert is_setup_mode(setup, 7)
    assert not is_setup_mode(installed, 7)


def test_latest_per_user_merges_and_separates_users() -> None:
    t1, t2, t3 = (datetime(2026, 1, d, tzinfo=UTC) for d in (1, 2, 3))
    groups = [
        MeasureGroup(t1, [ALICE], 0, 0, [Measure(1, 80.0)]),
        MeasureGroup(t2, [ALICE], 0, 0, [Measure(1, 70.0), Measure(8, 14.0)]),
        MeasureGroup(t2, [ALICE], 0, 0, [Measure(11, 60.0)]),  # heart rate arrives as its own group
        MeasureGroup(t2, [ALICE], 0, 0, [Measure(1, 70.0)]),  # the whole store is re-sent every sync
        MeasureGroup(t3, [BOB], 0, 0, [Measure(1, 90.0)]),
        MeasureGroup(t3, [], 0, 0, [Measure(1, 55.0)]),  # guest: no user ID
    ]
    latest = latest_per_user(groups)
    assert set(latest) == {ALICE, BOB, 0}
    assert latest[ALICE].measured_at == t2
    assert latest[ALICE].values == {"weight": 70.0, "fat_mass": 14.0, "heart_rate": 60.0, "fat_ratio": 20.0}
    assert latest[BOB].values == {"weight": 90.0}
    assert latest[0].values == {"weight": 55.0}
    assert latest_per_user([]) == {}


def test_estimated_dates_keep_spacing_and_preserve_dated_history() -> None:
    from custom_components.withings_local.wbs06_clock import estimate_dates

    now = datetime(2026, 12, 18, 6, 36, tzinfo=UTC)
    boot = datetime(1970, 1, 1, tzinfo=UTC)
    groups = [
        MeasureGroup(boot + timedelta(seconds=600), [ALICE], 0, 0, [Measure(1, 70.0)]),
        MeasureGroup(boot + timedelta(seconds=2000), [BOB], 0, 0, [Measure(1, 58.0)]),
    ]
    anchored, _, _ = estimate_dates(groups, [], now)
    assert [g.time for g in anchored] == [now - timedelta(seconds=1400), now]
    assert groups[0].time == boot + timedelta(seconds=600)  # inputs untouched

    # A reset between the records: the clock went backwards. The later period ends now.
    reset = [*groups, MeasureGroup(boot + timedelta(seconds=30), [ALICE], 0, 0, [Measure(1, 69.0)])]
    anchored, _, _ = estimate_dates(reset, [], now)
    assert anchored[2].time == now
    assert anchored[1].time == now - timedelta(seconds=1)
    assert anchored[0].time == now - timedelta(seconds=1401)
    real = [MeasureGroup(datetime(2026, 1, 1, tzinfo=UTC), [ALICE], 0, 0, [Measure(1, 70.0)])]
    anchored, _, _ = estimate_dates([*real, *reset], [], now)
    assert anchored[0].time == real[0].time
    assert anchored[3].time == now
    assert estimate_dates([], [], now) == ([], [], [])


def test_existing_clock_snapshot_is_logged_once_with_original_dates() -> None:
    from custom_components.withings_local.wbs06_clock import estimate_dates

    now = datetime(2026, 12, 18, 6, 36, tzinfo=UTC)
    raw = datetime(1970, 1, 1, 1, tzinfo=UTC)
    groups = [MeasureGroup(raw, [ALICE], 0, 0, [Measure(1, 70.0)])]
    _, original, _ = estimate_dates(groups, [], now)
    original[0].pop("logged")

    replay = now + timedelta(days=1)
    _, migrated, unlogged = estimate_dates(groups, original, replay)
    assert [group.time for group in unlogged] == [now]
    _, _, unlogged = estimate_dates(groups, migrated, replay)
    assert unlogged == []


async def test_unset_scale_clock_still_tracks_each_users_latest(hass, mock_bluetooth) -> None:
    """After a battery change the scale's clock restarts at zero; new weigh-ins must still count."""
    entry = MockConfigEntry(domain=DOMAIN, title="Scale", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    entry.add_to_hass(hass)
    coordinator = WithingsScaleCoordinator(hass, entry)
    boot = datetime(1970, 1, 1, tzinfo=UTC)
    first_sync = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)

    async def sync(at, groups):
        result = SyncResult(False, False, 2, 1181, groups, link_verified=True)
        with patch("custom_components.withings_local.coordinator.dt_util.utcnow", return_value=at):
            coordinator.data = await coordinator._merge_result(result)  # noqa: SLF001

    dated = MeasureGroup(first_sync - timedelta(days=1), [ALICE], 0, 0, [Measure(1, 71.0)])
    alice = MeasureGroup(boot + timedelta(seconds=1000), [ALICE], 0, 0, [Measure(1, 70.0)])
    await sync(first_sync, [dated, alice])
    assert coordinator.data.users[ALICE].measured_at == first_sync

    bob = MeasureGroup(boot + timedelta(seconds=1302), [BOB], 0, 0, [Measure(1, 58.0)])
    bob_time = first_sync + timedelta(minutes=5)
    await sync(bob_time, [dated, alice, bob])
    assert coordinator.data.users[ALICE].measured_at == first_sync
    assert coordinator.data.users[BOB].measured_at == bob_time

    # A restart recreates the coordinator and loads the original dates from HA storage.
    coordinator = WithingsScaleCoordinator(hass, entry)
    next_day = first_sync + timedelta(days=1)
    await sync(next_day, [dated, alice, bob])
    assert coordinator.data.users[ALICE].measured_at == first_sync
    assert coordinator.data.users[BOB].measured_at == bob_time

    # The first read after a reset may occur after the raw clock has caught up.
    # A new record with the same weight still gets a new date.
    alice_again = MeasureGroup(boot + timedelta(seconds=1600), [ALICE], 0, 0, [Measure(1, 70.0)])
    await sync(next_day, [dated, alice, bob, alice_again])
    assert coordinator.data.users[ALICE].measured_at == next_day
    assert coordinator.data.users[BOB].measured_at == bob_time

    # The reset can also produce a record identical to one retained in the store.
    after_reset = next_day + timedelta(days=1)
    await sync(after_reset, [dated, alice, bob, alice_again, alice])
    assert coordinator.data.users[ALICE].measured_at == after_reset
    assert coordinator.data.users[BOB].measured_at == bob_time


async def test_wbs06_logs_every_new_weigh_in_across_reads_and_restarts(hass, mock_bluetooth) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Body", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    entry.add_to_hass(hass)
    coordinator = WithingsScaleCoordinator(hass, entry)
    logged = []
    hass.bus.async_listen(EVENT_LOGBOOK_ENTRY, logged.append)
    dated = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    boot = datetime(1970, 1, 1, tzinfo=UTC)
    groups = [
        MeasureGroup(dated, [ALICE], 0, 0, [Measure(1, 70.0)]),
        MeasureGroup(boot + timedelta(seconds=1000), [ALICE], 0, 0, [Measure(1, 70.0)]),
        MeasureGroup(boot + timedelta(seconds=1300), [ALICE], 0, 0, [Measure(1, 70.0)]),
        MeasureGroup(boot + timedelta(seconds=1600), [], 0, 0, [Measure(1, 62.0)]),
    ]
    result = SyncResult(False, False, 2, 1181, groups, link_verified=True)
    now = dated + timedelta(days=1)
    with patch("custom_components.withings_local.coordinator.dt_util.utcnow", return_value=now):
        coordinator.data = await coordinator._merge_result(result)  # noqa: SLF001
        await coordinator._merge_result(result)  # noqa: SLF001

    coordinator = WithingsScaleCoordinator(hass, entry)
    await coordinator._merge_result(result)  # noqa: SLF001
    await hass.async_block_till_done()
    messages = [event.data["message"] for event in logged]
    assert len(messages) == 4
    assert len({message for message in messages if message.startswith("User 1 weighed 70 kg")}) == 3
    assert messages[-1].startswith("Guest weighed 62 kg")

    new_guest = MeasureGroup(boot + timedelta(seconds=2000), [], 0, 0, [Measure(1, 62.0)])
    new_result = SyncResult(False, False, 2, 1181, [*groups, new_guest], link_verified=True)
    await coordinator._merge_result(new_result)  # noqa: SLF001
    await hass.async_block_till_done()
    assert len(logged) == 5
    assert logged[-1].data["message"].startswith("Guest weighed 62 kg")


async def test_other_models_keep_raw_measurement_dates(hass, mock_bluetooth) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Body Smart", data={"address": ADDRESS, CONF_KL: TEST_KL})
    entry.add_to_hass(hass)
    coordinator = WithingsScaleCoordinator(hass, entry)
    raw = datetime(1970, 1, 1, 1, tzinfo=UTC)
    group = MeasureGroup(raw, [ALICE], 0, 0, [Measure(1, 70.0)])
    result = SyncResult(True, True, 2, 1, [group])
    data = await coordinator._merge_result(result)  # noqa: SLF001
    assert data.users[ALICE].measured_at == raw


async def test_retries_during_window_after_failure(hass, mock_bluetooth) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.withings_local.const import CONF_KL, DOMAIN
    from custom_components.withings_local.coordinator import WithingsScaleCoordinator

    from .conftest import ADDRESS, TEST_KL

    entry = MockConfigEntry(domain=DOMAIN, title="Body Smart", data={"address": ADDRESS, CONF_KL: TEST_KL})
    coordinator = WithingsScaleCoordinator(hass, entry)
    info = service_info()
    assert coordinator._needs_poll(info, None)  # noqa: SLF001
    assert not coordinator._needs_poll(info, 5)  # noqa: SLF001 - recent successful sync: wait
    coordinator.last_poll_successful = False
    assert coordinator._needs_poll(info, 5)  # noqa: SLF001 - recent failure: retry now


async def test_wbs06_does_not_initiate_le_sync_after_weigh_in(hass, mock_bluetooth) -> None:
    """Only incoming Classic RFCOMM reads WBS06 measurements."""
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    entry = MockConfigEntry(
        domain=DOMAIN, title="Body",
        data={"address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID},
    )
    coordinator = WithingsScaleCoordinator(hass, entry)
    info = service_info(name="Body", address=WBS06_ADDRESS, uuid=WBS06_UUID)
    with (
        patch("custom_components.withings_local.coordinator.establish_connection") as connect,
        patch("custom_components.withings_local.coordinator.read_measurements") as read,
    ):
        assert not coordinator._needs_poll(info, None)  # noqa: SLF001
        assert not coordinator._needs_poll(info, 1000)  # noqa: SLF001
        with pytest.raises(RuntimeError, match="incoming Classic RFCOMM"):
            await coordinator._async_sync(info)  # noqa: SLF001
    connect.assert_not_called()
    read.assert_not_called()


def test_setup_mode_detected_despite_merged_weigh_in_data() -> None:
    from custom_components.withings_local.coordinator import is_setup_mode

    from .conftest import INSTALLED_UUID

    merged = service_info(uuid=SETUP_UUID, mfr=b"\x12\x34\x56\x78")  # stale weigh-in bytes
    merged.service_uuids.append(INSTALLED_UUID)  # stale weigh-in UUID
    assert is_setup_mode(merged)
    assert not is_setup_mode(service_info())  # only a weigh-in advertisement


async def test_sync_ignores_readings_from_unverified_scale(hass, mock_bluetooth) -> None:
    """The device fails our challenge: nothing is recorded."""
    entry = MockConfigEntry(domain=DOMAIN, title="Body Smart", data={"address": ADDRESS, CONF_KL: TEST_KL})
    entry.add_to_hass(hass)  # a successful sync stores the users it saw on the entry
    coordinator = WithingsScaleCoordinator(hass, entry)
    when = datetime(2026, 1, 2, tzinfo=UTC)
    group = MeasureGroup(when, [ALICE], 0, 0, [Measure(1, 70.0)])

    def result(verified: bool) -> SyncResult:
        return SyncResult(True, verified, 2, 1311, [group], battery=80)

    client = MagicMock(disconnect=AsyncMock())
    with (
        patch("custom_components.withings_local.coordinator.establish_connection", AsyncMock(return_value=client)),
        patch("custom_components.withings_local.coordinator.WppSession"),
        patch("custom_components.withings_local.coordinator.read_measurements", AsyncMock(return_value=result(False))),
    ):
        data = await coordinator._async_sync(service_info())  # noqa: SLF001
    assert data.users == {} and data.battery is None and data.last_sync is None

    with (
        patch("custom_components.withings_local.coordinator.establish_connection", AsyncMock(return_value=client)),
        patch("custom_components.withings_local.coordinator.WppSession"),
        patch("custom_components.withings_local.coordinator.read_measurements", AsyncMock(return_value=result(True))),
    ):
        data = await coordinator._async_sync(service_info())  # noqa: SLF001
    assert data.users[ALICE].values == {"weight": 70.0} and data.battery == 80


async def test_wbs06_only_registers_incoming_profiles(hass, mock_bluetooth) -> None:
    """WBS13 keeps its existing BLE-only lifecycle."""
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    entry = MockConfigEntry(domain=DOMAIN, title="Body", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    coordinator = WithingsScaleCoordinator(hass, entry)
    server = MagicMock(start=AsyncMock(), stop=AsyncMock(), remove=AsyncMock())
    server.addresses = {WBS06_ADDRESS}
    server.remove.side_effect = lambda address: server.addresses.remove(address)
    with patch("custom_components.withings_local.coordinator.Wbs06RfcommServer", return_value=server) as factory:
        await coordinator.async_start_classic()
        await coordinator.async_start_classic()  # idempotent
        factory.assert_called_once()
        factory.assert_called_once_with()
        server.add.assert_called_once_with(WBS06_ADDRESS, coordinator._handle_classic_connection)
        server.start.assert_awaited_once()
        await coordinator.async_stop_classic()
        server.remove.assert_awaited_once_with(WBS06_ADDRESS)
        server.stop.assert_awaited_once()
        await coordinator.async_stop_classic()
        server.stop.assert_awaited_once()

    wbs13 = MockConfigEntry(domain=DOMAIN, title="Body Smart", data={"address": ADDRESS, CONF_KL: TEST_KL})
    coordinator13 = WithingsScaleCoordinator(hass, wbs13)
    with patch("custom_components.withings_local.coordinator.Wbs06RfcommServer") as factory:
        await coordinator13.async_start_classic()
        factory.assert_not_called()


async def test_two_wbs06_coordinators_share_one_listener_until_last_unload(hass, mock_bluetooth):
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    a = MockConfigEntry(domain=DOMAIN, title="Body A", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    b_address = "66:77:88:99:AA:BB"
    b = MockConfigEntry(domain=DOMAIN, title="Body B", data={
        "address": b_address, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    first, second = WithingsScaleCoordinator(hass, a), WithingsScaleCoordinator(hass, b)
    server = MagicMock(start=AsyncMock(), stop=AsyncMock(), remove=AsyncMock())
    addresses = set()
    server.add.side_effect = lambda addr, handler: addresses.add(addr)
    server.remove.side_effect = lambda addr: addresses.remove(addr)
    server.addresses = addresses
    with patch("custom_components.withings_local.coordinator.Wbs06RfcommServer", return_value=server) as factory:
        await asyncio.gather(first.async_start_classic(), second.async_start_classic())
        factory.assert_called_once_with()
        assert addresses == {WBS06_ADDRESS, b_address}
        server.start.assert_awaited_once()
        await first.async_stop_classic()
        server.stop.assert_not_awaited()
        assert addresses == {b_address}
        await second.async_stop_classic()
        server.stop.assert_awaited_once()


async def test_wbs06_integration_cannot_load_without_classic_listener(hass, mock_bluetooth) -> None:
    """No silent BLE fallback: WBS06 needs its RFCOMM service to receive readings."""
    from homeassistant.exceptions import ConfigEntryNotReady

    from custom_components.withings_local import async_setup_entry
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    entry = MockConfigEntry(
        domain=DOMAIN, title="Body",
        data={"address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.withings_local.coordinator.Wbs06RfcommServer"
    ) as server:
        server.return_value.start = AsyncMock(side_effect=RuntimeError("BlueZ unavailable"))
        with pytest.raises(ConfigEntryNotReady, match="Classic RFCOMM listener unavailable"):
            await async_setup_entry(hass, entry)
    server.return_value.start.assert_awaited_once()


@pytest.mark.enable_socket
async def test_wbs06_classic_measurements_require_verified_challenge(hass, mock_bluetooth) -> None:
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    entry = MockConfigEntry(domain=DOMAIN, title="Body", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    entry.add_to_hass(hass)
    coordinator = WithingsScaleCoordinator(hass, entry)
    measured = datetime(2026, 1, 2, tzinfo=UTC)
    group = MeasureGroup(measured, [ALICE], 0, 0, [Measure(1, 70.0)])
    local, remote = socket.socketpair()
    local.setblocking(False)
    try:
        read = AsyncMock(return_value=SyncResult(True, False, None, 1, [group]))
        with patch("custom_components.withings_local.coordinator.read_measurements", read):
            await coordinator._handle_classic_connection(local, WBS06_PATH)  # noqa: SLF001
        assert coordinator.data.users == {}
        assert coordinator.data.last_sync is None
        assert read.call_args.args[:2] == (None, TEST_KL)
        assert read.call_args.args[2].sync_ok is False
        assert {k: v for k, v in read.call_args.kwargs.items() if k != "trusted_link"} == {
            "app_version": 8050004, "authentication_timeout": 15.0,
        }
        assert callable(read.call_args.kwargs["trusted_link"])

        local2, remote2 = socket.socketpair()
        local2.setblocking(False)
        try:
            read = AsyncMock(return_value=SyncResult(True, True, 2, 1234, [group], battery=77))
            with patch("custom_components.withings_local.coordinator.read_measurements", read):
                await coordinator._handle_classic_connection(local2, WBS06_PATH)  # noqa: SLF001
            assert coordinator.data.users[ALICE].values["weight"] == 70.0
            assert coordinator.data.battery == 77
            assert coordinator.data.last_sync is not None
            assert read.call_args.args[2].sync_ok is False
            assert {k: v for k, v in read.call_args.kwargs.items() if k != "trusted_link"} == {
                "app_version": 8050004, "authentication_timeout": 15.0,
            }
            assert callable(read.call_args.kwargs["trusted_link"])
        finally:
            remote2.close()
    finally:
        remote.close()


@pytest.mark.enable_socket
async def test_wbs06_bonded_link_publishes_each_users_weight(hass, mock_bluetooth) -> None:
    """Stock v1181 skips the WPP challenge; a verified Classic bond lets both users' weights in."""
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    entry = MockConfigEntry(domain=DOMAIN, title="Body", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    entry.add_to_hass(hass)
    coordinator = WithingsScaleCoordinator(hass, entry)
    groups = [
        MeasureGroup(datetime(2026, 1, 2, 7, tzinfo=UTC), [ALICE], 0, 0, [Measure(1, 70.1)]),
        MeasureGroup(datetime(2026, 1, 2, 8, tzinfo=UTC), [BOB], 0, 0, [Measure(1, 58.4)]),
    ]
    link_checks: list[tuple] = []

    async def verify(sock, path):
        link_checks.append((sock, path))
        return True

    async def read(_ble, _kl, _session, *, trusted_link, **_options):
        assert await trusted_link()
        return SyncResult(False, False, 2, 1181, groups, battery=64, link_verified=True)

    local, remote = socket.socketpair()
    local.setblocking(False)
    try:
        with (
            patch("custom_components.withings_local.coordinator.bonded_link_verified", verify),
            patch("custom_components.withings_local.coordinator.read_measurements", read),
        ):
            await coordinator._handle_classic_connection(local, WBS06_PATH)  # noqa: SLF001
        assert link_checks == [(local, WBS06_PATH)]
        assert coordinator.data.users[ALICE].values["weight"] == 70.1
        assert coordinator.data.users[BOB].values["weight"] == 58.4
        assert coordinator.data.battery == 64
        assert coordinator.known_users == [ALICE, BOB]
    finally:
        remote.close()


@pytest.mark.enable_socket
async def test_wbs06_unverified_challenge_free_session_publishes_nothing(hass, mock_bluetooth) -> None:
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    entry = MockConfigEntry(domain=DOMAIN, title="Body", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    entry.add_to_hass(hass)
    coordinator = WithingsScaleCoordinator(hass, entry)
    group = MeasureGroup(datetime(2026, 1, 2, tzinfo=UTC), [ALICE], 0, 0, [Measure(1, 70.0)])
    local, remote = socket.socketpair()
    local.setblocking(False)
    try:
        read = AsyncMock(return_value=SyncResult(False, False, None, 1181, [group]))
        with patch("custom_components.withings_local.coordinator.read_measurements", read):
            await coordinator._handle_classic_connection(local, WBS06_PATH)  # noqa: SLF001
        assert coordinator.data.users == {}
        assert coordinator.data.last_sync is None
    finally:
        remote.close()


@pytest.mark.enable_socket
async def test_wbs06_classic_probe_timeout_is_logged_without_measurement(hass, mock_bluetooth, caplog) -> None:
    """Silence on the RFCOMM stream is diagnostic, not an authenticated sync."""
    from custom_components.withings_local.const import BODY_MODEL_ID, CONF_MODEL_ID

    entry = MockConfigEntry(domain=DOMAIN, title="Body", data={
        "address": WBS06_ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_MODEL_ID,
    })
    coordinator = WithingsScaleCoordinator(hass, entry)
    local, remote = socket.socketpair()
    local.setblocking(False)
    try:
        async def timeout_read(_ble, _kl, session, **_options):
            assert isinstance(session, RfcommWppSession)
            session.tx_bytes = 25
            session.rx_bytes = 0
            session.rx_chunks = 0
            raise TimeoutError

        with patch("custom_components.withings_local.coordinator.read_measurements", timeout_read):
            await coordinator._handle_classic_connection(local, WBS06_PATH)  # noqa: SLF001
        assert coordinator.data.users == {}
        assert coordinator.data.last_sync is None
        assert "sent 25 bytes, received 0 bytes in 0 chunks" in caplog.text
    finally:
        remote.close()


def test_body_comp_new_data_and_pairing_signal_from_fd77() -> None:
    from custom_components.withings_local.const import BODY_COMP_MODEL_ID
    from custom_components.withings_local.coordinator import is_setup_mode

    from .conftest import BODY_COMP_IDLE_FD77, BODY_COMP_SETUP_FD77, body_comp_info

    assert has_new_data(body_comp_info(), BODY_COMP_MODEL_ID)
    assert not has_new_data(body_comp_info(BODY_COMP_IDLE_FD77), BODY_COMP_MODEL_ID)
    assert not has_new_data(body_comp_info(BODY_COMP_SETUP_FD77), BODY_COMP_MODEL_ID)
    assert not has_new_data(service_info(), BODY_COMP_MODEL_ID)  # a Body Smart's advertisement
    assert not has_new_data(body_comp_info())  # Body Smart rules ignore FD77
    # Any Body Comp advertisement can start pairing; other models' can't.
    assert is_setup_mode(body_comp_info(BODY_COMP_IDLE_FD77), BODY_COMP_MODEL_ID)
    assert not is_setup_mode(service_info(uuid=SETUP_UUID), BODY_COMP_MODEL_ID)


async def test_body_comp_sync_uses_its_profile(hass, mock_bluetooth) -> None:
    from custom_components.withings_local.const import BODY_COMP_MODEL_ID, CONF_MODEL_ID
    from custom_components.withings_local.withings_wpp.devices import BODY_COMP

    from .conftest import body_comp_info

    entry = MockConfigEntry(
        domain=DOMAIN, title="Body Comp",
        data={"address": ADDRESS, CONF_KL: TEST_KL, CONF_MODEL_ID: BODY_COMP_MODEL_ID},
    )
    entry.add_to_hass(hass)
    coordinator = WithingsScaleCoordinator(hass, entry)
    client = MagicMock(disconnect=AsyncMock())
    result = SyncResult(True, True, 2, 1311, [MeasureGroup(datetime(2026, 1, 2, tzinfo=UTC), [ALICE], 0, 0, [Measure(1, 70.0)])])
    with (
        patch("custom_components.withings_local.coordinator.establish_connection", AsyncMock(return_value=client)),
        patch("custom_components.withings_local.coordinator.WppSession") as session,
        patch("custom_components.withings_local.coordinator.read_measurements", AsyncMock(return_value=result)),
    ):
        data = await coordinator._async_sync(body_comp_info())  # noqa: SLF001
    assert session.call_args.kwargs["profile"] is BODY_COMP
    assert data.users[ALICE].values == {"weight": 70.0}
