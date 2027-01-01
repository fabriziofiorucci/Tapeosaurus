#!/usr/bin/env python3

"""
Tapeosaurus — C16/Plus4, C64, ZX Spectrum and MSX TAP/TZX/CAS capture + extraction

Usage:
  python3 tapeosaurus.py -p /dev/ttyUSB0 out.tap
  python3 tapeosaurus.py -p /dev/ttyUSB0 -model c64 out.tap
  python3 tapeosaurus.py -p /dev/ttyUSB0 --prg out.tap
  python3 tapeosaurus.py -p /dev/ttyUSB0 -model c16 --novaload out.tap   (C16 only)
  python3 tapeosaurus.py -p /dev/ttyUSB0 -model spectrum out.tzx
  python3 tapeosaurus.py -p /dev/ttyUSB0 -model spectrum --tap out.tap
  python3 tapeosaurus.py -p /dev/ttyUSB0 -model msx out.cas
  python3 tapeosaurus.py -p /dev/ttyUSB0 -model msx --baud 2400 out.cas

Full cassette side (whole side + one image and one program file per program):
  python3 tapeosaurus.py -p /dev/ttyUSB0 -model c64 --side "My Tape - Side A"
  python3 tapeosaurus.py -i existing.tap --side "My Tape - Side A"

Edge mode is negotiated automatically: both edges for Novaload, Spectrum, MSX
and C16 full sides, falling edges otherwise. The device ACKs with CMD_EDGE_ACK
before capture begins.

Spectrum output is a .tzx file by default: standard ROM blocks as block 0x10,
custom loaders as Direct Recording (0x15). Pass --tap for a raw .tap instead,
which can only hold standard ROM blocks.

Commodore decoding lives in cbmtape.py, side splitting in side.py.
"""

import argparse
import os
import struct
import sys
import time
import wave
from array import array

try:
    import serial
except ImportError:
    serial = None      # only needed for capturing, not for --input

import cbmtape
import repair
import side
from side import safe_name, unique_path, write_file

FIRMWARE_HZ = 2_000_000
BAUD        = 500_000
OLD_BAUD    = 250_000     # firmware released before the faster link

# ---------------------------------------------------------------------------
# Machine clock frequencies
# ---------------------------------------------------------------------------
C16_PAL_HZ  = 886_724
C16_NTSC_HZ = 894_886

C64_PAL_HZ  = 985_248
C64_NTSC_HZ = 1_022_727

# ZX Spectrum clock — always 3.5 MHz regardless of PAL/NTSC video
SPECTRUM_HZ = 3_500_000

# ---------------------------------------------------------------------------
# Device → Host control commands
# ---------------------------------------------------------------------------
CMD_PLAY_PRESSED  = 0x01
CMD_PLAY_RELEASED = 0x02
CMD_OVERFLOW      = 0x03
CMD_EDGE_ACK      = 0x04   # Device confirms edge-mode change

# ---------------------------------------------------------------------------
# Host → Device command frame: 0xFF 0xFF 0xFF <cmd>
# ---------------------------------------------------------------------------
HOST_CMD_FALLING = 0x10   # Standard tape (FALLING edge)
HOST_CMD_CHANGE  = 0x11   # Novaload turbo / Spectrum (CHANGE — both edges)

READ_TIMEOUT_S         = 2
SILENCE_LIMIT_S        = 30     # stop after this much silence
SIDE_SILENCE_LIMIT_S   = 120    # same, for --side: gaps between programs are long
EDGE_ACK_TIMEOUT_S     = 3.0

# ===========================================================================
# ZX Spectrum ROM timing constants (all in 3.5 MHz T-states)
# ---------------------------------------------------------------------------
#  Pilot tone:   2168 T-states per half-pulse
#  Sync pulse 1:  667 T-states
#  Sync pulse 2:  735 T-states
#  Bit 0:         855 T-states per half-pulse  (pair = 1710)
#  Bit 1:        1710 T-states per half-pulse  (pair = 3420)
#  Pilot length: >= 8000 half-pulses for a header block (type 0x00)
#               >= 3220 half-pulses for a data  block (type 0xFF)
#
# Thresholds apply after normalising a block to the speed of its own pilot
# tone, so tapes recorded on a slightly fast or slow deck decode as well.
# The mean of the two half-pulses of a bit is compared with the midpoint
# between a "0" (855) and a "1" (1710).
# ===========================================================================

SPECTRUM_PILOT_HALF   = 2168
SPECTRUM_PILOT_MIN    = 1800
SPECTRUM_PILOT_MAX    = 2600
SPECTRUM_SYNC_MIN     =  400   # each sync half-pulse
SPECTRUM_SYNC_MAX     = 1000
SPECTRUM_BIT_THRESHOLD = 1280  # mean half-pulse below this → bit 0, above → bit 1
SPECTRUM_BIT_MIN      =  400   # anything outside is not a data bit
SPECTRUM_BIT_MAX      = 1940   # halfway between a "1" and the pilot tone
SPECTRUM_PILOT_MIN_COUNT = 100  # minimum pilot half-pulses before we declare a block

# Spectrum block flag byte values
SPECTRUM_FLAG_HEADER = 0x00
SPECTRUM_FLAG_DATA   = 0xFF

# Spectrum header block types (byte after flag)
SPECTRUM_HDR_PROGRAM  = 0x00
SPECTRUM_HDR_NUMARRAY = 0x01
SPECTRUM_HDR_CHARARRAY= 0x02
SPECTRUM_HDR_CODE     = 0x03

# ===========================================================================
# MSX tape constants (Kansas City Standard / FSK)
# ---------------------------------------------------------------------------
#
# MSX uses a variant of the Kansas City Standard (KCS) FSK encoding.
# The signal is captured in CHANGE mode (both edges), so each firmware tick
# interval represents a half-cycle of the carrier tone.
#
# The MSX BIOS uses a Z80 software delay loop rather than a fixed-frequency
# oscillator, so the actual pulse widths differ from pure KCS frequencies.
# At 1200 baud (default, from openMSX / MSX Technical Handbook):
#   Bit 0 → one  long  half-cycle at ~512 Hz  →  half-period ≈  976 µs ≈ 1952 firmware ticks
#   Bit 1 → two short half-cycles at ~1024 Hz →  half-period ≈  488 µs ≈  976 firmware ticks
#
# At 2400 baud (high-speed mode used by some software):
#   Bit 0 → one  long  half-cycle at ~1024 Hz →  half-period ≈  488 µs ≈  976 firmware ticks
#   Bit 1 → two short half-cycles at ~2048 Hz →  half-period ≈  244 µs ≈  488 firmware ticks
#
# Framing: 1 start bit (0), 8 data bits LSB-first, 2 stop bits (1)
#
# A "long" header tone is at the bit-1 frequency for ~6.7 seconds before
# the 8-byte CAS sync marker: 1F A6 DE BA CC 13 7D 74
# A "short" header is ~1.7 seconds of the bit-1 frequency.
#
# File type markers (10 bytes each, following the CAS sync header):
#   D3 D3 D3 D3 D3 D3 D3 D3 D3 D3  BASIC tokenised
#   EA EA EA EA EA EA EA EA EA EA  ASCII / TEXT
#   D0 D0 D0 D0 D0 D0 D0 D0 D0 D0  Binary / machine code (BSAVE)
#
# Header record: 6-byte filename (space-padded), followed by file-type-specific
# fields (start address, end address, entry address for binary files).
# ===========================================================================

MSX_CAS_SYNC  = bytes([0x1F, 0xA6, 0xDE, 0xBA, 0xCC, 0x13, 0x7D, 0x74])

MSX_TYPE_BASIC  = 0xD3   # tokenised BASIC
MSX_TYPE_ASCII  = 0xEA   # ASCII / text
MSX_TYPE_BINARY = 0xD0   # BSAVE binary / machine code

