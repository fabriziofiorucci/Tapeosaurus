"""
Commodore tape support for Tapeosaurus (C16/Plus4 and C64/128).

* .tap reading and writing
* KERNAL ("ROM loader") block decoder
* Turbo Tape 64 (+ clones, + the C16 version) and Novaload decoders

Pulse lengths are always machine clock cycles. A tape is either "full wave"
(one value per falling edge, TAP v0/v1) or "half wave" (one value per edge,
TAP v2).

How the decoders work: every pulse is reduced to one character per pulse
("S"/"M"/"L" for the KERNAL, "0"/"1" for turbo loaders). Each sync sequence then
is a fixed string that bytes.find() locates very quickly, which keeps a whole
45 minute side practical in plain Python. Tapes recorded on a fast or slow deck
are covered by repeating the search with scaled thresholds.
"""

import struct
from collections import namedtuple

# ---------------------------------------------------------------------------
# TAP files
# ---------------------------------------------------------------------------

TAP_HEADER = struct.Struct("<12sBBBBI")      # always 20 bytes, for every version
TAP_MAGIC = {"c16": b"C16-TAPE-RAW", "c64": b"C64-TAPE-RAW"}
TAP_PLATFORM = {"c64": 0, "c16": 2}          # 1 is the VIC-20
TAP_V0_OVERFLOW = 20_000                     # length of a zero byte in TAP v0

BASIC_START = {"c16": 0x1001, "c64": 0x0801}


def encode_cycles(cycles):
    """Encode one pulse as TAP v1/v2 data."""
    units = (cycles + 4) // 8
    if 1 <= units <= 0xFF:
        return bytes([units])
    cycles = max(1, min(cycles, 0xFFFFFF))
    return bytes([0, cycles & 0xFF, (cycles >> 8) & 0xFF, cycles >> 16])


def build_tap(pulses, model, ntsc=False, halfwave=False):
    data = bytearray()
    cache = {}
    for p in pulses:
        enc = cache.get(p)
        if enc is None:
            enc = cache[p] = encode_cycles(p)
        data += enc
    header = TAP_HEADER.pack(TAP_MAGIC[model], 2 if halfwave else 1,
                             TAP_PLATFORM[model], 1 if ntsc else 0, 0, len(data))
    return header + bytes(data)


TapImage = namedtuple("TapImage", "model ntsc halfwave pulses")


def parse_tap(raw):
    """Read a TAP image. Raises ValueError when it is not one."""
    if len(raw) < TAP_HEADER.size:
        raise ValueError("file too short to be a TAP image")
    magic, version, platform, video, _, size = TAP_HEADER.unpack_from(raw)
    models = {v: k for k, v in TAP_MAGIC.items()}
    if magic not in models:
        raise ValueError("not a C16 or C64 TAP image")
    if version > 2:
        raise ValueError(f"unsupported TAP version {version}")
    model = "c16" if platform == 2 else models[magic]

    start = TAP_HEADER.size
    # Older Tapeosaurus releases put a 4-byte sample rate after the v2 header.
    if version == 2 and raw[20:24] in (struct.pack("<I", 886_724),
                                       struct.pack("<I", 894_886)):
        start += 4
    data = raw[start:start + size] if size else raw[start:]

    pulses = []
    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b:
            pulses.append(b * 8)
            i += 1
        elif version == 0:
            pulses.append(TAP_V0_OVERFLOW)
            i += 1
        else:
            if i + 4 > n:
                break
            pulses.append(max(1, data[i+1] | data[i+2] << 8 | data[i+3] << 16))
            i += 4
    return TapImage(model, video == 1, version == 2, pulses)


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

def petscii_to_text(raw):
    out = []
    for c in raw:
        if c == 0xA0:
            c = 0x20
        elif 0xC1 <= c <= 0xDA:
            c -= 0x80
        elif 0x61 <= c <= 0x7A:
            c -= 0x20
        if 0x20 <= c <= 0x5B or c == 0x5D:
            out.append(chr(c))
    return "".join(out).strip()


# ---------------------------------------------------------------------------
# Decoded files
# ---------------------------------------------------------------------------

