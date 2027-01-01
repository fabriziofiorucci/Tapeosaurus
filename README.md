# Tapeosaurus

![Tapeosaurus](img/tapeosaurus.png)

Cycle-accurate tape dumper for the **Commodore 16 / Plus/4**, **Commodore 64 / 128**, **ZX Spectrum**, and **MSX** running on a single Wemos D1 Mini (ESP8266) with a 3D-printable enclosure.

Inspired by Francesco Vannini's [TrueTape64](https://github.com/francescovannini/truetape64).

Supports C16/Plus4 standard tape and Novaload turbo, Commodore 64/128 tapes, ZX Spectrum standard ROM tapes, and MSX standard tapes — producing standard `.tap` v2 / `.tzx` / `.cas` files compatible with VICE, Fuse, Tapuino, TZXDuino, openMSX, and any other TAP/TZX/CAS-capable emulator or hardware.

---

## Supported tapes

* Commodore 16 & Plus4
* Commodore 64 & 128
* Spectrum
* MSX

---

## Hardware

### What you need

| Qty | Part                                       | Note                                             |
| --- | ------------------------------------------ | ------------------------------------------------ |
| 1   | Wemos D1 Mini                              | Any revision; clones work fine                   |
| 1   | MP1584EN step-down module                  | Adjustable buck converter — set output to 5.00 V |
| 1   | MP1584EN step-down module                  | Adjustable buck converter — set output to 6.10 V |
| 1   | 10 kΩ resistor                             | READ voltage divider - in series with READ pin   |
| 1   | 20 kΩ resistor                             | READ voltage divider - shunt to GND              |
| 1   | 10 kΩ resistor                             | SENSE pull-up to 3.3 V                           |
| 1   | Green LED                                  | "Tape play" indicator                            |
| 1   | Red LED                                    | "Overflow" indicator                             |
| 1   | Yellow LED                                 | "Power on" indicator                             |
| 2   | 390 Ω resistors                            | Green and red LED current limiters               |
| 1   | 680 Ω resistor                             | Yellow LED current limiters                      |
| 1   | Passive piezo speaker                      | Tape audio feedback                              |
| 1   | 7-pin mini-DIN connector or salvaged cable | Commodore 16 Datasette connector                 |
| 1   | Mini tactile switch                        | Reset button                                     |
| 1   | DC jack barrel connector with PCB mount    | Power supply connector                           |
| 1   | >= 9V DC power supply                      | Powers both MP1584EN modules                     |

### MSX hardware notes

#### Using a Commodore tape player

MSX tapes can be dumped using a Commodore datasette, no firmware changes required.

#### Connecting an MSX tape player

MSX computers read tape via the **EAR** pin on the cassette connector (a 3.5 mm DIN jack or 8-pin DIN depending on the model). The EAR pin carries the audio signal from the tape deck at roughly 1 Vpp.

Use the same 10 kΩ / 20 kΩ voltage divider on the READ line as for Commodore tapes. No firmware changes are required — the `tapeosaurus.ino` sketch is identical; the CLI selects CHANGE edge mode automatically when `-model msx` is used.

#### MSX tape format

MSX uses a **Kansas City Standard (KCS)** variant FSK encoding:

| Baud rate | Bit 0 | Bit 1 |
|-----------|-------|-------|
| 1200 baud | 1 cycle @ 1200 Hz | 2 cycles @ 2400 Hz |
| 2400 baud | 1 cycle @ 2400 Hz | 2 cycles @ 4800 Hz |

Each byte is framed as: 1 start bit (0), 8 data bits (LSB first), 2 stop bits (1).

Output is a standard **.cas** file containing the 8-byte CAS sync header (`1F A6 DE BA CC 13 7D 74`) followed by decoded data, compatible with openMSX, fMSX, BlueMSX, CASDuino, and TZXDuino/CASduino.

### ZX Spectrum hardware notes

#### Using a Commodore tape player

Spectrum tapes can be dumped using a Commodore datasette, no firmware changes required.

