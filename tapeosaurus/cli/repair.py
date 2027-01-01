"""
Repair of turbo data with missing or extra edges.

On a worn tape, or with a dirty or misaligned head, the weak short waves next to
long ones can fade out. Two edges go missing and three half waves arrive as one
long one; a plain threshold decoder is out of step from there on. A click does
the opposite and adds two edges. An overflow in the dumper drops single pulses.

The decoder here looks for the sequence of bits that explains a whole stretch of
half waves best, allowing for those faults at a price (a Viterbi search). It
runs several times and learns from each result how the waves look in each part of
the tape and which of them tend to get lost. The checksum on tape tells whether
the result is right.
"""

from copy import copy
from heapq import heappop, heappush
from math import exp, log
from struct import pack

from cbmtape import TapeFile

# Prices are in units of squared deviation
SIGMA = 18.0                # expected jitter of an edge, in cycles
HUBER = 2.0                 # beyond this many sigmas the price grows linearly
FIRM_MIDDLE = 3.0           # the edge inside a long wave is that much firmer...
FIRM_END = 1.0              # ...and the one at its end
LEAK = 0.08                 # how fast the clock follows the tape
SLACK = 8.0                 # ...and how much of a difference it takes up at once
COST_MERGE = 10.0           # two edges lost...
COST_MORE = 6.0             # ...and every further two
COST_LONG = 25.0            # extra if the wave that vanished is a long one
COST_EXTRA = 10.0           # two edges too many
COST_DROP = 60.0            # one pulse lost by the dumper
COST_LOST = 100.0           # a pulse that makes no sense at all
BEAM = 60.0                 # drop hypotheses this much worse than the best
TAIL = 0.05                 # share of edges that end up anywhere
TAIL_SHORT = 40.0           # how far those go in short waves, in cycles...
TAIL_LONG = 15.0            # ...and in long ones
CHUNK = 1500                # the waves are measured again every so many pulses
WEIGHT = 30.0               # weight of the whole-file figures in each chunk

# A state is "just finished half wave h of bit b, which sits between the bits p
# and n". Neighbours matter: a strong long wave moves the edges of a short one.
_STATES = 16


def _state(p, b, n, h):
    return p * 8 + b * 4 + n * 2 + h


def _follow(s):
    if s & 1:
        return [_state(s >> 2 & 1, s >> 1 & 1, after, 0) for after in (0, 1)]
    return [s + 1]


def _paths(length, start, strict=False):
    """
    Every sequence of half waves that can follow a state.

    With strict, leave out those where a long wave would be among the lost ones
    (every second half wave of a run read as a single one).
    """
    seqs = [(n,) for n in _follow(start)]
    for at in range(1, length):
        seqs = [seq + (n,) for seq in seqs for n in _follow(seq[-1])
                if not (strict and at % 2 and n & 4)]
    return seqs


def _vanished(path):
    """Price of reading a run of half waves as one: every other one was lost."""
    lost = path[1::2]
    if not lost:
        return 0.0
    return (COST_MERGE + COST_MORE * (len(lost) - 1)
            + COST_LONG * sum(1 for x in lost if x & 4))


# Half waves that can be read as one pulse
_RUNS = [[q for n in (1, 3, 5, 7, 9) for q in _paths(n, s, n > 3)] for s in range(_STATES)]


_LEFT, _RIGHT = -136, 256   # range of edge displacements, in steps of 8 cycles


def _default_edges(firm):
    """Price of each edge displacement before anything is known about the tape."""
    row = []
    for off in range(_LEFT, _RIGHT, 8):
        far = abs(off + 4) / SIGMA
        row.append(firm * (far * far if far < HUBER else HUBER * (2 * far - HUBER)))
    return row


def _learned_edges(seen, state):
    """The same from a count of displacements."""
    total = sum(seen)
    reach = TAIL_LONG if state & 4 else TAIL_SHORT
    row = []
    for k, off in enumerate(range(_LEFT, _RIGHT, 8)):
        near = seen[k] / 2
        near += (seen[k - 1] if k else 0) / 4 + (seen[k + 1] if k + 1 < len(seen) else 0) / 4
        if state & 4 and abs(off + 4) > 40:
            near = 0
        chance = (1 - TAIL) * near / total + TAIL * 4 / reach * exp(-abs(off + 4) / reach)
        row.append(max(0.0, -2 * log(2 * chance)))
    return row


