"""Exercise both linked OTA handlers, the device ROM and Ali bootloader in Unicorn."""

import argparse
import hashlib
import json
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

from unicorn import (
    UC_ARCH_ARM,
    UC_HOOK_CODE,
    UC_HOOK_MEM_READ,
    UC_HOOK_MEM_WRITE,
    UC_MODE_MCLASS,
    UC_MODE_THUMB,
    UC_PROT_EXEC,
    UC_PROT_READ,
    Uc,
)
from unicorn.arm_const import (
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_R0,
    UC_ARM_REG_SP,
    UC_CPU_ARM_CORTEX_M4,
)

BASE, SPI = 0x18000000, 0x17FFF000
BOOT, HEADER, APP, OTA, ENV = 0x1000, 0x3000, 0x4000, 0x95000, 0xF4000
LIMIT = 0x5D000
ROM_HASH = "ca9b97c2a80a66ec70caabdc425c8bccc12696f64248860ee6309d11ee3a28d7"


def crc(data):
    return zlib.crc32(data) ^ 0xFFFFFFFF


class Firmware:
    def __init__(self, name, serial, elf):
        self.name = name
        self.serial = serial.read_bytes()
        self.raw = self.serial[APP - BOOT :]
        self.image = serial.with_name(serial.stem + "_ota.img").read_bytes()
        self._load_symbols(elf)
        assert len(self.raw) <= OTA - APP
        assert struct.unpack_from("<III", self.serial, HEADER - BOOT + 28) == (
            BASE + APP,
            len(self.raw),
            crc(self.raw),
        )
        assert struct.unpack_from("<II", self.raw) == (
            self.symbols["__StackTop"],
            self.symbols["Reset_Handler"] | 1,
        )
        magic, version, checksum, length = struct.unpack_from("<I24sII", self.image)
        assert magic == 0xAEAE and int(version.rstrip(b"\0")) == crc(self.raw)
        assert crc(self.image[36:]) == checksum and length == len(self.image) - 36 <= LIMIT

    def _load_symbols(self, elf):
        if elf is None:
            # Only this pair was byte-matched to the Mbed ELF used for these
            # nm -n -S addresses. A different release needs its own ELF.
            fixture = json.loads(Path(__file__).with_name("mbed_1_18_332.json").read_text())
            if (
                hashlib.sha256(self.serial).hexdigest() != fixture["serial_sha256"]
                or hashlib.sha256(self.image).hexdigest() != fixture["ota_sha256"]
            ):
                raise ValueError("Expected both Mbed 1.18.332 release files or a matching --source-elf")
            self.symbols = fixture["symbols"]
            self.cfg_size = fixture["cfg_size"]
            return

        self.symbols = {}
        for line in subprocess.check_output(
            ["arm-none-eabi-nm", "-n", "-S", elf], text=True
        ).splitlines():
            fields = line.split()
            if len(fields) in (3, 4):
                self.symbols[fields[-1]] = int(fields[0], 16)
                if fields[-1] == "g_cfg":
                    self.cfg_size = int(fields[1], 16)
        # The sibling .bin may itself be the serial image with a loader prefix.
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "app.bin"
            subprocess.run(["arm-none-eabi-objcopy", "-O", "binary", elf, raw], check=True)
            assert self.raw == raw.read_bytes(), f"{elf} does not match the serial image"

