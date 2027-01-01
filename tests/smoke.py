"""Run selected Thumb functions in the OpenRDA5981_ALT firmware. No radio or boot ROM."""

import sys, subprocess, struct, pathlib
from unicorn import *
from unicorn.arm_const import *

path = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".") / "bin/app"
raw = path.with_suffix(".bin").read_bytes()
syms = subprocess.check_output(
    ["arm-none-eabi-nm", "-n", "-S", str(path.with_suffix(".elf"))], text=True
)
s = {}
size = {}
for line in syms.splitlines():
    f = line.split()
    if len(f) >= 3 and f[0][0] in "0123456789abcdef":
        s.setdefault(f[-1], int(f[0], 16))
        if len(f) == 4:
            size[f[-1]] = int(f[1], 16)


def rd(a):
    return struct.unpack("<I", u.mem_read(a, 4))[0]


def wr(a, n):
    u.mem_write(a, struct.pack("<I", n))


def reg(r=0):
    return u.reg_read(UC_ARM_REG_R0 + r)


startup_test=False
def hook(u, a, n, d):
    global stopped
    if a in names:
        name = names[a]
        trace.append(name)
        if name in stops or name == "vAssertCalled":
            stopped = name
            u.emu_stop()
        elif startup_test and name in ("maclib_init","sys_arch_sem_wait"):
            # Assume radio ready and a completed tcpip thread startup. Do
            # exercise the real lwIP, netif and FreeRTOS creation paths.
            if name=="sys_arch_sem_wait":
                assert reg()==s["rda_lwip_tcpip_inited"]
                u.mem_write(s["rda_lwip_tcpip_init_flag"], b"\x01")
            u.reg_write(UC_ARM_REG_R0, 0)
            u.reg_write(UC_ARM_REG_PC, u.reg_read(UC_ARM_REG_LR))
        elif name in ("rda5981_read_flash", "rda5981_write_flash", "rda5981_erase_flash"):
            addr, ptr, length = reg(), reg(1), reg(2)
            if name != "rda5981_read_flash":
                assert 0xf4000 <= addr < 0xfe000
            if name == "rda5981_read_flash":
                assert addr >= 4096 and addr + length <= len(flash)
                u.mem_write(ptr, bytes(flash[addr:addr+length]))
            elif name == "rda5981_write_flash":
                assert length == 256 and addr % 256 == 0 and ptr % 4 == 0
                for i, b in enumerate(u.mem_read(ptr, length)):
                    if fail_write: continue
                    flash[addr+i] &= b
            else:
                assert addr % 4096 == 0 and ptr == 4096
                flash[addr:addr+4096] = bytes([255])*4096
            u.reg_write(UC_ARM_REG_R0, 0)
            u.reg_write(UC_ARM_REG_PC, u.reg_read(UC_ARM_REG_LR))
        elif name == "rda5981_flash_read_mac_addr":
            u.mem_write(reg(), bytes.fromhex("001122334455"))
            u.reg_write(UC_ARM_REG_R0, 0)
            u.reg_write(UC_ARM_REG_PC, u.reg_read(UC_ARM_REG_LR))
        elif name in (
            "rda_ccfg_boot",
            "__wrap_printf",
            "SystemCoreClockUpdate",
            "__wrap_puts",
            "puts",
        ):
            u.reg_write(UC_ARM_REG_PC, u.reg_read(UC_ARM_REG_LR))


def start(trace_code=True):
    global u, trace, stops, names
    u = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    u.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
    for addr, sz in [
        (0x17fff000, 0x1000),  # SPI controller, no response unless modelled
        (0x18004000, 0x100000),
        (0x100000, 0x20000),
        (0x180000, 0x18000),
        (0x20000000, 0x2000),  # test input buffers outside heap_5
        (0x40000000, 0x130000),
        (0xE000E000, 0x2000),
    ]:
        u.mem_map(addr, sz)
    u.mem_write(0x18004000, raw)
    u.mem_write(
        s["__data_start__"],
        bytes(u.mem_read(s["__etext"], s["__data_end__"] - s["__data_start__"])),
    )
    names = {v: k for k, v in s.items() if v >= 0x18004000}
    if trace_code:
        u.hook_add(UC_HOOK_CODE, hook)
    stops = set()
    wr(s["uxCriticalNesting"], 0)
    wr(0xE000ED08, 0x100000)
    u.mem_write(s["ucMaxSysCallPriority"], b"\x80")


def run(fn, *args, stop=(), irq=0):
    global stopped, trace, stops
    trace = []
    stopped = None
    stops = set(stop)
    u.reg_write(UC_ARM_REG_SP, 0x11FFF0)
    u.reg_write(UC_ARM_REG_LR, 0x18004001)
    u.reg_write(UC_ARM_REG_IPSR, irq)
    wr(0xE000ED04, irq)
    for i, v in enumerate(args):
        u.reg_write(UC_ARM_REG_R0 + i, v)
    try:
        # A dirty pin layout can trigger EasyFlash garbage collection on this tick.
        limit = 6000000 if fn == "Main_OnEverySecond" else 1500000
        u.emu_start(s[fn] | 1, 0x18004000, count=limit)
    except Exception:
        print(trace, hex(u.reg_read(UC_ARM_REG_PC)))
        raise
    if stopped == "vAssertCalled":
        print("ASSERT", bytes(u.mem_read(reg(), 85)).split(b"\0")[0], reg(1))
    assert stopped or u.reg_read(UC_ARM_REG_PC) == 0x18004000
    return reg()



def probe_flash(jedec, second=None, stuck=False, wip=False):
    spi = 0x17fff000
    fifo = []
    ids = iter((jedec, jedec if second is None else second))
    def access(uc, kind, addr, size, value, data):
        assert size == 4 and uc.reg_read(UC_ARM_REG_PRIMASK)
        assert 0x100000 <= uc.reg_read(UC_ARM_REG_PC) < 0x120000
        if kind == UC_MEM_WRITE and addr == spi:
            assert value in (5, 0x9f) and rd(spi + 4) == 0x300
            fifo[:] = [int(wip)] if value == 5 else next(ids).to_bytes(3, "big")
        if kind == UC_MEM_READ and addr == spi + 16:
            wr(addr, fifo.pop(0) if fifo else 0)
    wr(spi + 4, 0x10000)
    wr(spi + 12, int(stuck))
    saved = u.reg_read(UC_ARM_REG_PRIMASK)
    h = u.hook_add(UC_HOOK_MEM_READ | UC_HOOK_MEM_WRITE, access, begin=spi, end=spi + 16)
    run("rda5981_detect_flash_size")
    u.hook_del(h)
    assert u.reg_read(UC_ARM_REG_PRIMASK) == saved and rd(spi + 4) == 0x10000
    return run("HAL_RDA5981_FlashLength")

start()
for code in (0x14, 0x15, 0x16, 0x34, 0x35, 0x36):
    assert probe_flash(0xc84000 | code) == 1 << (code & 31)
for invalid in (0, 0xffffff, 0x004016, 0xff4015, 0xc80016, 0xc84013, 0xc84017, 0xc84037):
    assert probe_flash(invalid) == 0x100000
assert probe_flash(0xc84016, 0xc84015) == 0x100000
assert probe_flash(0xc84016, stuck=True) == 0x100000
assert probe_flash(0xc84016, wip=True) == 0x100000
print("JEDEC IDs, bounded timeouts, mismatched reads and 1 MiB fallback OK")

start()
base = s["__IramLeft"]
end = s["__StackLimit"]
assert end == 0x11f000 and s["__StackTop"] == 0x120000
assert s["__HeapBase"] == 0x180000 and s["__HeapLimit"] == 0x198000
run("vPortInitialiseBlocks")
available=rd(s["xFreeBytesRemaining"])
print("heap regions", hex(base), hex(end), "total free", available)
assert available == end-base + 0x18000 - 16
# Exercise the last byte of both banks, including the former libc reserve.
for lo, hi in ((base, end), (0x180000, 0x198000)):
    p = run("pvPortMalloc", hi - lo - 16)
    assert p == lo + 8 and p % 8 == 0
    u.mem_write(hi - 9, b"Z")
    run("vPortFree", p)
    assert rd(s["xFreeBytesRemaining"]) == available

# When the two regions are completely allocated the free list can consist
# solely of its end marker. The debug report must be safe in this state.
stats = 0x20000000
for reverse in (False, True):
    iram = run("pvPortMalloc", end - base - 16)
    dram = run("pvPortMalloc", 0x18000 - 16)
    assert iram and dram and run("_malloc_r", rd(s["_impure_ptr"]), 1) == 0
    run("vPortGetHeapStats", stats)
    # Available bytes, largest block, smallest block and number of blocks.
    assert not stopped and bytes(u.mem_read(stats, 16)) == bytes(16)
    for block in ((dram, iram) if reverse else (iram, dram)):
        run("_free_r", rd(s["_impure_ptr"]), block)
    run("vPortGetHeapStats", stats)
    assert rd(stats) == available and rd(stats + 4) == 0x18000 - 8
    assert rd(stats + 8) == end - base - 8 and rd(stats + 12) == 2
