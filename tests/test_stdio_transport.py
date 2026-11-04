import asyncio
import contextvars
import gc
import io
import os
import queue
import weakref

import anyio
import mcp_types as types
from mcp.server import stdio as sdk_stdio
from mcp.shared.message import SessionMessage

from eplan_mcp import stdio_transport


class FrameText(str):
    """Weak-referenceable string with ordinary wire contents."""


class InputFile:
    def __init__(self):
        self.queue = queue.Queue()
        self.last_line = None

    def readline(self):
        item = self.queue.get(timeout=5)
        result = FrameText("" if item is None else item)
        self.last_line = weakref.ref(result)
        return result


class Input:
    def __init__(self):
        self.raw = InputFile()
        self.file = anyio.wrap_file(self.raw)

    def __aiter__(self):
        # Exercise the actual pinned AnyIO async generator, including its yield.
        return self.file.__aiter__()

    async def put(self, item):
        self.raw.queue.put_nowait(item)

    async def readline(self):
        return await self.file.readline()


class Output:
    def __init__(self):
        self.flushed = asyncio.Event()
        self.bytes_written = 0

    async def write(self, value):
        self.bytes_written += len(value.encode())

    async def flush(self):
        self.flushed.set()


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)
        gc.collect()


async def idle_probe(provider):
    stdin, stdout = Input(), Output()
    async with provider(stdin, stdout) as (reader, writer):
        await stdin.put(
            '{"jsonrpc":"2.0","method":"fixture","params":{"data":"' + "x" * (2 * 1024**2) + '"}}\n'
        )
        received = await reader.receive()
        inbound = weakref.ref(received)
        raw_line = stdin.raw.last_line
        del received

        serialized = []

        class Response(types.JSONRPCResponse):
            def model_dump_json(self, **kwargs):
                value = FrameText(super().model_dump_json(**kwargs))
                serialized.append(weakref.ref(value))
                return value

        outgoing = SessionMessage(Response(jsonrpc="2.0", id=1, result={"data": "y" * (2 * 1024**2)}))

        class Payload:
            def __init__(self):
                self.data = bytearray(8 * 1024**2)

        payload = Payload()
        context_payload = weakref.ref(payload)
        variable = contextvars.ContextVar("output_fixture_payload")
        token = variable.set(payload)
        outbound = weakref.ref(outgoing)
        await writer.send(outgoing)
        variable.reset(token)
        del outgoing, payload, token
        await stdout.flushed.wait()
        await settle()
        result = {
            "inbound_released": inbound() is None,
            "outbound_released": outbound() is None,
            "raw_line_released": raw_line() is None,
            "serialized_released": bool(serialized) and serialized[0]() is None,
            "output_context_payload_released": context_payload() is None,
            "flushed_bytes": stdout.bytes_written,
        }
        # Keep stdin open during measurement; no next frame is required to release.
        await stdin.put(None)
        await writer.aclose()
    return result


def test_idle_frames_released_without_next_message():
    result = asyncio.run(asyncio.wait_for(idle_probe(stdio_transport.stdio_server), 10))
    assert result["inbound_released"] and result["outbound_released"]
    assert result["raw_line_released"] and result["serialized_released"]
    assert result["output_context_payload_released"]
    assert result["flushed_bytes"] > 2 * 1024**2


def test_malformed_frame_then_unterminated_final_frame_and_eof():
    async def run():
        stdin, stdout = Input(), Output()
        async with stdio_transport.stdio_server(stdin, stdout) as (reader, writer):
            await stdin.put("{broken\n")
            assert isinstance(await reader.receive(), Exception)
            await stdin.put('{"jsonrpc":"2.0","method":"final"}')
            assert (await reader.receive()).message.method == "final"
            await stdin.put(None)
            import anyio

            try:
                await reader.receive()
            except anyio.EndOfStream:
                pass
            else:
                raise AssertionError("Expected EOF")
            await writer.aclose()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_sdk_claims_restored_on_exit_and_second_claim_failure(monkeypatch):
    events = []
    fail_stdout = False

    def claim(fd, stream, mode, diversion):
        events.append(("claim", fd))
        if fd == 1 and fail_stdout:
            raise RuntimeError("fixture second claim failure")
        return io.BytesIO(), lambda: events.append(("restore", fd))

    monkeypatch.setattr(sdk_stdio, "_claim_fd", claim)

    async def run():
        async with stdio_transport.stdio_server() as (reader, writer):
            await writer.aclose()

    asyncio.run(asyncio.wait_for(run(), 10))
    assert events == [("claim", 0), ("claim", 1), ("restore", 1), ("restore", 0)]
    events.clear()
    fail_stdout = True
    import pytest

    with pytest.raises(RuntimeError, match="fixture second claim failure"):
        asyncio.run(run())
    assert events == [("claim", 0), ("claim", 1), ("restore", 0)]


def test_partial_os_pipe_frame_and_final_unterminated_frame():
    async def run():
        read_fd, write_fd = os.pipe()
        stdin = anyio.wrap_file(io.TextIOWrapper(os.fdopen(read_fd, "rb"), encoding="utf-8"))
        try:
            async with stdio_transport.stdio_server(stdin, Output()) as (reader, writer):
                try:
                    os.write(write_fd, b'{"jsonrpc":"2.0","method":"part')
                    receive = asyncio.create_task(reader.receive())
                    await asyncio.sleep(0.02)
                    assert not receive.done()
                    os.write(write_fd, b'ial"}\n')
                    assert (await receive).message.method == "partial"
                    os.write(write_fd, b'{"jsonrpc":"2.0","method":"last"}')
                    os.close(write_fd)
                    write_fd = None
                    assert (await reader.receive()).message.method == "last"
                finally:
                    if write_fd is not None:
                        os.close(write_fd)
                        write_fd = None
                    await writer.aclose()
        finally:
            if write_fd is not None:
                os.close(write_fd)
            await stdin.aclose()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_input_sender_context_remains_available():
    async def run():
        variable = contextvars.ContextVar("input_fixture")
        token = variable.set("handler needs this context")
        stdin = Input()
        try:
            async with stdio_transport.stdio_server(stdin, Output()) as (reader, writer):
                await stdin.put('{"jsonrpc":"2.0","method":"fixture"}\n')
                await reader.receive()
                assert reader.last_context.get(variable) == "handler needs this context"
                await stdin.put(None)
                await writer.aclose()
        finally:
            variable.reset(token)

    asyncio.run(asyncio.wait_for(run(), 10))


def test_failed_flush_releases_unused_output_context(monkeypatch):
    receivers = []
    original = stdio_transport.create_context_streams

    class Streams:
        def __class_getitem__(cls, item):
            def create(size):
                send, receive = original[item](size)
                receivers.append(receive)
                return send, receive

            return create

    monkeypatch.setattr(stdio_transport, "create_context_streams", Streams)

    async def run():
        stdin = Input()

        class BrokenOutput(Output):
            async def flush(self):
                await stdin.put(None)
                raise OSError("fixture flush failure")

        variable = contextvars.ContextVar("failed_output_fixture")
        async with stdio_transport.stdio_server(stdin, BrokenOutput()) as (_, writer):
            token = variable.set(object())
            try:
                await writer.send(SessionMessage(types.JSONRPCResponse(jsonrpc="2.0", id=1, result={})))
            finally:
                variable.reset(token)
            await asyncio.sleep(1)

    import pytest

    with pytest.raises(ExceptionGroup, match="TaskGroup"):
        asyncio.run(asyncio.wait_for(run(), 10))
    assert len(receivers) == 2
    assert receivers[1].last_context is None