class Board:
    """Fresh CPU for each reset. Only the SPI NOR contents persist."""

    def __init__(self, rom, flash):
        u = self.cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        u.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
        u.mem_map(0, len(rom), UC_PROT_READ | UC_PROT_EXEC)
        u.mem_write(0, rom)
        # Only the SPI command handler programs or erases the backing store.
        u.mem_map(BASE, len(flash))
        u.mem_write(BASE, flash)
        for addr, size in [
            (0x100000, 0x20000),
            (0x180000, 0x18000),
            (0x40000000, 0x12000),
            (0x40013000, 0x1000),
            (0x40015000, 0x11B000),
            (0x40181000, 4096),
            (0xE000E000, 0x2000),
        ]:
            u.mem_map(addr, size)
        self.initial = flash
        self.fifo = bytearray()
        self.wel = False
        self.events = []
        self.uart = bytearray()
        self.calls = []
        self.snapshots = {}
        self.low, self.high = HEADER, OTA + 4096
        # Normal flash boot, hardware revision 4, UART transmitter idle.
        u.mem_write(0x40000040, struct.pack("<I", BASE + BOOT + 4))
        u.mem_write(0x40001028, struct.pack("<I", 3 << 16))
        self.spi_regs = {}
        self.uart_regs = {0x20: 1 << 18}
        u.mmio_map(SPI, 4096, self.read_reg, self.spi_regs, self.spi, None)
        u.mmio_map(0x40012000, 4096, self.read_reg, self.uart_regs, self.tx, None)
        # Reads of the cache flush request register return complete.
        u.mmio_map(0x40014000, 4096, self.read_reg, {}, lambda *args: None, None)
        u.hook_add(UC_HOOK_CODE, self.jump, begin=0xABF4, end=0xABF4)

    @staticmethod
    def read_reg(u, offset, size, regs):
        value = regs.get(offset, 0)
        if isinstance(value, list):
            return value.pop(0) if value else 0
        return value

    def tx(self, u, offset, size, value, data):
        if offset == 0 and not self.uart_regs.get(0x0C, 0) & 0x80:
            self.uart.append(value & 255)
        self.uart_regs[offset] = value

    def jump(self, u, pc, size, data):
        self.calls.append(u.reg_read(UC_ARM_REG_R0))

    def spi(self, u, addr, size, value, data):
        if addr == 8:
            assert size == 1 and len(self.fifo) < 256
            self.fifo.append(value)
            return
        if addr:
            self.spi_regs[addr] = value
            return
        assert size == 4
        offset, cmd = divmod(value, 256)
        if cmd == 0x9f:
            assert self.spi_regs[4] == 3 << 8 and not self.wel
            self.spi_regs[16] = [0xc8, 0x40, len(self.initial).bit_length() - 1]
            return
        if cmd == 6:
            self.wel = True
            return
        if cmd == 5:
            self.spi_regs[16] = 2 if self.wel else 0
            return
        assert self.wel and cmd in (2, 0x20, 0xD8), hex(value)
        self.wel = False
        if cmd == 2:
            n = self.spi_regs[4] >> 8
            assert n == len(self.fifo) and 0 < n <= 256 - offset % 256
            old = u.mem_read(BASE + offset, n)
            payload = bytes(a & b for a, b in zip(old, self.fifo))
            self.fifo.clear()
        else:
            n = 4096 if cmd == 0x20 else 65536
            assert offset % n == 0
            payload = b"\xff" * n
        assert self.low <= offset and offset + n <= self.high, (hex(offset), n)
        u.mem_write(BASE + offset, payload)
        self.events.append((cmd, offset))
        # Capture the actual NOR state after specific completed commands.
        if cmd == 2 and offset in (OTA + 0x4000, APP + 0x10000, HEADER):
            self.snapshots.setdefault(offset, self.flash())

    def flash(self):
        result = bytes(self.cpu.mem_read(BASE, len(self.initial)))
        assert result[: self.low] == self.initial[: self.low]
        assert result[self.high :] == self.initial[self.high :]
        return result

    def run(self, start, stop):
        u = self.cpu
        try:
            u.emu_start(start, stop, timeout=120_000_000)
            assert u.reg_read(UC_ARM_REG_PC) == stop
        except Exception:
            print(
                "Stopped at",
                hex(u.reg_read(UC_ARM_REG_PC)),
                "LR",
                hex(u.reg_read(UC_ARM_REG_LR)),
                "UART",
                self.uart[-120:],
                "last SPI commands",
                self.events[-3:],
            )
            raise

    def boot(self, target, install=False, cleanup=False):
        u, s = self.cpu, target.symbols
        sp, entry = struct.unpack("<II", u.mem_read(0, 8))
        u.reg_write(UC_ARM_REG_SP, sp)
        self.run(entry, s["SystemInit"])
        # Mbed can request a second trip through ROM during early startup.
        pair = [0x18001091, s["Reset_Handler"] | 1]
        assert self.calls == pair or (target.name == "Mbed" and self.calls == pair * 2), self.calls
        assert u.reg_read(UC_ARM_REG_SP) == s["__StackTop"]
        flash = self.flash()
        assert flash[APP : APP + len(target.raw)] == target.raw
        start = s["__data_start__"]
        n = s["__data_end__"] - start
        assert u.mem_read(start, n) == u.mem_read(s["__etext"], n)
        assert b"booting..." in self.uart and b"Error" not in self.uart
        if install:
            assert b"done" in self.uart
            magic, version, address, length, checksum = struct.unpack_from("<I16sIII", flash, HEADER)
            assert magic == 0xEAEA and address == BASE + APP and version == target.image[4:20]
            assert length == OTA - APP and checksum == crc(flash[APP:OTA])
            assert flash[OTA : OTA + 4096] == b"\xff" * 4096
            assert self.events[-1] == (0x20, OTA)
        elif cleanup:
            assert self.events == [(0x20, OTA)]
            assert flash[OTA : OTA + 4096] == b"\xff" * 4096
        else:
            assert not self.events and self.initial == flash

        # Model the implemented five NVIC priority bits for the FreeRTOS port.
        def nvic(uc, access, addr, size, value, data):
            uc.mem_write(addr, bytes([uc.mem_read(addr, 1)[0] & 0xF8]))

        u.hook_add(UC_HOOK_MEM_READ, nvic, begin=0xE000E400, end=0xE000E400)
        stop = "prvPortStartFirstTask" if "uxCriticalNesting" in s else "osKernelStart"
        self.run(s["SystemInit"] | 1, s[stop])
        assert self.flash() == flash
        print(
            target.name,
            "installed" if install else "booted",
            hex(s["Reset_Handler"]),
            stop,
            hex(s[stop]),
            len(self.events),
            "flash operations",
        )
        return flash

    def application(self, source, image, expected=None):
        # Dispatch requests on a synthetic task stack after scheduler setup.
        # Stand in for socket traffic, delays, logging and response output.
        u, s = self.cpu, source.symbols
        self.initial = self.flash()
        self.low, self.high = ENV, 0xFE000
        self.events.clear()
        cursor = 637  # bytes in the first HTTP packet after its headers

        incoming = bytearray()
        outgoing = bytearray()
        client = "uxCriticalNesting" in s

        # Reserve real FreeRTOS memory for the synthetic 4 KiB HTTP stack
        # and request buffers. The upper 8 KiB is no longer a spare region.
        stack = 0x196000
        if client:
            u.reg_write(UC_ARM_REG_R0, 8192)
            u.reg_write(UC_ARM_REG_LR, BASE + APP + 1)
            self.run(s["pvPortMalloc"] | 1, BASE + APP)
            stack = u.reg_read(UC_ARM_REG_R0)
            assert stack and stack % 8 == 0
        req, body = stack + 4096, stack + 4608
        u.reg_write(UC_ARM_REG_SP, req - 16)

        # Mbed malloc takes an RTX lock, which requires a running kernel.
        free_blocks = list(range(0x190000, 0x194000, 512))

        def service(uc, pc, size, name):
            nonlocal cursor
            a, b, c = (uc.reg_read(UC_ARM_REG_R0 + i) for i in range(3))
            result = 0
            if name == "lwip_send":
                outgoing.extend(uc.mem_read(b, c))
                result = c
            elif name == "lwip_recv" and incoming:
                result = min(c, len(incoming))
                if client and incoming.startswith(b"POST /api/ota "):
                    # Return a short read in the middle of Content-Length.
                    result = min(result, incoming.index(b"Content-Length") + 8)
                uc.mem_write(b, bytes(incoming[:result]))
                del incoming[:result]
            elif name == "lwip_recv":
                chunk = image[cursor : cursor + min(713, c)]
                assert chunk and (
                    body <= b < body + 1024
                    or stack <= b < req
                    or (not client and 0x190000 <= b < 0x194000)
                ), hex(b)
                uc.mem_write(b, chunk)
                result = len(chunk)
                cursor += result
            elif name == "WiFI_GetMacAddress":
                uc.mem_write(a, bytes.fromhex("021122334455"))
            elif name == "rda_mutex_create":
                result = 1
            elif name == "malloc":
                assert a <= 512, a
                result = free_blocks.pop()
            elif name == "free":
                assert a not in free_blocks and 0x190000 <= a < 0x194000
                free_blocks.append(a)
            elif name == "http_rest_error":
                raise AssertionError(("upload failed", b, cursor))
            uc.reg_write(UC_ARM_REG_R0, result)
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

        locks = ("rda_mutex_create", "rda_mutex_wait", "rda_mutex_realease") if "osDelay" in s else ()
        if not client:
            locks += ("http_setup", "hprintf255", "poststr")
        for name in locks + (
            "WiFI_GetMacAddress",
            "lwip_recv",
            "addLogAdv",
            "http_rest_error",
            "lwip_send",
            "lwip_close",
            "osDelay",
            "vTaskDelay",
            "malloc",
            "free",
        ):
            if name in s:
                u.hook_add(UC_HOOK_CODE, service, name, begin=s[name], end=s[name])

        def call(name):
            u.reg_write(UC_ARM_REG_R0, req)
            u.reg_write(UC_ARM_REG_LR, BASE + APP + 1)
            self.run(s[name] | 1, BASE + APP)

        def request(packet, status):
            # Run a FreeRTOS HTTP client from recv through close. Stop immediately
            # before it suspends itself for the server to reclaim its task.
            incoming.extend(packet)
            outgoing.clear()
            u.mem_write(req, struct.pack("<III", 3, 0, 0))
            u.mem_write(stack, b"\xa5" * 4096)
            u.reg_write(UC_ARM_REG_SP, req)
            u.reg_write(UC_ARM_REG_R0, req)
            u.reg_write(UC_ARM_REG_LR, BASE + APP + 1)
            self.run(s["tcp_client_thread"] | 1, s["rtos_suspend_thread"])
            assert not incoming and u.mem_read(req + 8, 1) == b"\x01"
            assert outgoing.startswith(b"HTTP/1.1 " + status), outgoing[:80]
            used = len(bytes(u.mem_read(stack, 4096)).lstrip(b"\xa5"))
            assert used < 4096
            u.reg_write(UC_ARM_REG_SP, req - 16)
            return used

        def post(path, initial, total):
            head = f"POST /api/{path} HTTP/1.1\r\nContent-Length: {total}\r\n\r\n".encode()
            packet = head + initial
            assert len(packet) < 1024
            if client:
                used = request(packet, b"200")
                print(path, "HTTP stack watermark", used)
                return
            u.mem_write(body, packet.ljust(1024, b"\0"))
            # 32-bit http_request_t receive and reply buffers.
            u.mem_write(req, bytes(260))
            u.mem_write(req, struct.pack("<III", body, len(packet), 1024))
            u.mem_write(req + 236, struct.pack("<III", 0x197800, 0, 1024))
            call("HTTP_ProcessPacket")

        call("CFG_InitAndLoad")
        if expected is None:
            u.mem_write(req, b"OTA-round-trip\0")
            call("CFG_SetWiFiSSID")
            call("CFG_Save_IfThereArePendingChanges")
        else:
            assert not self.events
            assert bytes(u.mem_read(s["g_cfg"], source.cfg_size)) == expected
            print(source.name, "loaded matching", len(expected), "byte EasyFlash configuration")
        if image is None:
            return
        self.initial = self.flash()
        self.low, self.high = OTA, ENV
        self.events.clear()
        # mainConfig_t.otaCounter is a 16-bit field at offset 18.
        old_count = struct.unpack("<H", u.mem_read(s["g_cfg"] + 18, 2))[0]
        if client:
            # The normal Wi-Fi startup initialises lwIP before socket statistics run.
            call("lwip_init")
            # The real tcpip_init creates this before station callbacks run.
            u.reg_write(UC_ARM_REG_R0, s["lock_tcpip_core"])
            u.reg_write(UC_ARM_REG_LR, BASE + APP + 1)
            self.run(s["sys_mutex_new"] | 1, BASE + APP)
            assert u.reg_read(UC_ARM_REG_R0) == 0
        call("init_rest")
        if client:
            # Simulate a connected station with a -56 dBm reading.
            u.mem_write(s["module_state"], bytes([4]))
            u.mem_write(s["sta_state"], bytes([6]))
            u.mem_write(s["bss_info"] + 128, bytes([200]))
            peak = 0
            for i in range(20):
                for path, status in [("/", b"302"), ("/index", b"200")]:
                    get = f"GET {path} HTTP/1.1\r\nHost: 192.168.1.12\r\nConnection: close\r\n\r\n"
                    peak = max(peak, request(get.encode(), status))
                free = int.from_bytes(u.mem_read(s["xFreeBytesRemaining"], 4), "little")
                if i == 0:
                    warm = free
                assert warm == free
            print("20 root/index cycles, steady heap after warm-up, HTTP stack watermark", peak)
        post("ota", image[:cursor], len(image))
        assert int.from_bytes(u.mem_read(s["g_cfg_pendingChanges"], 4), "little") == 1
        post("reboot", b"", 0)
        assert int.from_bytes(u.mem_read(s["g_reset"], 4), "little") == 3
        self.initial = self.flash()
        count = len(self.events)
        if "uxCriticalNesting" in s:
            assert self.events[-1] == (2, OTA)
        self.low, self.high = ENV, 0xFE000
        # Run the scheduled reboot path on FreeRTOS. The Wi-Fi daemon isn't
        # serviced here, so an indefinite disconnect wait would stall reset.
        if client:
            call("Main_OnEverySecond")
            call("Main_OnEverySecond")
            assert int.from_bytes(u.mem_read(s["g_reset"], 4), "little") == 1
        else:
            call("CFG_Save_IfThereArePendingChanges")
        reset = []
        stages = []
        if client:

            def record(uc, pc, size, name):
                stages.append(name)
                if name == "HAL_DisconnectFromWifi":
                    uc.emu_stop()

            for name in ("HAL_DisconnectFromWifi", "rda_ccfg_ckrst", "rda_ccfg_perrst"):
                u.hook_add(UC_HOOK_CODE, record, name, begin=s[name], end=s[name])

        def aircr(uc, access, addr, size, value, data):
            reset.append(value)
            uc.emu_stop()

        u.hook_add(UC_HOOK_MEM_WRITE, aircr, begin=0xE000ED0C, end=0xE000ED0C)
        entry = s["Main_OnEverySecond"] if client else s["HAL_RebootModule"]
        u.emu_start(entry | 1, 0xFFFFFFFF, timeout=2000000)
        if client:
            assert stages == ["rda_ccfg_ckrst", "rda_ccfg_perrst"], stages
        assert len(reset) == 1 and reset[0] & 0xFFFF0005 == 0x05FA0001, reset
        assert len(self.events) > count
        cfg = bytes(u.mem_read(s["g_cfg"], source.cfg_size))
        assert b"OTA-round-trip" in cfg
        new_count = struct.unpack_from("<H", cfg, 18)[0]
        assert new_count == old_count + 1
        print(source.name, "OTA counter", old_count, "->", new_count)
        flash = self.flash()
        assert cursor == len(image) and flash[OTA : OTA + len(image)] == image
        print(source.name, "staged", cursor, "bytes, reset", hex(reset[0]), count, "flash operations")
        return flash, cfg


