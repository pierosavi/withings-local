"""RFCOMM WPP transport tests use an in-memory stream, not Bluetooth hardware."""

import asyncio
import socket
import struct

import pytest

from withings_wpp import auth
from withings_wpp import client as wpp_client
from withings_wpp.client import RfcommWppSession, ScaleClient, ScaleDisconnected, read_measurements
from withings_wpp.codec import DEVICE_REQUEST, Message, Tlv, decode_message, pack_str
from withings_wpp.fragfsm import FragFsmReassembler, frame
from withings_wpp.messages import Cmd, Obj

MAC = "00:11:22:33:44:55"  # synthetic, never a real device identifier
KL = "test-kl-not-a-real-secret-000000"
CHALLENGE = bytes(range(16))


@pytest.fixture(autouse=True)
def disable_real_hardware_settle_delay(monkeypatch) -> None:
    monkeypatch.setattr(wpp_client, "FRAGFSM_SETTLE_SECONDS", 0)


async def test_rfcomm_accepts_fragmented_stream_reply() -> None:
    """The stream transport reuses the GATT WPP decoder and request matching."""
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.setblocking(False)
    session = RfcommWppSession(local)
    loop = asyncio.get_running_loop()
    try:
        await loop.sock_sendall(peer, b"\x01\x00")
        await session.start()
        request = asyncio.create_task(ScaleClient(session).battery())
        data = await asyncio.wait_for(loop.sock_recv(peer, 128), 1)
        assert decode_message(FragFsmReassembler().feed(data)[0]).command == Cmd.BATTERY_PERCENT
        reply = Message(Cmd.BATTERY_PERCENT, (Tlv(Obj.BATTERY_PERCENT, struct.pack(">H", 81)),)).encode()
        wrapped = frame(reply)
        await loop.sock_sendall(peer, wrapped[:2])
        await loop.sock_sendall(peer, wrapped[2:6])
        await loop.sock_sendall(peer, wrapped[6:])
        assert await asyncio.wait_for(request, 1) == 81
        assert session.sync_ok is False
    finally:
        await session.close()
        peer.close()


async def test_rfcomm_disconnect_releases_waiting_request() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.setblocking(False)
    session = RfcommWppSession(local)
    try:
        await asyncio.get_running_loop().sock_sendall(peer, b"\x01\x00")
        await session.start()
        request = asyncio.create_task(ScaleClient(session).battery())
        data = await asyncio.wait_for(asyncio.get_running_loop().sock_recv(peer, 128), 1)
        assert decode_message(FragFsmReassembler().feed(data)[0]).command == Cmd.BATTERY_PERCENT
        peer.close()
        with pytest.raises(ScaleDisconnected, match="disconnected"):
            await asyncio.wait_for(request, 1)
    finally:
        await session.close()
        peer.close()


async def test_rfcomm_session_refuses_duplicate_reader() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.setblocking(False)
    session = RfcommWppSession(local)
    try:
        await asyncio.get_running_loop().sock_sendall(peer, b"\x01\x00")
        await session.start()
        with pytest.raises(RuntimeError, match="already started"):
            await session.start()
    finally:
        await session.close()
        peer.close()


async def test_rfcomm_waits_for_fragmented_reset_before_wpp() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.setblocking(False)
    session = RfcommWppSession(local)
    loop = asyncio.get_running_loop()
    try:
        starting = asyncio.create_task(session.start())
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(loop.sock_recv(peer, 64), 0.02)
        assert not starting.done()
        await loop.sock_sendall(peer, b"\x01")
        assert not starting.done()
        await loop.sock_sendall(peer, b"\x00")
        await asyncio.wait_for(starting, 1)
        request = asyncio.create_task(ScaleClient(session).battery())
        data = await asyncio.wait_for(loop.sock_recv(peer, 64), 1)
        assert decode_message(FragFsmReassembler().feed(data)[0]).command == Cmd.BATTERY_PERCENT
        reply = Message(Cmd.BATTERY_PERCENT, (Tlv(Obj.BATTERY_PERCENT, struct.pack(">H", 87)),))
        await loop.sock_sendall(peer, frame(reply.encode()))
        assert await asyncio.wait_for(request, 1) == 87
    finally:
        await session.close()
        peer.close()