print("Heap exhaustion, debug statistics and recovery in both free orders OK")

start()
run("entry_main", stop=["vTaskStartScheduler"])
assert stopped == "vTaskStartScheduler"
first = rd(s["sys_arch_protect_mutex"])
run("lwip_init", stop=["mem_init"])
second = rd(s["sys_arch_protect_mutex"])
print("lwIP protection mutex before/after lwip_init", hex(first), hex(second))
assert first == 0 and second != 0 and first != second
start()
run("vPortInitialiseBlocks")
for t in (4294967, 4294968):
    wr(s["xTickCount"], t)
    value = run("rda_get_cur_time_ms")
    print("tick", t, "ms", value)
    assert value == t
for ms in [0, 1, 2000, 0xFFFFFFFF]:
    run("rda_queue_recv", 0x180800, 0x180800, ms, stop=["xQueueReceive"])
    print("wait request", ms, "ticks", reg(2))
    assert stopped == "xQueueReceive" and reg(2) == ms


def mac_setup():
    # Fake NMAC identification. Run library callback registration up to PHY reset.
    wr(0x40020038, 0x4E4D4143)
    run("maclib_init", stop=["reset_phy_machw"])
    assert stopped == "reset_phy_machw" and rd(s["g_mac_int_vector"]) == 8
    assert rd(s["g_mbed_funcs"] + 56) == s["mltask_wakeup_cb"] + 1
    run("create_mac_interrupts")
    assert rd(0x100000 + 24 * 4) == s["mac_isr"] + 1
    assert u.mem_read(0xE000E408, 1)[0] == 248


mac_setup()
for cb, arg in [("wland_deauth_timer", 0x180800), ("mgmt_timeout_alarm_fn", 128)]:
    if cb == "mgmt_timeout_alarm_fn":
        run("create_mac1_alarms")
        ctx = rd(s["g_mgmt_alarm_handle_ap"])
    else:
        ctx = run("rda_alarm_create", s[cb] | 1, arg)
    assert ctx and rd(ctx)
    run("rda_timewrapper", rd(ctx), 0xDEADBEEF, stop=[cb])
    print(
        stopped,
        "timer",
        hex(rd(ctx)),
        "arg",
        hex(arg),
        "R0,R1",
        hex(reg()),
        hex(reg(1)),
    )
    assert stopped == cb
    assert reg() == rd(ctx) and reg(1) == arg
for sleep in (0, 1):
    start()
    run("vPortInitialiseBlocks")
    mac_setup()
    run("sys_sem_new", s["g_maclib_sem_sleep"], 0)
    sem = rd(s["g_maclib_sem_sleep"])
    if sleep:
        run("mltask_sleep_cb", stop=["sys_arch_sem_wait"])
        assert stopped == "sys_arch_sem_wait"
    assert rd(s["g_maclib_sleep_flag"]) == sleep
    wr(0x40020580, 4)
    wr(0x40020584, 0)
    run("mac_isr", 8, irq=24)
    print("IRQ 8, sleeping", sleep, trace, "sem count", rd(sem + 56))
    assert stopped is None and rd(sem + 56) == sleep and "acknowledge_interrupt" in trace
    if sleep:
        assert "xQueueGiveFromISR" in trace
# Exercise the direct lwIP posts the RDA archive uses. Empty waiter list.
start()
run("vPortInitialiseBlocks")
mac_setup()
mb = s["maclib_mbox"]
run("sys_mbox_new", mb, 1)
for irq in [0, 24]:
    run("sys_mbox_trypost", mb, 0x180800, irq=irq)
    print("mbox post exception", irq, "result", reg() & 255, trace)
    assert (
        stopped is None
        and ("xQueueGenericSendFromISR" if irq else "xQueueGenericSend") in trace
    )
    assert (reg() & 255) == (255 if irq else 0)
    run("xQueueReceive", rd(mb), 0x180804, 0)
    assert rd(0x180804) == 0x180800
    if not irq:
        run("sys_mbox_trypost", mb, 0x180800)
run("sys_mbox_trypost", mb, 0x180800, irq=24)
assert stopped is None and reg() & 255 == 0 and "xQueueGenericSendFromISR" in trace
print("IRQ post to empty mailbox succeeded")
run("sys_sem_new", s["g_maclib_sem_sleep"], 0)
run("sys_sem_signal", s["g_maclib_sem_sleep"])
assert "xQueueGenericSend" in trace and rd(rd(s["g_maclib_sem_sleep"]) + 56) == 1
print("task semaphore signal succeeded")
for outer, inner in [("vPort", "rda"), ("rda", "vPort")]:
    start()
    critical = {
        "vPort": ["vPortEnterCritical", "vPortExitCritical"],
        "rda": ["rda_critical_sec_start", "rda_critical_sec_end"],
    }
    masks = []
    for fn in [
        critical[outer][0],
        critical[inner][0],
        critical[inner][1],
        critical[outer][1],
    ]:
        run(fn)
        masks.append(hex(u.reg_read(UC_ARM_REG_BASEPRI)))
    print("nested", outer, inner, "BASEPRI", masks)
    assert masks == ["0x80", "0x80", "0x80", "0x0"]
# Actual FreeRTOS lists in this 32-bit build. Queue_t.xTasksWaitingToReceive
# is at offset 36. Select a low priority task with a higher one waiting.
for mode in ("mailbox", "semaphore"):
    start()
    run("vPortInitialiseBlocks")
    mac_setup()
    if mode == "mailbox":
        slot = s["maclib_mbox"]
        run("sys_mbox_new", slot, 1)
    else:
        slot = s["g_maclib_sem_sleep"]
        run("sys_sem_new", slot, 0)
        run("mltask_sleep_cb", stop=["sys_arch_sem_wait"])
        wr(0x40020580, 4)
        wr(0x40020584, 0)
    high = 0x180300
    low = 0x180304
    for priority, addr in [(3, low), (16, high)]:
        wr(0x11FFF0, priority)
        wr(0x11FFF4, addr)
        assert run("xTaskCreate", s["obk_task"] | 1, 0, 256, 0) == 1
    assert rd(s["pxCurrentTCB"]) == rd(high)
    eventlist = rd(slot) + 36
    u.reg_write(UC_ARM_REG_PRIMASK, 1)
    run("vTaskPlaceOnEventList", eventlist, 0xFFFFFFFF)
    run("vTaskSwitchContext")
    u.reg_write(UC_ARM_REG_PRIMASK, 0)
    assert rd(s["pxCurrentTCB"]) == rd(low) and rd(eventlist) == 1
    if mode == "mailbox":
        result = run("sys_mbox_trypost", slot, 0x180800, irq=24)
        assert result == 0
    else:
        run("mac_isr", 8, irq=24)
    pend = bool(rd(0xE000ED04) & (1 << 28))
    print(
        mode,
        "IRQ with waiting task, PendSV requested",
        pend,
        "still waiting",
        rd(eventlist),
    )
    assert pend
    assert stopped is None and rd(eventlist) == 0
    run("vTaskSwitchContext")
    assert rd(s["pxCurrentTCB"]) == rd(high)

start()
vectors=struct.unpack_from("<16I",raw)
for i,sym in [(0,"__StackTop"),(1,"Reset_Handler"),(11,"SVC_Handler"),(14,"PendSV_Handler"),(15,"SysTick_Handler")]:
    assert vectors[i]==s[sym]+(i!=0), (i, hex(vectors[i]),sym)
u.mem_write(0x100080,b'\xa5'*(0x1e000))
run("Reset_Handler", stop=["vTaskStartScheduler"])
assert stopped == "vTaskStartScheduler" and rd(s["pxCurrentTCB"])
for mode,expected in [(0,"001122334455"),(1,"041122334455")]:
    run("rda59xx_get_macaddr",0x20000000,mode)
    assert bytes(u.mem_read(0x20000000,6)).hex()==expected
run("WiFI_GetMacAddress",0x20000000)
assert bytes(u.mem_read(0x20000000,6)).hex()=="001122334455"
print("reset, vector table, factory MAC, AP MAC OK")
start()
run("vPortInitialiseBlocks")
fail_write=False
flash=bytearray([255])*0x100000
addr=0xf40fc
ptr=0x20000020
data=bytes(i%251 for i in range(530))
u.mem_write(ptr,data)
assert run("HAL_FlashWrite",ptr,len(data),addr)==0
assert flash[addr-1:addr+531]==b'\xff'+data+b'\xff'
fail_write=True
assert run("HAL_FlashWrite",ptr,len(data),addr+1024)==0xffffffff
fail_write=False
assert run("HAL_FlashRead",ptr,len(data),addr)==0 and bytes(u.mem_read(ptr,530))==data
for location,length in [(0xf3fff,1),(0xfdfff,2),(0xfe000,1),(0xffffffff,7),(0xf4000,0xffffffff)]:
    assert run("HAL_FlashWrite",ptr,length,location)==0xffffffff
