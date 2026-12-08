# WaveIR

WaveIR is a gesture-operated infrared remote built with a Seeed Studio XIAO nRF52840 and an APDS-9960 proximity sensor. This prototype replays a captured toilet remote command. The hardware can support other IR-controlled devices, but the current firmware is tailored to one recorded waveform.

## Status

A breadboard prototype successfully triggered a real toilet flush. The R2 carrier board is a prototype awaiting physical assembly and acceptance. Long-term reliability, battery life and enclosure fit remain unverified. Experimental sleep modes require further testing. IR transmission has no feedback from the target device.

## Hardware

- XIAO nRF52840 running CircuitPython 10.3.1
- APDS-9960 proximity sensor module
- 3.3 V IR transmitter module with DAT input
- 330 Ω series resistor on the transmitter data line
- USB power supply

| Connection | XIAO |
| --- | --- |
| APDS VCC / GND | 3V3 / GND |
| APDS SDA / SCL | D4 / D5 |
| APDS INT | D2 |
| IR transmitter VCC / GND | 3V3 / GND |
| IR transmitter DAT | D0 through 330 Ω |

The R2 board includes the 330 Ω resistor. Check the transmitter module's pinout and drive requirements before connecting it. The transmitter used in the prototype has an unidentified internal circuit.

Editable KiCad 10 board and schematic files, a draft bill of materials and harness mapping are in [hardware/pcb](hardware/pcb). The board source matches the R2 prototype fabrication package. Check component fit and verify connections before powering an assembled board. The enclosure has not been finalized.

## Installation

1. Install CircuitPython 10.3.1 for the XIAO nRF52840.
2. Copy `code.py`, `calibration.py`, `flush_log.py`, `boot.py`, `safemode.py` and `learned-flush.json` from [firmware](firmware) to the CIRCUITPY root.
3. Fully restart the board. Keep the sensor area clear for the first three seconds, then wait for the 60-second startup lockout.
4. Hold a hand near the sensor for about half a second, then move it away within three seconds. A transmission starts a 60-second lockout.

The included signal was captured from an ARROW RA-02-00 / Y-20 flush remote. The firmware requires exactly 69 positive pulse durations below 65535 microseconds, and transmits at 38 kHz. Other remotes may require different timings, carrier frequencies and firmware changes. The project does not yet provide a general-purpose learning interface.

The default mode polls the sensor. Set `FLUSH_INT_WAKE = "1"` in `settings.toml` to experiment with light sleep, or `FLUSH_INT_WAKE = "deep"` for the experimental deep sleep behavior. Deep mode can transmit on a proximity interrupt without the usual hold-and-release gesture. Validate false triggers and power consumption in the intended installation before relying on either mode.

The board writes diagnostic logs to `flush.log` and `flush.old`. `boot.py` gives the device write access, so the USB host sees the drive as read-only during normal operation. Update files through the serial REPL or change the boot configuration before restarting.

## Testing

Run `python3 firmware/test_controller.py` on a computer to exercise the controller logic using the included mocks. Hardware behavior still requires on-device testing.

## License

Original project files are available under the [MIT License](LICENSE). See [CONTRIBUTING.md](CONTRIBUTING.md) for contributions.
