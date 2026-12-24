"""Retain one ordinary theme in verified Edge builds (Windows x64)."""
import argparse
import bisect
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import struct
import sys
import time
import traceback

@dataclass(frozen=True)
class EdgeBuild:
    sha256: str
    collector_rva: int
    call_rva: int
    uninstall_rva: int
    collector_prefix: bytes
    legacy_notification: tuple[int, bytes] | None = None


class UnsupportedBuildError(RuntimeError):
    """Raised when an Edge DLL fails verification and must not be patched."""


BUILDS = {
    '139.0.3405.111': EdgeBuild(
        '3e9aa6cff358d7c6dd954b7a86b54ebe7c5ea08b63acecb373f88418d63687ba',
        0x3ECEFF0, 0x3ECF210, 0x6D5BCF0,
        bytes.fromhex('4157415641554154565755534881ecb8000000'),
        (0x9FEE9C0, bytes.fromhex('41565657534883ec68')),
    ),
    '144.0.3719.128': EdgeBuild(
        '95c4f19f35925d9ff2a3cde7496f91eda63cefe9ab1b90e04408ec7690e9de63',
        0x3CFB576, 0x3CFB60A, 0x736A608,
        bytes.fromhex('488b8c24a80000004831e1e8aacc5aff'),
    ),
    '156.0.4314.84': EdgeBuild(
        '165bf73ec52fde3e1127f982d89aef52c908b446c4dfae7881a5ea8cb5d7fa2f',
        0x42AA007, 0x42AA03E, 0x7F6BA40,
        bytes.fromhex('488b8c24c80000004831e1e8d9a14dff'),
    ),
    '157.0.4341.60': EdgeBuild(
        'e4c51cda4e2bc9f3896f23b14bc35166941d6c4e799428c76d64a7d55163d09d',
        0x42D197D, 0x42D19B4, 0x807F010,
        bytes.fromhex('488b8c24c80000004831e1e8b3e34eff'),
    ),
}

UNINSTALL_TYPE_MARKER = b'Extensions.UninstallType\x00'
ORPHANED_THEME_REASON_MOV = b'\x41\xb8\x07\x00\x00\x00'
RIP_LEA_RE = re.compile(rb'[\x48\x4c]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d]....', re.S)
RDX_SETUP_RE = re.compile(rb'(?:\x48\x89[\xc2\xca\xd2\xda\xe2\xea\xf2\xfa]|\x4c\x89[\xc2\xca\xd2\xda\xe2\xea\xf2\xfa]|\x48\x8d[\x10-\x17\x50-\x57\x90-\x97])', re.S)
ZERO_R9_RE = re.compile(rb'(?:\x45[\x31\x33]\xc9|\x41\xb9\x00\x00\x00\x00)', re.S)
STRING_STRIDE_RE = re.compile(rb'[\x48\x49]\x83[\xc0-\xc7]\x18', re.S)

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / '.native-host' / 'retention.json'
DEFAULT_EXE = Path(os.environ['ProgramFiles(x86)']) / 'Microsoft/Edge/Application/msedge.exe'
DEFAULT_PROFILE = Path(os.environ['LOCALAPPDATA']) / 'Microsoft/Edge/User Data'
k = c.WinDLL('kernel32', use_last_error=True)
nt = c.WinDLL('ntdll')
shell = c.WinDLL('shell32', use_last_error=True)


def api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