class _Model:
    """What half waves look like: lengths, and how often some of them merge."""

    def __init__(self, mean, price=None, edges=None):
        self.mean = mean
        price = price or {}
        self.edges = [
            _learned_edges(edges[s], s) if edges else
            _default_edges(1.0 if not s & 4 else FIRM_END if s & 1 else FIRM_MIDDLE)
            for s in range(_STATES)]
        table = [[(q[-1], sum(mean[x] for x in q), price.get(q, _vanished(q)), q)
                  for q in _RUNS[s]] for s in range(_STATES)]
        self.one = [[t for t in row if len(t[3]) == 1] for row in table]
        self.merge = [sorted((t for t in row if len(t[3]) > 1), key=lambda t: t[1])
                      for row in table]


def _search(pulses, models, drop=COST_DROP):
    """
    Return the best path as a list of (first pulse, pulse count, states,
    displacement of the last edge, price).

    Every edge has a place where it should be, and a hypothesis pays for how far
    off its edges are. An edge that moved costs once; a bit too many or too few
    leaves all the following edges off. models has one _Model for every CHUNK
    pulses (the last one goes on).
    """
    n = len(pulses)
    keep = 1 - LEAK
    # (state, distance in steps of 8) -> (cost, distance, previous layer, key, path)
    layers = [None] * (n + 1)
    layers[0] = {(s, 0): (0.0, 0.0, -1, None, (), 0.0) for s in range(_STATES)}

    def offer(at, state, off, cost, back, key, path):
        cost += edges[state][int(off - _LEFT) >> 3]
        raw = off
        off = off * keep - (SLACK if off > SLACK else -SLACK if off < -SLACK else off * keep)
        layer = layers[at]
        if layer is None:
            layer = layers[at] = {}
        new = (state, round(off / 8))
        old = layer.get(new)
        if old is None or cost < old[0]:
            layer[new] = (cost, off, back, key, path, raw)

    for i in range(n):
        if i % CHUNK == 0 and i // CHUNK < len(models):
            one, merge = models[i // CHUNK].one, models[i // CHUNK].merge
            edges = models[i // CHUNK].edges
        layer = layers[i]
        if not layer:
            continue
        limit = min(e[0] for e in layer.values()) + BEAM
        pulse = pulses[i]
        triple = pulse + pulses[i + 1] + pulses[i + 2] if i + 3 <= n else 9999
        for key, entry in layer.items():
            cost = entry[0]
            if cost > limit:
                continue
            s = key[0]
            here = entry[1] + pulse
            good = False
            for end, want, _, path in one[s]:
                off = here - want
                if -130 < off < 250:
                    offer(i + 1, end, off, cost, i, key, path)
                    good = good or -16 < off < 16
            if here > 170:
                for end, want, price, path in merge[s]:
                    off = here - want
                    if off < -130:
                        break
                    if off < 250:
                        offer(i + 1, end, off, cost + price, i, key, path)
            if good:
                continue
            if triple < 500:
                for end, want, _, path in one[s]:
                    off = entry[1] + triple - want
                    if -130 < off < 130:
                        offer(i + 3, end, off, cost + COST_EXTRA, i, key, path)
            for _, _, _, path in one[s]:
                for end, want, _, more in one[path[0]]:
                    off = here - want
                    if -60 < off < 60:
                        offer(i + 1, end, off, cost + drop, i, key, path + more)
        if not any(layers[i + 1:i + 4]):
            # Nothing explains this pulse: skip it and start afresh
            key = min(layer, key=lambda k: layer[k][0])
            for end in range(_STATES):
                offer(i + 1, end, 0.0, layer[key][0] + COST_LOST, i, key, ())

    steps = []
    at = n
    while not layers[at]:
        at -= 1
    key = min(layers[at], key=lambda k: layers[at][k][0])
    while at > 0:
        cost, _, back, last, path, off = layers[at][key]
        steps.append((back, at - back, path, off, cost - layers[back][last][0]))
        at, key = back, last
    steps.reverse()
    return steps


def _learn(pulses, steps, old, chunks, least):
    """
    Measure the waves in each chunk of an earlier result.

    No half of a long wave may come out below least: that would be a short wave
    read as a long one, and learning from it would confirm the mistake.
    """
    parts = [{} for _ in range(chunks)]         # path -> pulse lengths
    seen = [[[0] * ((_RIGHT - _LEFT) // 8) for _ in range(_STATES)] for _ in parts]
    for first, used, path, off, _ in steps:
        if not path:
            continue
        seen[min(first // CHUNK, chunks - 1)][path[-1]][int(off - _LEFT) >> 3] += 1
        if used == 1 and len(path) % 2:
            parts[min(first // CHUNK, chunks - 1)].setdefault(path, []).append(pulses[first])
    whole = {}
    for part in parts:
        for path, values in part.items():
            whole.setdefault(path, []).extend(values)

    def average(seen, centre, weight):
        mean = []
        for s in range(_STATES):
            near = [v for v in seen.get((s,), ()) if abs(v - centre[s]) < 60]
            value = (sum(near) + weight * centre[s]) / (len(near) + weight)
            mean.append(max(value, least) if s & 4 else value)
        return mean

    def share(q, part, rate, weight):
        lost = len(part.get(q, ()))
        return (lost + rate * weight) / (lost + len(part.get(q[:1], ())) + weight)

    mean = average(whole, old.mean, 5.0)
    runs = {q for row in _RUNS for q in row if len(q) > 1}
    rates = {q: share(q, whole, 0.002, 20.0) for q in runs}
    everywhere = [[sum(c) for c in zip(*(s[k] for s in seen))] for k in range(_STATES)]

    def edges(here):
        """This chunk's displacements, filled up with those of the whole file."""
        return [[c + w * WEIGHT / (sum(every) + 1) + 0.01 for c, w in zip(own, every)]
                for own, every in zip(here, everywhere)]

    return [_Model(average(part, mean, WEIGHT),
                   {q: min(_vanished(q), -2 * log(share(q, part, rates[q], WEIGHT)))
                    for q in runs},
                   edges(here))
            for part, here in zip(parts, seen)]


def decode(pulses, short, long, drop=COST_DROP, rounds=3):
    """
    Decode half waves into bits. short and long are the nominal full waves.

    Returns (bits, prices, positions, faults): a string of "0" and "1", for each
    bit how badly the pulses fit it and the index of the pulse it ends in, and how
    many faults were fixed.
    """
    # Get a first idea of the shape of the waves from the start of the data
    models = [_Model([(long if s >> 2 & 1 else short) / 2 for s in range(_STATES)])]
    for count in (4000, 4000, 10000):
        steps = _search(pulses[:count], models[:1], drop)
        models = _learn(pulses, [s for s in steps if len(s[2]) == 1], models[0], 1, 0.4 * long)
        models = [_Model(models[0].mean)]
    chunks = max(1, len(pulses) // CHUNK)
    for count in range(rounds):
        steps = _search(pulses, models, drop)
        if count < rounds - 1:
            models = _learn(pulses, steps, models[0], chunks, 0.4 * long)

    bits, prices, positions = [], [], []
    faults = owed = 0
    for first, used, path, _, price in steps:
        owed += price
        for s in path:
            if s & 1:
                bits.append("1" if s >> 2 & 1 else "0")
                positions.append(first + used - 1)
                prices.append(owed)
                owed = 0
        faults += used != 1 or len(path) != 1
    return "".join(bits), prices, positions, faults


# ---------------------------------------------------------------------------
# Several readings of the same data
# ---------------------------------------------------------------------------

_SUSPECT = 6.0              # bits with a higher price may be wrong...
_SUSPECT_BYTE = 12.0        # ...and so may eight in a row with a higher sum
_ANCHOR = 24                # bits in a row that two readings must share


# How far around a doubtful place to look for bits that the readings share. A
# fault can show up in the price a little later than it happened.
_PADS = sorted(((a, b) for a in (20, 35, 50, 100) for b in (10, 15, 25, 50)), key=sum)


def _excess(prices):
    """Prices above what is normal in that part of the tape."""
    out = []
    for i in range(0, len(prices), 200):
        part = prices[i:i + 200]
        usual = 3 * sorted(part)[len(part) // 2]
        out += [max(0.0, p - usual) for p in part]
    return out


def _suspects(prices):
    """Places where a reading is not to be trusted, as (start, end)."""
    spots = []
    recent = 0.0
    for i, price in enumerate(prices):
        recent += price - (prices[i - 8] if i >= 8 else 0.0)
        if price < _SUSPECT and recent < _SUSPECT_BYTE:
            continue
        if spots and i - spots[-1][1] < 40:
            spots[-1][1] = i + 1
        else:
            spots.append([i, i + 1])
    return spots


def _same_place(bits, start, end, other, drift):
    """
    Find in other what lies between start and end in bits, going by the bits
    around it. Returns (start, end) in the other reading, or None.
    """
    left = bits[start - _ANCHOR:start]
    right = bits[end:end + _ANCHOR]
    at = start - _ANCHOR + drift
    for reach in (4, 40, 400):
        low = max(0, at - reach)
        places = []
        pos = other.find(left, low, at + reach + _ANCHOR)
        while pos >= 0:
            places.append(pos)
            pos = other.find(left, pos + 1, at + reach + _ANCHOR)
        for pos in sorted(places, key=lambda p: abs(p - at)):
            begin = pos + _ANCHOR
            size = end - start
            ends = [begin + size + d for d in sorted(range(-100, 101), key=abs)
                    if other.startswith(right, begin + size + d) and size + d >= 0]
            if ends:
                return begin, ends[0]
    return None


def combine(readings, check, tries=12):
    """
    Merge readings (bits, prices) of the same data that start at the same bit.

    The reading with the fewest doubts is the base. Where it is doubtful, the
    others are asked for a version that fits their pulses better. If check(bits)
    then says no, the next best choices are tried, but only a few: a checksum of
    one byte finds "right" one wrong guess in 256.

    Returns (bits, number of places taken from another reading, check passed).
    """
    readings = sorted(readings, key=lambda r: sum(r[1]))
    readings = [(bits, _excess(prices)) for bits, prices in readings]
    bits, prices = readings[0]
    choices = []                      # (start, end, [(price, bits), ...])
    drifts = [0] * len(readings)
    done = 0
    for start, end in _suspects(prices):
        for before, after in _PADS:
            a, b = max(done, start - before), min(len(bits), end + after)
            if a < _ANCHOR:
                continue
            options = {bits[a:b]: sum(prices[a:b])}
            for k, (other, cost) in enumerate(readings[1:], 1):
                place = _same_place(bits, a, b, other, drifts[k])
                if place:
                    drifts[k] = place[1] - b
                    version = other[place[0]:place[1]]
                    price = sum(cost[place[0]:place[1]])
                    options[version] = min(price, options.get(version, price))
            if len(options) > 1:
                ranked = sorted((price, version) for version, price in options.items())
                choices.append((a, b, ranked))
                done = b
                break

    def build(picks):
        out, pos = [], 0
        for (a, b, ranked), pick in zip(choices, picks):
            out += [bits[pos:a], ranked[pick][1]]
            pos = b
        return "".join(out) + bits[pos:]

    first = (0,) * len(choices)
    queue, known = [(0.0, first)], {first}
    for _ in range(tries):
        if not queue:
            break
        regret, picks = heappop(queue)
        result = build(picks)
        if check(result):
            taken = sum(ranked[pick][1] != bits[a:b]
                        for (a, b, ranked), pick in zip(choices, picks))
            return result, taken, True
        for k, (_, _, ranked) in enumerate(choices):
            if picks[k] + 1 < len(ranked):
                new = picks[:k] + (picks[k] + 1,) + picks[k + 1:]
                if new not in known:
                    known.add(new)
                    more = ranked[new[k]][0] - ranked[picks[k]][0]
                    heappush(queue, (regret + more, new))
    return build(first), 0, False


# ---------------------------------------------------------------------------
# C16 Turbo Tape
# ---------------------------------------------------------------------------

SHORT, LONG = 216, 320      # full waves, in cycles
GAP = 40000                 # longer pulses are pauses
_COUNTDOWN = "".join(f"{v:08b}" for v in range(9, -1, -1))
_PILOT, _TRAILER = 512, 255 # bytes


def _parse(bits):
    """Returns (load address, size, data, checksum is right) or None."""
    def byte(k):
        return int(bits[k:k + 8], 2)
    at = len(_COUNTDOWN)
    if len(bits) < at + 48:
        return None
    load = byte(at) + 256 * byte(at + 8)
    size = byte(at + 16) + 256 * byte(at + 24) - load
    at += 32
    if size <= 0:
        return None
    raw = bytes(byte(k) for k in range(at, min(at + 8 * size + 8, len(bits) - 7), 8))
    total = 0
    for b in raw:
        total ^= b
    return load, size, raw[:size], len(raw) == size + 1 and total == 0


def _good(bits):
    found = _parse(bits)
    return found is not None and found[3]


def _regions(pulses, files):
    """The turbo part behind each boot file, as (boot file, start, end)."""
    for k, boot in enumerate(files):
        if boot.loader != "KERNAL" or boot.load_addr != 0x032A or boot.kind != "program":
            continue
        later = [f.start for f in files[k + 1:] if f.loader == "KERNAL"]
        stop = later[0] if later else len(pulses)
        best = start = boot.end
        size = 0
        for i in range(boot.end, stop + 1):
            if i == stop or pulses[i] > GAP:
                if i - start > size:
                    best, size = start, i - start
                start = i + 1
        if size > 10000:
            yield boot, best, best + size


def _read(pulses):
    """Decode a turbo part. Returns (bits, prices, faults) from the countdown on."""
    if _COUNTDOWN[:24] not in decode(pulses[:12000], SHORT, LONG)[0]:
        return None
    bits, prices, _, faults = decode(pulses, SHORT, LONG)
    at = bits.find(_COUNTDOWN)
    if at < 0:
        at = bits.find(_COUNTDOWN[:24])
    return (bits[at:], prices[at:], faults) if at >= 0 else None


def _waves(data):
    """Clean half waves for a program: pilot, countdown, data and trailer."""
    out = []
    for byte in data:
        for k in range(7, -1, -1):
            half = (LONG if byte >> k & 1 else SHORT) // 2
            out += (half, half)
    return out


def repair_files(pulses, files, others=(), say=print):
    """
    Repair the C16 Turbo Tape programs that were not read correctly.

    others has (pulses, files) of more dumps of the same tape. Programs that come
    out right get clean waves in place of the damaged ones.
    Returns (pulses, files, programs repaired); the arguments are not changed.
    """
    jobs = [(boot, a, b) for boot, a, b in _regions(pulses, files)
            if not any(f.ok and f.loader != "KERNAL" and f.start < b and f.end > a
                       for f in files)]
    if not jobs:
        return pulses, files, 0
    elsewhere = [(p, list(_regions(p, fs))) for p, fs in others]
    files = [copy(f) for f in files]
    done = 0
    for boot, a, b in reversed(jobs):            # back to front: positions stay valid
        say(f'🔧 Repairing "{boot.name}" (this takes a minute)...')
        readings = [_read(pulses[a:b])]
        for p, regions in elsewhere:
            same = [r for r in regions if r[0].name == boot.name]
            readings += [_read(p[x:y]) for _, x, y in same[:1]]
        readings = [r for r in readings if r]
        if not readings:
            say("   No turbo data found")
            continue
        bits, taken, ok = combine([r[:2] for r in readings], _good)
        found = _parse(bits)
        if found is None:
            say("   Not enough of the signal is left")
            continue
        load, size, data, _ = found
        files = [f for f in files
                 if f.loader == "KERNAL" or f.end <= a or f.start >= b]
        end = b
        if ok:
            check = 0
            for v in data:
                check ^= v
            head = bytes(range(9, -1, -1)) + pack("<HH", load, load + size)
            clean = _waves(b"\x02" * _PILOT + head + data + bytes([check])
                           + bytes(_TRAILER))
            pulses = list(pulses[:a]) + clean + list(pulses[b:])
            end = a + len(clean)
            for f in files:
                if f.start >= b:
                    f.start += end - b
                    f.end += end - b
                    f.waves = [(at + end - b, wrong) for at, wrong in f.waves]
            done += 1
            say("   Checksum OK" + (f", {taken} place(s) taken from another dump"
                                    if taken else ""))
        else:
            say("   Checksum still wrong: too much of the signal is missing. Dump the tape "
                "again\n   and give both dumps (see --also)")
        # The loader times its waves from the opposite edge to the KERNAL
        repaired = TapeFile("Turbo Tape C16", boot.name, load, data, size, a, end, ok,
                            phase=a & 1, waves=[(a, (a & 1) ^ 1)])
        repaired.repaired = ok
        files.append(repaired)
        files.sort(key=lambda f: f.start)
    return pulses, files, done