MSX_TYPE_NAMES = {
    MSX_TYPE_BASIC:  "BASIC",
    MSX_TYPE_ASCII:  "ASCII",
    MSX_TYPE_BINARY: "Binary",
}

# Half-cycle duration thresholds in firmware 2 MHz ticks.
# We detect a bit by examining the mean half-cycle length within a burst:
#   bit 1 → short half-cycles (high frequency)
#   bit 0 → long half-cycles  (low frequency)
# Threshold is set at the geometric mean of the two expected values.
#
# 1200 baud: bit1 half ≈ 976 ticks, bit0 half ≈ 1952 ticks → threshold ≈ 1464
# 2400 baud: bit1 half ≈ 488 ticks, bit0 half ≈  976 ticks → threshold ≈  732
# Thresholds derived from observed real hardware captures.
# At 1200 baud the two half-period clusters sit at ~430 ticks (bit-1, short)
# and ~840 ticks (bit-0, long), with a clean gap between 600 and 700 ticks.
# Threshold 649 sits in the middle of that gap and is robust to ±15% speed variation.
#   1200 baud: bit-1 short cluster ≈ 350–600 ticks  (~225 µs half-period)
#              bit-0 long  cluster ≈ 700–1000 ticks (~425 µs half-period)
#   2400 baud: half the durations → threshold ≈ 322
MSX_BIT_THRESHOLD_1200 = 649   # ticks — below: bit 1,  above: bit 0
MSX_BIT_THRESHOLD_2400 = 322   # ticks — below: bit 1,  above: bit 0

# Minimum number of consecutive bit-1 half-pulses to qualify as a header tone
MSX_HEADER_MIN_PULSES = 200

# A half-pulse longer than this many thresholds is a gap between blocks
MSX_GAP_FACTOR = 3

# TZX constants
TZX_SIGNATURE = b"ZXTape!"
TZX_EOF_MARKER = 0x1A
TZX_VERSION_MAJOR = 1
TZX_VERSION_MINOR = 20

# TZX block IDs used
TZX_BLOCK_STANDARD    = 0x10   # Standard Speed Data Block
TZX_BLOCK_TURBO       = 0x11   # Turbo Speed Data Block (used for raw direct-recording)
TZX_BLOCK_PURE_TONE   = 0x12   # Pure Tone
TZX_BLOCK_PULSE_SEQ   = 0x13   # Pulse Sequence
TZX_BLOCK_PURE_DATA   = 0x14   # Pure Data Block
TZX_BLOCK_DIRECT      = 0x15   # Direct Recording Block
TZX_BLOCK_TEXT_DESC   = 0x30   # Text Description (used for info comments)
TZX_BLOCK_ARCHIVE     = 0x32   # Archive Info


# ===========================================================================
# MSX tape decoder — FSK / Kansas City Standard
# ===========================================================================
#
# The MSX ROM loader uses CHANGE (both-edge) interrupt sampling, so the
# firmware delivers one tick value per signal edge (half-cycle boundary).
# We convert firmware 2 MHz ticks to microseconds and classify each
# half-cycle as belonging to a "short" (bit-1 carrier) or "long" (bit-0
# carrier) burst.
#
# Decoding strategy:
#   1. Scan for the header tone: a long run of consecutive "short"
#      half-pulses (bit-1 frequency).
#   2. After the header, detect the 8-byte CAS sync word.
#   3. Decode bytes (1 start bit + 8 data bits LSB-first + 2 stop bits)
#      until the signal ends.
#   4. Repeat from step 1 for the next block (short-header delimiter).
# ===========================================================================

def _msx_half_pulse_to_bit(ticks, threshold):
    return 1 if ticks < threshold else 0


def _msx_decode_byte(pulses, pos, threshold):
    """Decode one KCS byte (start + 8 data bits LSB-first + 2 stop) from pulses[pos].
    Returns (byte_value, next_pos) or (None, pos) on failure."""
    n = len(pulses)

    def read_bit(i):
        if i >= n:
            return None, i
        if pulses[i] > threshold * MSX_GAP_FACTOR:
            return None, i            # silence, not a bit
        bit = _msx_half_pulse_to_bit(pulses[i], threshold)
        count = 4 if bit == 1 else 2
        j = i + count
        if j > n:
            j = n
        return bit, j

    start_bit, p = read_bit(pos)
    if start_bit is None or start_bit != 0:
        return None, pos
    bv = 0
    for bi in range(8):
        b, p = read_bit(p)
        if b is None:
            return None, pos
        bv |= b << bi
    # consume stop bits (don't fail if missing at end of tape)
    for _ in range(2):
        b, p = read_bit(p)
        if b is None:
            break
    return bv, p


def _msx_find_header(pulses, scan_from, threshold, min_pulses):
    """Find a run of >= min_pulses consecutive short (bit-1) half-pulses.
    Returns index of first pulse AFTER the run, or -1."""
    n = len(pulses)
    i = scan_from
    while i < n:
        if _msx_half_pulse_to_bit(pulses[i], threshold) == 1:
            j = i
            while j < n and _msx_half_pulse_to_bit(pulses[j], threshold) == 1:
                j += 1
            if j - i >= min_pulses:
                return j
            i = j + 1
        else:
            i += 1
    return -1


def _msx_file_type(data):
    """Type of a file header record, or None if data is not one."""
    for candidate in (MSX_TYPE_BASIC, MSX_TYPE_ASCII, MSX_TYPE_BINARY):
        if len(data) >= 10 and data[:10].count(candidate) >= 9:
            return candidate
    return None


def extract_msx_blocks(pulses, baud=1200):
    """Decode MSX KCS tape blocks from the raw firmware pulse stream.

    MSX tape structure (per block):
      [header tone: long run of bit-1 pulses]
      [header record: 10x type-marker + 6-char filename + type-specific fields]
      [short header tone: shorter run of bit-1 pulses]
      [data body: raw payload bytes]

    Returns a list of dicts with keys: type_byte, type_name, filename, data, block_idx.
    Consecutive pairs of raw blocks are matched as (header_record, data_body).
    """
    threshold = MSX_BIT_THRESHOLD_1200 if baud == 1200 else MSX_BIT_THRESHOLD_2400

    # ── Phase 1: decode all raw blocks ──────────────────────────────────────
    raw_blocks = []
    scan_pos   = 0

    while scan_pos < len(pulses):
        after_header = _msx_find_header(pulses, scan_pos, threshold, MSX_HEADER_MIN_PULSES)
        if after_header < 0:
            break

        pos        = after_header
        data       = bytearray()
        n          = len(pulses)
        fail_streak = 0

        while pos < n:
            if _msx_half_pulse_to_bit(pulses[pos], threshold) == 1:
                j = pos
                while j < n and _msx_half_pulse_to_bit(pulses[j], threshold) == 1:
                    j += 1
                if j - pos >= 500:
                    break
                pos = j
                continue

            b, next_pos = _msx_decode_byte(pulses, pos, threshold)
            if b is None:
                if any(p > threshold * MSX_GAP_FACTOR for p in pulses[pos:pos + 44]):
                    break             # end of block
                fail_streak += 1
                if fail_streak > 20:
                    break
                pos += 1
                continue

            fail_streak = 0
            data.append(b)
            pos = next_pos

        if data:
            raw_blocks.append(bytes(data))
        scan_pos = pos if pos > after_header else after_header + 1

    # ── Phase 2: classify and pair blocks ───────────────────────────────────
    # Each file on tape is two raw blocks: a header record followed by a data body.
    # The header record starts with 10 identical type-marker bytes.
    # The data body follows immediately (next raw block).
    blocks    = []
    block_idx = 0
    i         = 0

    while i < len(raw_blocks):
        data = raw_blocks[i]

        type_byte = _msx_file_type(data)

        if type_byte is not None:
            # This is a header record — pair with the next raw block (data body)
            type_name = MSX_TYPE_NAMES.get(type_byte, f"Unknown({type_byte:#04x})")
            filename  = None
            if len(data) >= 16:
                filename = data[10:16].rstrip(b"\x00\x20").decode("ascii", errors="replace")

            # Append header record block
            blocks.append({
                "type_byte": type_byte,
                "type_name": type_name,
                "filename":  filename,
                "data":      data,
                "block_idx": block_idx,
                "role":      "header",
            })
            block_idx += 1
            i += 1

            # Append the data body: one block, except for ASCII files, which
            # are a series of 256-byte blocks up to an end-of-file mark ($1A).
            while i < len(raw_blocks):
                body = raw_blocks[i]
                if _msx_file_type(body) is not None:
                    break             # next file: the body of this one was lost
                blocks.append({
                    "type_byte": type_byte,
                    "type_name": type_name,
                    "filename":  filename,
                    "data":      body,
                    "block_idx": block_idx,
                    "role":      "data",
                })
                block_idx += 1
                i += 1
                if type_byte != MSX_TYPE_ASCII or 0x1A in body:
                    break
        else:
            # Unrecognised block — include as-is
            type_byte = data[0] if data else 0xFF
            blocks.append({
                "type_byte": type_byte,
                "type_name": MSX_TYPE_NAMES.get(type_byte, f"Unknown({type_byte:#04x})"),
                "filename":  None,
                "data":      data,
                "block_idx": block_idx,
                "role":      "unknown",
            })
            block_idx += 1
            i += 1

    return blocks