for location in (0xf3000,0xf4001,0xfe000,0xff000,0x1f4000):
    assert run("HAL_FlashEraseSector",location)==0xffffffff
assert run("HAL_FlashEraseSector",0xf4000)==0
assert all(i==255 for i in flash)
print("NOR page split, readback, failed programming, erase and range checks OK")
for repeat in range(2):
    start()
    run("vPortInitialiseBlocks")
    wr(0x11FFF0, 15)
    wr(0x11FFF4, 0)
    assert run("xTaskCreate",s["obk_task"]|1,0,2048,0) == 1
    if not repeat:
        u.mem_write(ptr,data)
        assert run("HAL_Configuration_SaveConfigMemory",ptr,len(data)) == 1, (trace[-10:],stopped)
    assert run("HAL_Configuration_ReadConfigMemory",ptr,len(data)) == len(data), (trace[-10:],stopped)
    assert bytes(u.mem_read(ptr,len(data)))==data
print("EasyFlash save, read, power-cycle and reload OK")
start()
run("vPortInitialiseBlocks")
assert "_sbrk" not in s and "_sbrk_r" not in s
# Grow into a preceding hole with overlapping data. Including the following
# hole lets heap_5 return a 32-byte block instead of wasting a 16-byte tail.
left, p, right, guard = [run("pvPortMalloc", n) for n in (32, 256, 8, 8)]
payload = bytes(range(256))
u.mem_write(p, payload)
run("vPortFree", left)
run("vPortFree", right)
before = rd(s["xFreeBytesRemaining"])
q = run("__wrap_realloc", p, 280)
assert q == left and bytes(u.mem_read(q, 256)) == payload
assert rd(s["xFreeBytesRemaining"]) == before - 24
assert run("__wrap_realloc", q, 0xffffffff) == 0
assert trace.count("vApplicationMallocFailedHook") == 1
assert bytes(u.mem_read(q, 256)) == payload
run("vPortFree", q)
run("vPortFree", guard)
assert rd(s["xFreeBytesRemaining"]) == available
print("Overlapping realloc, free space and failure recovery OK")
# Cross the newlib and public allocation APIs in both directions.
reent = rd(s["_impure_ptr"])
p = run("_calloc_r", reent, 47, 4)
assert p and bytes(u.mem_read(p, 188)) == bytes(188)
u.mem_write(p, bytes(range(188)))
q = run("__wrap_realloc", p, 94000)
assert q >= 0x180000 and q + 94000 <= 0x198000
assert run("_realloc_r", reent, q, 0x7fffffff) == 0
assert rd(reent) == 12 and bytes(u.mem_read(q, 188)) == bytes(range(188))
run("_free_r", reent, q)
p = run("__wrap_malloc", 16)
assert p and run("_realloc_r", reent, p, 0) == 0
p = run("_malloc_r", reent, 100)
assert p
run("__wrap_free", p)
assert run("_calloc_r", reent, 0x40000000, 4) == 0
assert rd(s["xFreeBytesRemaining"]) == available
assert run("__wrap_calloc",0x40000000,4)==0
import random
rng=random.Random(5981)
slots={}
for i in range(1000):
    k=rng.randrange(24)
    old,v=slots.get(k,(0,b''))
    length=rng.choice([0,0,1,3,256,1024,8192,16000,55000,rng.randrange(1,3000)])
    if old and not length:
        if i % 3:
            run("_free_r", reent, old)
        else:
            run("vPortFree", old)
        del slots[k]
        continue
    if length and i % 2:
        ptr = run("_realloc_r", reent, old, length)
    else:
        ptr = run("__wrap_realloc", old, length)
    assert not stopped, i
    if not ptr:
        if old: assert bytes(u.mem_read(old,len(v)))==v
        continue
    assert (base <= ptr < ptr+length <= end or 0x180000 <= ptr < ptr+length <= 0x198000), (i,hex(ptr),length)
    count=min(len(v),length)
    if count: assert bytes(u.mem_read(ptr,count))==v[:count],(i,k,length,len(v))
    new=bytes([i%251])*length
    u.mem_write(ptr,new)
    slots[k]=(ptr,new)
for ptr,v in slots.values():
    assert bytes(u.mem_read(ptr,len(v)))==v
    run("vPortFree", ptr)
assert rd(s["xFreeBytesRemaining"])==available,(rd(s["xFreeBytesRemaining"]), available)
print("1000 mixed allocator operations OK, all space recovered")
# newlib keeps a cache for decimal conversion. It must stabilise after warm-up.
for iteration in range(4):
    for num in (b"31.45", b"1.234567890123456789e-200", b"9.99999999999999e298"):
        u.mem_write(0x20000000, num + b"\0")
        run("atof", 0x20000000)
        assert struct.pack("<II", reg(), reg(1)) == struct.pack("<d", float(num))
    if iteration == 0:
        warm = rd(s["xFreeBytesRemaining"])
    assert rd(s["xFreeBytesRemaining"]) == warm < available
print("Unified newlib / FreeRTOS heap, decimal cache charged bytes", available - warm)

def nvic_read(uc, access, address, size, value, data):
    uc.mem_write(address,bytes([uc.mem_read(address,1)[0] & 0xf8]))
start()
u.hook_add(UC_HOOK_MEM_READ,nvic_read,begin=0xe000e400,end=0xe000e400)
wr(0xe000ed08,0)
u.mem_write(0x100000,b'\xa5'*0x1e000)
run("Reset_Handler",stop=["prvPortStartFirstTask"])
assert stopped=="prvPortStartFirstTask", trace[-20:]
assert rd(0xe000ed08)==0x100000 and bytes(u.mem_read(0x100000,124))==raw[:124]
assert rd(s['xIdleTaskHandles']) and rd(s['xTimerTaskHandle'])
assert rd(0xe000e014) == rd(s["SystemCoreClock"])//1000-1
assert rd(s["uxCriticalNesting"])==0
tcb=rd(s['pxCurrentTCB'])
assert rd(rd(tcb)+15*4) & ~1 == s['obk_task']
print("Reset to first task launch, RAM vector remap, SysTick reload and task stack OK")
startup_test=True
u.reg_write(UC_ARM_REG_BASEPRI,0)
u.reg_write(UC_ARM_REG_PRIMASK,0)
run("obk_task",0,stop=["rda_msleep","vTaskDelay"])
assert stopped in ("rda_msleep","vTaskDelay"),trace[-12:]
assert "maclib_init" in trace and "netif_add" in trace and "sys_thread_new" in trace
assert rd(s["uxCurrentNumberOfTasks"])==7,rd(s["uxCurrentNumberOfTasks"])
assert rd(s["rda_lwip_tcpip_inited"])==0
print("STA netif and 7 task contexts allocated, simulated TCP/IP ack and radio init")

# Exercise the linked vendor AP getter with a simulated station and changing
# signed samples in the Wi-Fi library's bss_info. Verify fallback and STA gating.
wr(s["module_state"], 4)
u.mem_write(s["sta_state"], b"\x06")
u.mem_write(s["r_bss_info"] + 42, bytes([(-71) & 255]))
for sample, expected in [(-57, -57), (-62, -62), (0, -71), (64, -64)]:
    u.mem_write(s["bss_info"] + 128, bytes([sample & 255]))
    assert run("HAL_GetWifiStrength") == expected & 0xffffffff
u.mem_write(s["sta_state"], b"\0")
assert run("HAL_GetWifiStrength") == (-71 & 0xffffffff)
wr(s["module_state"], 1)
assert run("HAL_GetWifiStrength") == 0

# Before association lwIP must point to the persistent OBK device name.
device = b"OpenRDA-test\0"
u.mem_write(0x20000000, device)
wr(s["g_configInitialized"], 1)
run("CFG_SetDeviceName", 0x20000000)
run("HAL_ConnectToWiFi", 0x20000000, 0, 0, stop=["xTaskCreate"])
assert stopped == "xTaskCreate"
run("connectTask", 0, stop=["rda59xx_sta_connect"])
assert stopped == "rda59xx_sta_connect"
assert "sys_mutex_lock" in trace and "sys_mutex_unlock" in trace
hostname = rd(s["lwip_sta_netif"] + 52)
assert hostname == run("CFG_GetDeviceName")
assert bytes(u.mem_read(hostname, len(device))) == device
print("Joined AP RSSI, scan fallback and pre-DHCP hostname OK")

# Debug statistics are in bytes and must not walk stacks at normal log level.
reports = []
def capture_log(uc, addr, size, data):
    if bytes(uc.mem_read(reg(2), 12)) == b"RDA heap min":
        sp = uc.reg_read(UC_ARM_REG_SP)
        reports.append((reg(3), rd(sp), rd(sp + 4), rd(sp + 8), rd(sp + 12)))
    uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

