"""Exercise application UART and SDK interrupt handlers in the RDA_UART_TCP=1 build."""

import argparse
from pathlib import Path
import struct
import subprocess

from unicorn import Uc, UC_ARCH_ARM, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE, UC_MODE_MCLASS, UC_MODE_THUMB
from unicorn.arm_const import UC_CPU_ARM_CORTEX_M4, UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_SP, UC_ARM_REG_PRIMASK

UART0, UART1 = 0x40012000, 0x40180000
IER, IIR, LCR, MCR, LSR, FSR = 4, 8, 12, 16, 20, 32
FULL = 1 << 19
IFCTRL, MUX_B, MUX_D = 0x40001020, 0x40001048, 0x40001058
SECONDARY = 26  # OBK_FLAG_USE_SECONDARY_UART
APP, RAM = 0x18004000, 0x100000


def test(sdk):
    app = sdk / "bin/app"
    symbols = {}
    for line in subprocess.check_output(["arm-none-eabi-nm", "-n", app.with_suffix(".elf")], text=True).splitlines():
        fields = line.split()
        if len(fields) == 3:
            symbols[fields[2]] = int(fields[0], 16)
    assert "HAL_UART_Init" in symbols, "Build with RDA_UART_TCP=1 to link the application UART"
    u = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    u.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
    for base, size in [(APP, 0x100000), (RAM, 0x20000), (0x180000, 0x18000),
                       (0x40000000, 0x200000), (0x42020000, 0x1000), (0xE000E000, 0x2000)]:
        u.mem_map(base, size)
    u.mem_write(APP, app.with_suffix(".bin").read_bytes())
    u.mem_write(symbols["__data_start__"], bytes(u.mem_read(
        symbols["__etext"], symbols["__data_end__"] - symbols["__data_start__"])))

    def read(addr):
        return int.from_bytes(u.mem_read(addr, 4), "little")

    def write(addr, value):
        u.mem_write(addr, struct.pack("<I", value))

    def call(name, *args, budget=500000):
        stack = 0x11FFF0
        u.reg_write(UC_ARM_REG_SP, stack)
        u.reg_write(UC_ARM_REG_LR, APP | 1)
        for i, value in enumerate(args):
            if i < 4:
                u.reg_write(UC_ARM_REG_R0 + i, value)
            else:
                write(stack + (i - 4) * 4, value)
        pc = symbols[name] if isinstance(name, str) else name
        u.emu_start(pc | 1, APP, count=budget)
        assert u.reg_read(UC_ARM_REG_PC) == APP, (name, "did not return")
        return u.reg_read(UC_ARM_REG_R0)

    write(0xE000ED08, RAM)  # VTOR points to writable RAM.
    write(symbols["uxCriticalNesting"], 0)
    call("vPortInitialiseBlocks")

    # DLH aliases IER while the divisor latch is selected.
    def latch(cpu, kind, addr, size, value, base):
        if value & 0x80:
            interrupts[base] = read(base + IER)
        elif read(addr) & 0x80:
            write(base + IER, interrupts[base])

    interrupts = {}
    for base in (UART0, UART1):
        u.hook_add(UC_HOOK_MEM_WRITE, latch, base, begin=base + LCR, end=base + LCR)

    def init(secondary, flow=False):
        call("CFG_SetFlag", SECONDARY, int(secondary))
        assert call("HAL_UART_Init", 9600, 0, int(flow), 0xFFFFFFFF, 0xFFFFFFFF)
        active, old = (UART1, UART0) if secondary or flow else (UART0, UART1)
        assert read(active + IER) & 1 and not read(old + IER) & 1
        assert bool(read(symbols["console_enabled"])) == (active == UART1)
        assert bool(read(IFCTRL) & 4) == flow
        if active == UART1:
            assert bool(read(UART1 + MCR) & 32) == flow

    def rx(base, value, ready=True):
        irq = 7 if base == UART0 else 9
        vector = read(RAM + (16 + irq) * 4)
        assert vector == symbols["uart0_irq" if irq == 7 else "uart1_irq"] | 1
        write(base + IIR, 4)
        write(base + LSR, int(ready))
        write(base, value)
        call(vector)

    # Pre-init TX must not touch the uninitialised serial object.
    call("HAL_UART_SendByte", 0xA5)
    init(False)  # Install both vectors so we can inject a late IRQ after switching.
    def teardown(cpu, kind, addr, size, value, data):
        if read(addr) & 1 and not value & 1 and not read(UART0 + LCR) & 0x80:
            assert cpu.reg_read(UC_ARM_REG_PRIMASK), "IRQ teardown exposed a stale callback"
    u.hook_add(UC_HOOK_MEM_WRITE, teardown, begin=UART0 + IER, end=UART0 + IER)
    for parity, bits in [(2, 0x1B), (1, 0x0B), (0, 3)]:
        assert call("HAL_UART_Init", 9600, parity, 0, 0xFFFFFFFF, 0xFFFFFFFF)
        assert read(UART0 + LCR) & 63 == bits
        assert not u.reg_read(UC_ARM_REG_PRIMASK)
    write(MUX_D, 2 << 6 | 2 << 9)
    init(True)
    assert read(MUX_B) & 0x1F8 == 5 << 3 | 5 << 6
    assert read(MUX_D) & 0xFC0 == 0
    ring = symbols["uartbuf"]
    fifo_reads = []
    hook = u.hook_add(UC_HOOK_MEM_READ, lambda *args: fifo_reads.append(1), begin=UART1, end=UART1)
    rx(UART1, 0xFF)
    assert len(fifo_reads) == 1, "Early RX must drain RBR"
    fifo_reads.clear()
    assert not read(ring), "RX allocated a buffer inside the ISR"
    call("UART_InitReceiveRingBufferEx", 0, 32)
    assert read(ring)
    rx(UART1, 0xAB, ready=False)
    u.hook_del(hook)
    assert not fifo_reads and read(ring + 8) == 0

    # Every alternate mux setting, including SPI (1) and PWM (4), must survive
    # unless that specific pad was still owned by UART1.
    for mux, start, function, flow in [(MUX_D, 2, 2, False), (MUX_B, 1, 5, True)]:
        for i in range(8):
            a, b = i, 7 - i
            shift = start * 3
            write(mux, (a | b << 3) << shift)
            init(True, flow)
            expected = (0 if a == function else a) | ((0 if b == function else b) << 3)
            assert (read(mux) >> shift) & 63 == expected, (mux, i)
    for i, (secondary, flow) in enumerate([(False, True), (True, False), (True, True), (False, False)]):
        init(secondary, flow)
        assert read(MUX_D) & 63 == (0x12 if flow else 0)
        if flow:
            assert read(MUX_D) & 0xFFF == 0x492
            # A late UART0 console setup must leave UART1 RTS/CTS active.
            call("serial_init", symbols["stdio_uart"], 1, 0)  # PA1 TX, PA0 RX
            assert read(IFCTRL) & 4 and read(UART1 + MCR) & 32
        active, old = (UART1, UART0) if secondary or flow else (UART0, UART1)
        rx(active, 0x80 + i)
        rx(old, 0xFF)
        assert read(ring + 8) == i + 1 and u.mem_read(read(ring) + i, 1)[0] == 0x80 + i
    init(True, True)
    write(MUX_D, (read(MUX_D) & ~63) | 1 | 4 << 3)
    init(True)
    assert read(MUX_D) & 63 == 1 | 4 << 3, "Teardown clobbered a reassigned CTS/RTS pad"
    print("UART1 alternate mux, flow control, console, port changes and vectored RX OK")

    # The ISR must never observe a partial replacement of a live ring.
    def replacing(cpu, kind, addr, size, value, data):
        assert cpu.reg_read(UC_ARM_REG_PRIMASK) == 1, "RX can see partial ring"
    hook = u.hook_add(UC_HOOK_MEM_WRITE, replacing, begin=ring, end=ring + 15)
    call("UART_InitReceiveRingBufferEx", 0, 4)
    u.hook_del(hook)
    assert not u.reg_read(UC_ARM_REG_PRIMASK)
    assert read(ring + 4) == 4 and not read(ring + 8) and not read(ring + 12)
    saved = bytes(u.mem_read(ring, 16))
    call("UART_InitReceiveRingBufferEx", 0, 0x100000)
    assert bytes(u.mem_read(ring, 16)) == saved
    for i in range(6):
        rx(UART1, i)
    assert read(ring + 8) == 2 and read(ring + 12) == 3
    assert u.mem_read(read(ring), 4) == bytes([4, 5, 2, 3])
    print("Atomic RX ring replacement, allocation failure and wraparound OK")

    # Full then available must result in exactly one write. FSR bit 24 alone
    # must never block TX. Leave a permanently full FIFO unchanged.
    for base in (UART0, UART1):
        init(base == UART1)
        tx = []
        def sent(cpu, kind, addr, size, value, data):
            tx.append(value)
        def available(cpu, kind, addr, size, value, data):
            nonlocal polls
            polls += 1
            assert not tx
            if polls == 4:
                write(addr, 0)

        writer = u.hook_add(UC_HOOK_MEM_WRITE, sent, begin=base, end=base)
        for status in (0, 1 << 24):
            write(base + FSR, status)
            call("HAL_UART_SendByte", 0x55)
            assert tx == [0x55]
            tx.clear()
        polls = 0
        write(base + FSR, FULL)
        hook = u.hook_add(UC_HOOK_MEM_READ, available, begin=base + FSR, end=base + FSR)
        call("HAL_UART_SendByte", 0xA5)
        u.hook_del(hook)
        assert polls >= 4 and tx == [0xA5]
        tx.clear()
        write(base + FSR, FULL)
        write(UART0 + FSR, FULL)  # Timeout reporting cannot rely on the console either.
        call("HAL_UART_SendByte", 0xAA, budget=100000000)
        assert not tx
        write(base + FSR, 0)
        call("HAL_UART_SendByte", 0x42)
        assert tx == [0x42]
        u.hook_del(writer)
    print("UART0 and UART1 pre-init, FIFO polling, timeout and TX recovery OK")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("UART checks require assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk", type=Path)
    test(parser.parse_args().sdk)