@pytest.mark.parametrize("knows_key", [True, False])
async def test_rfcomm_uses_verified_wpp_authentication_before_reading(knows_key: bool) -> None:
    """An accepted RFCOMM socket never makes measurements trusted by itself."""
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.setblocking(False)
    commands: list[int] = []

    async def scale() -> None:
        reassembler = FragFsmReassembler()
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(peer, b"\x01\x00")
        while chunk := await loop.sock_recv(peer, 4096):
            for raw in reassembler.feed(chunk):
                assert raw is not None
                req = decode_message(raw)
                commands.append(req.command)
                reply: Message | None = None
                if req.command == Cmd.PROBE:
                    assert req.find(Obj.APP_PROBE)[0].value == struct.pack(">BBI", 1, 1, 8050004)
                    assert req.find(Obj.APP_PROBE_OS_VERSION)
                    reply = Message(Cmd.PROBE_CHALLENGE, (
                        Tlv(Obj.PROBE_CHALLENGE, pack_str(MAC) + pack_str(CHALLENGE)),
                    ))
                elif req.command == Cmd.PROBE_CHALLENGE:
                    theirs = req.find(Obj.PROBE_CHALLENGE)[0].value[len(MAC) + 2 :]
                    answer = auth.answer(theirs, MAC, KL if knows_key else "wrong-key")
                    reply = Message(Cmd.PROBE, (Tlv(Obj.PROBE_CHALLENGE_RESPONSE, pack_str(answer)),))
                elif req.command == Cmd.BATTERY_PERCENT:
                    reply = Message(Cmd.BATTERY_PERCENT, (
                        Tlv(Obj.BATTERY_PERCENT, struct.pack(">H", 79)),
                    ))
                elif req.command == Cmd.CONNECT_REASON:
                    reply = Message(Cmd.CONNECT_REASON, (
                        Tlv(Obj.CONNECT_REASON, struct.pack(">H", 2)),
                    ))
                elif req.command == Cmd.STORED_MEASURE:
                    assert req.find(Obj.STORED_MEASURE_ACTION)
                    reply = Message(Cmd.STORED_MEASURE, (
                        Tlv(Obj.STORED_MEASURE_STATUS, struct.pack(">hib", 0, 0, 0)),
                    ))
                elif req.command == Cmd.DISCONNECT:
                    return
                else:
                    pytest.fail(f"unexpected WPP operation {req.command}")
                if reply is not None:
                    await loop.sock_sendall(peer, frame(reply.encode()))

    task = asyncio.create_task(scale())
    session = RfcommWppSession(local, sync_ok=False)
    try:
        result = await asyncio.wait_for(
            read_measurements(None, KL, session, app_version=8050004, authentication_timeout=1.5), 2
        )
        assert result.authenticated
        assert result.scale_verified is knows_key
        assert result.battery == (79 if knows_key else None)
        await asyncio.wait_for(task, 1)
        assert Cmd.SYNC_OK not in commands
        assert Cmd.DISCONNECT in commands
        assert session.rx_bytes > 0
        assert session.tx_bytes > 0
        assert session.rx_chunks > 0
        if not knows_key:
            assert Cmd.STORED_MEASURE not in commands
            assert Cmd.BATTERY_PERCENT not in commands
    finally:
        await session.close()
        peer.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _meta(uid: int, user: int, t: int) -> bytes:
    return struct.pack(">IBBI", uid, 1, 1, user) + struct.pack(">BI", 0, t)


def _weight(kg_x100: int) -> bytes:
    return struct.pack(">iHh", kg_x100, 1, -2)


# Synthetic identity with the v1181 object layout: PROBE_REPLY plus FACTORY_STATE, no challenge.
PLAIN_PROBE = Message(Cmd.PROBE, (
    Tlv(Obj.PROBE_REPLY, (
        struct.pack(">HH", 1, 7) + pack_str("Body") + pack_str(MAC) + pack_str("")
        + struct.pack(">I", 0xFFFFFF) + pack_str("") + struct.pack(">III", 4, 1181, 0xFFFFFF)
    )),
    Tlv(Obj.FACTORY_STATE, b"\x00"),
))


async def _challenge_free_scale(
    peer: socket.socket, commands: list[int], *, reason: int, request_sync_ok: bool
) -> None:
    """A stock-v1181 WBS06 as captured: no challenge, then plain reads. Two users stored."""
    reassembler = FragFsmReassembler()
    loop = asyncio.get_running_loop()
    await loop.sock_sendall(peer, b"\x01\x00")
    device_ack = frame(Message(Cmd.SYNC_OK | DEVICE_REQUEST).encode())
    while chunk := await loop.sock_recv(peer, 4096):
        for raw in reassembler.feed(chunk):
            req = decode_message(raw)
            commands.append(req.command)
            if req.command == Cmd.PROBE:
                reply = PLAIN_PROBE
            elif req.command == Cmd.CONNECT_REASON:
                reply = Message(Cmd.CONNECT_REASON, (Tlv(Obj.CONNECT_REASON, struct.pack(">H", reason)),))
            elif req.command == Cmd.BATTERY_PERCENT:
                reply = Message(Cmd.BATTERY_PERCENT, (Tlv(Obj.BATTERY_PERCENT, struct.pack(">H", 64)),))
            elif req.command == Cmd.STORED_MEASURE:
                action = req.find(Obj.STORED_MEASURE_ACTION)[0].value[0]
                if action == 0:
                    reply = Message(Cmd.STORED_MEASURE, (
                        Tlv(Obj.STORED_MEASURE_STATUS, struct.pack(">hib", 2, 1_700_000_000, 0)),
                    ))
                else:
                    assert action == 1, "only GET_STATE and GET_ALL may be sent"
                    reply = Message(Cmd.STORED_MEASURE, (
                        Tlv(Obj.STORED_MEASURE_META, _meta(1, 1001, 1_700_000_000)),
                        Tlv(Obj.STORED_MEASURE_DATA, _weight(7012)),
                        Tlv(Obj.STORED_MEASURE_META, _meta(2, 1002, 1_700_000_300)),
                        Tlv(Obj.STORED_MEASURE_DATA, _weight(5845)),
                        Tlv(Obj.NULL, b""),
                    ))
            elif req.command == Cmd.ERROR | DEVICE_REQUEST:
                continue
            elif req.command == Cmd.DISCONNECT:
                return
            else:
                pytest.fail(f"unexpected WPP operation {req.command}")
            wire = frame(reply.encode())
            if request_sync_ok and req.command in (Cmd.PROBE, Cmd.CONNECT_REASON):
                wire += device_ack
            await loop.sock_sendall(peer, wire)