def build_msx_cas(blocks):
    """
    Build an MSX .cas byte string from decoded blocks.

    Each block is preceded by the 8-byte CAS sync header, which must sit on an
    8-byte boundary: blocks are padded with zeros, as wav2cas does.
    If blocks is empty, returns an empty bytes object.

    The raw data from each block (including the type-marker bytes and filename)
    is otherwise written verbatim.
    """
    cas = bytearray()
    for blk in blocks:
        cas += bytes(-len(cas) % 8)
        cas += MSX_CAS_SYNC
        cas += blk["data"]
    return bytes(cas)


def print_msx_blocks(blocks):
    """Pretty-print decoded MSX tape blocks."""
    print()
    for blk in blocks:
        idx   = blk["block_idx"]
        tname = blk["type_name"]
        fname = blk["filename"] or "(unnamed)"
        dlen  = len(blk["data"])
        role  = blk.get("role", "")
        role_str = " [header]" if role == "header" else " [data]" if role == "data" else ""

        addr_str = ""
        if role == "data" and blk["type_byte"] == MSX_TYPE_BINARY:
            # The addresses are the first six bytes of the data body
            if len(blk["data"]) >= 6:
                start, end, entry = struct.unpack_from("<HHH", blk["data"])
                addr_str = f"  load=${start:04X} end=${end:04X} entry=${entry:04X}"

        print(f'  Block {idx}: {tname:<8}  "{fname}"{role_str}  ({dlen} bytes){addr_str}')
    print()


def msx_files(blocks):
    """Join blocks into files: a list of (type_byte, filename, contents, blocks)."""
    files = []
    for blk in blocks:
        role = blk["role"]
        if role == "data" and files:
            files[-1][3].append(blk)
        else:
            files.append((blk["type_byte"] if role == "header" else None,
                          blk["filename"], [], [blk]))
    out = []
    for ftype, name, _, blks in files:
        data = b"".join(b["data"] for b in blks if b["role"] != "header")
        if ftype == MSX_TYPE_BINARY and len(data) >= 6:
            start, end, _entry = struct.unpack_from("<HHH", data)
            data = data[6:6 + max(0, end - start + 1)]
        elif ftype == MSX_TYPE_ASCII:
            data = data.split(b"\x1a")[0]
        out.append((ftype, name, data, blks))
    return out


MSX_EXTENSIONS = {MSX_TYPE_BINARY: ".bin", MSX_TYPE_BASIC: ".bas",
                  MSX_TYPE_ASCII: ".asc", None: ".dat"}


def write_msx_output(args, blocks, output_path):
    """
    Write the MSX .cas output file and optionally extract binary/BASIC files.
    """
    cas_bytes = build_msx_cas(blocks)

    if cas_bytes:
        write_file(output_path, cas_bytes)
        print(f"✅ CAS written: {output_path} ({len(cas_bytes):,} B)")
    else:
        print("⚠  No MSX blocks decoded — CAS file not written.")
        print("   Check tape baud rate (try --baud 2400 for high-speed tapes)")
        return

    if args.prg:
        folder = os.path.dirname(output_path)
        for ftype, name, data, _ in msx_files(blocks):
            if not data:
                continue
            ext = MSX_EXTENSIONS[ftype]
            fn = unique_path(os.path.join(folder, safe_name(name or "") + ext))
            write_file(fn, data)
            print(f"  ✅ {ext[1:].upper()}: {fn} ({len(data)} B)")

# ===========================================================================
# Serial frame reader
# ===========================================================================

class FrameReader:
    """
    Splits the serial stream into 4-byte frames.

    If a byte gets lost every later frame would be misread, so after a bad
    checksum the reader slides forward one byte at a time until several valid
    frames follow each other.
    """

    RESYNC_FRAMES = 4

    def __init__(self, port):
        self.port = port
        self.buf = bytearray()
        self.pos = 0
        self.resync = False

    def _fill(self, count):
        """Buffer at least count bytes. Returns False on a read timeout."""
        while len(self.buf) - self.pos < count:
            if self.pos > 4096:
                del self.buf[:self.pos]
                self.pos = 0
            missing = count - (len(self.buf) - self.pos)
            chunk = self.port.read(max(missing, self.port.in_waiting))
            if not chunk:
                return False
            self.buf += chunk
        return True

    @staticmethod
    def _parse(raw):
        b0, b1, b2, ck = raw
        # Control / ACK frame from device (0x00 0x00 0x00 <cmd>). The device
        # never sends a zero tick count, so 00 00 00 is always a control frame.
        if b0 == 0 and b1 == 0 and b2 == 0:
            if ck in (CMD_PLAY_PRESSED, CMD_PLAY_RELEASED,
                      CMD_OVERFLOW, CMD_EDGE_ACK):
                return ("control", ck)
            return None
        if (b0 ^ b1 ^ b2) != ck:
            return None
        return ("data", b0 | (b1 << 8) | (b2 << 16))

    def _frame_at(self, offset):
        i = self.pos + offset
        return self._parse(self.buf[i:i + 4])

    def read_frame(self):
        if not self._fill(4):
            return ("timeout", None)
        if self.resync:
            while True:
                # At the end of the data there may be nothing left to compare
                # with: use the frames that did arrive.
                self._fill(4 * self.RESYNC_FRAMES)
                have = (len(self.buf) - self.pos) // 4
                if have == 0:
                    return ("timeout", None)
                if all(self._frame_at(4 * k)
                       for k in range(min(have, self.RESYNC_FRAMES))):
                    self.resync = False
                    break
                self.pos += 1

        frame = self._frame_at(0)
        if frame is None:
            self.resync = True
            self.pos += 1
            return ("error", "checksum")
        self.pos += 4
        return frame

# ===========================================================================
# Edge-mode negotiation
# ===========================================================================

def send_edge_command(reader, use_change: bool) -> bool:
    """
    Send an edge-mode command and wait for CMD_EDGE_ACK.
    Returns True if the device acknowledged, False on timeout.
    """
    cmd       = HOST_CMD_CHANGE if use_change else HOST_CMD_FALLING
    mode_name = "CHANGE (both edges)" if use_change else "FALLING (standard)"
    ack       = bytes([0, 0, 0, CMD_EDGE_ACK])
    print(f"→  Setting edge mode: {mode_name}")
    reader.port.write(bytes([0xFF, 0xFF, 0xFF, cmd]))
    reader.port.flush()

    deadline = time.monotonic() + EDGE_ACK_TIMEOUT_S
    while time.monotonic() < deadline:
        reader.buf += reader.port.read(reader.port.in_waiting or 1)
        at = reader.buf.find(ack)
        if at >= 0:
            # Keep what follows: PLAY may already have been pressed.
            del reader.buf[:at + 4]
            print(f"✔  Edge mode confirmed by device: {mode_name}")
            return True

    reader.buf.clear()
    return False