#### Using a standard tape player

The Spectrum EAR socket outputs a 5 V audio signal (not TTL).  The same
**10 kΩ / 20 kΩ voltage divider** used for the Commodore READ line is suitable
here — connect the EAR tip to the divider input and the sleeve to GND.

The Spectrum has no motor-control line equivalent to SENSE; the capture starts
as soon as the CLI detects the first pulse.  Because `CAPTURE_WITHOUT_SENSE`
defaults to `0`, the firmware waits for the SENSE pin to go LOW before it
starts storing pulses.  For Spectrum use, either:

- wire a simple switch to the SENSE pin (pull it LOW when you press PLAY), **or**
- recompile the firmware with `#define CAPTURE_WITHOUT_SENSE 1` (the CLI will
  still wait for the first `CMD_PLAY_PRESSED` event, which in this mode fires
  on the first pulse rather than on the SENSE signal).

### Pin mapping

| Wemos Pin | GPIO   | Function                                              |
| --------- | ------ | ----------------------------------------------------- |
| D1        | GPIO5  | Overflow LED (lit if data overflow triggered)         |
| D4        | GPIO2  | Onboard LED (active LOW - lit while recording)        |
| D5        | GPIO14 | SENSE from Datasette (INPUT\_PULLUP, switch to GND)   |
| D6        | GPIO12 | READ from Datasette (via 10 kΩ/20 kΩ divider → 3.3 V) |
| D7        | GPIO13 | Passive piezo speaker                                 |

### Schematics

![Schematics](schematics/schematics.png)

> ⚠ The ESP8266 is a 3.3 V device. The Datasette/EAR READ line is 5 V. The 10 kΩ / 20 kΩ divider is **mandatory** — skipping it will damage GPIO12.

### 3D-printable enclosure

Autodesk Fusion 360 files are provided [here](CAD).

### MP1584EN Step-Down Calibration

Each module must be pre-adjusted before connecting the Datasette.

**Module U2 — 5 V (Datasette logic supply)** Connect 12 V, measure OUT+ and adjust the trimpot to 5.00 V.

**Module U3 — 6.1 V (Datasette motor)** Connect 12 V, measure OUT+ and adjust the trimpot to 6.10–6.15 V. Recheck with the motor spinning under load. Values above 6.5 V risk burning the motor winding.

### Quick Sanity Checks Before First Use

- [ ] MP1584EN-U2 output reads 5.00 V (Datasette logic supply)
- [ ] MP1584EN-U3 output reads 6.10–6.15 V on MOTOR line (Datasette disconnected)
- [ ] Multimeter reads ~3.3 V on Wemos 3V3 pin
- [ ] SENSE pin reads ~3.3 V at idle (no tape playing)
- [ ] SENSE pin reads ~0 V when PLAY is pressed (with cassette inserted)
- [ ] No short between 5V and GND (continuity check — no beep)
- [ ] READ pin reads ~3.3 V with tape playing (signal swings around this level)

---

## Firmware

> ⚠ **Updating from an earlier version? Flash the firmware again.** The serial link now runs at 500 000 baud instead of 250 000. At the old speed, fast turbo loaders such as Turbo Tape on the C16 lost pulses and could not be loaded. The CLI still talks to an old firmware, and warns you when it finds one.

### Requirements

- Arduino IDE 1.8+ or 2.x
- ESP8266 Arduino core — add this URL in **File → Preferences → Additional Boards Manager URLs**:
`https://arduino.esp8266.com/stable/package_esp8266com_index.json`

### Board settings

| Setting       | Value                            |
| ------------- | -------------------------------- |
| Board         | LOLIN(WEMOS) D1 R2 & mini        |
| CPU Frequency | **80 MHz** ← must be 80, not 160 |
| Upload Speed  | 921600                           |

> The `CLOCK_SCALE 40` constant (80 MHz ÷ 40 = 2 MHz ticks) is hardcoded. Changing CPU frequency without updating this value will corrupt all timing.

### Tuning options

