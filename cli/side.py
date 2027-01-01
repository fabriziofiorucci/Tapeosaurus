"""
Full-side dumps: split one cassette side into its programs.

Output directory:

    <name>/<name>.tap            the whole side (.tzx for Spectrum, .cas for MSX)
    <name>/tap/01_NAME.tap       one image per program
    <name>/prg/01_NAME.prg       one program file per program
    <name>/prg/01_NAME_parts/    the other files of a multi-part program
    <name>/index.txt             what was found, and any read errors
"""

import os
import re

import cbmtape

_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)$")


def safe_name(name, default="NONAME", limit=16):
    """Turn a name read from tape into a portable file name."""
    s = re.sub(r"[^A-Za-z0-9_+\-]+", "_", name.strip())[:limit].strip("_")
    if _RESERVED.match(s):
        s = "_" + s
    return s or default


def unique_path(path):
    """Return path, or path with a counter when it already exists."""
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path = f"{base}_{n}{ext}"
        n += 1
    return path


def write_file(path, data):
    with open(path, "wb") as f:
        f.write(data)


# ---------------------------------------------------------------------------
# Commodore: grouping files into programs
# ---------------------------------------------------------------------------

# Fewer undecoded pulses than this are noise, clicks or a loader's trailer.
MIN_UNDECODED = 2000


class Program:
    """One piece of software: a boot file plus everything it loads."""

    def __init__(self, files, start):
        self.files = files
        self.start = start
        self.end = start
        self.undecoded = 0            # pulses in formats we cannot decode
        self.overflow = False

    def main_file(self, model):
        """The file to offer as "the" PRG: the game rather than its loader."""
        usable = [f for f in self.files if f.kind == "program" and f.data]
        if not usable:
            return None
        turbo = [f for f in usable if f.loader != "KERNAL"]
        runnable = [f for f in turbo
                    if f.basic or f.load_addr == cbmtape.BASIC_START[model]]
        if runnable:
            return max(runnable, key=lambda f: len(f.data))
        if turbo and max(len(f.data) for f in turbo) > len(usable[0].data):
            return max(turbo, key=lambda f: len(f.data))
        return usable[0]

    @property
    def name(self):
        for f in self.files:
            if f.name:
                return f.name
        return ""


def _starts_program(f, group, model, split):
    """Does f begin a new program, or does it belong to the open one?"""
    if group is None:
        return True
    if f.kind == "data":
        return False
    at_basic = f.basic or f.load_addr == cbmtape.BASIC_START[model]
    if f.loader == "KERNAL":
        # Autostart loaders live below $0400. Machine code loaded anywhere else
        # is normally a part fetched by the program before it.
        return split == "file" or at_basic or f.load_addr < 0x0400
    if f.loader == "Turbo Tape":
        # The first turbo file is what the KERNAL-loaded boot program is for.
        # Later ones are separate programs if they can be RUN on their own.
        if all(g.loader == "KERNAL" for g in group.files):
            return False
        return split == "file" or (at_basic and bool(f.name))
    return False


def _undecoded_pulses(pulses, start, end, halfwave):
    """Count pulses in a region that look like data in an unknown format."""
    step = 2 if halfwave else 1
    count = 0
    chunk = 256
    for i in range(start, end, chunk):
        part = pulses[i:min(i + chunk, end)]
        if halfwave:
            part = [a + b for a, b in zip(part[::2], part[1::2])]
        if not part:
            continue
        signal = sum(1 for p in part if 100 <= p <= 2500)
        # Equal pulses are a leader or trailer tone, not data.
        mid = sorted(part)[len(part) // 2]
        tone = sum(1 for p in part if 0.8 * mid <= p <= 1.2 * mid)
        if signal >= len(part) * 0.9 and tone < len(part) * 0.9:
            count += len(part) * step
    return count


def split_programs(pulses, files, model, halfwave=False, split="auto"):
    programs = []
    group = None
    for f in files:
        if _starts_program(f, group, model, split):
            group = Program([], f.start)
            programs.append(group)
        group.files.append(f)

    # Data in front of the first readable header (or a side with none at all).
    first = programs[0].start if programs else len(pulses)
    if _undecoded_pulses(pulses, 0, first, halfwave) >= MIN_UNDECODED:
        programs.insert(0, Program([], 0))

    for i, p in enumerate(programs):
        if halfwave:
            p.start &= ~1             # keep the polarity of the original
        p.end = programs[i + 1].start if i + 1 < len(programs) else len(pulses)
        if halfwave and i + 1 < len(programs):
            p.end &= ~1
        pos = p.start
        for f in p.files:
            p.undecoded += _undecoded_pulses(pulses, pos, f.start, halfwave)
            pos = max(pos, f.end)
        p.undecoded += _undecoded_pulses(pulses, pos, p.end, halfwave)
        if p.undecoded < MIN_UNDECODED:
            p.undecoded = 0
    return programs


def write_commodore_side(outdir, pulses, model, ntsc=False, halfwave=False,
                         split="auto", overflows=(), hz=1_000_000, files=None):
    """Split a side that has already been saved. Returns the programs found."""
    if files is None:
        files = cbmtape.find_files(pulses, model, halfwave)
    programs = split_programs(pulses, files, model, halfwave, split)

    tap_dir = os.path.join(outdir, "tap")
    prg_dir = os.path.join(outdir, "prg")
    os.makedirs(tap_dir, exist_ok=True)
    os.makedirs(prg_dir, exist_ok=True)

    lines = []

    def say(text=""):
        print(text)
        lines.append(text)

    say(f"{len(programs)} program(s) found")
    elapsed = pos = 0
    for n, p in enumerate(programs, 1):
        elapsed += sum(pulses[pos:p.start])
        pos = p.start
        seconds = int(elapsed / hz)
        stem = f"{n:02d}_{safe_name(p.name, 'UNKNOWN')}"

        say()
        say(f'{n:02d}  "{p.name}"  at {seconds // 60}:{seconds % 60:02d}')
        image = cbmtape.build_tap(pulses[p.start:p.end], model, ntsc, halfwave)
        write_file(os.path.join(tap_dir, stem + ".tap"), image)
        say(f"    tap/{stem}.tap  ({len(image):,} B)")

        main = p.main_file(model)
        if main:
            fn = stem + main.suffix
            write_file(os.path.join(prg_dir, fn), main.contents())
            say(f"    prg/{fn}  {main.describe()}")
        parts = [f for f in p.files if f is not main and f.data]
        for k, f in enumerate(parts, 1):
            parts_dir = os.path.join(prg_dir, stem + "_parts")
            os.makedirs(parts_dir, exist_ok=True)
            fn = f"{k:02d}_{safe_name(f.name)}{f.suffix}"
            write_file(os.path.join(parts_dir, fn), f.contents())
            say(f"    prg/{stem}_parts/{fn}  {f.describe()}")

        for f in p.files:
            if not f.data:
                say(f"    ⚠  {f.describe()}: header found, data unreadable")
        damaged = any(f.data and not f.ok for f in p.files)
        if damaged:
            say("    ⚠  Part of this program could not be read, or pulses are missing: "
                "dump the tape again")
        if not main:
            say("    ⚠  No PRG: nothing here uses a loader Tapeosaurus can decode")
        elif p.undecoded and not damaged:
            say(f"    ⚠  {p.undecoded:,} pulses use an unknown turbo loader: the PRG "
                "is only the part that could be decoded, the TAP is complete")
        if any(p.start <= o <= p.end + 5000 for o in overflows):
            say("    ⚠  Buffer overflow while capturing this program: dump it again")

    with open(os.path.join(outdir, "index.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return programs
