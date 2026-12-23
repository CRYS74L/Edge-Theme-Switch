import ctypes as c
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import retain


class RetentionTests(unittest.TestCase):
    def test_watch_retries_access_denied_and_checks_new_processes_without_slowing_down(self):
        snapshots = [{10: 1, 11: 10}, {10: 1, 11: 10}, {10: 1, 11: 10},
                     {10: 1, 11: 10}, {10: 1, 11: 2}]
        attempts = []
        ticks = iter([0, 2, 4, 6, 8])
        elapsed = 0

        def wait_for_poll(_event, interval):
            nonlocal elapsed
            self.assertEqual(interval, 400)
            next_tick = next(ticks, None)
            if next_tick is None:
                return 0
            elapsed = next_tick
            return 258

        def attach(pid, *_args, ignored_pids, **_kwargs):
            attempts.append(pid)
            if pid == 10 and attempts.count(10) < 4:
                raise c.WinError(5)
            if pid == 11 and attempts.count(11) == 1:
                ignored_pids.add(pid)
                return None
            return {'pid': pid}

        with (patch.object(retain, 'wait', side_effect=wait_for_poll),
              patch.object(retain, 'edge_processes', side_effect=snapshots),
              patch.object(retain.time, 'monotonic', side_effect=lambda: elapsed),
              patch.object(retain, 'patch', side_effect=attach),
              patch.object(retain, 'open_process', return_value=None),
              patch.object(retain, 'log') as record):
            retain.watch_edge(None, None, 'a' * 32, None, False)
        self.assertEqual(attempts.count(10), 4)
        self.assertEqual(attempts.count(11), 2)
        self.assertEqual(
            [call.args[1]['pid'] for call in record.call_args_list if call.args[1]['event'] == 'protected'],
            [10, 11],
        )

    def test_stable_watch_wakes_on_browser_exit_and_stops_on_its_stop_event(self):
        with patch.object(retain, 'wait_multiple', side_effect=[1, 258, 0]) as wait_for_either:
            handles = {42: 9}
            self.assertTrue(retain.wait_for_poll(3, handles))
            self.assertTrue(retain.wait_for_poll(3, handles))
            self.assertFalse(retain.wait_for_poll(3, handles))
            count, waited_handles, wait_all, timeout = wait_for_either.call_args.args
            self.assertEqual((count, list(waited_handles), wait_all, timeout), (2, [3, 9], False, 1500))

    def test_only_the_selected_long_string_skips_the_original_call(self):
        selected = 'abcdefghijklmnopabcdefghijklmnop'
        original = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(lambda _owner, _id: 77)
        stub = retain.build_stub(selected, c.cast(original, c.c_void_p).value)
        alloc = retain.api(retain.k, 'VirtualAlloc', c.c_void_p, c.c_void_p, c.c_size_t, retain.w.DWORD, retain.w.DWORD)
        release = retain.api(retain.k, 'VirtualFree', retain.w.BOOL, c.c_void_p, c.c_size_t, retain.w.DWORD)
        address = alloc(None, 4096, 0x3000, 0x40)
        retain.require(address)
        try:
            c.memmove(address, stub, len(stub))
            call = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(address)

            def invoke(text, *, short=False, length=32):
                text_buffer = c.create_string_buffer(text.encode('ascii'))
                value = c.create_string_buffer(24)
                struct.pack_into('<QQQ', value, 0, c.addressof(text_buffer), length, 0 if short else 1 << 63)
                return call(None, c.addressof(value))

            self.assertEqual(invoke(selected), 0)
            self.assertEqual(invoke('bbcdefghijklmnopabcdefghijklmnop'), 77)
            self.assertEqual(invoke('abcdefghijklmnopabcdefghijklmnoa'), 77)
            self.assertEqual(invoke(selected, length=33), 77)
            self.assertEqual(invoke(selected, short=True), 77)
        finally:
            retain.require(release(address, 0, 0x8000))

    def test_unknown_binary_is_rejected_before_using_an_offset(self):
        with tempfile.TemporaryDirectory() as directory:
            dll = Path(directory) / '157.0.4341.60' / 'msedge.dll'
            dll.parent.mkdir()
            dll.write_bytes(b'not the supported Edge binary')
            with self.assertRaisesRegex(RuntimeError, 'Unsupported Edge DLL hash'):
                retain.original_bytes(dll)

    def test_future_build_is_rejected_even_if_its_dll_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            dll = Path(directory) / '200.0.5000.0' / 'msedge.dll'
            dll.parent.mkdir()
            dll.write_bytes(b'not a reviewed Edge binary')
            with self.assertRaisesRegex(RuntimeError, 'Unsupported Edge build 200'):
                retain.original_bytes(dll)

    def test_invalid_identity_is_rejected(self):
        for value in ['', 'a' * 31, 'a' * 33, '0' * 32]:
            with self.assertRaises(ValueError):
                retain.build_stub(value, 0)

    def _build_synthetic_pe64(self, *, duplicate_call=False, include_stride=True):
        """Construct a minimal valid PE32+ (x64) DLL with .text, .rdata and .pdata."""
        pe_off = 0x80
        opt_size = 240
        num_sections = 3
        text_rva, text_raw, text_size = 0x1000, 0x400, 0x400
        rdata_rva, rdata_raw, rdata_size = 0x2000, 0x800, 0x200
        pdata_rva, pdata_raw, pdata_size = 0x3000, 0xA00, 0x200

        # Build .rdata with Extensions.UninstallType\0 at rdata_rva + 0x10
        rdata = bytearray(rdata_size)
        marker_off = 0x10
        marker = b'Extensions.UninstallType\x00'
        rdata[marker_off:marker_off + len(marker)] = marker
        marker_rva = rdata_rva + marker_off

        # Build .text:
        # 1) UninstallExtension at text_rva + 0x100..0x130 referencing marker_rva via LEA RAX, [RIP+disp]
        # 2) RemoveUnusedThemes collector at text_rva + 0x200..0x290 calling UninstallExtension with r8d=7, r9d=0, rdx=rbx
        text = bytearray(text_size)
        uninstall_rva = text_rva + 0x100
        lea_rva = uninstall_rva + 4
        disp = marker_rva - (lea_rva + 7)
        uninstall_code = (
            b'\x48\x83\xec\x28'  # sub rsp, 0x28
            + b'\x48\x8d\x05' + struct.pack('<i', disp)  # lea rax, [rip+disp]
            + b'\x31\xc0\x48\x83\xc4\x28\xc3'  # xor eax, eax; add rsp, 0x28; ret
        )
        text[0x100:0x100 + len(uninstall_code)] = uninstall_code

        collector_rva = text_rva + 0x200
        prefix = bytes.fromhex('488b8c24a80000004831e1e811223344')
        call_off_in_collector = len(prefix) + 6 + 6 + 3
        call_rva = collector_rva + call_off_in_collector
        rel_call = uninstall_rva - (call_rva + 5)
        stride_bytes = bytes.fromhex('4883c3184c39f375ee') if include_stride else bytes.fromhex('909090909090909090')
        collector_code = (
            prefix
            + bytes.fromhex('4889f94889da')  # mov rcx, rdi; mov rdx, rbx
            + bytes.fromhex('41b807000000')  # mov r8d, 7
            + bytes.fromhex('4531c9')        # xor r9d, r9d
            + b'\xe8' + struct.pack('<i', rel_call)
            + stride_bytes
            + b'\xc3'
        )
        text[0x200:0x200 + len(collector_code)] = collector_code

        funcs = [
            (uninstall_rva, uninstall_rva + len(uninstall_code), 0),
            (collector_rva, collector_rva + len(collector_code), 0),
        ]
        if duplicate_call:
            dup_rva = text_rva + 0x300
            dup_call_rva = dup_rva + call_off_in_collector
            dup_rel = uninstall_rva - (dup_call_rva + 5)
            dup_code = (
                prefix
                + bytes.fromhex('4889f94889da41b8070000004531c9')
                + b'\xe8' + struct.pack('<i', dup_rel)
                + stride_bytes
                + b'\xc3'
            )
            text[0x300:0x300 + len(dup_code)] = dup_code
            funcs.append((dup_rva, dup_rva + len(dup_code), 0))

        pdata = bytearray(pdata_size)
        for idx, (b_addr, e_addr, u_addr) in enumerate(funcs):
            struct.pack_into('<III', pdata, idx * 12, b_addr, e_addr, u_addr)

        image = bytearray(pdata_raw + pdata_size)
        image[0:2] = b'MZ'
        struct.pack_into('<I', image, 0x3c, pe_off)
        image[pe_off:pe_off + 4] = b'PE\x00\x00'
        struct.pack_into('<HH', image, pe_off + 4, 0x8664, num_sections)
        struct.pack_into('<H', image, pe_off + 20, opt_size)
        opt_off = pe_off + 24
        struct.pack_into('<H', image, opt_off, 0x20b)
        struct.pack_into('<I', image, opt_off + 108, 16)
        struct.pack_into('<II', image, opt_off + 112 + 3 * 8, pdata_rva, len(funcs) * 12)

        sec_off = opt_off + opt_size
        for idx, (name, va, vs, roff, rsize) in enumerate([
            (b'.text\x00\x00\x00', text_rva, text_size, text_raw, text_size),
            (b'.rdata\x00\x00', rdata_rva, rdata_size, rdata_raw, rdata_size),
            (b'.pdata\x00\x00', pdata_rva, pdata_size, pdata_raw, pdata_size),
        ]):
            base = sec_off + idx * 40
            image[base:base + 8] = name
            struct.pack_into('<IIII', image, base + 8, vs, va, rsize, roff)

        image[text_raw:text_raw + text_size] = text
        image[rdata_raw:rdata_raw + rdata_size] = rdata
        image[pdata_raw:pdata_raw + pdata_size] = pdata
        return bytes(image), collector_rva, call_rva, uninstall_rva, prefix

    def test_unknown_future_pe64_build_is_discovered_verified_and_cached(self):
        raw_dll, collector_rva, call_rva, uninstall_rva, prefix = self._build_synthetic_pe64()
        with tempfile.TemporaryDirectory() as directory:
            dll = Path(directory) / '199.0.1234.56' / 'msedge.dll'
            dll.parent.mkdir()
            dll.write_bytes(raw_dll)
            cache = Path(directory) / 'discovered-builds.json'
            retain.verified_binary.cache_clear()
            build, read_prefix, call, resolution = retain.resolve_binary(dll, cache_path=cache)
            self.assertEqual(resolution, 'discovered')
            self.assertEqual(build.collector_rva, collector_rva)
            self.assertEqual(build.call_rva, call_rva)
            self.assertEqual(build.uninstall_rva, uninstall_rva)
            self.assertTrue(read_prefix.startswith(prefix))
            self.assertEqual(call[0], 0xe8)
            self.assertTrue(cache.is_file())

            retain.verified_binary.cache_clear()
            build2, _p2, _c2, resolution2 = retain.resolve_binary(dll, cache_path=cache)
            self.assertEqual(resolution2, 'cached')
            self.assertEqual(build2, build)

    def test_ambiguous_or_incomplete_pe64_build_is_safely_rejected(self):
        for kwargs in ({'duplicate_call': True}, {'include_stride': False}):
            raw_dll, *_ = self._build_synthetic_pe64(**kwargs)
            with tempfile.TemporaryDirectory() as directory:
                dll = Path(directory) / '199.0.9999.1' / 'msedge.dll'
                dll.parent.mkdir()
                dll.write_bytes(raw_dll)
                retain.verified_binary.cache_clear()
                with self.assertRaises(retain.UnsupportedBuildError):
                    retain.resolve_binary(dll)

    def test_watch_stops_retrying_same_pid_after_unsupported_build(self):
        snapshots = [{99: 1}, {99: 1}, {99: 1}]
        attempts = []
        ticks = iter([0, 1, 2])

        def wait_for_poll(_event, _interval):
            return 0 if next(ticks, None) is None else 258

        def fail_once(pid, *_args, **_kwargs):
            attempts.append(pid)
            raise retain.UnsupportedBuildError('Unsupported Edge build 999.0.0.1; no process memory was changed.')

        with (patch.object(retain, 'wait', side_effect=wait_for_poll),
              patch.object(retain, 'edge_processes', side_effect=snapshots),
              patch.object(retain, 'patch', side_effect=fail_once),
              patch.object(retain, 'log') as record):
            retain.watch_edge(None, None, 'a' * 32, None, False)
        self.assertEqual(attempts, [99])
        self.assertEqual(len(record.call_args_list), 1)
        self.assertEqual(record.call_args_list[0].args[1]['event'], 'not-protected')


if __name__ == '__main__':
    unittest.main()
