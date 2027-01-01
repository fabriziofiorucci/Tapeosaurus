"""Synthesises tape signals for the tests. Pulse lengths are in machine cycles."""

import random
import struct

KERNAL = {"c64": (384, 528, 688), "c16": (424, 848, 1696)}
GAP = 1_500_000


def kernal_byte(value, model):
    s, m, l = KERNAL[model]
    out = [l, m]
    parity = 1
    for i in range(8):
        bit = value >> i & 1
        parity ^= bit
        out += [m, s] if bit else [s, m]
    return out + ([m, s] if parity else [s, m])


def kernal_block(payload, model, leader):
    s, _, l = KERNAL[model]
    check = 0
    for b in payload:
        check ^= b
    out = []
    for base, lead in ((0x80, leader), (0, 79)):
        out += [s] * lead
        for v in [base | n for n in range(9, 0, -1)] + list(payload) + [check]:
            out += kernal_byte(v, model)
        out += [l, s]
    return out + [s] * 78


def kernal_file(name, load, data, model="c64", ftype=1):
    header = struct.pack("<BHH16s", ftype, load, load + len(data),
                         name.encode().ljust(16)).ljust(192, b" ")
    return (kernal_block(header, model, 2000) + [GAP // 4]
            + kernal_block(data, model, 1000) + [GAP])


def _bits(data, short, long, lsb=False):
    out = []
    for b in data:
        order = range(8) if lsb else range(7, -1, -1)
        out += [long if b >> i & 1 else short for i in order]
    return out


def turbotape_file(name, load, data, short=208, long=320, ftype=1):
    sync = bytes([2] * 300) + bytes(range(9, 0, -1))
    header = struct.pack("<BHHB16s", ftype, load, load + len(data), 0,
                         name.encode().ljust(16)).ljust(193, b" ")
    check = 0
    for b in data:
        check ^= b
    return (_bits(sync + header, short, long)
            + _bits(sync + b"\0" + data + bytes([check]), short, long)
            + [short] * 200 + [GAP])


def turbotape_c16_file(name, load, data, short=216, long=320):
    """Half waves: the turbo part starts on the other edge."""
    check = 0
    for b in data:
        check ^= b
    boot = struct.pack("<BHH16s", 3, 0x032A, 0x032D, name.encode().ljust(16)) + bytes(171)
    out = halves(kernal_block(boot, "c16", 2000) + [GAP // 4]
                 + kernal_block(b"\x7a\x03\x4c", "c16", 1000))
    stream = (bytes([2] * 300) + bytes(range(9, -1, -1))
              + struct.pack("<HH", load, load + len(data)) + data + bytes([check]) + bytes(50))
    return out + [GAP // 4] + halves(_bits(stream, short, long)) + [GAP]


def novaload_file(name, load, data, short=288, long=688):
    head = bytes([len(name)]) + name.encode() + struct.pack(
        "<HHH", load - 0x100, load + len(data), len(data) + 0x100)
    stream = bytearray()
    total = 0
    for part in [head] + [data[i:i + 256] for i in range(0, len(data), 256)]:
        total = (total + sum(part)) & 0xFF
        stream += part + bytes([total])
        total = total * 2 & 0xFF
    return ([short] * 2000 + [long] + _bits(b"\xaa" + stream, short, long, lsb=True)
            + [short] * 50 + [GAP])


def halves(pulses, skew=0.5):
    out = []
    for p in pulses:
        a = int(p * skew)
        out += [a, p - a]
    return out


def wobble(pulses, speed=1.0, jitter=0.0, seed=1):
    rnd = random.Random(seed)
    return [max(1, round(p * speed * (1 + rnd.uniform(-jitter, jitter)))) for p in pulses]


def weak_spots(pulses, places):
    """A worn tape: at each place the next short wave after a long one is lost."""
    out = list(pulses)
    for at in sorted(places, reverse=True):
        while not (out[at] > 130 and out[at + 1] > 130 and out[at + 2] < 130
                   and out[at + 3] < 130 and out[at + 4] < 130):
            at += 1
        out[at + 2:at + 5] = [sum(out[at + 2:at + 5])]
    return out


def payload(size, seed):
    rnd = random.Random(seed)
    # include the countdown bytes, which must not be mistaken for a new block
    return (bytes([0x83, 0x82, 0x81, 3, 2, 1]) + rnd.randbytes(size))[:size]


# --- Spectrum and MSX, in 2 MHz firmware ticks ---

def spectrum_block(raw, speed=1.0):
    t = [2168] * 1000 + [667, 735]
    for b in raw:
        for i in range(7, -1, -1):
            t += [1710 if b >> i & 1 else 855] * 2
    return [round(x * speed / 1.75) for x in t]


def spectrum_file(name, data, ftype=3, param=0x8000, speed=1.0):
    head = struct.pack("<BB10sHHH", 0, ftype, name.encode().ljust(10),
                       len(data), param, 0x8000)
    out = []
    for block in (head, b"\xff" + data):
        x = 0
        for b in block:
            x ^= b
        out += spectrum_block(block + bytes([x]), speed) + [2_000_000]
    return out


def msx_block(data, header=2000):
    out = [417] * header
    for b in data:
        for bit in [0] + [b >> i & 1 for i in range(8)] + [1, 1]:
            out += [417] * 4 if bit else [833] * 2
    return out + [2_000_000]


def msx_file(name, ftype, bodies):
    out = msx_block(bytes([ftype] * 10) + name.encode().ljust(6))
    for body in bodies:
        out += msx_block(body, 800)
    return out