def connect(port, use_change):
    """
    Open the port and set the edge mode. Returns a FrameReader.

    Firmware from before the 500 000 baud link still works, at its own speed,
    but cannot keep up with fast turbo loaders.
    """
    for baud in (BAUD, OLD_BAUD):
        ser = serial.Serial(port, baud, timeout=READ_TIMEOUT_S)
        try:
            # Opening the port resets the ESP8266: let it boot, then drop the
            # garbage from the reset sequence
            time.sleep(2)
            ser.reset_input_buffer()
            reader = FrameReader(ser)
            if send_edge_command(reader, use_change):
                if baud == OLD_BAUD:
                    print("⚠  The device runs an old firmware with a slow serial link. Fast turbo")
                    print("   loaders will lose pulses: flash sketch/tapeosaurus/tapeosaurus.ino")
                return reader
        except BaseException:
            ser.close()
            raise
        ser.close()
        print(f"   No answer at {baud:,} baud")
    sys.exit("ERROR: the device does not answer. Check the port and the firmware.")

# ===========================================================================
# ZX Spectrum — pulse-level decoder
# ===========================================================================
#
# The Spectrum ROM loader samples both edges (CHANGE mode).  Each half-pulse
# is one firmware tick interval from the ISR.  We convert firmware ticks to
# Spectrum T-states using:
#
#   t_states = firmware_ticks * (SPECTRUM_HZ / FIRMWARE_HZ)
#            = firmware_ticks * (3_500_000 / 2_000_000)
#            = firmware_ticks * 1.75
#
# State machine:
#   PILOT  — consume half-pulses in the pilot-tone range until count drops out
#   SYNC1  — expect a short sync-1 half-pulse (~667 T)
#   SYNC2  — expect a slightly longer sync-2 half-pulse (~735 T)
#   DATA   — pairs of half-pulses per bit (both half-pulses same width):
#               width < SPECTRUM_BIT_THRESHOLD → bit 0
#               width ≥ SPECTRUM_BIT_THRESHOLD → bit 1
#             Each byte is 8 bits MSB-first, followed by a parity bit.
#             The block ends when we have read the expected number of bytes
#             (taken from the header if available, otherwise we stop when
#             the pilot tone of the next block begins).
#
# A complete standard ROM block is:
#   flag byte (0x00 = header, 0xFF = data)
#   payload bytes
#   checksum byte  (XOR of flag + all payload bytes)
#
# Standard header payload (17 bytes):
#   type       [0]      0x00=Program 0x01=NumArray 0x02=CharArray 0x03=Code
#   filename   [1..10]  10 ASCII chars, space-padded
#   length     [11..12] little-endian word
#   param1     [13..14] for Program: LINE autostart (or 0x8000 if none)
#                       for Code: load address
#   param2     [15..16] for Program: length of BASIC area
#                       for Code: 0x8000
# ===========================================================================

def _spectrum_ticks_to_tstates(firmware_ticks):
    """Convert firmware 2 MHz tick count to Spectrum 3.5 MHz T-states."""
    return round(firmware_ticks * SPECTRUM_HZ / FIRMWARE_HZ)


def _spectrum_read_block(half_pulses, idx, speed, expected=None):
    """
    Read the bytes of one ROM block. idx points just after the sync pulses and
    speed is the measured pilot length relative to the nominal one.
    expected is the number of bytes announced by the preceding header, if any.

    Returns (raw_bytes, next_idx).
    """
    n    = len(half_pulses)
    lo   = SPECTRUM_BIT_MIN * speed * 2
    mid  = SPECTRUM_BIT_THRESHOLD * speed * 2
    hi   = SPECTRUM_BIT_MAX * speed * 2
    raw  = bytearray()
    ends = [idx]                      # position after each whole byte
    value = nbits = 0

    while idx + 1 < n:
        hp1 = half_pulses[idx]
        hp2 = half_pulses[idx + 1]
        # Both halves of a bit have a similar width (within what worn tapes do);
        # anything else is a gap, noise or the pilot of the next block.
        if not lo <= hp1 + hp2 <= hi or max(hp1, hp2) > 1.8 * min(hp1, hp2):
            break
        value = value << 1 | (hp1 + hp2 >= mid)
        nbits += 1
        idx += 2
        if nbits == 8:
            raw.append(value)
            ends.append(idx)
            value = nbits = 0

    # Noise after the block can look like a few more bits. Cut the block where
    # its header says it ends, provided that the checksum agrees.
    for length in (expected, 19 if raw[:1] == b"\0" else None):
        if length and length < len(raw):
            xor = 0
            for b in raw[:length]:
                xor ^= b
            if xor == 0:
                return bytes(raw[:length]), ends[length]
    return bytes(raw), ends[-1]


def _spectrum_find_block(half_pulses, scan_from):
    """
    Scan half_pulses[scan_from:] for a pilot tone followed by sync pulses.

    Returns (pilot_start, first_data_idx, pilot_count, speed), or None.
    """
    n = len(half_pulses)
    i = scan_from

    while i < n:
        j = i
        while j < n and SPECTRUM_PILOT_MIN <= half_pulses[j] <= SPECTRUM_PILOT_MAX:
            j += 1
        pilot_count = j - i
        if pilot_count >= SPECTRUM_PILOT_MIN_COUNT and j + 2 < n:
            speed = sum(half_pulses[i:j]) / pilot_count / SPECTRUM_PILOT_HALF
            if all(SPECTRUM_SYNC_MIN * speed <= p <= SPECTRUM_SYNC_MAX * speed
                   for p in half_pulses[j:j + 2]):
                return i, j + 2, pilot_count, speed
        i = j + 1

    return None


def _spectrum_parse_header(payload):
    """
    Parse a standard Spectrum ROM header payload (17 bytes).
    Returns a dict with decoded fields or None if payload is too short.
    """
    if len(payload) < 17:
        return None

    block_type = payload[0]
    filename   = "".join(
        chr(c) if 0x20 <= c < 0x7F else "?" for c in payload[1:11]).rstrip()
    length     = struct.unpack_from("<H", payload, 11)[0]
    param1     = struct.unpack_from("<H", payload, 13)[0]
    param2     = struct.unpack_from("<H", payload, 15)[0]

    type_names = {
        SPECTRUM_HDR_PROGRAM:   "Program",
        SPECTRUM_HDR_NUMARRAY:  "Number array",
        SPECTRUM_HDR_CHARARRAY: "Character array",
        SPECTRUM_HDR_CODE:      "Bytes",
    }
    type_str = type_names.get(block_type, f"Unknown({block_type:#04x})")

    load_addr = None
    if block_type == SPECTRUM_HDR_CODE:
        load_addr = param1
    elif block_type == SPECTRUM_HDR_PROGRAM:
        load_addr = 0x5CCB   # conventional BASIC area start

    return {
        "block_type": block_type,
        "type_str":   type_str,
        "filename":   filename,
        "length":     length,
        "param1":     param1,
        "param2":     param2,
        "load_addr":  load_addr,
    }


