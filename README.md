# OpenRDA5981_FreeRTOS

Experimental RDA5981 SDK for the OpenBeken `OpenRDA5981_ALT` target, based on KS’s FreeRTOS port. It uses FreeRTOS 10.4.3, lwIP 2.2.1 and the AliOS RDA Wi-Fi library.

## Build

Use Linux or WSL with GNU Make, Git, Python 3 and the GNU Arm Embedded 9-2020-q2-update toolchain on your PATH. The application pins this SDK as a submodule.

```sh
git clone --branch rda5981-freertos --single-branch https://github.com/divadiow/OpenBK7231T_App.git
cd OpenBK7231T_App
make OpenRDA5981_ALT APP_VERSION=freertos-test
```

The serial test image is `output/freertos-test/OpenRDA5981_ALT_freertos-test.bin`. It includes the bootloader. Back up the entire flash before bench testing. Capture UART0 at 921600 baud from reset.

## Smoke tests

With Unicorn 2.1.4 installed, run this from the application directory after building.

```sh
python3 sdk/OpenRDA5981_FreeRTOS/tests/smoke.py sdk/OpenRDA5981_FreeRTOS output/freertos-test/OpenRDA5981_ALT_freertos-test_ota.img
```

The tests run compiled ARM code with simulated peripherals. Boot on hardware, Wi-Fi association and the ROM flash routines still need board testing. The separate `_ota.img` uses the Mbed bootloader layout. Upload staging is tested in simulation. Bootloader installation and recovery still need a hardware test. Use the existing `OpenRDA5981` target for the Mbed build.
