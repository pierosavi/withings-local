"""Link-layer verification for challenge-free WBS06 sessions, without Bluetooth hardware."""

import struct
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.withings_local import classic_link
from custom_components.withings_local.classic_link import bonded_link_verified, link_matches_socket

ADDRESS = "00:11:22:33:44:55"  # synthetic
PATH = "/org/bluez/hci1/dev_00_11_22_33_44_55"
WIRE = bytes.fromhex(ADDRESS.replace(":", ""))[::-1]
HANDLE = 0x0042
SECURE = classic_link.HCI_LM_AUTH | classic_link.HCI_LM_ENCRYPT


def rfcomm_socket(peer: str = ADDRESS, handle: int = HANDLE) -> MagicMock:
    sock = MagicMock()
    sock.getpeername.return_value = (peer, 5)
    sock.getsockopt.return_value = struct.pack("=H3sx", handle, b"\x00\x00\x00")
    return sock


def link(handle=HANDLE, address=WIRE, kind=1, outgoing=0, mode=SECURE):
    return patch.object(classic_link, "_link_info", return_value=(handle, address, kind, outgoing, mode))


def test_secure_incoming_link_on_the_socket_matches() -> None:
    with link() as info:
        assert link_matches_socket(rfcomm_socket(), 1, ADDRESS)
    info.assert_called_once_with(1, WIRE)


@pytest.mark.parametrize("changes", [
    {"mode": classic_link.HCI_LM_AUTH},  # authenticated but not encrypted
    {"mode": classic_link.HCI_LM_ENCRYPT},
    {"mode": 0},
    {"outgoing": 1},  # we never connect to the scale over Classic
    {"handle": HANDLE + 1},  # some other link, not this socket's
    {"kind": 2},  # SCO
    {"address": b"\x00" * 6},
])
def test_any_mismatch_fails(changes) -> None:
    with link(**changes):
        assert not link_matches_socket(rfcomm_socket(), 1, ADDRESS)


def test_socket_from_another_peer_fails_before_any_ioctl() -> None:
    with link() as info:
        assert not link_matches_socket(rfcomm_socket(peer="66:77:88:99:AA:BB"), 1, ADDRESS)
    info.assert_not_called()


def test_link_info_packs_the_kernel_request() -> None:
    raw = MagicMock()
    raw.__enter__.return_value = raw

    def fill(_sock, request_code, buffer, mutate):
        assert request_code == classic_link.HCIGETCONNINFO and mutate
        assert bytes(buffer[:8]) == WIRE + b"\x01\x00"
        struct.pack_into("=H6sBBHI", buffer, 8, HANDLE, WIRE, 1, 0, 1, SECURE)

    with (
        # Linux constants, so the test also runs where Python lacks Bluetooth sockets.
        patch.object(classic_link.socket, "AF_BLUETOOTH", 31, create=True),
        patch.object(classic_link.socket, "BTPROTO_HCI", 1, create=True),
        patch.object(classic_link.socket, "socket", return_value=raw) as make,
        patch.object(classic_link.fcntl, "ioctl", side_effect=fill),
    ):
        assert classic_link._link_info(1, WIRE) == (HANDLE, WIRE, 1, 0, SECURE)  # noqa: SLF001
    make.assert_called_once_with(31, classic_link.socket.SOCK_RAW, 1)
    raw.bind.assert_called_once_with((1, 0))


async def test_verified_needs_bond_and_secure_link() -> None:
    bonded = AsyncMock(return_value=True)
    with patch.object(classic_link.ClassicPairingSession, "bonded", bonded), link():
        assert await bonded_link_verified(rfcomm_socket(), PATH)


async def test_unbonded_scale_is_not_verified(caplog) -> None:
    bonded = AsyncMock(return_value=False)
    with patch.object(classic_link.ClassicPairingSession, "bonded", bonded), link() as info:
        assert not await bonded_link_verified(rfcomm_socket(), PATH)
    info.assert_not_called()
    assert "no stored Classic bond" in caplog.text
    assert ADDRESS not in caplog.text


async def test_insecure_link_is_not_verified(caplog) -> None:
    bonded = AsyncMock(return_value=True)
    with patch.object(classic_link.ClassicPairingSession, "bonded", bonded), link(mode=0):
        assert not await bonded_link_verified(rfcomm_socket(), PATH)
    assert "not authenticated and encrypted" in caplog.text


async def test_errors_mean_not_verified(caplog) -> None:
    bonded = AsyncMock(side_effect=OSError("no bus"))
    with patch.object(classic_link.ClassicPairingSession, "bonded", bonded):
        assert not await bonded_link_verified(rfcomm_socket(), PATH)
    assert "OSError" in caplog.text


async def test_bad_device_path_is_not_verified() -> None:
    assert not await bonded_link_verified(rfcomm_socket(), "/org/bluez/hci0")