logger = u.hook_add(UC_HOOK_CODE, capture_log, begin=s["addLogAdv"], end=s["addLogAdv"])
run("HAL_PrintNetworkInfo")
assert not stopped and not reports and "uxTaskGetStackHighWaterMark" not in trace
run("QuickTick_StartThread")
assert not stopped and rd(s["uxCurrentNumberOfTasks"]) == 8
print("Heap after Wi-Fi task creation and QuickTick", rd(s["xFreeBytesRemaining"]))
wr(s["g_loglevel"], 4)
run("HAL_PrintNetworkInfo")
assert not stopped and len(reports) == 1, (reports, trace[-20:])
minimum, largest, main_spare, timer_spare, quick_spare = reports[0]
assert 0 < minimum <= rd(s["xFreeBytesRemaining"])
assert 0 < largest <= rd(s["xFreeBytesRemaining"])
# Only initial exception frames have been placed on these synthetic stacks.
assert 5888 < main_spare < 6144 and 3840 < timer_spare < 4096
assert 3840 < quick_spare < 4096
print("Debug heap minimum, largest block and main/timer/quick spare bytes", reports[0])
u.hook_del(logger)
wr(s["g_loglevel"], 3)

# Exercise real lwIP descriptors, including a gap and descriptor reuse.
startup_test = False
capacity = run("LWIP_GetMaxSockets")
assert capacity == 20 and run("LWIP_GetActiveSockets") == 0
fds = [run("lwip_socket", 2, kind, 0) for kind in (2, 1, 2)]
assert len(set(fds)) == 3 and max(fds) < capacity
assert run("LWIP_GetActiveSockets") == 3
assert run("lwip_close", fds[1]) == 0 and run("LWIP_GetActiveSockets") == 2
assert run("lwip_socket", 2, 2, 0) == fds[1]
assert run("LWIP_GetActiveSockets") == 3
for fd in fds:
    assert run("lwip_close", fd) == 0
assert run("LWIP_GetActiveSockets") == 0
print("lwIP TCP/UDP socket metrics, close and reuse OK, capacity", capacity)

# Run one daemon message with real FreeRTOS queues and the OBK callback.
# Only the WLAND radio task and the wait between messages are simulated.
daemon = rd(s["daemon_queue"])
messages = 1
msg = 0x20000000
def daemon_step(uc, addr, size, name):
    if name == "rda_queue_recv" and trace.count(name) > messages:
        uc.reg_write(UC_ARM_REG_PC, 0x18004001)
    elif name == "rda59xx_send_wland_msg":
        uc.reg_write(UC_ARM_REG_R0, 0)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

for name in ("rda_queue_recv", "rda59xx_send_wland_msg"):
    u.hook_add(UC_HOOK_CODE, daemon_step, name, begin=s[name], end=s[name])

run("HAL_WiFi_SetupStatusCallback", s["Main_OnWiFiStatusChange"] | 1)

# Stop at the WLAND transport. The linked MAC setter/getter below check the
# actual vendor encoding without needing a radio or waiting on its semaphore.
ps_modes = []
ps_error = 0
def power_request(uc, addr, size, data):
    assert (reg(), reg(2), reg(3)) == (11, 1, 0)
    ps_modes.append(uc.mem_read(reg(1), 1)[0])
    uc.reg_write(UC_ARM_REG_R0, ps_error)
    uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

wid_fn = s["wland_fil_set_cmd_data"]
u.hook_add(UC_HOOK_CODE, power_request, begin=wid_fn, end=wid_fn)

for active, uptime, delay in [(False, 379, 15), (True, 379, 15), (False, 12, 5)]:
    wr(s["module_state"], 5)
    wr(s["g_bHasWiFiConnected"], 1)
    wr(s["g_secondsElapsed"], uptime)
    wr(s["g_timeSinceLastPingReply"], 293)
    if active:
        run("CMD_Disconnect", 0, 0, 0, 0, stop=["rda_sem_wait"])
        assert not stopped and "rda_queue_send" in trace
    else:
        u.mem_write(msg, struct.pack("<4I", 2, 2, 0, 0))  # DISCONNECT_PASSIVE
        assert run("rda_queue_send", daemon, msg, 0) == 0
    run("rda59xx_daemon", 0)
    assert not stopped and trace.count("Main_OnWiFiStatusChange") == 1, trace[-20:]
    assert rd(s["module_state"]) == 1 and rd(s["g_bHasWiFiConnected"]) == 0
    assert rd(s["g_timeSinceLastPingReply"]) == 0xffffffff and rd(s["g_connectToWiFi"]) == delay
    assert run("rda_queue_recv", daemon, msg, 0) != 0  # no SDK retry
print("Passive link loss and Disconnect command clear Wi-Fi, reset ping and schedule one OBK retry")

# Keep the linked STA state machine and lwIP netif. Simulate radio commands
# and lease timing, including a stale signal across the 32-bit tick wrap.
sta = s["lwip_sta_netif"]
run("netif_set_link_up", sta)
def station_event(uc, addr, size, name):
    result = 0
    if name == "rda_queue_send" and reg() == daemon:
        return
    if name == "netifapi_netif_common" and reg(2) != (s["dhcp_start"] | 1):
        return
    if name == "sys_arch_sem_wait" and reg() == s["lwip_sta_netif_linked"]:
        waits.append(reg(1))  # association finished but the link stayed down
    elif name == "sys_arch_sem_wait":
        assert reg() == s["lwip_sta_netif_has_addr"]
        waits.append(reg(1))
        elapsed, address, timeout = events.pop(0)
        assert 0 < elapsed <= reg(1)
        wr(s["xTickCount"], (rd(s["xTickCount"]) + elapsed) & 0xffffffff)
        wr(sta + 4, address)
        result = 0xffffffff if timeout else elapsed
    uc.reg_write(UC_ARM_REG_R0, result)
    uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

for name in ("rda59xx_del_scan_all_result", "rda59xx_scan_internal", "rda59xx_get_scan_result_special",
             "rda_queue_send", "rda59xx_set_data_rate", "rda_msleep",
             "netifapi_netif_common", "sys_arch_sem_wait"):
    u.hook_add(UC_HOOK_CODE, station_event, name, begin=s[name], end=s[name])
ip = 0x0201a8c0
for events, expected, status in [
    ([(3000, 0, False), (12000, ip, False)], [20000, 17000], 4),
    ([(20000, ip, True)], [20000], 4),
    ([(20000, 0, True)] * 4, [20000] * 4, 2),
    ([], [6000] * 4, 3),
]:
    waits = []
    success = status == 4
    if status == 3:
        run("netif_set_link_down", sta)
    wr(sta + 4, 0)
    wr(s["xTickCount"], 0xfffffc00)
    wr(s["module_state"], 1)
    # Queue before association. No radio request until IPv4 is ready.
    assert run("rda59xx_sta_power_save", 1) == 0
    messages = 2
    ps_modes.clear()
    ack = run("rda59xx_sta_connect", s["station"], stop=["rda_sem_wait"])
    assert stopped == "rda_sem_wait"
    run("rda59xx_daemon", 0)
    assert not stopped and not events and waits == expected, (stopped, waits, trace[-15:])
    assert ps_modes == ([2] if success else [])
    assert rd(s["module_state"]) == (5 if success else 1)
    assert rd(s["g_bHasWiFiConnected"]) == int(success)
    assert u.mem_read(s["g_newWiFiStatus"], 1)[0] == status
    assert run("rda_queue_recv", daemon, msg, 0) != 0
    assert run("rda_sem_wait", ack, 0) == 0
    run("rda_sem_delete", ack)
    if success:
        # Deliver a lease loss and renewal through the linked netif callback.
        messages = 1
        for addr, expected_ip in [(0, b"0.0.0.0"), (0x6301a8c0, b"192.168.1.99")]:
            wr(msg, addr)
            wr(msg + 4, 0x00ffffff)
            wr(msg + 8, 0x0101a8c0)
            run("netifapi_netif_set_addr", sta, msg, msg + 4, msg + 8)
            assert "rda59xx_sta_address_changed" in trace
            run("rda59xx_daemon", 0)
            assert not stopped and "Main_OnWiFiStatusChange" in trace
            assert rd(s["module_state"]) == 5 and rd(s["g_connectToWiFi"]) == 0
            assert rd(s["g_bHasWiFiConnected"]) == bool(addr)
            assert bytes(u.mem_read(run("HAL_GetMyIPString"), 16)).split(b"\0")[0] == expected_ip
        assert run("rda_queue_recv", daemon, msg, 0) != 0
print("STA IPv4 loss and renewal without radio reconnect OK")
print("STA stale event, late IPv4, timeout boundary, DHCP and association retries OK")

# Exercise the normal OBK boot path and scheduled commands on a fresh CPU.
# Use an erased configuration and stand in for task delays and radio bring-up.
start()
u.hook_add(UC_HOOK_MEM_READ, nvic_read, begin=0xe000e400, end=0xe000e400)
wr(0xe000ed08, 0)
flash = bytearray([255]) * 0x100000
run("Reset_Handler", stop=["prvPortStartFirstTask"])
assert stopped == "prvPortStartFirstTask"
u.reg_write(UC_ARM_REG_BASEPRI, 0)
u.reg_write(UC_ARM_REG_PRIMASK, 0)
startup_test = True
run("obk_task", 0, stop=["rda_msleep"])
assert stopped == "rda_msleep"
startup_test = False

