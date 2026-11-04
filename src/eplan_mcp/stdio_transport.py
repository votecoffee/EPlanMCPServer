"""App-owned SDK 2.3 stdio loops with request-scoped frame references.

Descriptor claims and restoration remain owned by the pinned SDK. Keep this
adapter narrow: no global patching and no changes to framing or stream ownership.
"""

import sys
from contextlib import asynccontextmanager

import anyio
import anyio.lowlevel
import mcp_types as types
from mcp.server import stdio as sdk_stdio
from mcp.shared._context_streams import create_context_streams
from mcp.shared.message import SessionMessage
from universal_tools.extensions import ExtensionServer


async def _deliver_line(line, writer):
    try:
        message = types.jsonrpc_message_adapter.validate_json(line, by_name=False)
    except Exception as error:
        await writer.send(error)
        return
    await writer.send(SessionMessage(message))


async def _write_message(message, stdout):
    serialized = message.message.model_dump_json(by_alias=True, exclude_unset=True)
    await stdout.write(serialized + "\n")
    await stdout.flush()


@asynccontextmanager
async def stdio_server(stdin=None, stdout=None):
    restore_stdin = restore_stdout = None
    try:
        if not stdin:
            buffer, restore_stdin = sdk_stdio._claim_fd(0, sys.stdin, "rb", sdk_stdio._open_stdin_diversion)
            stdin = anyio.wrap_file(sdk_stdio._UnownedTextWrapper(buffer, encoding="utf-8", errors="replace"))
        if not stdout:
            buffer, restore_stdout = sdk_stdio._claim_fd(
                1, sys.stdout, "wb", sdk_stdio._open_stdout_diversion
            )
            stdout = anyio.wrap_file(sdk_stdio._UnownedTextWrapper(buffer, encoding="utf-8"))

        reader_writer, reader = create_context_streams[SessionMessage | Exception](0)
        writer, writer_reader = create_context_streams[SessionMessage](0)

        async def stdin_reader():
            try:
                async with reader_writer:
                    while True:
                        line = await stdin.readline()
                        try:
                            if not line:
                                break
                            await _deliver_line(line, reader_writer)
                        finally:
                            del line
            except anyio.ClosedResourceError:
                await anyio.lowlevel.checkpoint()

        async def stdout_writer():
            try:
                async with writer_reader:
                    async for message in writer_reader:
                        try:
                            await _write_message(message, stdout)
                        finally:
                            # Serialization does not use the sender's context.
                            # Input contexts remain intact for SDK dispatch.
                            writer_reader.last_context = None
                            del message
            except anyio.ClosedResourceError:
                await anyio.lowlevel.checkpoint()

        async with anyio.create_task_group() as group:
            group.start_soon(stdin_reader)
            group.start_soon(stdout_writer)
            yield reader, writer
    finally:
        if restore_stdout is not None:
            restore_stdout()
        if restore_stdin is not None:
            restore_stdin()


class StdioExtensionServer(ExtensionServer):
    async def run_stdio_async(self):
        async with stdio_server() as (reader, writer):
            await self._lowlevel_server.run(
                reader, writer, self._lowlevel_server.create_initialization_options()
            )
