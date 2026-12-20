# firmware_demo

A tiny ESP-IDF program for the **ESP32-C3 Super Mini**: it blinks the onboard
blue LED (GPIO8, active low) at 1 Hz and prints, at boot and every 2 seconds:

```
FLASHLINE version=1.2.0 robot=7 mac=AA:BB:CC:DD:EE:FF
```

FlashLine builds and flashes this project for you, but you can also build it by hand.

## Build from VS Code (ESP-IDF extension)

1. Install the **Espressif IDF** extension and run its setup (ESP-IDF v5.x).
2. `File > Open Folder...` and pick this `firmware_demo` folder.
3. Click the target in the status bar (or `ESP-IDF: Set Espressif Device Target`) and choose **esp32c3** (the USB-Serial-JTAG / built-in USB option).
4. Select your COM port, then click **Build**, **Flash** and **Monitor** (the flame icon does all three).

No `robot_id.h` is needed: without it the robot number defaults to `0`.

## Build from a terminal

```
idf.py set-target esp32c3
idf.py build flash monitor -p COM5
```

## Things to know

- The Super Mini has no UART chip; the console runs over USB-Serial-JTAG (set in `sdkconfig.defaults`).
- To change the version, edit `version.txt` (FlashLine reads the same file).
- `main/robot_id.h` is generated per unit by FlashLine and is git-ignored. To try it by hand: `#define ROBOT_ID 7`.
- If the board is not detected, hold **BOOT**, tap **RESET**, then release BOOT to enter download mode.