def skip_delay(uc, addr, size, data):
    uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

for name in ("rda_msleep", "vTaskDelay"):
    u.hook_add(UC_HOOK_CODE, skip_delay, begin=s[name], end=s[name])

def stack_test(fn):
    # The harness runs a single call at a time on the 4 KiB scratch stack.
    u.mem_write(0x11f000, b"\xa5" * 4096)
    run(fn, 0)
    assert not stopped
    return len(bytes(u.mem_read(0x11f000, 4096)).lstrip(b"\xa5"))

main_used = stack_test("Main_Init")
assert "QuickTick_StartThread" in trace and "HTTPServer_Start" in trace
initial = rd(s["xFreeBytesRemaining"])
assert initial >= 100 * 1024, initial  # default build, before starting the radio
peak = 0
for cycle in range(4):
    for cmd in (b"SetChannel 1 100", b"loglevel 4", b"backlog SetChannel 1 20; SetChannel 2 25", b"loglevel 3"):
        u.mem_write(0x20000000, cmd + b"\0")
        run("RepeatingEvents_AddRepeatingEvent", 0x20000000, 0, 1, 5)
        peak = max(peak, stack_test("QuickTick"))
        assert "CMD_ExecuteCommand" in trace
    if not cycle:
        warm = rd(s["xFreeBytesRemaining"])
    assert rd(s["xFreeBytesRemaining"]) == warm, (cycle, warm, rd(s["xFreeBytesRemaining"]))
assert main_used < 3072 and peak < 3072
print("OBK init free", initial, "main/quick stack touched", main_used, peak, "steady command heap", warm)

def command(line):
    u.mem_write(0x20000000, line + b"\0")
    result = run("CMD_ExecuteCommand", 0x20000000, 0)
    assert not stopped
    return result

def flag(name):
    return u.mem_read(s[name], 1)[0]

# A short-lived task must release even the decimal conversion cache.
run("vTaskSwitchContext")
parent, state = rd(s["pxCurrentTCB"]), rd(s["_impure_ptr"])
before = rd(s["xFreeBytesRemaining"])
wr(0x11fff0, 30)  # priority and returned task handle on the caller's stack
wr(0x11fff4, 0x20001600)
assert run("xTaskCreate", s["tcp_client_thread"] | 1, 0, 1024, 0) == 1
worker = rd(0x20001600)
run("vTaskSwitchContext")
assert rd(s["pxCurrentTCB"]) == worker and rd(s["_impure_ptr"]) != state
u.mem_write(0x20000000, b"0.123456789012345678\0")
run("atof", 0x20000000)
run("vTaskSuspend", 0)
run("vTaskSwitchContext")
assert rd(s["pxCurrentTCB"]) == parent and rd(s["_impure_ptr"]) == state
run("vTaskDelete", worker)
assert rd(s["xFreeBytesRemaining"]) == before
print("Per-task newlib state and decimal cache reclaimed")