def extract_spectrum_blocks(pulses):
    """
    Decode standard Spectrum ROM tape blocks from the raw firmware pulse stream.
    Pulses are in firmware 2 MHz ticks (CHANGE mode — both edges).

    Returns a list of dicts:
        {
            "flag":         int,       0x00=header, 0xFF=data
            "payload":      bytes,     raw payload (excluding flag and checksum)
            "checksum":     int,       checksum byte as found on tape
            "checksum_ok":  bool,
            "header_info":  dict|None, parsed header fields (flag==0x00 only)
            "pilot_count":  int,       number of pilot half-pulses seen
            "start", "end": int,       position in the pulse stream
        }
    """
    # Convert to T-states
    half_pulses = [_spectrum_ticks_to_tstates(t) for t in pulses]

    blocks   = []
    scan_pos = 0
    expected = None

    while True:
        found = _spectrum_find_block(half_pulses, scan_pos)
        if found is None:
            break
        pilot_start, data_start, pilot_count, speed = found

        raw, next_idx = _spectrum_read_block(half_pulses, data_start, speed, expected)
        scan_pos = max(next_idx, data_start)
        if len(raw) < 2:
            continue

        flag, payload, checksum = raw[0], raw[1:-1], raw[-1]
        xor = 0
        for b in raw:
            xor ^= b

        header_info = None
        if flag == SPECTRUM_FLAG_HEADER:
            header_info = _spectrum_parse_header(payload)
        expected = header_info["length"] + 2 if header_info else None

        blocks.append({
            "flag":        flag,
            "payload":     payload,
            "checksum":    checksum,
            "checksum_ok": xor == 0,
            "header_info": header_info,
            "pilot_count": pilot_count,
            "start":       pilot_start,
            "end":         scan_pos,
        })

    return blocks


def print_spectrum_blocks(blocks):
    """Pretty-print decoded Spectrum blocks."""
    print()
    for i, blk in enumerate(blocks):
        flag = blk["flag"]
        ok   = "✔" if blk["checksum_ok"] else "✘ bad checksum"
        plen = len(blk["payload"])

        if flag == SPECTRUM_FLAG_HEADER and blk["header_info"]:
            h = blk["header_info"]
            la_str = f"${h['load_addr']:04X}" if h["load_addr"] is not None else "N/A"
            print(f"  Block {i}: Header  {ok}")
            print(f"    Type    : {h['type_str']}")
            print(f"    Name    : \"{h['filename']}\"")
            print(f"    Length  : {h['length']} bytes")
            print(f"    Load    : {la_str}")
        elif flag == SPECTRUM_FLAG_DATA:
            print(f"  Block {i}: Data    {ok}  ({plen} bytes payload)")
        else:
            print(f"  Block {i}: Flag={flag:#04x}  {ok}  ({plen} bytes payload)")
    print()


# ===========================================================================
# ZX Spectrum — TZX file builder
# ===========================================================================
#
# We write TZX Standard Speed Data blocks (0x10) for each decoded ROM block.
# Everything else that carries a signal (turbo / custom loaders) is stored as a
# TZX Direct Recording block (0x15), sampled at 44.1 kHz.
#
# TZX Standard Speed Data block (0x10) layout:
#   1 byte  block ID = 0x10
#   2 bytes pause after block in ms (little-endian)  — 1000 ms default
#   2 bytes data length in bytes (little-endian)
#   N bytes data  (flag byte + payload + checksum)
#
# TZX Direct Recording block (0x15) layout:
#   1 byte  block ID = 0x15
#   2 bytes T-states per sample (little-endian)  — 79, i.e. 44.1 kHz
#   2 bytes pause after block in ms
#   1 byte  used bits in last byte (1-8)
#   3 bytes data length in bytes (little-endian, 24-bit)
#   N bytes packed pulse data (1 bit per sample, MSB first)
# ===========================================================================

def _tzx_header():
    """Return the 10-byte TZX file header."""
    return (
        TZX_SIGNATURE
        + bytes([TZX_EOF_MARKER, TZX_VERSION_MAJOR, TZX_VERSION_MINOR])
    )


def _tzx_standard_block(flag, payload, checksum, pause_ms=1000):
    """
    Build a TZX Standard Speed Data block (0x10).
    The block data is: flag byte + payload bytes + checksum byte.
    """
    block_data = bytes([flag]) + payload + bytes([checksum])
    return (
        bytes([TZX_BLOCK_STANDARD])
        + struct.pack("<H", pause_ms)
        + struct.pack("<H", len(block_data))
        + block_data
    )


def _tzx_text_description(text):
    """Build a TZX Text Description block (0x30)."""
    encoded = text.encode("ascii", errors="replace")
    return bytes([TZX_BLOCK_TEXT_DESC, len(encoded)]) + encoded


def _tzx_archive_info(title=None, author=None, comment=None):
    """Build a TZX Archive Info block (0x32)."""
    strings = []
    if title:
        strings.append((0x00, title))
    if author:
        strings.append((0x01, author))
    if comment:
        strings.append((0xFF, comment))
    if not strings:
        return b""

    body = bytes([len(strings)])
    for code, text in strings:
        enc = text.encode("ascii", errors="replace")
        body += bytes([code, len(enc)]) + enc

    return bytes([TZX_BLOCK_ARCHIVE]) + struct.pack("<H", len(body)) + body


# The TZX specification asks for 79 (44.1 kHz) or 158 (22.05 kHz) here.
TZX_TSTATES_PER_SAMPLE = 79
# Data length is a 24-bit field; longer recordings are split over blocks.
TZX_DIRECT_MAX_SAMPLES = 8 * 8_000_000