| Define                  | Default | Description                                                                              |
| ----------------------- | ------- | ---------------------------------------------------------------------------------------- |
| `CAPTURE_WITHOUT_SENSE` | `0`     | Set to `1` to capture without waiting for PLAY — useful for Spectrum or READ wiring tests |

> Edge mode (FALLING/CHANGE) is not a compile-time setting. It is controlled entirely at runtime by the Python CLI over the serial control protocol. The default on power-up is FALLING (standard KERNAL) — safe until the CLI sets it otherwise.  For `-model spectrum` the CLI automatically sends `HOST_CMD_CHANGE` before capture.

---

## Python CLI

### Install

```
pip install -r cli/requirements.txt
```

### Usage

```
# Standard C16/Plus4 tape (PAL)
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 output.tap

# C16/Plus4 Novaload turbo
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 --novaload output.tap

# C16/Plus4 Novaload turbo → TAP + extract PRG files
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 --novaload --prg output.tap

# C16/Plus4 NTSC machine
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 --ntsc output.tap

# C16/Plus4 Extract PRG files after capture
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 --prg output.tap

# C64/128 tape (PAL)
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c64 output.tap

# ZX Spectrum tape → TZX (default, recommended)
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model spectrum output.tzx

# ZX Spectrum tape → raw .tap
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model spectrum --tap output.tap

# ZX Spectrum tape → TZX + extract .bin files
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model spectrum --prg output.tzx

# MSX tape (1200 baud, default)
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model msx output.cas

# MSX tape (2400 baud high-speed)
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model msx --baud 2400 output.cas

# MSX tape → CAS + extract files
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model msx --prg output.cas
```

Passing `--novaload` is required for C16/Plus4 Novaload turbo tapes (not with `--side`, which always captures both edges on the C16). The CLI automatically sends the correct edge mode command to the ESP before waiting for PLAY, then selects the appropriate decode path after capture. No switches, no recompile.

With `--novaload --prg` the PRG files are written next to the TAP, each under the name it has on tape: the standard-speed boot program and every Novaload file after it. A game stored in several Novaload files gives several PRGs. To extract them from a Novaload TAP dumped earlier, without the hardware:

```
python3 cli/tapeosaurus.py -i output.tap --prg
```

**Polarity.** Tapes captured on both edges (`--novaload`, or `--side` on the C16) only load if the TAP starts on the right half of a wave, and which half a capture starts on is a matter of chance. The CLI checks this after every capture and corrects the TAP when needed. To repair a TAP dumped earlier that does not load, give an output file (`--prg` is optional):

```
python3 cli/tapeosaurus.py -i not_loading.tap --prg fixed.tap
```

### Dumping a full cassette side

`--side` records a whole side in one go and then splits it into the programs found on it. The last argument is the directory to create:

```
# C64 side
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c64 --side "Compilation 12 - Side A"

# C16/Plus4 side: standard and Novaload programs can be mixed
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 --side "Compilation 12 - Side A"

# Split a side that has already been dumped (no hardware needed)
python3 cli/tapeosaurus.py -i side_a.tap --side "Compilation 12 - Side A"
```

Rewind the tape, press PLAY and let it run to the end, then press STOP (or Ctrl+C). Recording also ends after 120 seconds without any pulse; change that with `--silence SECONDS`.

```
Compilation 12 - Side A/
├── Compilation 12 - Side A.tap    the whole side
├── index.txt                      what was found, where, and any read error
├── tap/
│   ├── 01_FIRST_GAME.tap          one image per program
│   └── 02_SECOND_GAME.tap
└── prg/
    ├── 01_FIRST_GAME.prg          one PRG per program
    ├── 01_FIRST_GAME_parts/       its other files, if it has more than one
    └── 02_SECOND_GAME.prg
```

The image of the whole side is saved before the splitting starts, so nothing is lost if a program is not recognised.