class TapeFile:
    """One file found on tape. start/end are indexes into the pulse list."""

    def __init__(self, loader, name, load_addr, data, size, start, end,
                 ok, basic=False, kind="program", errors=0, waves=(), phase=0):
        self.loader = loader          # "KERNAL", "Turbo Tape", "Turbo Tape C16", "Novaload"
        self.name = name
        self.load_addr = load_addr
        self.data = data
        self.size = size              # expected length, from the header
        self.start = start
        self.end = end
        self.ok = ok
        self.basic = basic            # starts with a plain LOAD + RUN
        self.kind = kind              # "program" or "data" (SEQ file)
        self.errors = errors
        # Half-wave tapes: the edge the file was decoded from, and for each block
        # (position, 1 if its polarity is the wrong one for the machine)
        self.phase = phase
        self.waves = list(waves)
        self.repaired = False         # rebuilt from a damaged signal

    @property
    def end_addr(self):
        return self.load_addr + self.size

    def prg(self):
        return struct.pack("<H", self.load_addr) + self.data

    def contents(self):
        """What to store on disk."""
        return self.data if self.kind == "data" else self.prg()

    @property
    def suffix(self):
        return ("" if self.ok else "_DAMAGED") + (".seq" if self.kind == "data" else ".prg")

    def describe(self):
        status = ("REPAIRED" if self.repaired else "OK") if self.ok else "READ ERRORS"
        if self.kind == "data":
            return f'"{self.name}" SEQ {len(self.data)} B, {self.loader}, {status}'
        return (f'"{self.name}" ${self.load_addr:04X}-${self.end_addr & 0xFFFF:04X} '
                f'{len(self.data)} B, {self.loader}, {status}')


# ---------------------------------------------------------------------------
# Pulse views
# ---------------------------------------------------------------------------