open_process = api(k, 'OpenProcess', w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
close = api(k, 'CloseHandle', w.BOOL, w.HANDLE)
snapshot = api(k, 'CreateToolhelp32Snapshot', w.HANDLE, w.DWORD, w.DWORD)
image_name = api(k, 'QueryFullProcessImageNameW', w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD))
read_process = api(k, 'ReadProcessMemory', w.BOOL, w.HANDLE, c.c_void_p, c.c_void_p, c.c_size_t, c.POINTER(c.c_size_t))
write_process = api(k, 'WriteProcessMemory', w.BOOL, w.HANDLE, c.c_void_p, c.c_void_p, c.c_size_t, c.POINTER(c.c_size_t))
protect = api(k, 'VirtualProtectEx', w.BOOL, w.HANDLE, c.c_void_p, c.c_size_t, w.DWORD, c.POINTER(w.DWORD))
allocate = api(k, 'VirtualAllocEx', c.c_void_p, w.HANDLE, c.c_void_p, c.c_size_t, w.DWORD, w.DWORD)
free = api(k, 'VirtualFreeEx', w.BOOL, w.HANDLE, c.c_void_p, c.c_size_t, w.DWORD)
flush = api(k, 'FlushInstructionCache', w.BOOL, w.HANDLE, c.c_void_p, c.c_size_t)
query_info = api(nt, 'NtQueryInformationProcess', c.c_long, w.HANDLE, w.ULONG, c.c_void_p, w.ULONG, c.POINTER(w.ULONG))
get_times = api(k, 'GetProcessTimes', w.BOOL, w.HANDLE, c.POINTER(w.FILETIME), c.POINTER(w.FILETIME), c.POINTER(w.FILETIME), c.POINTER(w.FILETIME))
open_thread = api(k, 'OpenThread', w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
suspend = api(k, 'SuspendThread', w.DWORD, w.HANDLE)
resume = api(k, 'ResumeThread', w.DWORD, w.HANDLE)
thread_context = api(k, 'GetThreadContext', w.BOOL, w.HANDLE, c.c_void_p)
create_event = api(k, 'CreateEventW', w.HANDLE, c.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR)
open_event = api(k, 'OpenEventW', w.HANDLE, w.DWORD, w.BOOL, w.LPCWSTR)
set_event = api(k, 'SetEvent', w.BOOL, w.HANDLE)
wait = api(k, 'WaitForSingleObject', w.DWORD, w.HANDLE, w.DWORD)
wait_multiple = api(k, 'WaitForMultipleObjects', w.DWORD, w.DWORD, c.POINTER(w.HANDLE), w.BOOL, w.DWORD)
split_command = api(shell, 'CommandLineToArgvW', c.POINTER(w.LPWSTR), w.LPCWSTR, c.POINTER(c.c_int))
local_free = api(k, 'LocalFree', c.c_void_p, c.c_void_p)


class ProcessEntry(c.Structure):
    _fields_ = [('size', w.DWORD), ('usage', w.DWORD), ('pid', w.DWORD),
                ('heap', c.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
                ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD), ('name', w.WCHAR * 260)]


class ModuleEntry(c.Structure):
    _fields_ = [('size', w.DWORD), ('module', w.DWORD), ('pid', w.DWORD),
                ('global_usage', w.DWORD), ('usage', w.DWORD), ('base', c.c_void_p),
                ('module_size', w.DWORD), ('handle', w.HMODULE), ('name', w.WCHAR * 256), ('path', w.WCHAR * 260)]


class ThreadEntry(c.Structure):
    _fields_ = [('size', w.DWORD), ('usage', w.DWORD), ('tid', w.DWORD), ('pid', w.DWORD),
                ('priority', w.LONG), ('delta', w.LONG), ('flags', w.DWORD)]


class UnicodeString(c.Structure):
    _fields_ = [('length', w.USHORT), ('maximum', w.USHORT), ('buffer', c.c_void_p)]


for prefix, typ in [('Process32', ProcessEntry), ('Module32', ModuleEntry)]:
    for suffix in ['FirstW', 'NextW']:
        api(k, prefix + suffix, w.BOOL, w.HANDLE, c.POINTER(typ))
for suffix in ['First', 'Next']:
    api(k, 'Thread32' + suffix, w.BOOL, w.HANDLE, c.POINTER(ThreadEntry))


def require(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


@contextmanager
def handle(value):
    if not value or value == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        yield value
    finally:
        close(value)


def entries(flag, pid, typ, first, next_fn):
    # The loader may change its DLL list while Edge is starting.
    for attempt in range(5):
        candidate = snapshot(flag, pid)
        if candidate != c.c_void_p(-1).value or c.get_last_error() != 24 or attempt == 4:
            break
        time.sleep(0.025)
    with handle(candidate) as h:
        item = typ()
        item.size = c.sizeof(item)
        more = first(h, c.byref(item))
        while more:
            yield item
            more = next_fn(h, c.byref(item))


def edge_processes():
    return {x.pid: x.parent for x in entries(2, 0, ProcessEntry, k.Process32FirstW, k.Process32NextW)
            if x.name.lower() == 'msedge.exe'}


def edge_pids():
    return list(edge_processes())


def command_line(h):
    size = w.ULONG()
    query_info(h, 60, None, 0, c.byref(size))
    buf = c.create_string_buffer(size.value)
    status = query_info(h, 60, buf, len(buf), c.byref(size))
    if status:
        raise RuntimeError(f'Cannot read process command line: {status & 0xffffffff:#x}')
    value = UnicodeString.from_buffer(buf)
    return c.wstring_at(value.buffer, value.length // 2)


def process_identity(h, profile, executable=DEFAULT_EXE):
    text = c.create_unicode_buffer(32768)
    length = w.DWORD(len(text))
    require(image_name(h, 0, text, c.byref(length)))
    expected = executable
    if Path(text.value).resolve() != expected.resolve():
        return None
    cmd = command_line(h)
    count = c.c_int()
    argv = split_command(cmd, c.byref(count))
    require(argv)
    try:
        args = [argv[i] for i in range(count.value)]
    finally:
        local_free(argv)
    if any(x.startswith('--type=') for x in args):
        return None
    explicit = next((x.split('=', 1)[1] for x in args if x.startswith('--user-data-dir=')), None)
    if not explicit and expected != DEFAULT_EXE:
        return None
    actual = Path(explicit) if explicit else DEFAULT_PROFILE
    if actual.resolve() != profile.resolve():
        return None
    times = [w.FILETIME() for _ in range(4)]
    require(get_times(h, *(c.byref(x) for x in times)))
    stamp = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    return expected, stamp


def read(h, address, size):
    buf, done = c.create_string_buffer(size), c.c_size_t()
    require(read_process(h, address, buf, size, c.byref(done)))
    if done.value != size:
        raise RuntimeError('Incomplete process memory read.')
    return buf.raw


def write(h, address, data):
    buf, done = c.create_string_buffer(data), c.c_size_t()
    require(write_process(h, address, buf, len(data), c.byref(done)))
    if done.value != len(data) or read(h, address, len(data)) != data:
        raise RuntimeError('Process memory write verification failed.')


def build_stub(theme_id, uninstall_address):
    if not re.fullmatch('[a-p]{32}', theme_id):
        raise ValueError('Expected a 32-character extension identity.')
    stub, branches = bytearray(), []

    def branch(opcode):
        stub.extend([opcode, 0])
        branches.append(len(stub) - 1)

    # libc++ string: a 32-character extension ID uses the long representation.
    stub.extend(bytes.fromhex('807a1700'))
    branch(0x79)
    stub.extend(bytes.fromhex('48837a0820'))
    branch(0x75)
    stub.extend(bytes.fromhex('488b02'))
    for offset in range(0, 32, 8):
        stub.extend(bytes.fromhex('49ba') + theme_id[offset:offset + 8].encode('ascii'))
        stub.extend(bytes.fromhex('4c3910') if offset == 0 else bytes.fromhex('4c3950') + bytes([offset]))
        branch(0x75)
    stub.extend(bytes.fromhex('31c0c3'))
    fallback = len(stub)
    stub.extend(bytes.fromhex('48b8') + struct.pack('<Q', uninstall_address) + bytes.fromhex('ffe0'))
    for at in branches:
        stub[at] = fallback - at - 1
    return bytes(stub)


def _parse_pe64(mm):
    size = len(mm)
    if size < 0x100 or mm[:2] != b'MZ':
        return None
    pe = struct.unpack_from('<I', mm, 0x3c)[0]
    if pe + 24 + 160 > size or mm[pe:pe + 4] != b'PE\x00\x00':
        return None
    machine, num_sections = struct.unpack_from('<HH', mm, pe + 4)
    optional_size = struct.unpack_from('<H', mm, pe + 20)[0]
    if machine != 0x8664 or optional_size < 144 or pe + 24 + optional_size + num_sections * 40 > size:
        return None
    if struct.unpack_from('<H', mm, pe + 24)[0] != 0x20b:
        return None
    num_dirs = struct.unpack_from('<I', mm, pe + 24 + 108)[0]
    if num_dirs <= 3:
        return None
    exc_rva, exc_size = struct.unpack_from('<II', mm, pe + 24 + 112 + 3 * 8)
    sections = []
    sec_off = pe + 24 + optional_size
    for index in range(num_sections):
        header = mm[sec_off + index * 40:sec_off + (index + 1) * 40]
        name = header[:8].rstrip(b'\x00').decode('latin1')
        virtual_size, virtual_addr, raw_size, raw_offset = struct.unpack_from('<IIII', header, 8)
        if raw_offset + raw_size <= size:
            sections.append((name, virtual_addr, virtual_size, raw_offset, raw_size))
    return sections, exc_rva, exc_size


def discover_edge_build(dll, digest):
    """Locate the orphaned-theme UninstallExtension call in an x64 Edge DLL via strict unique anchors."""
    if dll.stat().st_size < 0x100:
        return None
    with dll.open('rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        parsed = _parse_pe64(mm)
        if parsed is None:
            return None
        sections, exc_rva, exc_size = parsed

        def rva_to_off(rva):
            for _, va, _vs, roff, rsize in sections:
                if va <= rva < va + rsize:
                    return roff + (rva - va)
            return None

        def off_to_rva(off):
            for _, va, _vs, roff, rsize in sections:
                if roff <= off < roff + rsize:
                    return va + (off - roff)
            return None

        if not exc_rva or exc_size < 12:
            return None
        exc_off = rva_to_off(exc_rva)
        if exc_off is None or exc_off + exc_size > len(mm):
            return None
        funcs = [(b, e) for b, e, _ in struct.iter_unpack('<III', mm[exc_off:exc_off + (exc_size // 12) * 12])
                 if b and e > b]
        if not funcs:
            return None
        funcs.sort()
        starts = [b for b, _ in funcs]

        def scope(rva):
            idx = bisect.bisect_right(starts, rva) - 1
            return funcs[idx] if idx >= 0 and rva < funcs[idx][1] else None

        marker_rvas = set()
        cursor = 0
        while True:
            hit = mm.find(UNINSTALL_TYPE_MARKER, cursor)
            if hit < 0:
                break
            rva = off_to_rva(hit)
            if rva is not None:
                marker_rvas.add(rva)
            cursor = hit + 1
        if not marker_rvas:
            return None

        text_sec = next((s for s in sections if s[0] == '.text'), None)
        if text_sec is None:
            return None
        _, text_rva, _, text_off, text_rsize = text_sec
        text_end = text_off + text_rsize

        @lru_cache(maxsize=64)
        def is_uninstall_extension(callee_start, callee_end):
            c_off = rva_to_off(callee_start)
            c_len = callee_end - callee_start
            if c_off is None or c_len <= 0 or c_off + c_len > len(mm):
                return False
            c_bytes = mm[c_off:c_off + c_len]
            for lm in RIP_LEA_RE.finditer(c_bytes):
                at = callee_start + lm.start()
                dst = at + 7 + struct.unpack_from('<i', lm.group(), 3)[0]
                if dst in marker_rvas:
                    return True
            return False

        candidates = {}
        scan = text_off
        while scan < text_end:
            pos = mm.find(ORPHANED_THEME_REASON_MOV, scan, text_end)
            if pos < 0:
                break
            scan = pos + 1
            mov_rva = text_rva + (pos - text_off)
            caller_fn = scope(mov_rva)
            if caller_fn is None:
                continue
            caller_start, caller_end = caller_fn
            caller_start_off = rva_to_off(caller_start)
            caller_end_off = rva_to_off(caller_end - 1)
            if caller_start_off is None or caller_end_off is None:
                continue
            caller_end_off += 1
            call_search_start = pos + len(ORPHANED_THEME_REASON_MOV)
            call_search_end = min(caller_end_off - 4, call_search_start + 28)
            if call_search_start >= call_search_end:
                continue
            for rel_pos in range(call_search_start, call_search_end):
                if mm[rel_pos] != 0xe8:
                    continue
                call_rva = text_rva + (rel_pos - text_off)
                if call_rva in candidates:
                    continue
                callee_rva = call_rva + 5 + struct.unpack_from('<i', mm, rel_pos + 1)[0]
                callee_fn = scope(callee_rva)
                if callee_fn is None or callee_fn[0] != callee_rva:
                    continue
                if not is_uninstall_extension(callee_fn[0], callee_fn[1]):
                    continue
                pre_start = max(caller_start_off, rel_pos - 32)
                pre_window = mm[pre_start:rel_pos]
                if not ZERO_R9_RE.search(pre_window) or not RDX_SETUP_RE.search(pre_window):
                    continue
                post_end = min(caller_end_off, rel_pos + 5 + 40)
                post_window = mm[rel_pos + 5:post_end]
                if not STRING_STRIDE_RE.search(post_window):
                    continue
                candidates[call_rva] = (caller_start, caller_end, call_rva, callee_rva)

        if len(candidates) != 1:
            return None
        collector_rva, collector_end, call_rva, uninstall_rva = next(iter(candidates.values()))
        if collector_end - collector_rva < 16:
            return None
        collector_off = rva_to_off(collector_rva)
        if collector_off is None:
            return None
        collector_prefix = bytes(mm[collector_off:collector_off + 16])
        return EdgeBuild(digest, collector_rva, call_rva, uninstall_rva, collector_prefix)


def _load_cached_build(cache_path, version, digest):
    if not cache_path or not cache_path.is_file():
        return None
    try:
        entries_map = json.loads(cache_path.read_text('utf-8'))
        item = entries_map.get(version)
        if not isinstance(item, dict) or item.get('sha256') != digest:
            return None
        return EdgeBuild(
            digest,
            int(item['collector_rva']),
            int(item['call_rva']),
            int(item['uninstall_rva']),
            bytes.fromhex(item['collector_prefix']),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cached_build(cache_path, version, build):
    if not cache_path:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        existing = {}
        if cache_path.is_file():
            try:
                loaded = json.loads(cache_path.read_text('utf-8'))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, ValueError):
                existing = {}
        existing[version] = {
            'sha256': build.sha256,
            'collector_rva': build.collector_rva,
            'call_rva': build.call_rva,
            'uninstall_rva': build.uninstall_rva,
            'collector_prefix': build.collector_prefix.hex(),
        }
        tmp = cache_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(existing, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        tmp.replace(cache_path)
    except OSError:
        pass


def _verify_build_in_dll(dll, build):
    with dll.open('rb') as f:
        f.seek(0x3c)
        pe = struct.unpack('<I', f.read(4))[0]
        f.seek(pe + 6)
        count = struct.unpack('<H', f.read(2))[0]
        f.seek(pe + 20)
        optional = struct.unpack('<H', f.read(2))[0]
        f.seek(pe + 24 + optional)
        raw = None
        for _ in range(count):
            section = f.read(40)
            virtual_size, virtual, size, offset = struct.unpack_from('<IIII', section, 8)
            if virtual <= build.collector_rva < virtual + size:
                raw = offset + build.collector_rva - virtual
        if raw is None:
            raise UnsupportedBuildError('Verified function is outside the image sections.')
        f.seek(raw)
        prefix = f.read(64)
        if not prefix.startswith(build.collector_prefix):
            raise UnsupportedBuildError('Unsupported theme collector signature.')
        f.seek(raw + build.call_rva - build.collector_rva)
        call = f.read(5)
        if call[0] != 0xe8 or build.call_rva + 5 + struct.unpack_from('<i', call, 1)[0] != build.uninstall_rva:
            raise UnsupportedBuildError('Unsupported theme collector call site.')
    return prefix, call


def resolve_binary(dll, cache_path=None):
    stat = dll.stat()
    cache_key = str(cache_path.resolve()) if cache_path else None
    return verified_binary(str(dll.resolve()), stat.st_size, stat.st_mtime_ns, cache_key)


def original_bytes(dll, cache_path=None):
    build, prefix, call, _resolution = resolve_binary(dll, cache_path=cache_path)
    return build, prefix, call


@lru_cache(maxsize=4)
def verified_binary(path, size, modified, cache_path_str=None):
    dll = Path(path)
    cache_path = Path(cache_path_str) if cache_path_str else None
    version = dll.parent.name
    with dll.open('rb') as f:
        digest = hashlib.file_digest(f, 'sha256').hexdigest()

    builtin = BUILDS.get(version)
    if builtin is not None:
        if digest != builtin.sha256:
            raise UnsupportedBuildError('Unsupported Edge DLL hash; no process memory was changed.')
        prefix, call = _verify_build_in_dll(dll, builtin)
        return builtin, prefix, call, 'builtin'

    cached = _load_cached_build(cache_path, version, digest)
    if cached is not None:
        try:
            prefix, call = _verify_build_in_dll(dll, cached)
            return cached, prefix, call, 'cached'
        except UnsupportedBuildError:
            pass

    discovered = discover_edge_build(dll, digest)
    if discovered is None:
        raise UnsupportedBuildError(f'Unsupported Edge build {version}; no process memory was changed.')
    prefix, call = _verify_build_in_dll(dll, discovered)
    _save_cached_build(cache_path, version, discovered)
    return discovered, prefix, call, 'discovered'


@contextmanager
def paused_threads(pid, address, extra_ranges=()):
    held = []
    try:
        tids = [x.tid for x in entries(4, 0, ThreadEntry, k.Thread32First, k.Thread32Next) if x.pid == pid]
        for tid in tids:
            h = open_thread(0x4a, False, tid)
            if not h:
                if c.get_last_error() == 87:  # Thread exited after enumeration.
                    continue
                raise c.WinError(c.get_last_error())
            if suspend(h) == 0xffffffff:
                close(h)
                raise c.WinError(c.get_last_error())
            held.append(h)
            buf = c.create_string_buffer(1248)
            aligned = (c.addressof(buf) + 15) & ~15
            c.c_uint32.from_address(aligned + 48).value = 0x100001
            require(thread_context(h, aligned))
            rip = c.c_uint64.from_address(aligned + 248).value
            if any(start <= rip < start + length for start, length in [(address, 5), *extra_ranges]):
                raise RuntimeError('A browser thread is at the patch site; retry on a later poll.')
        yield
    finally:
        for h in reversed(held):
            resume(h)
            close(h)


def patch(pid, profile, theme_id, suppress_outdated=False, executable=DEFAULT_EXE, *, ignored_pids=None, cache_path=None):
    with handle(open_process(0x1438, False, pid)) as h:
        identity = process_identity(h, profile, executable)
        if identity is None:
            if ignored_pids is not None:
                ignored_pids.add(pid)
            return None
        exe, stamp = identity
        age = time.time() - (stamp / 10000000 - 11644473600)
        module = next((x for x in entries(0x18, pid, ModuleEntry, k.Module32FirstW, k.Module32NextW)
                       if x.name.lower() == 'msedge.dll'), None)
        if module is None:
            return None
        dll = Path(module.path)
        if dll.resolve().parent not in (exe.parent.resolve(), (exe.parent / dll.parent.name).resolve()):
            raise RuntimeError('The browser DLL is outside the selected Edge installation.')
        build, prefix, original, resolution = resolve_binary(dll, cache_path=cache_path)
        site = module.base + build.call_rva
        current_call = read(h, site, len(original))
        collector_prefix = read(h, module.base + build.collector_rva, len(prefix))
        offset = build.call_rva - build.collector_rva
        # Some builds' verified prefix includes the one call we replace.
        if offset < len(prefix):
            collector_prefix = (collector_prefix[:offset] + original +
                                collector_prefix[offset + len(original):])[:len(prefix)]
        if collector_prefix != prefix:
            raise RuntimeError('Collector entry no longer matches the verified DLL.')
        suppress_outdated = bool(suppress_outdated and build.legacy_notification)
        if suppress_outdated:
            rva, outdated_prefix = build.legacy_notification
            outdated_site = module.base + rva
            detector = read(h, outdated_site, len(outdated_prefix))

        result = {'pid': pid, 'created': stamp, 'theme_id': theme_id, 'edge_build': dll.parent.name,
                  'site': site, 'original_call': original.hex(), 'age_seconds': round(age, 3),
                  'verified': True, 'resolution': resolution, 'outdated_notification_suppressed': suppress_outdated}
        stub = build_stub(theme_id, module.base + build.uninstall_rva)
        if current_call != original:
            # A helper restart should recognize its own patch and leave it in place.
            if current_call[0] != 0xe8:
                raise RuntimeError('Collector call site was changed by another program.')
            address = site + 5 + struct.unpack_from('<i', current_call, 1)[0]
            if read(h, address, len(stub)) != stub:
                raise RuntimeError('Collector call does not match this theme protection.')
            if suppress_outdated and detector != b'\xc3' + outdated_prefix[1:]:
                raise RuntimeError('Outdated-notification detector no longer matches this configuration.')
            return {**result, 'allocation': address, 'patched_call': current_call.hex(), 'already_active': True}
        if suppress_outdated and detector != outdated_prefix:
            raise RuntimeError('Outdated-notification detector was already changed.')
        allocation = None
        call_written = False
        try:
            start = (module.base + module.module_size + 0xffff) & ~0xffff
            for index in range(4096):
                candidate = start + index * 0x10000
                if not -(2**31) <= candidate - site - 5 < 2**31:
                    break
                allocation = allocate(h, candidate, 4096, 0x3000, 4)
                if allocation:
                    break
            if not allocation:
                raise RuntimeError('Cannot allocate a nearby theme retention stub.')
            write(h, allocation, stub)
            old = w.DWORD()
            require(protect(h, allocation, 4096, 0x20, c.byref(old)))
            require(flush(h, allocation, len(stub)))
            replacement = b'\xe8' + struct.pack('<i', allocation - site - 5)
            extra = [(outdated_site, len(outdated_prefix))] if suppress_outdated else []
            with paused_threads(pid, site, extra):
                if read(h, site, 5) != original:
                    raise RuntimeError('Collector changed during installation.')
                require(protect(h, site, 5, 0x40, c.byref(old)))
                try:
                    if suppress_outdated:
                        detector_protection = w.DWORD()
                        require(protect(h, outdated_site, 1, 0x40, c.byref(detector_protection)))
                        try:
                            write(h, outdated_site, b'\xc3')
                            require(flush(h, outdated_site, 1))
                        finally:
                            discarded = w.DWORD()
                            require(protect(h, outdated_site, 1, detector_protection.value, c.byref(discarded)))
                    # Retain the allocation even if verification fails after a partial write.
                    call_written = True
                    write(h, site, replacement)
                    require(flush(h, site, 5))
                except BaseException:
                    write(h, site, original)
                    require(flush(h, site, 5))
                    call_written = False
                    if suppress_outdated and read(h, outdated_site, 1) == b'\xc3':
                        detector_protection = w.DWORD()
                        require(protect(h, outdated_site, 1, 0x40, c.byref(detector_protection)))
                        try:
                            write(h, outdated_site, outdated_prefix[:1])
                            require(flush(h, outdated_site, 1))
                        finally:
                            discarded = w.DWORD()
                            require(protect(h, outdated_site, 1, detector_protection.value, c.byref(discarded)))
                    raise
                finally:
                    discarded = w.DWORD()
                    require(protect(h, site, 5, old.value, c.byref(discarded)))
            return {**result, 'allocation': allocation, 'patched_call': replacement.hex(), 'already_active': False}
        finally:
            if allocation and not call_written:
                require(free(h, allocation, 0, 0x8000))


def event_name(profile):
    suffix = hashlib.sha256(str(profile.resolve()).casefold().encode()).hexdigest()[:20]
    return 'Local\\EdgeThemeRetention-' + suffix


def log(state_dir, event):
    state_dir.mkdir(parents=True, exist_ok=True)
    event['time'] = time.time()
    p = state_dir / 'retention.log'
    if p.exists() and p.stat().st_size > 2_000_000:
        p.replace(state_dir / 'retention.previous.log')
    with p.open('a', encoding='utf-8') as f:
        f.write(json.dumps(event, ensure_ascii=False) + '\n')


def wait_for_poll(event, protected_handles):
    if not protected_handles or len(protected_handles) >= 64:
        return wait(event, 400) == 258
    handles = (w.HANDLE * (1 + len(protected_handles)))(event, *protected_handles.values())
    # Wake at once for a clean close or restart. An open browser needs only a slow poll.
    result = wait_multiple(len(handles), handles, False, 1500)
    require(result != 0xffffffff)
    return result != 0


def watch_edge(event, profile, theme, state_dir, suppress_outdated):
    previous = {}
    done, ignored = set(), set()
    failures, retry_at = {}, {}
    protected_handles = {}
    cache_path = (state_dir / 'discovered-builds.json') if state_dir is not None else None
    try:
        while wait_for_poll(event, protected_handles):
            live = edge_processes()
            unchanged = {pid for pid, parent in live.items() if previous.get(pid) == parent}
            previous = live
            for pid, process in list(protected_handles.items()):
                if pid not in unchanged or wait(process, 0) == 0:
                    close(protected_handles.pop(pid))
                    unchanged.discard(pid)
            done.intersection_update(unchanged)
            ignored.intersection_update(unchanged)
            failures = {pid: message for pid, message in failures.items() if pid in unchanged}
            retry_at = {pid: deadline for pid, deadline in retry_at.items() if pid in unchanged}

            for pid in live.keys() - done - ignored:
                if time.monotonic() < retry_at.get(pid, 0):
                    continue
                try:
                    result = patch(pid, profile, theme, suppress_outdated=suppress_outdated,
                                   ignored_pids=ignored, cache_path=cache_path)
                    if result:
                        done.add(pid)
                        if process := open_process(0x100000, False, pid):  # SYNCHRONIZE
                            protected_handles[pid] = process
                        log(state_dir, {'event': 'protected', **result})
                except UnsupportedBuildError as error:
                    message = str(error)
                    if failures.get(pid) != message:
                        failures[pid] = message
                        log(state_dir, {'event': 'not-protected', 'pid': pid, 'error': message, 'details': traceback.format_exc()})
                    # The loaded msedge.dll will not change during this process's lifetime.
                    ignored.add(pid)
                except (OSError, RuntimeError) as error:
                    message = str(error)
                    if failures.get(pid) != message:
                        failures[pid] = message
                        log(state_dir, {'event': 'not-protected', 'pid': pid, 'error': message, 'details': traceback.format_exc()})
                    if getattr(error, 'winerror', None) == 5:
                        # Access denied can be temporary. Keep retrying, especially on a new browser.
                        retry_at[pid] = time.monotonic() + (6 if live[pid] in done else 1.2)
                    else:
                        retry_at[pid] = time.monotonic() + 1.0
    finally:
        for process in protected_handles.values():
            close(process)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--once', type=int)
    parser.add_argument('--stop', action='store_true')
    parser.add_argument('--check-dll', type=Path)
    parser.add_argument('--inspect-dll', type=Path)
    parser.add_argument('--list-builds', action='store_true')
    args = parser.parse_args()
    if args.list_builds:
        print('\n'.join(BUILDS))
        return
    if args.check_dll:
        resolve_binary(args.check_dll)
        print(args.check_dll.parent.name)
        return
    if args.inspect_dll:
        build, _prefix, call, resolution = resolve_binary(args.inspect_dll)
        print(json.dumps({
            'version': args.inspect_dll.parent.name,
            'resolution': resolution,
            'sha256': build.sha256,
            'collector_rva': hex(build.collector_rva),
            'call_rva': hex(build.call_rva),
            'uninstall_rva': hex(build.uninstall_rva),
            'collector_prefix': build.collector_prefix.hex(),
            'original_call': call.hex(),
        }, indent=2))
        return
    config = json.loads(args.config.read_text('utf-8-sig'))
    profile = Path(config['profile'])
    theme = config['theme_id']
    state_dir = Path(config['state_dir'])
    executable = Path(config.get('executable', DEFAULT_EXE)).resolve()
    if executable != DEFAULT_EXE.resolve() and (not args.once or profile.resolve() == DEFAULT_PROFILE.resolve()):
        raise ValueError('Alternate executable paths are for a one-time test of an isolated browser only.')
    suppress_outdated = config.get('suppress_outdated_notification', False)
    if not re.fullmatch('[a-p]{32}', theme):
        raise ValueError('Invalid theme ID in retention configuration.')
    name = event_name(profile)
    if args.stop:
        h = open_event(2, False, name)
        if h:
            with handle(h):
                require(set_event(h))
        return
    if args.once:
        result = patch(args.once, profile, theme, suppress_outdated=suppress_outdated,
                       executable=executable, cache_path=state_dir / 'discovered-builds.json')
        if result is None:
            raise RuntimeError('The supplied PID is not an eligible browser.')
        print(json.dumps(result))
        return
    with handle(create_event(None, True, False, name)) as event:
        if c.get_last_error() == 183:
            return
        log(state_dir, {'event': 'watch-started', 'helper_pid': os.getpid()})
        watch_edge(event, profile, theme, state_dir, suppress_outdated)
        log(state_dir, {'event': 'watch-stopped'})


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        if sys.stderr is not None:
            print(f'Theme retention failed: {error}', file=sys.stderr)
        raise
