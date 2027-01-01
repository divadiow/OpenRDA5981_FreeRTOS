"""Run the linked RDA OTA handler with fragmented input and a simulated NOR."""
import lzma
import pathlib
import struct
import zlib

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_SP

START, END = 0x95000, 0xE0000
MAX_IMAGE = END - START  # Including the header, before the largest LittleFS volume


def check_ota(cpu, symbols, filename, raw):
    image = pathlib.Path(filename).read_bytes()
    magic, version, crc, size = struct.unpack_from('<I24sII', image)
    assert magic == 0xAEAE and size == len(image) - 36
    assert len(image) <= MAX_IMAGE <= END - START and len(raw) <= START - 0x4000
    assert int(version.rstrip(b'\0')) == zlib.crc32(raw) ^ 0xffffffff
    assert crc == zlib.crc32(image[36:]) ^ 0xffffffff
    # Ali requires an explicit size. Older liblzma rejects that size with
    # Python's end marker, so check the header and raw stream independently.
    props, dictionary, expanded = struct.unpack_from("<BIQ", image, 36)
    assert (props, dictionary, expanded) == (0x5D, 512 * 1024, len(raw))
    filters = [dict(id=lzma.FILTER_LZMA1, dict_size=dictionary, lc=3, lp=0, pb=2)]
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=filters)
    assert decoder.decompress(image[36 + 13:]) == raw
    assert decoder.eof and not decoder.unused_data
    flash = bytearray(END - START)
    status = cursor = 0
    writes = []
    errors = []
    stream = b''
    fail_at = None

    def io(uc, pc, length, name):
        nonlocal cursor, status
        a, b, c = [uc.reg_read(UC_ARM_REG_R0 + i) for i in range(3)]
        result = 0
        if name == 'lwip_recv':
            chunk = stream[cursor:cursor + min(c, 113)]
            if chunk:
                uc.mem_write(b, chunk)
            result = len(chunk)
            cursor += result
        elif name == 'http_rest_error':
            errors.append(b)
        elif name == 'CFG_IncrementOTACount':
            assert uc.mem_read(symbols['otaBusy'], 1)[0]  # still protected from reboot
            status += 1
        elif name.startswith('rda5981_'):
            offset = a - START
            assert 0 <= offset < len(flash)
            if name == 'rda5981_erase_flash':
                assert b == 4096 and offset % 4096 == 0
                flash[offset:offset+b] = b'\xff' * b
            else:
                assert c == 256 and offset % 256 == 0
                if name == 'rda5981_write_flash':
                    writes.append(offset)
                    if offset != fail_at:
                        for i, byte in enumerate(uc.mem_read(b, c)):
                            flash[offset+i] &= byte
                else:
                    uc.mem_write(b, bytes(flash[offset:offset+c]))
        uc.reg_write(UC_ARM_REG_R0, result)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    for name in ('lwip_recv', 'vTaskDelay', 'rda5981_read_flash', 'rda5981_write_flash',
                 'rda5981_erase_flash', 'http_rest_error', 'addLogAdv', 'http_setup',
                 'hprintf255', 'poststr', 'CFG_IncrementOTACount'):
        addr = symbols[name]
        cpu.hook_add(UC_HOOK_CODE, io, name, begin=addr, end=addr)

    def upload(data, expected, initial=23, declared=None, failed_page=None):
        nonlocal stream, cursor, status, fail_at
        cursor, stream, status, fail_at = initial, data, 0, failed_page
        writes.clear()
        errors.clear()
        req, body = 0x20000000, 0x20000200
        # 32-bit http_request_t fields bodystart, bodylen and contentLength.
        cpu.mem_write(req + 220, struct.pack('<III', body, initial, declared or len(data)))
        cpu.mem_write(body, data[:initial])
        cpu.reg_write(UC_ARM_REG_SP, 0x11fff0)
        cpu.reg_write(UC_ARM_REG_LR, 0x18004001)
        cpu.reg_write(UC_ARM_REG_R0, req)
        cpu.emu_start(symbols['http_rest_post_flash'] | 1, 0x18004000, count=16000000)
        assert cpu.reg_read(UC_ARM_REG_PC) == 0x18004000
        assert not cpu.mem_read(symbols['otaBusy'], 1)[0]
        if expected:
            assert errors == [expected] and not status and 0 not in writes
        else:
            assert not errors and status == 1 and writes[-1] == 0
            assert cursor == len(data) and flash[:cursor] == data

    oversized = bytearray(image.ljust(MAX_IMAGE+1, b"\xff"))
    struct.pack_into("<II", oversized, 28, zlib.crc32(oversized[36:]) ^ 0xffffffff, len(oversized)-36)
    upload(bytes(oversized), 400)
    assert not writes
    boundary = oversized[:-1]
    struct.pack_into("<II", boundary, 28, zlib.crc32(boundary[36:]) ^ 0xffffffff, len(boundary)-36)
    upload(bytes(boundary), None)
    assert len(flash) == MAX_IMAGE
    upload(b'XX' + image[2:], 400)
    assert not writes
    upload(image[:4123], 400, declared=len(image))
    upload(image, 500, failed_page=512)
    upload(image[:-1] + bytes([image[-1] ^ 1]), 400)
    assert flash[:256] == b'\xff' * 256
    upload(image, None, initial=637)
    print("OTA round-trip, fragmented upload, header last, size, magic, EOF, write and CRC failure checks OK")