class _View:
    """Full-wave view of the tape, one quantised byte per pulse."""

    def __init__(self, cycles, unit, step, phase):
        self.unit = unit              # cycles per quantisation step
        self.step = step              # raw pulses per full wave
        self.phase = phase
        self.q = bytes([min(255, int(c // unit)) for c in cycles])

    def raw(self, i):
        return i * self.step + self.phase

    def classify(self, limits, symbols):
        """Map each pulse to a symbol; limits are ascending, in cycles."""
        table = bytearray(256)
        for v in range(256):
            mid = (v + 0.5) * self.unit
            k = 0
            while k < len(limits) and mid >= limits[k]:
                k += 1
            table[v] = symbols[k]
        return self.q.translate(bytes(table))


def _make_views(pulses, unit, halfwave):
    if not halfwave:
        return [_View(pulses, unit, 1, 0)]
    # Which edge starts a wave is not known, so look at both possibilities.
    return [_View([a + b for a, b in zip(pulses[ph::2], pulses[ph + 1::2])],
                  unit, 2, ph) for ph in (0, 1)]


def _walk_back(symbols, pos, limit, wanted):
    """Follow a leader tone backwards from pos, tolerating dropouts."""
    chunk = 64
    while pos - chunk >= limit and \
            symbols.count(wanted, pos - chunk, pos) >= chunk * 0.8:
        pos -= chunk
    while pos > limit and symbols[pos - 1:pos] == wanted:
        pos -= 1
    return pos


# ---------------------------------------------------------------------------
# KERNAL blocks
# ---------------------------------------------------------------------------
#
# A byte is a "long, medium" marker, eight bits LSB first and an odd parity bit;
# bit 0 is "short, medium" and bit 1 is "medium, short". "long, short" ends a
# block. A block is a leader of short pulses, the countdown $89..$81 ($09..$01
# for the second copy), the contents and an XOR checksum. Program data carries
# no type byte; only headers do.

# (short|medium limit, medium|long limit, longest valid pulse) in cycles
_KERNAL_LIMITS = {
    "c64": (456, 608, 1000),          # nominal 384 / 528 / 688
    "c16": (600, 1200, 2500),         # nominal 424 / 848 / 1696
}
_KERNAL_UNIT = {"c64": 4, "c16": 10}
_SPEEDS = (1.0, 0.93, 1.07, 0.86, 1.15)


def kernal_byte_symbols(value):
    out = b"LM"
    parity = 1
    for bit in range(8):
        b = value >> bit & 1
        parity ^= b
        out += b"MS" if b else b"SM"
    return out + (b"MS" if parity else b"SM")


_KERNAL_BYTES = {kernal_byte_symbols(v): v for v in range(256)}
_KERNAL_TAILS = {
    copy: b"".join(kernal_byte_symbols(base | n) for n in (3, 2, 1))
    for copy, base in ((1, 0x80), (2, 0x00))
}


class _Block:
    """One copy of a KERNAL block."""

    def __init__(self, copy, body, bad, start, sync, end, phase):
        self.copy = copy
        self.body = body              # contents followed by the checksum byte
        self.bad = bad                # positions of unreadable bytes
        self.start = start
        self.sync = sync
        self.end = end
        self.phase = phase            # which edge the waves start on

    @property
    def ok(self):
        if self.bad or len(self.body) < 2:
            return False
        x = 0
        for b in self.body:
            x ^= b
        return x == 0


def _read_kernal_block(sym, pos):
    """Read bytes from pos to the end-of-data marker."""
    body = bytearray()
    bad = set()
    n = len(sym)
    while pos + 20 <= n:
        value = _KERNAL_BYTES.get(sym[pos:pos + 20])
        if value is not None:
            body.append(value)
            pos += 20
            continue
        if sym[pos:pos + 2] == b"LS":             # end of data
            pos += 2
            break
        # Unreadable byte: carry on at the next byte marker, if there is one.
        nxt = sym.find(b"LM", pos + 1, pos + 45)
        if nxt < 0:
            stop = sym.find(b"LSSSS", pos, pos + 45)
            if stop >= 0:
                bad.add(len(body))
                body.append(0)
                pos = stop + 2
            break
        for _ in range(max(1, round((nxt - pos) / 20))):
            bad.add(len(body))
            body.append(0)
        pos = nxt
    return body, bad, pos


def _find_kernal_blocks(views, model):
    found = []
    for view in views:
        for speed in _SPEEDS:
            s_m, m_l, top = (x * speed for x in _KERNAL_LIMITS[model])
            sym = view.classify((s_m * 0.5, s_m, m_l, top), b"XSMLX")
            for copy, tail in _KERNAL_TAILS.items():
                at = sym.find(tail)
                while at >= 0:
                    sync = at + len(tail)
                    # Program data may contain the bytes 3, 2, 1: insist on a
                    # leader (or the gap between copies) before the countdown.
                    lead = max(0, sync - 180)
                    if sym.count(b"S", max(0, lead - 40), lead) < 24:
                        at = sym.find(tail, sync)
                        continue
                    body, bad, end = _read_kernal_block(sym, sync)
                    if body:
                        # The countdown is 9 bytes long; the leader is before it.
                        lead = _walk_back(sym, lead, 0, b"S")
                        while sym[end:end + 1] == b"S":
                            end += 1
                        found.append(_Block(copy, body, bad, view.raw(lead),
                                            view.raw(sync), view.raw(end),
                                            view.phase))
                    at = sym.find(tail, sync)

    # The same block is usually found several times (speeds, edges).
    found.sort(key=lambda b: b.sync)
    groups = []
    for b in found:
        if groups and b.sync - groups[-1][0].sync < 100:
            groups[-1].append(b)
        else:
            groups.append([b])
    return [max(g, key=lambda b: (b.ok, -len(b.bad), len(b.body), _votes(g, b.phase)))
            for g in groups]


def _votes(candidates, phase):
    """
    How often a block decoded when its waves are taken to start on this edge.
    Turbo data can decode from the wrong edge too, but only just: it works with
    fewer thresholds than the right one.
    """
    return sum(1 for c in candidates if c.ok and c.phase == phase)


def _merge_copies(first, second):
    """Repair the first copy of a block with the second, as the KERNAL does."""
    if second is None or first.ok:
        best = first
    elif second.ok:
        best = second
    elif len(first.body) == len(second.body):
        body = bytearray(first.body)
        for i in first.bad:
            body[i] = second.body[i]
        best = _Block(1, body, first.bad & second.bad, 0, first.sync, 0,
                      first.phase)
    else:
        best = max(first, second, key=lambda b: (len(b.body) - 2 * len(b.bad)))
    start = first.start
    end = second.end if second else first.end
    return _Block(best.copy, best.body, best.bad, start, best.sync, end, best.phase)


def decode_kernal(views, model):
    blocks = _find_kernal_blocks(views, model)
    units = []
    i = 0
    while i < len(blocks):
        second = None
        if blocks[i].copy == 1 and i + 1 < len(blocks) and blocks[i + 1].copy == 2:
            second = blocks[i + 1]
        units.append(_merge_copies(blocks[i], second))
        i += 2 if second else 1

    files = []
    header = None                     # (block, type, load, end, name)
    seq = None                        # open SEQ file

    def flush_header():
        # A header whose data never turned up: keep it, so the program still
        # gets its own TAP image.
        nonlocal header
        if header:
            blk, htype, load, end, name = header
            files.append(TapeFile("KERNAL", name, load, b"", end - load,
                                  blk.start, blk.end, False, basic=htype == 1,
                                  waves=[(blk.start, blk.phase)]))
        header = None

    for blk in units:
        payload = bytes(blk.body[:-1])
        size = len(payload)
        if header:
            _, htype, load, end, name = header
            want = end - load
            looks_like_header = (150 <= size <= 300 and payload[0] in (1, 3, 4, 5)
                                 and size != want)
            if not looks_like_header:
                data = payload[:want]
                files.append(TapeFile(
                    "KERNAL", name, load, data, want, header[0].start, blk.end,
                    blk.ok and len(data) == want, basic=htype == 1,
                    errors=len(blk.bad),
                    waves=[(b.start, b.phase) for b in (header[0], blk)]))
                header = None
                continue
            flush_header()

        kind = payload[0] if payload else 0
        if kind == 2 and seq and size > 1:
            seq.data += payload[1:]
            seq.size = len(seq.data)
            seq.end = blk.end
            seq.ok = seq.ok and blk.ok
            continue
        seq = None
        if size >= 21 and kind in (1, 3, 4):
            load, end = struct.unpack_from("<HH", payload, 1)
            name = petscii_to_text(payload[5:21])
            if kind == 4:
                seq = TapeFile("KERNAL", name, 0, b"", 0, blk.start, blk.end,
                               blk.ok, kind="data",
                               waves=[(blk.start, blk.phase)])
                files.append(seq)
            elif end > load:
                header = (blk, kind, load, end, name)
    flush_header()
    return files


# ---------------------------------------------------------------------------
# Turbo loaders: one pulse per bit, a single threshold
# ---------------------------------------------------------------------------

def _bits_to_bytes(bits, pos, count, lsb_first=False):
    chunk = bits[pos:pos + count * 8]
    count = len(chunk) // 8
    chunk = chunk[:count * 8]
    if not count:
        return b""
    if lsb_first:
        chunk = chunk[::-1]
        return int(chunk, 2).to_bytes(count, "big")[::-1]
    return int(chunk, 2).to_bytes(count, "big")


def _byte_bits(values):
    return "".join(f"{v:08b}" for v in values).encode()


_TT_PILOT = _byte_bits([0x02])
_TT_SYNC = _TT_PILOT * 4 + _byte_bits(range(9, 0, -1))
# Turbo Tape 64 switches at 256 cycles. Clones and speeds vary a lot.
_TT_THRESHOLDS = [round(200 * 1.07 ** k) for k in range(16)]


def decode_turbotape(views, basic_start):
    """
    Turbo Tape 64 and clones, including the C16 one: MSB first, pilot $02, countdown 9..1.
    Header: type (1 or 2), start, end, one unused byte, 16 character name.
    Data: a zero byte, the program, an XOR checksum.
    """
    found = []
    for view in views:
        for threshold in _TT_THRESHOLDS:
            bits = view.classify((threshold,), b"01")
            header = None
            at = bits.find(_TT_SYNC)
            while at >= 0:
                pos = at + len(_TT_SYNC)
                start = at
                while start >= 8 and bits[start - 8:start] == _TT_PILOT:
                    start -= 8
                head = _bits_to_bytes(bits, pos, 22)
                if len(head) == 22 and head[0] in (1, 2):
                    load, end = struct.unpack_from("<HH", head, 1)
                    if end > load:
                        header = (start, head[0], load, end,
                                  petscii_to_text(head[6:22]))
                    pos += 22 * 8
                elif head[:1] == b"\0" and header:
                    hstart, htype, load, end, name = header
                    size = end - load
                    raw = _bits_to_bytes(bits, pos + 8, size + 1)
                    data = raw[:size]
                    x = 0
                    for b in raw:
                        x ^= b
                    pos = min(len(bits), pos + 8 + (size + 1) * 8)
                    found.append(TapeFile(
                        "Turbo Tape", name, load, data, size,
                        view.raw(hstart), view.raw(pos),
                        len(raw) == size + 1 and x == 0, basic=htype == 1,
                        phase=view.phase))
                    header = None
                elif head[:1] == b"\0":
                    item = _read_turbotape_c16(view, bits, start, pos, basic_start)
                    if item:
                        found.append(item[0])
                        pos = item[1]
                at = bits.find(_TT_SYNC, pos)
    return _best_copies(found)


def _read_turbotape_c16(view, bits, start, pos, basic_start):
    """
    The single-file C16 version of Turbo Tape 64. There
    is no turbo header block: the addresses follow the zero byte after the
    countdown, then the program and an XOR checksum. The name is in the KERNAL
    header of the small autostart file (vector at $032A) in front of it.
    """
    head = _bits_to_bytes(bits, pos, 5)
    if len(head) < 5:
        return None
    load, end = struct.unpack_from("<HH", head, 1)
    size = end - load
    if size <= 0:
        return None
    body = pos + 40
    # Never read on into the gap after the file, e.g. if pulses are missing
    gap = view.q.find(b"\xff", body)
    stop = min(len(bits), body + (size + 1) * 8, gap if gap >= 0 else len(bits))
    raw = _bits_to_bytes(bits[:stop], body, size + 1)
    x = 0
    for b in raw:
        x ^= b
    ok = len(raw) == size + 1 and x == 0
    if not ok and load != basic_start:
        return None                   # the data block of a lost Turbo Tape header
    # This loader times its waves from the opposite edge to the KERNAL.
    at = view.raw(start)
    return TapeFile("Turbo Tape C16", "", load, raw[:size], size, at,
                    view.raw(stop), ok, phase=view.phase,
                    waves=[(at, view.phase ^ 1)]), stop


_NOVA_SYNC = b"0" * 256 + b"1" + b"01010101"      # pilot, sync bit, $AA LSB first
_NOVA_THRESHOLDS = [round(300 * 1.08 ** k) for k in range(9)]


def decode_novaload(views):
    """
    Novaload: LSB first, a pilot of short pulses, one long pulse, $AA.
    Header: name length, name, start-$100, end, length+$100, running checksum.
    Data: blocks of 256 bytes, each followed by the running checksum.
    """
    found = []
    for view in views:
        for threshold in _NOVA_THRESHOLDS:
            bits = view.classify((threshold,), b"01")
            at = bits.find(_NOVA_SYNC)
            while at >= 0:
                pos = at + len(_NOVA_SYNC)
                item = _read_novaload(view, bits, at, pos)
                if item:
                    found.append(item[0])
                    pos = item[1]
                at = bits.find(_NOVA_SYNC, pos)
    return _best_copies(found)


def _read_novaload(view, bits, at, pos):
    start = _walk_back(bits, at, 0, b"0")
    first = _bits_to_bytes(bits, pos, 1, True)
    if not first:
        return None
    hlen = first[0] + 8
    head = _bits_to_bytes(bits, pos, hlen, True)
    if len(head) < hlen or sum(head[:-1]) & 0xFF != head[-1]:
        return None
    load, end, length = struct.unpack_from("<HHH", head, first[0] + 1)
    load = (load + 0x100) & 0xFFFF
    size = end - load
    if size <= 0:
        return None
    pos += hlen * 8
    total = sum(head)
    data = bytearray()
    ok = True
    while len(data) < size:
        want = min(256, size - len(data))
        block = _bits_to_bytes(bits, pos, want + 1, True)
        pos += (want + 1) * 8
        if len(block) < want + 1:
            data += block[:want]
            ok = False
            break
        total += sum(block[:-1])
        ok = ok and (total & 0xFF) == block[-1]
        total += block[-1]
        data += block[:-1]
    pos = min(pos, len(bits))
    name = petscii_to_text(head[1:1 + first[0]])
    return TapeFile("Novaload", name, load, bytes(data), size, view.raw(start),
                    view.raw(pos), ok,
                    phase=view.phase, waves=[(view.raw(start), view.phase)]), pos


def _best_copies(found):
    """Keep the best of several overlapping decodes of the same file."""
    def overlapping(f):
        return [g for g in found if g.start < f.end and f.start < g.end]
    ranked = sorted(found, key=lambda f: (not f.ok, -len(f.data),
                                          -_votes(overlapping(f), f.phase)))
    kept = []
    for f in ranked:
        if all(f.end <= k.start or f.start >= k.end for k in kept):
            kept.append(f)
    return sorted(kept, key=lambda f: f.start)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def find_files(pulses, model, halfwave=False):
    """Decode every file the known loaders can read, in tape order."""
    views = _make_views(pulses, _KERNAL_UNIT[model], halfwave)
    files = decode_kernal(views, model)
    turbo = decode_turbotape(views, BASIC_START[model]) + decode_novaload(views)
    files += [t for t in turbo
              if t.ok or all(t.end <= f.start or t.start >= f.end for f in files)]
    files.sort(key=lambda f: f.start)
    for a, b in zip(files, files[1:]):
        if b.loader == "Turbo Tape C16" and a.loader == "KERNAL":
            b.name = a.name
        # A leader directly after the previous file belongs to the next one.
        a.end = min(a.end, b.start) if a.start < b.start else a.end
    return files


def _guess_phase(pulses):
    """
    Phase of a half-wave tape without any decodable file: the two halves of a
    wave are about equal, while neighbouring halves of two waves often are not.
    """
    def mismatch(phase):
        return sum(abs(a - b) for a, b in zip(pulses[phase::2], pulses[phase + 1::2])
                   if a < 2500 and b < 2500)
    return 1 if mismatch(0) > 1.25 * mismatch(1) else 0


def align_halfwaves(pulses, files):
    """
    Make every wave of a half-wave tape start on an even position.

    Emulators give the pulses of a v2 TAP alternating polarity from the first
    one on, and a tape played with the wrong polarity does not load. Which edge
    a capture begins with is a matter of chance, and a missed edge flips it
    again later on. Where needed, the longest pulse just before a block is
    split in two, which changes the polarity but not the timing.

    Returns the new pulses (the same object if nothing had to change) and moves
    the positions in files along.
    """
    waves = sorted(w for f in files for w in f.waves if f.ok)
    if not waves:
        waves = [(1, 1)] if _guess_phase(pulses) else []
    splits = []
    for pos, phase in waves:
        if (phase + len(splits)) % 2:
            lo = max(splits[-1] + 1 if splits else 0, pos - 50)
            if lo < pos:
                splits.append(max(range(lo, pos), key=lambda i: pulses[i]))
    if not splits:
        return pulses

    out = []
    prev = 0
    for at in splits:
        half = max(1, pulses[at] // 2)
        out += pulses[prev:at]
        out += [half, max(1, pulses[at] - half)]
        prev = at + 1
    out += pulses[prev:]

    def moved(pos):
        return pos + sum(1 for at in splits if at < pos)
    for f in files:
        f.start, f.end = moved(f.start), moved(f.end)
        f.waves = [(moved(p), 0) for p, _ in f.waves]
    return out
