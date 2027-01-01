# OpenRDA5981_FreeRTOS

RDA5981 SDK for the OpenBeken `OpenRDA5981` target, based on KS’s FreeRTOS port. It uses [FreeRTOS Kernel V11.3.4](https://github.com/FreeRTOS/FreeRTOS-Kernel/tree/42f31723b1badb1cf23dbf05934d3d0d8ad65435), lwIP 2.2.1 and the AliOS RDA Wi-Fi library.

`freertos/` contains the upstream kernel sources, headers and GCC Cortex-M4F port. The RDA configuration and two-bank allocator live in `include/FreeRTOSConfig.h` and `middleware/heap_5.c`.

## Build

Use Linux or WSL with GNU Make, Git, Python 3 with the standard lzma module and the GNU Arm Embedded 9-2020-q2-update toolchain on your PATH. The application pins this SDK as a submodule.

```sh
git clone --branch rda5981-freertos-cleanup --single-branch https://github.com/divadiow/OpenBK7231T_App.git
cd OpenBK7231T_App
make OpenRDA5981 APP_VERSION=freertos-test
```

The serial image is `output/freertos-test/OpenRDA5981_freertos-test.bin`. It includes the bootloader. Back up the entire flash before bench testing. Capture UART0 at 921600 baud from reset.

## Smoke tests

With Unicorn 2.1.4 installed, run this from the application directory after building.

```sh
python3 sdk/OpenRDA5981_FreeRTOS/tests/smoke.py sdk/OpenRDA5981_FreeRTOS output/freertos-test/OpenRDA5981_freertos-test_ota.img
```

To exercise both UARTs with a linked UART_TCP driver, build the opt-in variant. Flag 26 selects UART1 on PB1/PB2. Hardware flow control selects UART1 on PD0–PD3 regardless of the flag. Unicorn models registers and invokes the firmware interrupt vectors. Pin timing and electrical handshaking still need a board.

```sh
make OpenRDA5981 APP_VERSION=uart-test RDA_UART_TCP=1
python3 sdk/OpenRDA5981_FreeRTOS/tests/uart.py sdk/OpenRDA5981_FreeRTOS
```

## Saved settings

The FreeRTOS port keeps the original EasyFlash layout and reads RF calibration from the factory sector at `0xFF000`. A user MAC change saves a six-byte `RdaMac` override and takes effect at the next boot. Mbed ignores that key and uses its previous MAC. A blank chip can save a locally generated address in the same key. Erasing EasyFlash clears the override.

## OTA round trip

For the migration check use both [Mbed 1.18.332 release files](https://github.com/openshwprojects/OpenBK7231T_App/releases/tag/1.18.332), `OpenRDA5981_1.18.332.bin` and `OpenRDA5981_1.18.332_ota.img`, in the same directory. The fixture checks both SHA-256 hashes before using startup and HTTP symbols from a byte-matched rebuild of OpenBeken `c8aaa90b` with GCC 6-2017-q2. Supply a 64 KiB revision 4 ROM dump from your own module. No ROM or firmware binaries are bundled with the tests.

```sh
python3 sdk/OpenRDA5981_FreeRTOS/tests/bootloader.py /path/to/rom.bin \
  previous/OpenRDA5981_1.18.332.bin \
  output/freertos-test/OpenRDA5981_freertos-test.bin --extended
```

For a different previous Mbed or FreeRTOS build, keep its matching serial and OTA images and pass `--source-elf previous/app.elf`. The test uses `arm-none-eabi-nm` and `arm-none-eabi-objcopy` to check the ELFs against their images. It runs the ROM, the serial image’s Ali bootloader, and startup to each OS scheduler on a simulated 1 MiB NOR. On FreeRTOS it also exercises the HTTP client worker with 20 requests each to `/` and `/index` and checks heap stability after warm-up. It calls the linked HTTP parser for `/api/ota` and `/api/reboot`, saves pending configuration and runs the reset routine. It checks both installs byte for byte, cold boots and cross-OS EasyFlash reads. The Ali loader accepts up to 0x5D000 compressed bytes plus a 36-byte header. Both packaging and HTTP staging cap the complete OTA at 0x4B000 bytes (307,200) to preserve even the largest legacy LittleFS volume at 0xE0000–0xF3FFF.

`--extended` adds invalid CRC, interrupted upload, resets between flash commands during installation, and size boundary cases. The model uses ideal flash operations, a fresh CPU on reset, simulated peripherals and socket input, and a synthetic task context for HTTP. It skips task scheduling, radio operation and real-time delays. It cannot predict behaviour during a voltage dip or interrupted sector erase. Keep a serial recovery path and a full backup for hardware tests.
