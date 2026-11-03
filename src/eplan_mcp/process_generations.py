"""Fresh x64 kernel process generations; no process/job adoption or control.

SystemProcessInformation (class 5), Windows 7+ x64 layout: CreateTime at 32,
UniqueProcessId at 80, thread array at 256 (80 bytes per thread). See Microsoft's
NtQuerySystemInformation documentation and System Informer's phnt/ntexapi.h.
All times remain exact 100 ns FILETIME integers, never datetime/float values.
"""

from __future__ import annotations

import ctypes
import ntpath
import os
import platform
import re
import struct

from .coordination import ResourceBusy

MAX_BYTES = 16 * 1024**2
MAX_ATTEMPTS = 6
MAX_PROCESSES = 65536
HEADER_BYTES = 256
THREAD_BYTES = 80
LENGTH_MISMATCH = 0xC0000004


def parse_snapshot(data, base, self_pid, self_created):
    """Validate the COMPLETE successful buffer before returning any generation."""
    if not isinstance(data, bytes) or not HEADER_BYTES <= len(data) <= MAX_BYTES:
        raise ValueError("Invalid process snapshot length")
    if type(base) is not int or base <= 0 or base + len(data) >= 2**64:
        raise ValueError("Invalid process snapshot address")
    if type(self_pid) is not int or self_pid < 5 or type(self_created) is not int or self_created <= 0:
        raise ValueError("Unknown snapshot caller generation")
    generations, offset = {}, 0
    while True:
        if len(generations) >= MAX_PROCESSES or offset + HEADER_BYTES > len(data):
            raise ValueError("Incomplete or excessive process snapshot")
        following, threads = struct.unpack_from("<II", data, offset)
        end = offset + following if following else len(data)
        minimum = HEADER_BYTES + threads * THREAD_BYTES
        if (following and following % 8) or end > len(data) or end - offset < minimum:
            raise ValueError("Invalid process record/thread bounds")
        created = struct.unpack_from("<q", data, offset + 32)[0]
        pid = struct.unpack_from("<Q", data, offset + 80)[0]
        length, maximum = struct.unpack_from("<HH", data, offset + 56)
        pointer = struct.unpack_from("<Q", data, offset + 64)[0]
        if length % 2 or maximum % 2 or length > maximum:
            raise ValueError("Invalid process image length")
        if maximum and not base + offset + minimum <= pointer <= base + end - maximum:
            raise ValueError("Invalid process image bounds")
        if not maximum and (length or pointer):
            raise ValueError("Ambiguous empty process image")
        if pid > 2**32 - 1 or pid in generations or created < 0 or (pid != 0 and created == 0):
            raise ValueError("Invalid/duplicate process generation")
        generations[pid] = created
        if not following:
            break
        offset = end
    if 0 not in generations or 4 not in generations or generations.get(self_pid) != self_created:
        raise ValueError("Incomplete snapshot or caller generation mismatch")
    return generations


def complete_snapshot(query, self_pid, self_created):
    """Finite allocation/retry budget. Failed/partial responses never classify PID absence."""
    size = 256 * 1024
    for _ in range(MAX_ATTEMPTS):
        status, returned, data, base = query(size)
        if type(status) is not int or type(returned) is not int or not 0 < returned <= MAX_BYTES:
            raise ValueError("Unknown process snapshot status/length")
        status &= 0xFFFFFFFF
        if status == LENGTH_MISMATCH:
            size = max(size * 2, returned)
            if size > MAX_BYTES:
                break
            continue
        if status != 0 or returned > size or not isinstance(data, bytes) or len(data) != returned:
            raise ValueError("Unavailable or partial process snapshot")
        return parse_snapshot(data, base, self_pid, self_created)
    raise ValueError("Process snapshot query budget exhausted")


def system_generations():
    """New uncached syscall buffer on every invocation, including each proposed owner."""
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8 or platform.machine().lower() != "amd64":
        raise ValueError("Process generation snapshot requires Windows x64")
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.GetProcessTimes.argtypes = [w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4)]
    kernel.GetProcessTimes.restype = w.BOOL
    times = [w.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(kernel.GetCurrentProcess(), *(ctypes.byref(t) for t in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [w.ULONG, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]
    query.restype = ctypes.c_int32

    def native(size):
        buffer = ctypes.create_string_buffer(size)
        returned = w.ULONG()
        status = query(5, buffer, size, ctypes.byref(returned))
        data = buffer.raw[: returned.value] if status == 0 and returned.value <= size else b""
        return status, returned.value, data, ctypes.addressof(buffer)

    return complete_snapshot(native, os.getpid(), created)


def original_generation_present(identity, host_id, *, _snapshot=None):
    """Only a validated same-host generation can be classified as departed."""
    try:
        if (
            not isinstance(identity, dict)
            or not isinstance(host_id, str)
            or not re.fullmatch(r"[a-f0-9]{64}", host_id)
            or identity.get("host_id") != host_id
            or type(identity.get("pid")) is not int
            or not 5 <= identity["pid"] <= 2**32 - 1
            or not isinstance(identity.get("created"), str)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", identity["created"])
            or not 0 < int(identity["created"]) < 2**63
            or not isinstance(identity.get("executable"), str)
            or "\0" in identity["executable"]
            or not ntpath.isabs(identity["executable"])
        ):
            raise ValueError("Unknown original process identity")
        # No persistent cache, process open, journal mutation or ownership inference.
        generations = (_snapshot or system_generations)()
        return generations.get(identity["pid"]) == int(identity["created"])
    except (OSError, ValueError, KeyError, TypeError, struct.error) as error:
        raise ResourceBusy("Unknown original metadata generation; admission refused") from error