def check_limit(rom, source, target, staged):
    # Keep the original LZMA stream, extend its trailing padding and update
    # the compressed length and CRC. Only the second case must be ignored.
    print("Compressed size limit, exactly 0x5d000 and one byte over")
    for n in (LIMIT, LIMIT + 1):
        data = bytearray(staged)
        payload = target.image[36:].ljust(n, b"\xff")
        data[OTA + 36 : OTA + 36 + n] = payload
        struct.pack_into("<II", data, OTA + 28, crc(payload), n)
        Board(rom, bytes(data)).boot(target if n == LIMIT else source, install=n == LIMIT)


def check_persistence(rom, alt):
    """Run real saves and read them back on a fresh CPU with only NOR retained."""
    class StorageBoard(Board):
        drop = False

        def spi(self, u, addr, size, value, data):
            if self.drop and addr == 0 and value & 255 == 2:
                self.drop = self.wel = False
                self.fifo.clear()
                return
            super().spi(u, addr, size, value, data)

    flash = bytearray(b"\xff" * 0x100000)
    flash[BOOT:BOOT + len(alt.serial)] = alt.serial
    flash[0xFF000:] = bytes(range(256)) * 16
    factory = bytes.fromhex("021122334455")
    struct.pack_into("<I8s6s", flash, 0xFF000, 0x3C001, b"RDA5981", factory)
    s = alt.symbols
    arg = 0x20000000

    def start(image):
        board = StorageBoard(rom, bytes(image))
        board.boot(alt)
        board.cpu.mem_map(arg, 0x4000)
        board.low, board.high = ENV, 0xFE000
        for symbol in ("addLogAdv", "vTaskDelay"):
            board.cpu.hook_add(UC_HOOK_CODE, lambda u, *args: u.reg_write(
                UC_ARM_REG_PC, u.reg_read(UC_ARM_REG_LR)), begin=s[symbol], end=s[symbol])
        return board

    def call(board, name, value=b"", stop=None):
        u = board.cpu
        if isinstance(value, bytes):
            u.mem_write(arg, value + b"\0")
        u.reg_write(UC_ARM_REG_R0, arg if isinstance(value, bytes) else value)
        u.reg_write(UC_ARM_REG_SP, arg + (0x2000 if value else 0x4000))
        u.reg_write(UC_ARM_REG_LR, BASE + APP + 1)
        board.run(s[name] | 1, s[stop] if stop else BASE + APP)
        return u.reg_read(UC_ARM_REG_R0)

    # Execute the real ROM read routine at the top of each device. The
    # system sector remains in the first MiB, even on the larger parts.
    for capacity in (0x100000, 0x200000, 0x400000):
        image = flash + bytearray(capacity - len(flash))
        image[-12:] = b"end-of-flash"
        test = start(image)
        assert call(test, "HAL_RDA5981_FlashLength") == capacity
        buf = arg + 257  # deliberately misaligned destination
        def read_at(name, addr, length):
            test.cpu.reg_write(UC_ARM_REG_R0 + 1, buf)
            test.cpu.reg_write(UC_ARM_REG_R0 + 2, length)
            return call(test, name, addr)
        for n in range(1, 13):
            for offset in (capacity - n, BASE + capacity - n):
                assert read_at("rda5981_read_flash", offset, n) == 0
                assert test.cpu.mem_read(buf, n) == image[-n:]
        for offset in (0xff000, BASE + 0xff000):
            assert read_at("rda5981_read_flash", offset, 8) == 0
            assert test.cpu.mem_read(buf, 8) == flash[0xff000:0xff008]
        for offset, n in ((0, 1), (capacity - 2, 3), (capacity + BOOT, 4),
                          (BASE + capacity + BOOT, 4), (0xff000, 0xffffffff)):
            assert read_at("rda5981_read_flash", offset, n) == 0xffffffff
            assert read_at("rda5981_write_flash", offset, n) == 0xffffffff
            test.cpu.reg_write(UC_ARM_REG_R0 + 1, n)
            assert call(test, "rda5981_erase_flash", offset) == 0xffffffff
        assert not test.events
    print("ROM reads at 1/2/4 MiB, fixed system sector and alias rejection OK")

    # A new filesystem must remain inside the legacy partition. A cold
    # mount must leave both filesystem and configuration flash untouched.
    for size in (0x4000, 0x8000, 0x14000):
        volume = start(flash)
        call(volume, "CFG_InitAndLoad")
        call(volume, "CFG_SetLFS_Size", size)
        volume.initial = volume.flash()
        volume.low, volume.high = ENV - size, ENV
        volume.events.clear()
        call(volume, "init_lfs", 1)
        assert call(volume, "lfs_present") and volume.events
        cold = start(volume.flash())
        call(cold, "CFG_InitAndLoad")
        call(cold, "CFG_SetLFS_Size", size)
        cold.events.clear()
        call(cold, "init_lfs", 0)
        assert call(cold, "lfs_present") and not cold.events
        assert int.from_bytes(cold.cpu.mem_read(s["LFS_Start"], 4), "little") == ENV - size
    print("LittleFS format and cold mount at 16, 32 and 80 KiB OK")

    def reload(image):
        cold = start(image)
        call(cold, "CFG_InitAndLoad")
        assert not cold.events
        return bytes(cold.cpu.mem_read(s["g_cfg"], alt.cfg_size))

    board = start(flash)
    u = board.cpu
    call(board, "CFG_InitAndLoad")
    save = "CFG_Save_IfThereArePendingChanges"
    pending = s["g_cfg_pendingChanges"]
    call(board, "CFG_SetWiFiSSID", b"snapshot-one")
    # Pause after the checksum, run a setter on a different stack, then
    # resume the save. The first record must load and the later edit must stick.
    u.ctl_flush_tb()
    call(board, save, stop="HAL_Configuration_SaveConfigMemory")
    context = u.context_save()
    call(board, "CFG_SetShortStartupCommand", b"Power 1")
    u.context_restore(context)
    u.ctl_flush_tb()
    board.run(s["HAL_Configuration_SaveConfigMemory"] | 1, BASE + APP)
    assert any(u.mem_read(pending, 4))
    saved = reload(board.flash())
    assert b"snapshot-one" in saved and b"Power 1" not in saved
    call(board, save)
    assert not any(u.mem_read(pending, 4))
    assert b"Power 1" in reload(board.flash())

    call(board, "CFG_SetWiFiSSID", b"snapshot-two")
    board.drop = True
    call(board, save)
    assert not board.drop and any(u.mem_read(pending, 4))
    call(board, save)
    assert not any(u.mem_read(pending, 4))
    assert b"snapshot-two" in reload(board.flash())

    call(board, "HAL_FlashVars_IncreaseBootCount")
    board.drop = True
    call(board, "HAL_RDA5981_MarkBootComplete")
    assert not board.drop
    cold = start(board.flash())
    call(cold, "HAL_FlashVars_IncreaseBootCount")
    assert call(cold, "HAL_FlashVars_GetBootFailures") == 1

    # Both Mbed and the first ALT images must retain RGB, meter data,
    # timestamp and channels. Only boot_count should change on startup.
    mbed = struct.pack("<HH", 12, 11) + bytes(range(4, 64))
    pad = b"\xA5" * 4
    early_alt = mbed[:28] + pad + mbed[28:56] + bytes(4) + mbed[56:60] + pad + mbed[60:] + pad
    buf = arg + 128
    for blob in (mbed, early_alt):
        u.mem_write(buf, blob)
        u.reg_write(UC_ARM_REG_R0 + 1, buf)
        u.reg_write(UC_ARM_REG_R0 + 2, len(blob))
        assert call(board, "ef_set_env_blob", b"OBK_FV") == 0
        cold = start(board.flash())
        call(cold, "HAL_FlashVars_IncreaseBootCount")
        cold.cpu.reg_write(UC_ARM_REG_R0 + 1, buf)
        cold.cpu.reg_write(UC_ARM_REG_R0 + 2, 80)
        cold.cpu.reg_write(UC_ARM_REG_R0 + 3, 0)
        assert call(cold, "ef_get_env_blob", b"OBK_FV") == 64
        assert cold.cpu.mem_read(buf, 64) == struct.pack("<H", 13) + mbed[2:]
    print("Mbed and early ALT retained variables reload in the 64-byte OBK_FV format")

    # Simulate EasyFlash mutex allocation failing until after early boot.
    for channel_first in (False, True):
        cold = start(board.flash())
        def no_mutex(cpu, *args):
            cpu.reg_write(UC_ARM_REG_R0, 0)
            cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))
        address = s["xQueueCreateMutex"]
        hook = cold.cpu.hook_add(UC_HOOK_CODE, no_mutex, begin=address, end=address)
        call(cold, "HAL_FlashVars_IncreaseBootCount")
        assert not call(cold, "HAL_RDA5981_MarkBootComplete")
        cold.cpu.hook_del(hook)
        cold.cpu.ctl_flush_tb()
        if channel_first:
            call(cold, "CFG_InitAndLoad")
            call(cold, "HAL_FlashVars_GetChannelValue", 0)
            assert call(cold, "HAL_FlashVars_GetBootFailures") == 2
        assert call(cold, "HAL_RDA5981_MarkBootComplete") == 1
        assert cold.cpu.mem_read(s["flash_vars"], 64) == struct.pack("<HH", 13, 13) + mbed[4:]
    print("Late EasyFlash init recovers the boot count exactly once")

    # No MAC change may erase the factory sector, even transiently.
    # The simulated SPI controller only permits EasyFlash writes here.
    def next_boot(image, expected):
        cold = start(image)
        call(cold, "obk_task", 0, stop="rda59xx_wifi_init")
        assert cold.cpu.mem_read(s["macaddr"], 6) == expected
        assert call(cold, "rda5981_flash_read_mac_addr", buf) == 0
        assert cold.cpu.mem_read(buf, 6) == factory
        # The RF/PHY tables occupy the last 848 bytes of the vendor record.
        offset = 0xFF000 + 384
        for bit, length in enumerate((40, 248, 72, 488), start=14):
            cold.cpu.reg_write(UC_ARM_REG_R0 + 1, length)
            cold.cpu.reg_write(UC_ARM_REG_R0 + 2, 1 << bit)
            assert call(cold, "rda5981_read_sys_data", buf) == 0
            assert cold.cpu.mem_read(buf, length) == flash[offset:offset + length]
            offset += length
        assert cold.flash()[0xFF000:] == flash[0xFF000:]
        return cold

    mac = bytes.fromhex("024455667788")
    board = next_boot(board.flash(), factory)
    board.events.clear()
    assert call(board, "HAL_RDA5981_TryLockOTA") == 1
    assert call(board, "WiFI_SetMacAddress", mac) == 0
    call(board, "HAL_RDA5981_UnlockOTA")
    for invalid in (0, bytes(6), b"\xff" * 6, b"\x01" + mac[1:]):
        assert call(board, "WiFI_SetMacAddress", invalid) == 0
    assert not board.events
    assert call(board, "WiFI_SetMacAddress", mac) == 1 and board.events
    # The running STA keeps its address until the next boot.
    call(board, "WiFI_GetMacAddress", buf)
    assert board.cpu.mem_read(buf, 6) == factory
    board = next_boot(board.flash(), mac)
    assert call(board, "WiFI_SetMacAddress", mac) == 1 and not board.events
    board.drop = True
    assert call(board, "WiFI_SetMacAddress", bytes.fromhex("02aabbccddee")) == 0
    assert not board.drop
    board = next_boot(board.flash(), mac)
    assert b"snapshot-two" in reload(board.flash())

    # A truncated, oversized or multicast key must fall back to sysdata.
    for invalid in (mac[:-1], mac + b"x", b"\x01" + mac[1:], bytes(6)):
        board.cpu.mem_write(buf, invalid)
        board.cpu.reg_write(UC_ARM_REG_R0 + 1, buf)
        board.cpu.reg_write(UC_ARM_REG_R0 + 2, len(invalid))
        assert call(board, "ef_set_env_blob", b"RdaMac") == 0
        next_boot(board.flash(), factory)

    # Blank modules keep a locally generated unicast address across boots.
    blank = flash.copy()
    blank[0xFF000:] = b"\xff" * 4096
    cold = start(blank)
    call(cold, "obk_task", 0, stop="rda59xx_wifi_init")
    generated = bytes(cold.cpu.mem_read(s["macaddr"], 6))
    assert generated[0] & 3 == 2
    cold = start(cold.flash())
    # Model different startup entropy on the second boot.
    cold.cpu.mem_write(s["macaddr"], generated[:5] + bytes([generated[5] ^ 1]))
    call(cold, "obk_task", 0, stop="rda59xx_wifi_init")
    assert cold.cpu.mem_read(s["macaddr"], 6) == generated and not cold.events
    assert cold.flash()[0xFF000:] == blank[0xFF000:]
    print("Concurrent saves, MAC override, invalid keys, blank chip, missed writes and factory retention OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rom", type=Path)
    parser.add_argument("previous", type=Path, help="Mbed or earlier FreeRTOS serial image")
    parser.add_argument("current", type=Path, help="current FreeRTOS serial image")
    parser.add_argument(
        "--source-elf",
        type=Path,
        help="previous ELF, defaults to the adjacent .elf or pinned Mbed 1.18.332 release symbols",
    )
    parser.add_argument("--target-elf", type=Path, default=Path(__file__).resolve().parents[1] / "bin/app.elf")
    parser.add_argument(
        "--extended",
        action="store_true",
        help="also exercise storage failures, interruptions, damaged uploads and the bootloader size limit",
    )
    args = parser.parse_args()
    if not __debug__:
        parser.error("Assertions are required, run without -O")
    rom = args.rom.read_bytes()
    assert hashlib.sha256(rom).hexdigest() == ROM_HASH, "Expected the 64 KiB revision 4 RDA5981 ROM"
    source_elf = args.source_elf or args.previous.with_suffix(".elf")
    if args.source_elf is None and not source_elf.exists():
        source_elf = None
    previous = Firmware("Mbed", args.previous, source_elf)
    if "uxCriticalNesting" in previous.symbols:
        previous.name = "previous FreeRTOS"
    current = Firmware("FreeRTOS", args.current, args.target_elf)
    assert "uxCriticalNesting" in current.symbols
    assert previous.serial[: HEADER - BOOT] == current.serial[: HEADER - BOOT]
    assert previous.raw != current.raw, "Round trip requires two different firmware images"
    if args.extended:
        check_persistence(rom, current)
    # Guard partition table and system data with a non-blank pattern.
    # EasyFlash starts erased and is populated by the previous firmware.
    flash = bytearray(bytes(range(256)) * 4096)
    flash[BOOT:0xFE000] = b"\xff" * (0xFE000 - BOOT)
    # Guard the full 80 KiB legacy LittleFS range on both sides of the upgrade.
    files = bytes(range(256)) * ((ENV - 0xE0000) // 256)
    flash[0xE0000:ENV] = files
    flash[BOOT : BOOT + len(previous.serial)] = previous.serial
    board = Board(rom, bytes(flash))
    board.boot(previous)
    cfg = None
    for source, target in [(previous, current), (current, previous)]:
        staged, cfg = board.application(source, target.image, cfg)
        assert staged[0xE0000:ENV] == files
        loader = Board(rom, staged)
        installed = loader.boot(target, install=True)
        assert installed[0xE0000:ENV] == files
        if args.extended:
            print("Interrupted upload and bad compressed CRC must keep", source.name)
            Board(rom, board.snapshots[OTA + 0x4000]).boot(source)
            damaged = bytearray(staged)
            damaged[OTA + 4096] ^= 1
            Board(rom, bytes(damaged)).boot(source)
            print("Power loss during programming and after header commit must recover", target.name)
            for point in (APP + 0x10000, HEADER):
                recovered = Board(rom, loader.snapshots[point])
                result = recovered.boot(target, install=point != HEADER, cleanup=point == HEADER)
                assert result == installed
            if source is previous:
                check_limit(rom, source, target, staged)
        board = Board(rom, installed)
        board.boot(target)
    board.application(previous, None, cfg)
    print(previous.name, "-> FreeRTOS ->", previous.name, "OK")


if __name__ == "__main__":
    main()