def _tzx_direct_recording(pulses, pause_ms=1000, max_samples=TZX_DIRECT_MAX_SAMPLES):
    """
    Build TZX Direct Recording blocks (0x15) from raw firmware tick pulses:
    one bit per sample, the level changing at every pulse boundary.
    """
    out = bytearray()

    def flush(runs, count, pause):
        bits = b"".join(runs)
        bits += b"0" * (-count % 8)
        data = int(bits, 2).to_bytes(len(bits) // 8, "big")
        out.extend(bytes([TZX_BLOCK_DIRECT])
                   + struct.pack("<HH", TZX_TSTATES_PER_SAMPLE, pause)
                   + bytes([count % 8 or 8])
                   + struct.pack("<I", len(data))[:3]
                   + data)

    ticks_per_sample = TZX_TSTATES_PER_SAMPLE * FIRMWARE_HZ / SPECTRUM_HZ
    runs, count = [], 0
    level = 1
    time_ticks = 0
    done = 0                          # samples written so far
    for ticks in pulses:
        time_ticks += ticks
        # Round the running total, so that errors do not add up
        samples = round(time_ticks / ticks_per_sample) - done
        done += samples
        while samples:
            part = min(samples, max_samples - count)
            runs.append((b"1" if level else b"0") * part)
            count += part
            samples -= part
            if count == max_samples:
                flush(runs, count, 0)
                runs, count = [], 0
        level ^= 1
    if count:
        flush(runs, count, pause_ms)
    return bytes(out)


# A region between ROM blocks needs this many signal pulses to be kept
SPECTRUM_MIN_CUSTOM_PULSES = 2000


def _has_custom_data(pulses):
    """True if a region outside the ROM blocks contains a loader's data."""
    signal = sum(1 for p in pulses if 200 <= p <= 1600)     # 350-2800 T-states
    return signal >= SPECTRUM_MIN_CUSTOM_PULSES


def build_tzx(decoded_blocks, pulses=(), source_info=None, start=0, end=None):
    """
    Build a complete TZX byte string for pulses[start:end].

    Decoded ROM blocks become Standard Speed Data blocks (0x10). Turbo data
    around them is kept as Direct Recording blocks (0x15).

    source_info: optional string written as a TZX archive info comment.
    """
    end = len(pulses) if end is None else end
    tzx = bytearray(_tzx_header())

    if source_info:
        tzx += _tzx_archive_info(
            title="Tapeosaurus capture",
            comment=f"Captured by Tapeosaurus. {source_info}"
        )

    pos = start
    for blk in decoded_blocks:
        region = pulses[pos:blk["start"]]
        if _has_custom_data(region):
            tzx += _tzx_direct_recording(region, pause_ms=0)
        # The checksum found on tape is stored even if it is wrong, so that a
        # read error stays visible to the emulator.
        tzx += _tzx_standard_block(blk["flag"], blk["payload"], blk["checksum"])
        pos = blk["end"]
    region = pulses[pos:end]
    if _has_custom_data(region) or (not decoded_blocks and len(region)):
        tzx += _tzx_direct_recording(region)

    return bytes(tzx)


def build_spectrum_tap(decoded_blocks):
    """
    Build a ZX Spectrum .tap byte string.

    Each .tap block is:  length_lo length_hi  flag  payload...  checksum
    (length covers flag + payload + checksum, i.e. payload_len + 2)

    If no decoded blocks are available, we cannot write a valid .tap and
    return an empty bytes object (the caller should warn the user).
    """
    tap = bytearray()
    for blk in decoded_blocks:
        block_data = bytes([blk["flag"]]) + blk["payload"] + bytes([blk["checksum"]])
        tap += struct.pack("<H", len(block_data)) + block_data
    return bytes(tap)


# ===========================================================================
# Spectrum post-capture output
# ===========================================================================

def spectrum_files(blocks):
    """Pair headers with their data: a list of (header_info, data_block)."""
    return [(a["header_info"], b) for a, b in zip(blocks, blocks[1:])
            if a["header_info"] and b["flag"] == SPECTRUM_FLAG_DATA]


def write_spectrum_output(args, decoded_blocks, pulses, output_path):
    """
    Write the Spectrum output file (.tzx or .tap) and optionally extract
    binary files when --prg is requested.
    """
    if args.spectrum_tap and decoded_blocks:
        tap_bytes = build_spectrum_tap(decoded_blocks)
        write_file(output_path, tap_bytes)
        print(f"✅ TAP written: {output_path} ({len(tap_bytes):,} B)")
    else:
        if args.spectrum_tap:
            # Never throw a capture away: fall back to the format that can hold it.
            output_path = unique_path(os.path.splitext(output_path)[0] + ".tzx")
            print("⚠  No standard ROM blocks decoded: a .tap cannot hold this tape, "
                  "writing a TZX instead.")
        source = f"Model: ZX Spectrum. Pulses: {len(pulses):,}."
        tzx_bytes = build_tzx(decoded_blocks, pulses, source_info=source)
        write_file(output_path, tzx_bytes)
        print(f"✅ TZX written: {output_path} ({len(tzx_bytes):,} B)")

    if args.prg:
        folder = os.path.dirname(output_path)
        for hdr, blk in spectrum_files(decoded_blocks):
            fn = unique_path(os.path.join(folder, safe_name(hdr["filename"]) + ".bin"))
            write_file(fn, blk["payload"])
            la = hdr["load_addr"]
            la_str = f"${la:04X}" if la is not None else "N/A"
            print(f"  ✅ BIN: {fn} ({len(blk['payload'])} B, load {la_str})")
    return output_path


# ===========================================================================
# Full-side output — Spectrum and MSX
# ===========================================================================

def _write_index(outdir, lines):
    print("\n".join(lines))
    with open(os.path.join(outdir, "index.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _side_dirs(outdir):
    dirs = [os.path.join(outdir, d) for d in ("tap", "prg")]
    for d in dirs:
        os.makedirs(d, exist_ok=True)
    return dirs


def write_spectrum_side(outdir, stem, pulses):
    """Whole side as .tzx (and .tap), then one image per program."""
    blocks = extract_spectrum_blocks(pulses)
    write_file(os.path.join(outdir, stem + ".tzx"), build_tzx(blocks, pulses))
    if blocks:
        write_file(os.path.join(outdir, stem + ".tap"), build_spectrum_tap(blocks))

    # A BASIC program header is what LOAD "" looks for: it starts a program.
    groups = []
    for blk in blocks:
        hdr = blk["header_info"]
        if not groups or (hdr and hdr["block_type"] == SPECTRUM_HDR_PROGRAM):
            groups.append([])
        groups[-1].append(blk)

    tap_dir, prg_dir = _side_dirs(outdir)
    lines = [f"{len(groups)} program(s) found"]
    for n, group in enumerate(groups, 1):
        hdr = group[0]["header_info"]
        name = hdr["filename"] if hdr else ""
        base = f"{n:02d}_{safe_name(name, 'UNKNOWN')}"
        end = groups[n][0]["start"] if n < len(groups) else len(pulses)
        lines += ["", f'{n:02d}  "{name}"  ({len(group)} blocks)']

        write_file(os.path.join(tap_dir, base + ".tap"), build_spectrum_tap(group))
        lines.append(f"    tap/{base}.tap")
        gaps = zip([b["end"] for b in group], [b["start"] for b in group[1:]] + [end])
        if any(_has_custom_data(pulses[a:b]) for a, b in gaps):
            tzx = build_tzx(group, pulses, start=group[0]["start"], end=end)
            write_file(os.path.join(tap_dir, base + ".tzx"), tzx)
            lines.append(f"    tap/{base}.tzx")
            lines.append("    ⚠  Uses a custom loader: only the .tzx is complete")
        for k, (h, blk) in enumerate(spectrum_files(group), 1):
            fn = f"{base}_{k:02d}_{safe_name(h['filename'])}.bin"
            write_file(os.path.join(prg_dir, fn), blk["payload"])
            lines.append(f"    prg/{fn}  {h['type_str']}, {len(blk['payload'])} B")
        bad = sum(not b["checksum_ok"] for b in group)
        if bad:
            lines.append(f"    ⚠  {bad} block(s) with a bad checksum")
    _write_index(outdir, lines)


def write_wav(path, pulses, rate=44_100):
    """Save the captured waveform; MSX emulators load it directly."""
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(rate)
        out = bytearray()
        total = done = 0
        level = 0
        for ticks in pulses:
            total += ticks
            samples = round(total * rate / FIRMWARE_HZ) - done
            done += samples
            out += (b"\xd0" if level else b"\x30") * samples
            level ^= 1
            if len(out) > 1 << 20:
                w.writeframes(out)
                out.clear()
        w.writeframes(out)


def write_msx_side(outdir, stem, pulses, baud):
    """Whole side as .cas and .wav, then one .cas per program."""
    write_wav(os.path.join(outdir, stem + ".wav"), pulses)
    blocks = extract_msx_blocks(pulses, baud=baud)
    if blocks:
        write_file(os.path.join(outdir, stem + ".cas"), build_msx_cas(blocks))

    # A BASIC or ASCII file starts a program; the binaries after it are its
    # parts. A binary with no loader in front is a program by itself.
    groups = []
    for f in msx_files(blocks):
        ftype = f[0]
        if ftype in (MSX_TYPE_BASIC, MSX_TYPE_ASCII):
            new = True
        elif ftype == MSX_TYPE_BINARY:
            new = not groups or groups[-1][0][0] not in (MSX_TYPE_BASIC, MSX_TYPE_ASCII)
        else:
            new = not groups
        if new:
            groups.append([])
        groups[-1].append(f)

    tap_dir, prg_dir = _side_dirs(outdir)
    lines = [f"{len(groups)} program(s) found"]
    if not blocks:
        lines.append(f"No blocks decoded at {baud} baud: try the other --baud value. "
                     "The .wav holds the whole recording.")
    for n, group in enumerate(groups, 1):
        name = group[0][1] or ""
        base = f"{n:02d}_{safe_name(name, 'UNKNOWN')}"
        lines += ["", f'{n:02d}  "{name}"  ({len(group)} files)']
        cas = build_msx_cas([b for f in group for b in f[3]])
        write_file(os.path.join(tap_dir, base + ".cas"), cas)
        lines.append(f"    tap/{base}.cas")
        for k, (ftype, fname, data, _) in enumerate(group, 1):
            if data:
                fn = f"{base}_{k:02d}_{safe_name(fname or '')}{MSX_EXTENSIONS[ftype]}"
                write_file(os.path.join(prg_dir, fn), data)
                lines.append(f"    prg/{fn}  {len(data)} B")
    _write_index(outdir, lines)


# ===========================================================================
# Commodore post-capture output
# ===========================================================================

def write_commodore_prgs(files, folder):
    for f in files:
        if not f.data:
            continue
        path = unique_path(os.path.join(folder, safe_name(f.name) + f.suffix))
        write_file(path, f.contents())
        print(f"  {'✅' if f.ok else '⚠ '} PRG: {path} ({len(f.data)} B @ ${f.load_addr:04X})")


def list_commodore_files(pulses, model, halfwave):
    print(f"🔍 Decoding {'C64' if model == 'c64' else 'C16'} tape blocks...")
    files = cbmtape.find_files(pulses, model, halfwave)
    for f in files:
        print(f"  Found: {f.describe()}")
    if not files:
        print("  ⚠  No standard KERNAL, Turbo Tape or Novaload files found")
        print("  The TAP is still complete: play it in VICE, or try tapclean")
    return files


# ===========================================================================
# Capture
# ===========================================================================

def decode_and_align(path, pulses, model, ntsc, halfwave, show=True):
    """
    Decode the files on tape. If the capture has the wrong polarity for an
    emulator, correct it and save the image in path again.
    Returns (files, pulses).
    """
    if show:
        files = list_commodore_files(pulses, model, halfwave)
    else:
        files = cbmtape.find_files(pulses, model, halfwave)
    if halfwave:
        aligned = cbmtape.align_halfwaves(pulses, files)
        if aligned is not pulses:
            pulses = aligned
            write_file(path, cbmtape.build_tap(pulses, model, ntsc, halfwave))
            print(f"🔁 Inverted signal polarity corrected in {path}")
    return files, pulses


def load_other_dumps(args, model):
    """Read the images given with --also. Returns [(pulses, files), ...]."""
    others = []
    for path in args.also:
        try:
            with open(path, "rb") as f:
                tape = cbmtape.parse_tap(f.read())
        except (OSError, ValueError) as e:
            sys.exit(f"ERROR: {path}: {e}")
        if not tape.halfwave:
            print(f"⚠  {path} was captured without --novaload and cannot be used; ignoring")
            continue
        others.append((tape.pulses, cbmtape.find_files(tape.pulses, model, True)))
    return others


def repair_tape(pulses, files, others, model, halfwave):
    """
    Rebuild damaged C16 turbo programs. Returns (pulses, files, programs
    repaired); without any, pulses is the list that was passed in.
    """
    if model != "c16" or not halfwave:
        return pulses, files, 0
    fixed, files, count = repair.repair_files(pulses, files, others)
    if count:
        fixed = cbmtape.align_halfwaves(fixed, files)
        for f in files:
            if f.repaired:
                print(f"   {f.describe()}")
    return fixed, files, count


def capture(args, use_change):
    """
    Record until PLAY is released, the tape stays silent, or Ctrl+C.
    Returns (pulses in firmware ticks, positions of buffer overflows).
    """
    if serial is None:
        sys.exit("ERROR: pyserial is required. Install with: pip install pyserial")
    try:
        reader = connect(args.port, use_change)
    except serial.SerialException as e:
        sys.exit(f"ERROR: {e}")

    pulses    = array("I")            # compact: a side is millions of pulses
    overflows = []
    errors    = 0
    started   = time.monotonic()

    try:
        print("Waiting for PLAY (LED lights up)...")
        while reader.read_frame() != ("control", CMD_PLAY_PRESSED):
            pass
        print("▶  RECORDING...")
        if args.side:
            print("   Let the tape run to the end of the side, then press STOP "
                  "(or Ctrl+C).")
        started = time.monotonic()
        silence = 0

        while True:
            ftype, val = reader.read_frame()
            if ftype == "timeout":
                silence += READ_TIMEOUT_S
                print(f"\r … silence ({silence}s)      ", end="", flush=True)
                if silence >= args.silence:
                    print(f"\n⏹  Stopped after {silence}s silence")
                    break
                continue
            silence = 0
            if ftype == "data":
                pulses.append(val)
                if len(pulses) % 5000 == 0:
                    t = int(time.monotonic() - started)
                    print(f"\r … {t // 60}:{t % 60:02d}  {len(pulses):,} pulses",
                          end="", flush=True)
            elif ftype == "control":
                if val == CMD_PLAY_RELEASED:
                    print(f"\n✅ STOPPED — {len(pulses):,} pulses")
                    break
                if val == CMD_OVERFLOW:
                    overflows.append(len(pulses))
                    print("\n⚠  Buffer overflow")
            elif ftype == "error":
                errors += 1
                print("\n⚠  Frame error — resynchronising")
    except KeyboardInterrupt:
        print("\nStopped by user.")
    except (serial.SerialException, OSError) as e:
        print(f"\n⚠  Connection lost ({e}) — keeping what was captured")
    finally:
        reader.port.close()

    if not pulses:
        sys.exit("❌ No data captured")
    if overflows:
        print("⚠  Buffer overflow — pulses were lost, turbo programs will not load")
    if errors:
        print(f"⚠  {errors} serial frame error(s) — data may be incomplete")
    return pulses, overflows


# ===========================================================================
# Main
# ===========================================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="Tapeosaurus — C16/Plus4, C64, ZX Spectrum and MSX TAP/TZX/CAS capture"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("-p", "--port",  help="Serial port")
    source.add_argument("-i", "--input", metavar="TAP",
                        help="Read an existing C16/C64 .tap instead of capturing")
    parser.add_argument("output",        nargs="?", default=None,
                        help="Output file (.tap for C16/C64, .tzx or .tap for Spectrum, .cas for MSX); "
                             "with --side, the directory to create")
    parser.add_argument("--side",        action="store_true",
                        help="Dump a full cassette side: one image of the whole side, plus one "
                             "image and one program file for each program found on it")
    parser.add_argument("--also",        action="append", default=[], metavar="TAP",
                        help="Another dump of the same tape, used to fill in what this one read "
                             "badly; can be given more than once — C16 turbo tapes only")
    parser.add_argument("--split",       choices=["auto", "file"], default="auto",
                        help="With --side, C16/C64 only: 'auto' (default) keeps multi-part programs "
                             "together, 'file' makes every named file a program of its own")
    parser.add_argument("--silence",     type=int, metavar="SECONDS",
                        help=f"Stop after this much silence (default {SILENCE_LIMIT_S}, "
                             f"or {SIDE_SILENCE_LIMIT_S} with --side)")
    parser.add_argument("--novaload",    action="store_true",
                        help="Capture both edges, for Novaload and other turbo tapes — C16 only")
    parser.add_argument("--ntsc", "-v",  action="store_true", help="NTSC clock instead of PAL (C16/C64 only)")
    parser.add_argument("--prg",         action="store_true",
                        help="Extract PRG/BIN files from decoded blocks (always on with --side)")
    parser.add_argument("-model", "--model", choices=["c16", "c64", "spectrum", "msx"], default=None,
                        help="Target computer: c16 (default), c64, spectrum, or msx")
    parser.add_argument("--baud",        type=int, choices=[1200, 2400], default=1200,
                        help="MSX tape baud rate: 1200 (default) or 2400")
    parser.add_argument("--tap",         action="store_true", dest="spectrum_tap",
                        help="Write .tap instead of .tzx (Spectrum model only)")
    args = parser.parse_args()

    if args.input and not (args.side or args.prg or args.output):
        parser.error("--input needs --side, --prg or an output file")
    if args.input and args.model in ("spectrum", "msx"):
        parser.error("--input only reads Commodore .tap images")
    if args.also and args.model not in (None, "c16"):
        parser.error("--also only works with C16 tapes")
    if args.silence is None:
        args.silence = SIDE_SILENCE_LIMIT_S if args.side else SILENCE_LIMIT_S

    model = args.model or "c16"
    if args.novaload and model != "c16":
        print(f"⚠  --novaload is not supported for -model {model}; ignoring")
        args.novaload = False
    if args.ntsc and model in ("spectrum", "msx"):
        print(f"⚠  --ntsc has no effect for -model {model}")
    if args.spectrum_tap and model != "spectrum":
        print("⚠  --tap is only meaningful for -model spectrum; ignoring")
        args.spectrum_tap = False
    if args.baud != 1200 and model != "msx":
        print("⚠  --baud is only meaningful for -model msx; ignoring")
    return args


def make_side_dir(output):
    """Create the output directory of --side, never reusing one with files in it."""
    path = os.path.splitext(output)[0] if output.lower().endswith(
        (".tap", ".tzx", ".cas")) else output
    path = os.path.normpath(path)
    if os.path.isdir(path) and not os.listdir(path):
        return path
    path = unique_path(path)
    os.makedirs(path)
    return path


def main():
    # Windows consoles may not be able to print every symbol used here
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args = parse_args()

    # ── Existing image ──────────────────────────────────────────────────────
    if args.input:
        try:
            with open(args.input, "rb") as f:
                raw = f.read()
            tape = cbmtape.parse_tap(raw)
        except (OSError, ValueError) as e:
            sys.exit(f"ERROR: {args.input}: {e}")
        model = args.model or tape.model
        hz    = _commodore_hz(model, tape.ntsc)
        print(f"{args.input}: {model.upper()} TAP, {len(tape.pulses):,} pulses")
        stem = os.path.splitext(os.path.basename(args.input))[0]
        others = load_other_dumps(args, model)
        if args.side:
            outdir = make_side_dir(args.output or os.path.splitext(args.input)[0] + "_side")
            path = os.path.join(outdir, stem + ".tap")
            write_file(path, raw)
            print(f"📼 Splitting side → {outdir}")
            files, pulses = decode_and_align(path, tape.pulses, model, tape.ntsc,
                                             tape.halfwave, show=False)
            pulses, files, _ = repair_tape(pulses, files, others, model, tape.halfwave)
            side.write_commodore_side(outdir, pulses, model, tape.ntsc, tape.halfwave,
                                      args.split, hz=hz, files=files)
        elif args.output:
            # A clean copy: current header, no trailing junk, right polarity
            write_file(args.output, cbmtape.build_tap(tape.pulses, model, tape.ntsc,
                                                      tape.halfwave))
            files, pulses = decode_and_align(args.output, tape.pulses, model, tape.ntsc,
                                             tape.halfwave)
            pulses, files, count = repair_tape(pulses, files, others, model, tape.halfwave)
            if count:
                write_file(args.output, cbmtape.build_tap(pulses, model, tape.ntsc, True))
            print(f"✅ TAP written: {args.output}")
        else:
            files = list_commodore_files(tape.pulses, model, tape.halfwave)
            _, files, _ = repair_tape(tape.pulses, files, others, model, tape.halfwave)
        if args.prg and not args.side:
            write_commodore_prgs(files, os.path.dirname(args.output or args.input))
        return

    # ── Capture ─────────────────────────────────────────────────────────────
    model = args.model or "c16"
    if args.output is None:
        if args.side:
            args.output = time.strftime("side_%Y%m%d_%H%M%S")
        elif model == "spectrum" and not args.spectrum_tap:
            args.output = "out.tzx"
        elif model == "msx":
            args.output = "out.cas"
        else:
            args.output = "out.tap"

    # Edge mode:
    #   C16 standard → FALLING
    #   C16 Novaload → CHANGE; also for a full side, which may mix both kinds
    #   C64          → FALLING
    #   Spectrum/MSX → CHANGE (both edges carry information)
    use_change = model in ("spectrum", "msx") or \
        (model == "c16" and (args.novaload or args.side))

    if model == "spectrum":
        print(f"ZX Spectrum — 3.5 MHz — output: {'.tap' if args.spectrum_tap else '.tzx'}")
    elif model == "msx":
        print(f"MSX — {args.baud} baud — output: .cas")
    else:
        hz    = _commodore_hz(model, args.ntsc)
        scale = hz / FIRMWARE_HZ
        label = "C64" if model == "c64" else "C16/Plus4" + (" Novaload" if args.novaload else "")
        print(f"{label} {'NTSC' if args.ntsc else 'PAL'} — scale: {scale:.6f}")

    others = load_other_dumps(args, model) if model == "c16" else []

    # Find out about an unusable output path now, not after a 45 minute capture
    try:
        if args.side:
            outdir = make_side_dir(args.output)
            stem   = os.path.basename(outdir)
        else:
            folder = os.path.dirname(args.output)
            if folder:
                os.makedirs(folder, exist_ok=True)
            open(args.output, "ab").close()
    except OSError as e:
        sys.exit(f"ERROR: cannot write {args.output}: {e}")
    print(f"Capturing → {outdir if args.side else args.output}")

    try:
        ticks, overflows = capture(args, use_change)
    except SystemExit:
        # Nothing captured: do not leave an empty file or directory behind
        if args.side:
            os.rmdir(outdir)
        elif os.path.getsize(args.output) == 0:
            os.remove(args.output)
        raise

    if model == "spectrum":
        if args.side:
            write_spectrum_side(outdir, stem, ticks)
            return
        print("🔍 Decoding ZX Spectrum ROM blocks...")
        blocks = extract_spectrum_blocks(ticks)
        if blocks:
            print_spectrum_blocks(blocks)
        written = write_spectrum_output(args, blocks, ticks, args.output)
        if written != args.output and os.path.getsize(args.output) == 0:
            os.remove(args.output)
        print("💡 Compatible with: Fuse, SpecEmu, ZXSpin, TZXDuino")

    elif model == "msx":
        if args.side:
            write_msx_side(outdir, stem, ticks, args.baud)
            return
        print("🔍 Decoding MSX tape blocks...")
        blocks = extract_msx_blocks(ticks, baud=args.baud)
        if blocks:
            print_msx_blocks(blocks)
        write_msx_output(args, blocks, args.output)
        if not blocks:
            # Keep the recording, so that the tape need not be played again
            os.remove(args.output)
            wav = unique_path(os.path.splitext(args.output)[0] + ".wav")
            write_wav(wav, ticks)
            print("   Ensure the EAR output of the tape player is connected to the READ pin.")
            print(f"✅ Raw recording written: {wav}")
        else:
            print("💡 CAS compatible with: openMSX, fMSX, BlueMSX, CASDuino, TZXDuino")

    else:
        pulses = [max(1, round(t * scale)) for t in ticks]
        image  = cbmtape.build_tap(pulses, model, args.ntsc, halfwave=use_change)
        # Save the image before anything else gets a chance to fail
        path = os.path.join(outdir, stem + ".tap") if args.side else args.output
        write_file(path, image)
        print(f"✅ TAP written: {path} ({len(image):,} B)")
        if args.side:
            print("🔍 Looking for programs (this can take a minute)...")
            files, pulses = decode_and_align(path, pulses, model, args.ntsc, use_change,
                                             show=False)
            pulses, files, _ = repair_tape(pulses, files, others, model, use_change)
            side.write_commodore_side(outdir, pulses, model, args.ntsc, use_change,
                                      args.split, overflows, hz, files)
        else:
            files, pulses = decode_and_align(path, pulses, model, args.ntsc, use_change)
            pulses, files, count = repair_tape(pulses, files, others, model, use_change)
            if count:
                # Keep the recording as it is, next to the one that loads
                fixed = unique_path(os.path.splitext(path)[0] + "_repaired.tap")
                write_file(fixed, cbmtape.build_tap(pulses, model, args.ntsc, True))
                print(f"✅ Repaired TAP written: {fixed}")
            if args.prg:
                write_commodore_prgs(files, os.path.dirname(args.output))


def _commodore_hz(model, ntsc):
    if model == "c64":
        return C64_NTSC_HZ if ntsc else C64_PAL_HZ
    return C16_NTSC_HZ if ntsc else C16_PAL_HZ


if __name__ == "__main__":
    main()