**What counts as a program.** A new program starts at each file that `LOAD` + `RUN` can start: a BASIC program, or an autostart loader below `$0400`. Machine code files and turbo blocks that follow it are kept with it as its parts. The numbered PRG is the main program: when a small loader boots a turbo-loaded game, it is the game, and the loader goes to the `_parts` directory. If the tape holds stand-alone machine code programs that end up merged, use `--split file` to make every named file a program of its own.

**Which files become a PRG.** The standard KERNAL loader (both copies of each block are used to repair read errors), Turbo Tape 64 and its clones, [Turbo Tape on the C16](#turbo-tape-on-the-c16), and Novaload. Other turbo loaders cannot be turned into a PRG: their `.tap` is complete and works in an emulator, while the `.prg` holds only the standard-speed loader. `index.txt` says so when that happens. A file that could not be read completely is saved with `_DAMAGED` in its name: dump that tape again.

A turbo file with no boot program of its own needs the matching turbo loader in memory to load from its `.tap`. Its `.prg` works by itself.

**Spectrum and MSX.** `--side` also works with `-model spectrum` (whole side as `.tzx` and `.tap`, one `.tap` per program, plus a `.tzx` where a custom loader is used) and `-model msx` (whole side as `.cas` and `.wav`, one `.cas` per program). The files of each program go to `prg/` as `.bin`, `.bas` or `.asc`.

### Turbo Tape on the C16

Programs saved with a C16 version of Turbo Tape 64 need no special option besides capturing both edges:

```
# One program → TAP + PRG
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 --novaload --prg output.tap

# A side with several programs → one TAP and one PRG each
python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c16 --side "My tape - Side A"
```

Despite its name, `--novaload` only selects the capture of both edges. This loader needs it: it times its waves from the opposite edge to the KERNAL, which a full-wave TAP cannot represent. It also needs the 500 000 baud firmware.

**Worn tapes.** This format packs its waves tightly, and at weak spots on a tape the short waves next to long ones fade out. A TAP with even one such fault ends in `?LOAD ERROR`. When the checksum of a program is wrong, Tapeosaurus works out the missing waves from the ones around them. If that makes the checksum right, the program is listed as `REPAIRED` and its waves are written anew:

* with `--side`, in the `.tap` of that program; the image of the whole side stays as it was recorded
* without `--side`, in a second file, `output_repaired.tap`; `output.tap` is the recording

This also works on a TAP dumped earlier, without the tape:

```
python3 cli/tapeosaurus.py -i output.tap --prg fixed.tap
```

**Two dumps of one tape.** If the checksum is still wrong, one dump does not hold enough information. A tape rarely reads badly in the same places twice, so clean the head, dump the tape again and give both files. Each one fills in what the other lacks. `--also` can be repeated for a third dump, and works with `--side` too:

```
python3 cli/tapeosaurus.py -i first.tap --also second.tap --prg fixed.tap
```

The checksum is a single byte, so about one wrong guess in 256 gets past it. Tapeosaurus tries only a few combinations for that reason. Check a repaired program before you archive it.

The format is described [below](#turbo-tape-on-the-c16--technical-details).

### What happens at startup

1. CLI connects and waits 2 seconds for the ESP to boot
2. Sends `CMD_SET_EDGE_FALLING` or `CMD_SET_EDGE_CHANGE` depending on model / flags
3. Waits up to 3 seconds for the ESP's confirmation echo; without one, tries again at the 250 000 baud of earlier firmware
4. Prints the confirmed edge mode and waits for PLAY

```
C16/Plus4 PAL — scale: 0.443362
Capturing → output.tap
→  Setting edge mode: FALLING (standard)
✔  Edge mode confirmed by device: FALLING (standard)
Waiting for PLAY (LED lights up)...
```

```
C64 PAL — scale: 0.492624
Capturing → output.tap
→  Setting edge mode: FALLING (standard)
✔  Edge mode confirmed by device: FALLING (standard)
Waiting for PLAY (LED lights up)...
```

```
ZX Spectrum — 3.5 MHz — output: .tzx
Capturing → output.tzx
→  Setting edge mode: CHANGE (both edges)
✔  Edge mode confirmed by device: CHANGE (both edges)
Waiting for PLAY (LED lights up)...
```

```
MSX — 1200 baud — output: .cas
Capturing → output.cas
→  Setting edge mode: CHANGE (both edges)
✔  Edge mode confirmed by device: CHANGE (both edges)
Waiting for PLAY (LED lights up)...
```

### Real examples

#### Dumping a C16/Plus4 Novaload tape

```
$ python3 cli/tapeosaurus.py -p /dev/ttyUSB0 --novaload "./BMX Racers.tap"
C16/Plus4 Novaload PAL — scale: 0.443362
Capturing → ./BMX Racers.tap
→  Setting edge mode: CHANGE (both edges)
✔  Edge mode confirmed by device: CHANGE (both edges)
Waiting for PLAY (LED lights up)...
▶  RECORDING...
  … silence (2s)
✅ STOPPED — 313,211 pulses
✅ TAP written: ./BMX Racers.tap (313,240 B)
🔍 Decoding C16 tape blocks...
```

#### Dumping a C64/128 tape

```
$ python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model c64 "./Treasure Island.tap"
C64 PAL — scale: 0.492624
Capturing → ./Treasure Island.tap
→  Setting edge mode: FALLING (standard)
✔  Edge mode confirmed by device: FALLING (standard)
Waiting for PLAY (LED lights up)...
▶  RECORDING...
 … 460,000 pulses
✅ STOPPED — 461,633 pulses
✅ TAP written: ./Treasure Island.tap (461,860 B)
🔍 Decoding C64 tape blocks...
```

#### Dumping a ZX Spectrum tape

```
$ python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model spectrum --prg "Manic Miner.tzx"
ZX Spectrum — 3.5 MHz — output: .tzx
Capturing → Manic Miner.tzx
→  Setting edge mode: CHANGE (both edges)
✔  Edge mode confirmed by device: CHANGE (both edges)
Waiting for PLAY (LED lights up)...
▶  RECORDING...
  … 420,000 pulses
✅ STOPPED — 421,044 pulses
🔍 Decoding ZX Spectrum ROM blocks...

  Block 0: Header  ✔
    Type    : Bytes
    Name    : "Manic Min"
    Length  : 49152 bytes
    Load    : $8000
  Block 1: Data    ✔  (49152 bytes payload)

✅ TZX written: Manic Miner.tzx (98,340 B)
  ✅ BIN: Manic_Min.bin (49152 B, load $8000)
💡 Compatible with: Fuse, SpecEmu, ZXSpin, TZXDuino
```

#### Dumping an MSX tape

```
$ python3 cli/tapeosaurus.py -p /dev/ttyUSB0 -model msx --prg "Knightmare.cas"
MSX — 1200 baud — output: .cas
Capturing → Knightmare.cas
→  Setting edge mode: CHANGE (both edges)
✔  Edge mode confirmed by device: CHANGE (both edges)
Waiting for PLAY (LED lights up)...
▶  RECORDING...
  … 580,000 pulses
✅ STOPPED — 581,290 pulses
🔍 Decoding MSX tape blocks...

  Block 0: Binary    "KNIGHT" [header]  (16 bytes)
  Block 1: Binary    "KNIGHT" [data]  (16390 bytes)  load=$8000 end=$BFFF entry=$8000

✅ CAS written: Knightmare.cas (16,422 B)
  ✅ BIN: KNIGHT.bin (16384 B)
💡 CAS compatible with: openMSX, fMSX, BlueMSX, CASDuino, TZXDuino
```

### Machine clock reference

| Machine                         | Clock      | Notes                       |
| ------------------------------- | ---------- | --------------------------- |
| Commodore 16 / Plus4 (standard) | 886 724 Hz PAL / 894 886 Hz NTSC | |
| Commodore 16 / Plus4 (Novaload) | 886 724 Hz PAL / 894 886 Hz NTSC | |
| Commodore 64 / 128              | 985 248 Hz PAL / 1 022 727 Hz NTSC | |
| ZX Spectrum (all models)        | 3 500 000 Hz | Fixed; --ntsc has no effect |
| MSX (all models)                | FSK / KCS — 1200 or 2400 baud | Decoded from pulse widths; --ntsc has no effect |


The firmware always outputs 2 MHz-equivalent ticks; the CLI scales them to the correct machine clock before writing the TAP/TZX file.

---

## ZX Spectrum — Technical Details

### Timing constants (3.5 MHz T-states)

| Signal            | T-states   |
| ----------------- | ---------- |
| Pilot half-pulse  | 2168       |
| Sync-1 half-pulse | 667        |
| Sync-2 half-pulse | 735        |
| Bit-0 half-pulse  | 855 × 2    |
| Bit-1 half-pulse  | 1710 × 2   |

### Block types

| Flag byte | Meaning                            |
| --------- | ---------------------------------- |
| 0x00      | Header block (19 bytes payload)    |
| 0xFF      | Data block (variable payload)      |

### Header block layout (flag = 0x00, 17 payload bytes)

| Offset | Size | Field    | Notes                                         |
| ------ | ---- | -------- | --------------------------------------------- |
| 0      | 1    | type     | 0=Program 1=NumArray 2=CharArray 3=Code/Bytes |
| 1      | 10   | filename | space-padded ASCII                            |
| 11     | 2    | length   | data block payload length                     |
| 13     | 2    | param1   | Program: LINE; Code: load address            |
| 15     | 2    | param2   | Program: BASIC length; Code: 0x8000          |

### Output formats

**TZX (default, `-model spectrum`)** — Standard Speed Data blocks (0x10) for
each decoded ROM block.  Anything else that carries a signal (custom/turbo
loaders) is written as Direct Recording blocks (0x15) at 44.1 kHz, so the raw
waveform is preserved.  Compatible with Fuse, SpecEmu, ZXSpin,
RealSpectrum, TZXDuino, and PZX2TZX tools.

**TAP (`--tap`)** — Raw `.tap` block stream, compatible with Fuse `--tape`,
ZX-Uno, and RetroVirtualMachine.  Only available when ROM blocks are
successfully decoded; custom loaders should use TZX, and a tape without any ROM
block is saved as TZX even if `--tap` was given.

---

## MSX — Technical Details

### Tape encoding (Kansas City Standard variant)

MSX uses **Frequency Shift Keying (FSK)** based on the Kansas City Standard:

| Baud rate | Bit 0 | Bit 1 | Header tone |
| --------- | ----- | ----- | ----------- |
| 1200 baud | 1 cycle @ 1200 Hz (833 µs) | 2 cycles @ 2400 Hz (417 µs) | 2400 Hz × 16 000 half-pulses (~6.7 s) |
| 2400 baud | 1 cycle @ 2400 Hz (417 µs) | 2 cycles @ 4800 Hz (208 µs) | 4800 Hz × 32 000 half-pulses (~6.7 s) |

A **short header** (~1.7 s) separates the file header record from the data body.

Each byte is framed as: **1 start bit (0) + 8 data bits LSB-first + 2 stop bits (1)** — 11 bits total.

The signal is captured in **CHANGE edge mode** (both edges), identical to the Spectrum path.

### CAS sync word and file type markers

Every logical block on tape begins with the 8-byte sync word, followed by 10 repeating type-marker bytes:

| Sync word (hex)               | `1F A6 DE BA CC 13 7D 74` |
| ----------------------------- | ------------------------- |
| BASIC tokenised marker        | `D3 D3 D3 D3 D3 D3 D3 D3 D3 D3` |
| ASCII / text marker           | `EA EA EA EA EA EA EA EA EA EA` |
| Binary / machine code marker  | `D0 D0 D0 D0 D0 D0 D0 D0 D0 D0` |

### File header record layout

The 6-byte filename (space-padded) follows immediately after the 10 type-marker bytes, which completes the 16-byte header block.

For binary (BSAVE) files the **data block** starts with three little-endian words:

| Offset | Size | Field         | Notes                  |
| ------ | ---- | ------------- | ---------------------- |
| 0      | 2    | start address | load address           |
| 2      | 2    | end address   | inclusive              |
| 4      | 2    | entry address | execution entry point  |

ASCII files have several 256-byte data blocks; the last one contains the end-of-file mark `$1A`.

### Output format

**CAS (`.cas`)** — Standard MSX cassette image.  Each block is stored as the 8-byte CAS sync word followed by the raw decoded data (type markers + filename + payload), padded with zeros so that every sync word sits on an 8-byte boundary.  Compatible with openMSX (`-cassetteplayer`), fMSX, BlueMSX, CASDuino, TZXDuino/CASduino, and `cas2wav`.

Pass `--prg` to additionally extract individual files:
- Binary (BSAVE) blocks → `.bin` (raw payload, load address shown in output)
- BASIC tokenised blocks → `.bas` (raw tokenised BASIC)
- ASCII / text blocks → `.asc`


---

## Turbo Tape on the C16 — Technical Details

A single-file C16 version of Turbo Tape 64. It has the pilot, countdown, bit order, checksum and timing of the C64 original: its loader uses the same limit of 263 cycles ($0107) between a 0 and a 1. Turbo Tape 64's separate turbo header is gone, because the KERNAL header carries the name and the loader.

1. A KERNAL header (type 3, $032A–$032D) with the name. The loader is in the rest of it, at $0348–$03F2.
2. A 3-byte KERNAL file that points the vector at $032A to the loader, which starts it.
3. The turbo data, one full wave per bit, most significant bit first. About 216 cycles is a 0 and 320 a 1:

| Field         | Size  | Notes                                |
| ------------- | ----- | ------------------------------------ |
| Pilot         | ~510  | $02, repeated                        |
| Countdown     | 9     | $09 $08 … $01                        |
| Unused        | 1     | $00 (Turbo Tape 64 has the block type here) |
| Start address | 2     | low byte first                       |
| End address   | 2     | low byte first, not included         |
| Program       | n     |                                      |
| Checksum      | 1     | XOR of all program bytes             |
| Trailer       | ~255  | $00                                  |

It is not among the C16 loaders documented in the [Plus/4 Encyclopedia](https://plus4world.com/plus4encyclopedia/500281). The nearest one there is Turbó-15, which shares the $02 pilot and the countdown but has neither addresses nor a checksum. The C64 original is described [here](https://www.geocities.ws/SiliconValley/Platform/8224/c64tape/turbo.txt).

---

## How it works

### Timing

1. A GPIO ISR fires on every pulse boundary (`FALLING` for standard, `CHANGE` for Novaload/Spectrum).
2. `ESP.getCycleCount()` is sampled inside the ISR — an 80 MHz hardware counter.
3. The delta between consecutive calls is divided by 40 to produce a 2 MHz tick unit.
4. Ticks are clamped to 24 bits and pushed into a 4096-entry ring buffer.
5. `loop()` drains the buffer to serial at 500 000 baud: 4 bytes per pulse, so up to 12 500 pulses per second. Turbo Tape on the C16 sends up to about 8 200.

Wi-Fi is completely disabled at boot to eliminate scheduler jitter.

### Control protocol

All serial frames are exactly 4 bytes, in both directions.
The `[FF][FF][FF][CMD]` structure is used for host→device commands and `[00][00][00][CMD]` device→host events.

Device is Wemos D1 ESP, Host is the Linux host where `tapeosaurus.py` is run.

**Device → Host:**

| Frame            | Bytes                    | Meaning                                   |
| ---------------- | ------------------------ | ----------------------------------------- |
| Pulse data       | `[B0][B1][B2][B0^B1^B2]` | 24-bit tick count, 2 MHz clock, LSB first |
| PLAY pressed     | `[00][00][00][01]`       | Tape started — begin recording            |
| PLAY released    | `[00][00][00][02]`       | Tape stopped — end recording              |
| Overflow         | `[00][00][00][03]`       | Ring buffer full, data lost               |
| Edge mode change | `[00][00][00][04]`       | Confirmation: edge-mode changed           |

**Host → Device:**

| Frame       | Bytes              | Meaning                                  |
| ----------- | ------------------ | ---------------------------------------- |
| Set FALLING | `[FF][FF][FF][10]` | Switch to FALLING edge (standard KERNAL) |
| Set CHANGE  | `[FF][FF][FF][11]` | Switch to CHANGE edge (Novaload / Spectrum / turbo) |

---

## Troubleshooting

| Symptom                                 | Likely cause                   | Fix                                                                                                  |
| --------------------------------------- | ------------------------------ | ---------------------------------------------------------------------------------------------------- |
| `No answer at 500,000 baud`             | Old firmware                   | Flash the current sketch. If there is no answer at 250,000 baud either, check the port and power-cycle the Wemos |
| 0 pulses captured                       | READ wiring or wrong edge mode | Set `CAPTURE_WITHOUT_SENSE 1` to test READ independently; verify `--novaload` flag matches tape type |
| Novaload tape loads garbled             | Edge mode mismatch             | Ensure `--novaload` is passed for turbo tapes                                                        |
| Frame error: timeout before tape starts | Normal — motor spin-up gap     | CLI tolerates 30 s of silence before stopping                                                        |
| Motor doesn't spin / spins wrong speed  | MP1584EN-U3 not calibrated     | Set to 6.10–6.15 V with a multimeter before connecting                                               |
| Overflow LED lights up                  | Buffer draining too slowly     | Flash the current firmware (500 000 baud); close other apps using the port. The dump has lost pulses: repeat it |
| A PRG is named `_DAMAGED`               | Lost pulses or a worn tape     | See above for overflows; otherwise clean the heads and dump again. For Turbo Tape on the C16, [combine both dumps](#turbo-tape-on-the-c16) |
| `?LOAD ERROR` with a C16 Turbo Tape TAP | Weak spots on the tape         | Use the repaired TAP, or [combine two dumps](#turbo-tape-on-the-c16)                                 |
| Garbled timing                          | CPU not at 80 MHz              | Check board settings in Arduino IDE                                                                  |
| Datasette not powering on               | MP1584EN-U2 not calibrated     | Verify 5 V output before connecting Datasette                                                        |
| Spectrum: no blocks decoded             | Custom/turbo loader            | TZX Direct Recording block is still written — use tzxtools or PlayTZX to play it back               |
| Spectrum: bad checksum warnings         | Worn tape or level mismatch    | Try adjusting the EAR volume on the source device; increase divider tolerance                        |
| Spectrum: SENSE never fires             | No SENSE wiring                | Compile with `CAPTURE_WITHOUT_SENSE 1` for Spectrum use                                              |
| MSX: no blocks decoded                  | Wrong baud rate                | Try `--baud 2400`; most commercial game tapes are 1200 baud but some publishers used 2400            |
| MSX: garbled data                       | Signal level too high/low (not applicable when Commodore datasette is used)      | Adjust tape deck volume; verify 10 kΩ/20 kΩ divider is fitted on the EAR line                       |
| MSX: SENSE never fires                  | No SENSE wiring (not applicable when Commodore datasette is used)                | Compile with `CAPTURE_WITHOUT_SENSE 1`; MSX has no motor-control equivalent to Datasette SENSE       |

---

## Tests

```
pip install pytest
pytest tests
```

The tests need no hardware: they synthesise tape signals and a serial device.

---

## Tested tapes

Here's a list of successfully [tested tapes](TAPES.md).

---

## Credits & license

Inspired by [TrueTape64](https://github.com/francescovannini/truetape64) by Francesco Vannini.

**License:** GNU General Public License v3.0

---

*Made for the Commodore, Spectrum and MSX preservation community · Long live the Datasette 🖤*