async def _run_challenge_free(trusted: bool | None, *, reason: int = 2, request_sync_ok: bool = False):
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.setblocking(False)
    commands: list[int] = []
    checks: list[bool] = []

    async def trusted_link() -> bool:
        checks.append(True)
        return bool(trusted)

    task = asyncio.create_task(_challenge_free_scale(
        peer, commands, reason=reason, request_sync_ok=request_sync_ok
    ))
    session = RfcommWppSession(local, sync_ok=True)  # the trusted path must not send it anyway
    try:
        result = await asyncio.wait_for(read_measurements(
            None, KL, session, app_version=8050004, authentication_timeout=1,
            trusted_link=None if trusted is None else trusted_link,
        ), 2)
        if trusted is not None:
            await asyncio.wait_for(task, 1)
        return result, commands, checks
    finally:
        await session.close()
        peer.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_challenge_free_session_reads_both_users_over_trusted_link() -> None:
    result, commands, checks = await _run_challenge_free(True, request_sync_ok=True)
    assert checks == [True]
    assert result.link_verified and result.trusted
    assert not result.authenticated and not result.scale_verified
    assert result.connect_reason == 2
    assert result.firmware == 1181
    assert result.battery == 64
    assert {g.user_id: g.value("weight") for g in result.groups} == {1001: 70.12, 1002: 58.45}
    assert all(command & ~DEVICE_REQUEST != Cmd.SYNC_OK for command in commands)
    assert commands.count(Cmd.ERROR | DEVICE_REQUEST) == 2
    assert commands[-1] == Cmd.DISCONNECT
    # Nothing is read before the link is trusted and the session is known to be a weigh-in.
    assert commands.index(Cmd.CONNECT_REASON) < commands.index(Cmd.STORED_MEASURE)
    assert commands.index(Cmd.CONNECT_REASON) < commands.index(Cmd.BATTERY_PERCENT)


async def test_challenge_free_session_on_untrusted_link_reads_nothing() -> None:
    result, commands, checks = await _run_challenge_free(False)
    assert checks == [True]
    assert not result.trusted
    assert result.groups == []
    assert commands == [Cmd.PROBE, Cmd.DISCONNECT]


async def test_challenge_free_session_that_is_not_a_weigh_in_reads_nothing() -> None:
    result, commands, _ = await _run_challenge_free(True, reason=1)
    assert not result.trusted
    assert result.connect_reason == 1
    assert commands == [Cmd.PROBE, Cmd.CONNECT_REASON, Cmd.DISCONNECT]


async def test_challenge_free_session_without_link_check_keeps_old_behaviour() -> None:
    result, commands, _ = await _run_challenge_free(None)
    assert not result.trusted
    assert result.groups == []
    assert commands == [Cmd.PROBE]


async def test_challenge_path_never_consults_link_check() -> None:
    """A scale that does send the challenge must still pass it; the bond cannot replace it."""
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.setblocking(False)

    async def scale() -> None:
        reassembler = FragFsmReassembler()
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(peer, b"\x01\x00")
        while chunk := await loop.sock_recv(peer, 4096):
            for raw in reassembler.feed(chunk):
                req = decode_message(raw)
                if req.command == Cmd.PROBE:
                    reply = Message(Cmd.PROBE_CHALLENGE, (
                        Tlv(Obj.PROBE_CHALLENGE, pack_str(MAC) + pack_str(CHALLENGE)),
                    ))
                elif req.command == Cmd.PROBE_CHALLENGE:
                    theirs = req.find(Obj.PROBE_CHALLENGE)[0].value[len(MAC) + 2 :]
                    answer = auth.answer(theirs, MAC, "wrong-key")
                    reply = Message(Cmd.PROBE, (Tlv(Obj.PROBE_CHALLENGE_RESPONSE, pack_str(answer)),))
                elif req.command == Cmd.DISCONNECT:
                    return
                else:
                    pytest.fail(f"unexpected WPP operation {req.command}")
                await loop.sock_sendall(peer, frame(reply.encode()))

    async def trusted_link() -> bool:
        pytest.fail("link check consulted on the challenge path")

    task = asyncio.create_task(scale())
    session = RfcommWppSession(local, sync_ok=False)
    try:
        result = await asyncio.wait_for(read_measurements(
            None, KL, session, app_version=8050004, authentication_timeout=1, trusted_link=trusted_link,
        ), 2)
        assert result.authenticated and not result.scale_verified
        assert not result.trusted
    finally:
        await session.close()
        peer.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