# Mirror GPIO direction bit-band writes into DIR. The wake selector must
# match a live input, even when its role is absent from the button map.
u.mem_map(0x42020000, 4096)
def gpio_direction(uc, access, addr, length, value, data):
    bit = 1 << ((addr - 0x42020200) // 4)
    wr(0x40001010, (rd(0x40001010) & ~bit) | (bit if value else 0))

u.hook_add(UC_HOOK_MEM_WRITE, gpio_direction, begin=0x42020200, end=0x4202027f)

# Exercise the web worker against short reads and the real REST dispatch.
def web_checks():
    incoming, outgoing = bytearray(), bytearray()
    uploaded = []
    def service(uc, addr, size, name):
        a, b, c = reg(), reg(1), reg(2)
        result = 0
        if name == "lwip_recv":
            result = min(c, len(incoming), chunk)
            uc.mem_write(b, bytes(incoming[:result]))
            del incoming[:result]
        elif name == "lwip_send":
            outgoing.extend(uc.mem_read(b, c))
            result = c
        elif name == "http_rest_post_flash":
            uploaded.append(rd(a + 228))  # parsed Content-Length
        uc.reg_write(UC_ARM_REG_R0, result)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    hooks = [u.hook_add(UC_HOOK_CODE, service, name, begin=s[name], end=s[name])
             for name in ("lwip_recv", "lwip_send", "lwip_close", "http_rest_post_flash")]
    def request(packet):
        incoming[:] = packet
        outgoing.clear()
        u.mem_write(0x20000000, struct.pack("<III", 3, 0, 0))
        run("tcp_client_thread", 0x20000000, stop=["rtos_suspend_thread"])
        assert stopped == "rtos_suspend_thread" and not incoming
        return bytes(outgoing)
    head = b"POST /api/ota HTTP/1.1\r\nHost: 192.168.1.1\r\nContent-Length: 4096\r\n\r\n"
    # Cover every possible first split, including the Content-Length digits.
    for chunk in range(1, len(head) + 1):
        request(head)
    assert uploaded == [4096] * len(head), uploaded
    assert not request(head[:-1]) and len(uploaded) == len(head)
    chunk = 13
    def get(url):
        return request(b"GET /" + url + b" HTTP/1.1\r\nHost: test\r\n\r\n")
    assert get(b"api/flash/0-1400").startswith(b"HTTP/1.1 400")
    data = get(b"api/flash/f4000-500")
    assert b"Content-Length: 1280" in data and data.split(b"\r\n\r\n", 1)[1] == flash[0xf4000:0xf4500]
    fields = b"&mask=255.255.255.0&dns=1.1.1.1&gate=192.168.1.1"
    ip = b"cfg_ip?IP=192.168.1.47"
    assert b'Saved.' in get(ip + fields)
    for bad in (b"256", b"1x", b"1.2", b""):
        assert b"Settings unchanged" in get(b"cfg_ip?IP=192.168.1.48" + fields[:-1] + bad)
    assert b'value="192.168.1.47"' in get(b"cfg_ip")
    assert b'Saved.' in get(b"cfg_ip?IP=0.0.0.0" + fields)
    def post(path, body):
        return request(b"POST /api/" + path + b" HTTP/1.1\r\nHost: test\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    import json
    for code in (0x16, 0x15, 0x14):
        capacity = probe_flash(0xef4000 | code)
        assert json.loads(get(b"api/info").split(b"\r\n\r\n", 1)[1])["flash_size_bytes"] == capacity
        original = len(flash)
        flash.extend(bytes(capacity - original))
        saved = flash[capacity - 4:capacity]
        flash[capacity - 4:capacity] = b"TAIL"
        assert get(b"api/flash/%x-4" % (capacity - 4)).endswith(b"TAIL")
        assert get(b"api/flash/%x-5" % (capacity - 4)).startswith(b"HTTP/1.1 400")
        assert get(b"api/flash/%x-1" % (capacity + 4096)).startswith(b"HTTP/1.1 400")
        assert run("HAL_FlashEraseSector", capacity - 4096) == 0xffffffff
        flash[capacity - 4:capacity] = saved
        del flash[original:]
    reply = post(b"cmnd", b"SetChannel 4 456")
    assert "res" in json.loads(reply.split(b"\r\n\r\n", 1)[1])
    before = run("PIN_GetPinChannelForPinIndex", 0)
    assert post(b"pins", b'{"extra":{"channels":[12]}}').startswith(b"HTTP/1.1 200")
    assert post(b"pins", b'{"channels":[12],"roles":[0,7]}').startswith(b"HTTP/1.1 400")
    for bad in (b"r0=foo", b"r0=64", b"e0=-1"):
        assert b"No changes applied" in get(b"cfg_pins?0=7&" + bad)
    assert run("PIN_GetPinChannelForPinIndex", 0) == before
    assert run("PIN_GetPinRoleForPinIndex", 0) == 0
    assert command(b"SetPinChannel IO3 7") == 0 and run("PIN_GetPinChannelForPinIndex", 3) == 7
    assert command(b"SetPinChannel IO3 7 9") == 0
    for bad in (b"1 64", b"4 foo", b"foo 5", b"1x 0", b"$CHmissing", b"1 2 3"):
        assert command(b"SetPinChannel IO3 " + bad) == 4
        assert run("PIN_GetPinChannelForPinIndex", 3) == 7
        assert run("PIN_GetPinChannel2ForPinIndex", 3) == 9
    assert command(b"SetPinChannel IO3 0x03 0") == 0
    assert run("PIN_GetPinChannelForPinIndex", 3) == 3
    assert command(b"SetPinChannel IO3 0") == 0
    # No edge may hit channel zero while the new counter is being armed.
    chunk = 1024
    roles = json.loads(get(b"api/pins").split(b"\r\n\r\n", 1)[1])["rolenames"]
    rising, falling = roles.index("Counter_r"), roles.index("Counter_f")
    def check_order(uc, addr, size, data):
        if reg() == 0 and reg(1) == 11:
            assert not rd(0x4000101c) & 0xc0
    setter = s["PIN_SetPinChannelForPinIndex"]
    guard = u.hook_add(UC_HOOK_CODE, check_order, begin=setter, end=setter)
    for layout in (None, {"roles": [rising], "channels": [11]}, {"channels": [11], "roles": [rising]}):
        if layout:
            assert post(b"pins", json.dumps(layout).encode()).startswith(b"HTTP/1.1 200")
        else:
            assert b"Pins update" in get(b"cfg_pins?0=%d&r0=11" % rising)
        assert run("RDA_InterruptAttached", 0) and run("PIN_GetPinChannelForPinIndex", 0) == 11
        assert command(b"ClearIO") == 0 and not rd(0x4000101c) & 0xc0
    u.hook_del(guard)
    def set_roles(values, status):
        assert post(b"pins", json.dumps({"roles": values}).encode()).startswith(b"HTTP/1.1 %d" % status)
    set_roles([0, rising, falling], 200)
    set_roles([rising, rising, falling], 400)
    assert not run("RDA_InterruptAttached", 0)
    set_roles([rising, 0, falling], 200)  # release IO1 before arming IO0
    assert [run("RDA_InterruptAttached", pin) for pin in (0, 1, 2)] == [1, 0, 1]
    assert command(b"ClearIO") == 0
    for h in hooks:
        u.hook_del(h)
    print("HTTP split headers, EOF, backup range and static IP form OK")

web_checks()

# A transient lwIP accept error must leave the same server task listening.
def listener_checks():
    hits = []
    def event(uc, addr, size, name):
        hits.append(name)
        if name == "lwip_setsockopt":
            assert reg() != 0xffffffff
            return
        if name == "lwip_bind" and hits.count(name) == 1:
            uc.reg_write(UC_ARM_REG_R0, 0xffffffff)
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
        if name == "lwip_accept":
            if hits.count(name) == 2:
                uc.reg_write(UC_ARM_REG_PC, 0x18004001)
            else:
                wr(error, 113)  # connection aborted
                uc.reg_write(UC_ARM_REG_R0, 0xffffffff)
                uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    error = run("__errno")
    hooks = [u.hook_add(UC_HOOK_CODE, event, name, begin=s[name], end=s[name])
             for name in ("lwip_bind", "lwip_setsockopt", "lwip_accept")]
    run("tcp_server_thread", 0)
    assert not stopped and hits.count("lwip_bind") == hits.count("lwip_accept") == 2, hits
    assert "rtos_create_thread" not in trace and "lwip_close" in trace
    for h in hooks:
        u.hook_del(h)
    run("lwip_close", rd(s["listen_sock"]))
    wr(s["listen_sock"], 0xffffffff)
    print("HTTP bind retry and transient accept error OK")
listener_checks()

assert command(b"SetChannel 4 456") == 0
assert command(b"SetChannelType 4 Current_div10") == 0
publish = next(name for name in s if name.startswith('MQTT_PublishMain.isra'))
for scale, value in [(1, b"45.600000"), (0, b"456")]:
    assert command(b"SetFlag 33 %d" % scale) == 0
    run("MQTT_ChannelPublish", 4, 0, stop=[publish])
    actual = bytes(u.mem_read(reg(1), 32)).split(b"\0")[0]
    assert stopped == publish and actual == value, actual
print("MQTT decimal and integer payloads OK")

messages = 1
run("HAL_WiFi_SetupStatusCallback", s["Main_OnWiFiStatusChange"] | 1)
u.hook_add(UC_HOOK_CODE, daemon_step, "rda_queue_recv", begin=s["rda_queue_recv"], end=s["rda_queue_recv"])
u.hook_add(UC_HOOK_CODE, power_request, begin=wid_fn, end=wid_fn)
# Check raw API lock ownership in the real application call paths.
core_depth = 0
protected = set()
def core_call(uc, addr, size, name):
    global core_depth
    if name in ("sys_mutex_lock", "sys_mutex_unlock"):
        if reg() == s["lock_tcpip_core"]:
            core_depth += 1 if name == "sys_mutex_lock" else -1
    else:
        assert core_depth > 0, (name, trace[-16:])
        protected.add(name)
        if name == "mqtt_client_connect":  # don't put a connection on the wire
            uc.reg_write(UC_ARM_REG_R0, 0xffffffff)
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

for name in ("sys_mutex_lock", "sys_mutex_unlock", "dns_gethostbyname_addrtype",
             "mqtt_client_connect", "raw_new", "dhcps_init"):
    u.hook_add(UC_HOOK_CODE, core_call, name, begin=s[name], end=s[name])
u.mem_write(msg, b"192.168.1.1\0")
run("Main_SetupPingWatchDog", msg)
run("CFG_SetMQTTHost", msg)
wr(s["g_bHasWiFiConnected"], 1)
wr(s["mqtt_loopsWithDisconnected"], 999)
run("MQTT_RunEverySecondUpdate")
assert not stopped and not core_depth and protected == {"raw_new", "dns_gethostbyname_addrtype", "mqtt_client_connect"}, (protected, trace[-25:])
u.mem_write(msg, b"\0")
run("CFG_SetMQTTHost", msg)
wr(s["g_bHasWiFiConnected"], 0)

# An AP request behind a station message must keep feeding the watchdog.
# Deliver a timeout, then confirm the automatically retried AP.
daemon = rd(s["daemon_queue"])
ack = run("rda59xx_sta_connect", s["station"], stop=["rda_sem_wait"])
assert stopped == "rda_sem_wait" and command(b"OpenAP") == 0
def ap_tick():
    for _ in range(5):
        run("Main_OnEverySecond", stop=["rda_sem_wait"])
        assert not stopped and "HAL_Run_WDT" in trace
    assert not run("Main_IsOpenAccessPointMode")

ap_tick()
run("rda59xx_daemon", 0)
assert "rda59xx_scan_internal" not in trace and not stopped
assert run("rda_sem_wait", ack, 0) == 0
run("rda_sem_delete", ack)
radio_pause = []
def ap_radio(uc, addr, size, name):
    if name == "rda_queue_send" and reg() == daemon:
        return
    if name == "sys_arch_sem_wait":
        assert reg() == s["lwip_ap_netif_linked"]
        radio_pause.append(reg(1))
    uc.reg_write(UC_ARM_REG_R0, 0xffffffff if name == "sys_arch_sem_wait" else 0)
    uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

radio_hooks = [u.hook_add(UC_HOOK_CODE, ap_radio, name, begin=s[name], end=s[name])
               for name in ("rda_queue_send", "sys_arch_sem_wait", "rda59xx_low_level_output")]
run("rda59xx_daemon", 0)
assert not stopped and radio_pause == [6000] and rd(s["g_openAP"]) == 5
assert not run("Main_IsOpenAccessPointMode")
ap_tick()
run("netif_set_link_up", s["lwip_ap_netif"])
run("rda59xx_daemon", 0)
assert not stopped and "dhcps_init" in protected and not core_depth
assert run("Main_IsOpenAccessPointMode") and not rd(s["g_bHasWiFiConnected"])
assert rd(s["g_connectToWiFi"]) == 0
for h in radio_hooks:
    u.hook_del(h)
print("MQTT, DNS, ping and DHCP server locks, nonblocking OpenAP and retry OK")
assert command(b"PowerSave_WFI 1") == 0
for state, cmd, ps_error, expected, active in [
    (33, b"PowerSave", 0, [], 0),  # AP only
    (5, b"PowerSave", 0, [2], 1),
    (5, b"PowerSave 0", -1, [0], 1),  # no driver acknowledgement
    (5, b"PowerSave 0", 0, [0], 0),
]:
    wr(s["module_state"], state)
    ps_modes.clear()
    assert command(cmd) == 0 and not ps_modes
    run("rda59xx_daemon", 0)
    assert not stopped and ps_modes == expected and flag("g_powersave") == active
    assert flag("g_use_wfi") == 1
for i in range(10):
    assert command(b"PowerSave 1") == 0
assert command(b"PowerSave 1") == 5 and not flag("g_powersave")

# Exercise the timed command through the normal task countdown. A simulated
# timer advances only for the successful case. Nothing here models RF power.
for bad in (b"0", b"-1", b"42949673", b"4294967297", b"1x", b"2 3"):
    assert command(b"DeepSleep " + bad) == 4, bad

# These pads only offer PWL/LPG. ADC and unroutable counters are unavailable.
for bad in (b"1 PWM", b"26 PWM_n", b"2 PWM_ScriptOnly", b"3 ADC", b"14 Counter_r", b"21 Counter_f"):
    assert command(b"SetPinRole " + bad) == 4, bad
for pin in (1, 2, 26):
    assert not run("HAL_PIN_CanThisPinBePWM", pin)
initial_hz = rd(s["g_pwmFrequency"])
for bad in (b"0", b"-1", b"1000001", b"abc"):
    assert command(b"PWMFrequency " + bad) == 4 and rd(s["g_pwmFrequency"]) == initial_hz
for pin, peer in ((0, 24), (8, 22), (25, 27)):
    assert command(b"SetPinRole %d PWM" % pin) == 0
    assert command(b"SetPinRole %d PWM_n" % peer) == 4
    assert command(b"SetPinRole %d None" % pin) == 0
for pin in (0, 8):
    assert command(b"SetPinRole %d PWM" % pin) == 0
    run("HAL_PIN_PWM_Update", pin, 0x42480000)  # 50%
pwm_enable = rd(s["PWM_MATCH"]) - 4  # EXIF MISCCFG precedes PWM0CFG
assert rd(pwm_enable) & 0x500 == 0x500
assert command(b"SetPinRole 0 None") == 0
assert rd(pwm_enable) & 0x500 == 0x100 and rd(0x40000008) & 4
assert command(b"SetPinRole 8 None") == 0
assert not (rd(pwm_enable) & 0x500 or rd(0x40000008) & 4)
print("RDA role validation and independent PWM stop OK")

for pin in range(29):
    want = pin if pin in (*range(10), 12, 13) else pin - 8 if 22 <= pin <= 27 else 0xffffffff
    assert run("gpio_irq_selector", pin) == want
ctrl, sel = 0x4000101c, 0x40001034
def pulse(mask):
    # Inject latched interrupts with DIN already low. A short pulse must
    # count even if the live level has changed by the time the ISR runs.
    assert rd(rd(0xe000ed08) + 21 * 4) == s["handle_interrupt_in"] | 1
    wr(ctrl, (rd(ctrl) & 0xffff) | (mask << 21))
    run("handle_interrupt_in", irq=21)
    assert (rd(ctrl) >> 17) & 3 == mask
    assert "CHANNEL_Add" not in trace
    wr(ctrl, rd(ctrl) & 0xffff)
assert command(b"SetPinRole 3 PWM") == 0 and command(b"ClearIO") == 0
for pin, ch, role in [(3, 6, b"Counter_r"), (27, 7, b"Counter_f")]:
    assert command(b"SetPinChannel %d %d" % (pin, ch)) == 0
    assert command(b"SetPinRole %d " % pin + role) == 0
assert rd(sel) & 0x3ff == 3 | (19 << 5) and rd(ctrl) & 0xcf == 0xc4
counter_r = run("PIN_GetPinRoleForPinIndex", 3)
assert command(b"SetPinRole 12 Counter_r") == 4
for mask in (3, 1, 3, 0):
    pulse(mask)
run("PIN_ticks", 0)
assert run("CHANNEL_Get", 6) == 3 and run("CHANNEL_Get", 7) == 2
pulse(1)
assert command(b"SetPinChannel 3 8") == 0
assert run("CHANNEL_Get", 6) == 4
pulse(3)
assert command(b"SetPinRole 27 None") == 0
assert command(b"SetPinRole 12 Counter_r") == 0
assert rd(sel) & 0x3ff == 3 | (12 << 5) and rd(ctrl) & 0xcf == 0xcc
pulse(1)
run("PIN_ApplyCounterDeltas")
assert run("CHANNEL_Get", 8) == 2 and run("CHANNEL_Get", 7) == 3
pulse(1)
assert command(b"SetPinRole 3 Counter_f") == 0
assert run("CHANNEL_Get", 8) == 3
assert rd(ctrl) & 0xcf == 0xc8
for pin in (3, 12):
    assert command(b"SetPinRole %d None" % pin) == 0
assert not rd(ctrl) & 0xc0
# Simulate a saved layout from before the two-counter limit. Freeing a
# slot must rearm the inactive counter without requiring another reboot.
u.mem_write(s["g_enable_pins"], b"\0")
for pin in (0, 1, 2):
    run("PIN_SetPinRoleForPinIndex", pin, counter_r)
u.mem_write(s["g_enable_pins"], b"\1")
run("PIN_SetupPins")
assert [run("RDA_InterruptAttached", pin) for pin in range(3)] == [1, 1, 0]
assert command(b"SetPinRole 0 None") == 0
assert [run("RDA_InterruptAttached", pin) for pin in range(3)] == [0, 1, 1]
assert command(b"ClearIO") == 0 and not rd(ctrl) & 0xc0
print("Both GPIO counters, simultaneous pulses, channel edits and reuse OK")

selectors = {i: i for i in (*range(10), 12, 13)}
selectors.update({22: 14, 23: 15})
for pin in range(29):
    assert run("gpio_powerdown_selector", pin) == selectors.get(pin, 0xffffffff)
for bad in (b"PinDeepSleep -1", b"PinDeepSleep 1x", b"PinDeepSleep 42949673", b"PinDeepSleep 5 -1",
            b"PinDeepSleep 5 3 1", b"DSEdge 3", b"DSEdge 0 24", b"DSEdge 2 -1", b"DSEdge 1 3x"):
    assert command(bad) == 4, bad
assert command(b"PinDeepSleep 10") == 5 and not rd(s["g_bWantPinDeepSleep"])
assert not rd(s["g_reset"])
assert command(b"SetPinRole 3 dInput_NoPullUp") == 0
for bad in (b"PinDeepSleep600", b"DeepSleep3 5", b"DSEdge1 1", b"PinDeepSleep $duration",
            b"PinDeepSleep 30 $ioPin", b"PinDeepSleep -0"):
    assert command(bad) == 4 and not rd(s["g_reset"]), bad
assert command(b"PinDeepSleep") == 0 and rd(s["rdaWakePin"]) == 3
assert command(b"DeepSleep 5") == 5
run("RESET_ScheduleModuleReset", 0)
assert rd(s["rdaWakePin"]) == 0xffffffff
assert command(b"SetPinRole 22 Btn") == 0
assert command(b"PinDeepSleep 5") == 5  # ambiguous
assert command(b"PinDeepSleep 5 22") == 0
assert command(b"SetPinRole 22 Rel") == 0  # changed during countdown
for _ in range(2):
    run("Main_OnEverySecond", stop=["HAL_RebootModule", "HAL_DisconnectFromWifi", "HAL_RDA5981_DeepSleep"])
    assert not stopped
assert not rd(s["g_reset"]) and not flag("otaBusy")
assert command(b"PinDeepSleep 5 22") == 5 and command(b"PinDeepSleep 5 24") == 5
assert command(b"PinDeepSleep 0 3") == 0 and run("HAL_RDA5981_TryLockOTA") == 1
for _ in range(2):
    run("Main_OnEverySecond", stop=["HAL_RebootModule", "HAL_DisconnectFromWifi", "HAL_RDA5981_DeepSleep"])
    assert not stopped
assert not rd(s["g_reset"]) and rd(s["rdaWakePin"]) == 0xffffffff
u.mem_write(s["otaBusy"], b"\0")
run("OTA_IncrementProgress", 1)
assert command(b"DeepSleep 10") == 5 and command(b"PinDeepSleep") == 5
run("OTA_ResetProgress")
assert command(b"DeepSleep 30") == 0 and command(b"DeepSleep 10") == 5
run("RESET_ScheduleModuleReset", 1)
assert not rd(s["rdaSleepSeconds"])
run("Main_OnEverySecond", stop=["CFG_Save_IfThereArePendingChanges"])
assert stopped == "CFG_Save_IfThereArePendingChanges"
assert run("RDA_ScheduleDeepSleep", 10, 0xffffffff) == 0  # normal reboot already saving
run("RESET_ScheduleModuleReset", 0)
assert command(b"DeepSleep 30") == 0
assert run("HAL_RDA5981_TryLockOTA") == 1
for _ in range(2):
    run("Main_OnEverySecond", stop=["HAL_RebootModule", "HAL_DisconnectFromWifi", "HAL_RDA5981_DeepSleep"])
    assert not stopped
assert not rd(s["rdaSleepSeconds"]) and not rd(s["g_reset"])
u.mem_write(s["otaBusy"], b"\0")

def config_lock(held):
    # FreeRTOS Queue_t starts with two pointers then u.xSemaphore.
    mutex = rd(s["ef_mutex"])
    assert mutex and rd(mutex + 8) == (rd(s["pxCurrentTCB"]) if held else 0)
    assert rd(mutex + 12) == int(held)

# A pending reboot must wait for the same lock used during upload.
run("RESET_ScheduleModuleReset", 1)
assert run("HAL_RDA5981_TryLockOTA") == 1
run("Main_OnEverySecond", stop=["HAL_RebootModule"])
assert not stopped and rd(s["g_reset"]) == 1 and "HAL_Run_WDT" in trace
run("HAL_RDA5981_UnlockOTA")
run("CFG_MarkAsDirty")
fail_write = True
run("Main_OnEverySecond", stop=["HAL_RebootModule"])
assert not stopped and rd(s["g_cfg_pendingChanges"]) and not flag("otaBusy")
config_lock(False)
fail_write = False
run("Main_OnEverySecond", stop=["HAL_RebootModule"])
assert stopped == "HAL_RebootModule" and flag("otaBusy") and not rd(s["g_cfg_pendingChanges"])
config_lock(True)
run("HAL_RDA5981_UnlockConfig")
config_lock(False)
run("HAL_RDA5981_UnlockOTA")
run("RESET_ScheduleModuleReset", 0)

# Even a pin-only startup sleep must wait through normal boot accounting.
assert command(b"PinDeepSleep 0 3") == 0
for second in range(1, 6):
    wr(s["xTickCount"], second * 1000)
    run("Main_OnEverySecond", stop=["HAL_RDA5981_DeepSleep", "HAL_RebootModule"])
    assert not stopped and not flag("g_bBootMarkedOK") and not flag("otaBusy")
    assert rd(s["g_reset"]) == 1 and "HAL_Run_WDT" in trace

# A failed boot marker must not permit an immediate return to sleep.
fail_write = True
wr(s["xTickCount"], 6000)
run("Main_OnEverySecond", stop=["HAL_RDA5981_DeepSleep", "HAL_RebootModule"])
assert not stopped and not flag("g_bBootMarkedOK") and not flag("otaBusy")
assert "HAL_RDA5981_MarkBootComplete" in trace and rd(s["g_reset"]) == 1
fail_write = False

# Model a task requesting restart during the final save.
def late_restart(uc, addr, size, data):
    if flag("otaBusy"):
        uc.reg_write(UC_ARM_REG_R0, 3)
        uc.reg_write(UC_ARM_REG_PC, s["RESET_ScheduleModuleReset"] | 1)

save_fn = s["CFG_Save_IfThereArePendingChanges"]
hook_restart = u.hook_add(UC_HOOK_CODE, late_restart, begin=save_fn, end=save_fn)
wr(s["xTickCount"], 6000)
run("Main_OnEverySecond", stop=["HAL_RDA5981_DeepSleep", "HAL_RebootModule"])
u.hook_del(hook_restart)
assert not stopped and flag("g_bBootMarkedOK") and "HAL_RDA5981_MarkBootComplete" in trace
assert rd(s["g_reset"]) == 3 and rd(s["rdaWakePin"]) == 0xffffffff and not flag("otaBusy")
config_lock(False)
run("RESET_ScheduleModuleReset", 0)
print("Boot success before sleep, restart override and OTA exclusion OK")

def clock(uc, access, addr, size, value, data):
    wr(addr, (rd(addr) + data) & 0xffffffff)

def powerdown(uc, access, addr, size, value, data):
    if (value & 0x18060100) == 0x18060100:
        armed.append(value)  # clear timestamp and interrupt while enabling the timer
    if value & (1 << 25):
        assert armed and uc.reg_read(UC_ARM_REG_PRIMASK) == 1
        assert not (value & 0x118) and (value & 0x60000) == 0x60000
        assert rd(0x4000000c) & 0x300 == 0x100
        assert rd(0x40002008) & 16 and rd(0x40000008) & 8
        assert rd(0x4000004c) == 0x18001004
        assert rd(0x40000020) == seconds * 100 and rd(0x40000050) == 327
        shutdown.append(value)
        uc.reg_write(UC_ARM_REG_PC, 0x18004001)

def timer_model(on_write):
    u.mem_map(0xe0001000, 4096)  # DWT cycle counter
    wr(0x40001028, 3 << 16)  # silicon revision 4
    wr(0x40000004, 0x18)
    wr(0x4000000c, 0x5200)
    wr(s["SystemCoreClock"], 160000000)
    u.hook_add(UC_HOOK_MEM_READ, clock, 160000, begin=0xe0001004, end=0xe0001004)
    motion = u.hook_add(UC_HOOK_MEM_READ, clock, 1, begin=0x40000024, end=0x40000024)
    capture = u.hook_add(UC_HOOK_MEM_WRITE, on_write, begin=0x40000004, end=0x40000004)
    return motion, capture

# Exercise real command parsing, countdown and register programming. Stop
# at the power-down write. The physical input and reset are not emulated.
def pin_stop(uc, access, addr, size, value, data):
    if value & (1 << 25):
        shutdown.append(value)
        uc.reg_write(UC_ARM_REG_PC, 0x18004001)

motion, capture = timer_model(pin_stop)
assert command(b"SetPinRole 22 Btn") == 0
assert command(b"SetPinRole 0 dInput_n") == 0
assert command(b"DSEdge 2") == 0
for pin, seconds, level, edge in [(0, 0, 1, 2), (3, 5, 0, 2), (22, 0, 0, 1), (22, 5, 1, 0)]:
    shutdown = []
    wr(0x4000100c, level << pin)
    wr(0x40000004, 0x65e18)  # stale GPIO, UART, timer and edge bits
    if edge != 2:
        assert command(b"DSEdge %d %d" % (edge, pin)) == 0
    assert command(b"PinDeepSleep %d %d" % (seconds, pin)) == 0
    for _ in range(2):
        run("Main_OnEverySecond", stop=["HAL_RebootModule", "HAL_DisconnectFromWifi"])
        assert not stopped
    assert len(shutdown) == 1 and flag("otaBusy")
    assert trace.index("CFG_Save_IfThereArePendingChanges") < trace.index("HAL_RDA5981_DeepSleep")
    falling = level if edge == 2 else edge
    assert (shutdown[0] & 0x5f18) == (8 | (selectors[pin] << 9) | (falling << 14))
    assert shutdown[0] & 0x60000 == (0x60000 if seconds else 0)
    assert not seconds or rd(0x40000020) == seconds * 100
    assert rd(0x4000004c) == 0x18001004 and not rd(0x4000000c) & 0x200
    # Resume the test CPU from the simulated terminal power-down.
    config_lock(True)
    wr(s["uxCriticalNesting"], 0)
    u.reg_write(UC_ARM_REG_BASEPRI, 0)
    u.reg_write(UC_ARM_REG_PRIMASK, 0)
    run("HAL_RDA5981_UnlockConfig")
    config_lock(False)
    u.mem_write(s["otaBusy"], b"\0")
    run("RESET_ScheduleModuleReset", 0)
u.hook_del(motion)
u.hook_del(capture)
print("GPIO selectors, raw/forced edges, optional timer and wake input validation OK")

assert command(b"DeepSleep 30") == 0
run("Main_OnEverySecond")
assert rd(s["g_reset"]) == 1
# Finish the scheduled sleep with a stalled clock. It must fall back to reboot.
armed, shutdown = [], []
wr(0x40000004, 0x18)
wr(0x4000000c, 0x5200)
u.hook_add(UC_HOOK_MEM_WRITE, powerdown, begin=0x40000004, end=0x40000004)
run("Main_OnEverySecond", stop=["HAL_RebootModule", "HAL_DisconnectFromWifi"])
assert stopped == "HAL_RebootModule" and armed and not shutdown
assert rd(0x40000020) == 3000 and flag("otaBusy")
assert trace.index("CFG_Save_IfThereArePendingChanges") < trace.index("HAL_RDA5981_DeepSleep")
assert "rda_ccfg_ckrst" not in trace and rd(0x4000000c) & 0x200

for seconds in (1, 30, 42949672):
    start()
    armed, shutdown = [], []
    timer_model(powerdown)
    run("HAL_RDA5981_DeepSleep", seconds, 0xffffffff)
    assert not stopped and armed and len(shutdown) == 1
    assert "rda_ccfg_aontmr_cksrc" in trace and "rda_ccfg_ckrst" in trace
print("Timed power-down, stationary timer, OTA and reboot interlocks OK")

start()
table = s["g_char_wid_struct"]
index = next(i for i in range(size["g_char_wid_struct"] // 12) if rd(table + i * 12) & 0xffff == 11)
for mode in (2, 0):
    u.mem_write(0x20000200, bytes([mode]))
    run("set_wid", 0x20000200, 1, index, 0)
    assert not stopped and run("get_PowerManagementMode") == mode
print("STA power save, driver response, AP, queue full and independent WFI OK")

# A delayed first wake must not generate several status samples at the same tick.
start()
samples = []
def delayed_wake(uc, addr, size, name):
    if name == "xTaskDelayUntil":
        deadline = rd(reg()) + reg(1)
        wr(reg(), deadline)
        wr(s["xTickCount"], max(3500, deadline))
    if name == "Main_OnEverySecond":
        samples.append(rd(s["xTickCount"]))
    uc.reg_write(UC_ARM_REG_R0, 0)
    uc.reg_write(UC_ARM_REG_PC, 0x18004001 if len(samples) == 3 else uc.reg_read(UC_ARM_REG_LR))

for name in ("rda59xx_wifi_init", "Main_Init", "xTaskDelayUntil", "Main_OnEverySecond"):
    u.hook_add(UC_HOOK_CODE, delayed_wake, name, begin=s[name], end=s[name])
run("obk_task", 0)
assert samples == [3500, 4500, 5500], samples
print("No catch-up burst after a late main task wake", samples)

if len(sys.argv) > 2:
    from ota import check_ota
    start(trace_code=False)
    check_ota(u, s, sys.argv[2], raw)
