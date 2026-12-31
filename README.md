# OpenRDA5981_FreeRTOS

Experimental RDA5981 SDK for the OpenBeken `OpenRDA5981_ALT` target, based on KS’s FreeRTOS port. It uses [FreeRTOS Kernel V11.3.4](https://github.com/FreeRTOS/FreeRTOS-Kernel/tree/42f31723b1badb1cf23dbf05934d3d0d8ad65435), lwIP 2.2.1 and the AliOS RDA Wi-Fi library.

`freertos/` contains the upstream kernel sources, headers and GCC Cortex-M4F port. The RDA configuration and two-bank allocator live in `include/FreeRTOSConfig.h` and `middleware/heap_5.c`.

## Build

Use Linux or WSL with GNU Make, Git, Python 3 and the GNU Arm Embedded 9-2020-q2-update toolchain on your PATH. The application pins this SDK as a submodule.

```sh
git clone --branch rda5981-freertos-11.3.4 --single-branch https://github.com/divadiow/OpenBK7231T_App.git
cd OpenBK7231T_App
make OpenRDA5981_ALT APP_VERSION=freertos-test
```

The serial test image is `output/freertos-test/OpenRDA5981_ALT_freertos-test.bin`. It includes the bootloader. Back up the entire flash before bench testing. Capture UART0 at 921600 baud from reset.

## Smoke tests

With Unicorn 2.1.4 installed, run this from the application directory after building.

```sh
python3 sdk/OpenRDA5981_FreeRTOS/tests/smoke.py sdk/OpenRDA5981_FreeRTOS output/freertos-test/OpenRDA5981_ALT_freertos-test_ota.img
```

## OTA round trip

Build both targets in the same checkout and supply your own 64 KiB RDA5981 ROM dump. The test checks the expected revision by SHA-256. The dump is not distributed with the SDK.

```sh
make OpenRDA5981 APP_VERSION=1.18.999
python3 sdk/OpenRDA5981_FreeRTOS/tests/bootloader.py /path/to/rom.bin \
  output/1.18.999/OpenRDA5981_1.18.999.bin \
  output/freertos-test/OpenRDA5981_ALT_freertos-test.bin --extended
```

The test reads the matching ELFs, raw application binaries and adjacent `_ota.img` files. It runs the ROM, the serial image’s Ali bootloader, and startup to each OS scheduler on a simulated 1 MiB NOR. On FreeRTOS it also exercises the HTTP client worker with 20 requests each to `/` and `/index` and checks heap stability after warm-up. It calls the linked HTTP parser for `/api/ota` and `/api/reboot`, saves pending configuration and runs the reset routine. It checks both installs byte for byte, cold boots and cross-OS EasyFlash reads. The bootloader accepts up to 0x5D000 compressed bytes plus a 36-byte header.

`--extended` adds invalid CRC, interrupted upload, resets between flash commands during installation, and size boundary cases. The model uses ideal flash operations, a fresh CPU on reset, simulated peripherals and socket input, and a synthetic task context for HTTP. It skips task scheduling, radio operation and real-time delays. It cannot predict behaviour during a voltage dip or interrupted sector erase. Keep a serial recovery path and a full backup for hardware tests.
