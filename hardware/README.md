# shmoo-dut rev A

![shmoo-dut rev A from the top](../docs/board.jpg)

KiCad 10 project of the board. Open `shmoo-dut.kicad_pro`.

- Four SPI EEPROMs with the same pinout on one bus, each with its own chip select.
- Eight SN74LVC1T45 level shifters between the 3.3 V of the Pico and the supply of the chips (1.8 to 5.5 V).
- The clock comes back to the Pico from the end of the bus (SCK_R on GP9). With that the delay of the bench can be measured.
- `fab/` has the Gerbers, BOM and placement as ordered from JLCPCB in November 2026.
- The 3D models of the Pico are not included.
