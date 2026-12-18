"""Verify that an incoming WBS06 RFCOMM socket rides a bonded, encrypted Classic link.

Stock WBS06 firmware (seen on v1181) answers PROBE over Classic without the
WPP challenge, so the application layer cannot prove the scale knows kl.
The Bluetooth layer can: a stored BR/EDR bond plus an authenticated and
encrypted ACL link means the peer holds the link key exchanged when the user
paired the scale in setup mode. Anyone merely copying the scale's address
cannot produce that link.

Every check is read-only: one BlueZ property read and one HCIGETCONNINFO
ioctl. Nothing is sent to the controller or the scale.
"""

from __future__ import annotations

import fcntl
import logging
import socket
import struct

from .classic_pairing import BLUEZ_PATH, ClassicPairingSession

_LOGGER = logging.getLogger(__name__)

HCIGETCONNINFO = 0x800448D5  # _IOR('H', 213, int)
SOL_RFCOMM = 18
RFCOMM_CONNINFO = 2
ACL_LINK = 1
HCI_LM_AUTH = 0x02
HCI_LM_ENCRYPT = 0x04
# struct hci_conn_info_req is 8 bytes (bdaddr, type, padding); hci_conn_info follows.
_CONN_INFO_REQ = struct.Struct("=6sBx")
_CONN_INFO = struct.Struct("=H6sBBHI")


def _link_info(adapter: int, address: bytes) -> tuple[int, bytes, int, int, int]:
    """(handle, address, type, outgoing, link mode) of the ACL link to `address`."""
    request = bytearray(_CONN_INFO_REQ.pack(address, ACL_LINK) + bytes(_CONN_INFO.size))
    with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI) as raw:
        raw.bind((adapter, 0))
        fcntl.ioctl(raw, HCIGETCONNINFO, request, True)
    handle, actual, kind, outgoing, _state, mode = _CONN_INFO.unpack_from(request, _CONN_INFO_REQ.size)
    return handle, actual, kind, outgoing, mode


def link_matches_socket(sock: socket.socket, adapter: int, address: str) -> bool:
    """The socket's own ACL link is incoming, authenticated and encrypted, to `address`."""
    peer, _channel = sock.getpeername()
    if peer.upper() != address:
        return False
    wire = bytes.fromhex(address.replace(":", ""))[::-1]
    (socket_handle,) = struct.unpack_from("=H", sock.getsockopt(SOL_RFCOMM, RFCOMM_CONNINFO, 6))
    handle, actual, kind, outgoing, mode = _link_info(adapter, wire)
    return (
        handle == socket_handle
        and actual == wire
        and kind == ACL_LINK
        and not outgoing
        and mode & (HCI_LM_AUTH | HCI_LM_ENCRYPT) == HCI_LM_AUTH | HCI_LM_ENCRYPT
    )


async def bonded_link_verified(sock: socket.socket, device_path: str) -> bool:
    """True only when every link-layer check passes. Logs which one failed, never addresses."""
    match = BLUEZ_PATH.fullmatch(device_path)
    if match is None:
        _LOGGER.warning("WBS06 link not verified: unexpected BlueZ device path")
        return False
    adapter = int(match.group(1))
    address = match.group(2).replace("_", ":").upper()
    try:
        if not await ClassicPairingSession(device_path).bonded():
            _LOGGER.warning("WBS06 link not verified: no stored Classic bond (pair the scale again)")
            return False
        if not link_matches_socket(sock, adapter, address):
            _LOGGER.warning("WBS06 link not verified: Classic link is not authenticated and encrypted")
            return False
    except Exception as err:  # noqa: BLE001 - any failure means "not verified"
        _LOGGER.warning("WBS06 link not verified: %s", type(err).__name__)
        return False
    return True
