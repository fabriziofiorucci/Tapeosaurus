import os
import struct
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "cli"))

import cbmtape
import repair
import side
import tapeosaurus as t
from tapegen import (halves, kernal_byte, kernal_file, msx_file, novaload_file,
                     payload, spectrum_file, turbotape_c16_file, turbotape_file,
                     weak_spots, wobble)

# ---------------------------------------------------------------- TAP images


def test_tap_round_trip():
    pulses = [8, 384, 2040, 2048, 5000, 0xFFFFFF]
    raw = cbmtape.build_tap(pulses, "c16", halfwave=True)
    assert raw[:12] == b"C16-TAPE-RAW"
    assert raw[12:16] == bytes([2, 2, 0, 0])
    assert struct.unpack("<I", raw[16:20])[0] == len(raw) - 20
    assert cbmtape.parse_tap(raw).pulses == pulses


def test_reads_images_of_earlier_releases():
    # 24-byte header, platform 0 and a dummy TAP appended to the data
    old = (struct.pack("<12sBBBBII", b"C16-TAPE-RAW", 2, 0, 0, 0, 3, 886_724)
           + bytes([48, 49, 50]) + b"C16-TAPE-RAW junk")
    tape = cbmtape.parse_tap(old)
    assert tape.model == "c16" and tape.pulses == [384, 392, 400]


def test_pulse_rounding():
    assert cbmtape.encode_cycles(391) == bytes([49])      # was truncated to 48


# ------------------------------------------------------------------ decoders

@pytest.mark.parametrize("model,load", [("c64", 0x0801), ("c16", 0x1001)])
@pytest.mark.parametrize("speed", [0.88, 1.0, 1.12])
def test_kernal(model, load, speed):
    data = payload(700, 1)
    pulses = wobble(kernal_file("HELLO", load, data, model), speed, 0.05)
    f, = cbmtape.find_files(pulses, model)
    assert (f.name, f.load_addr, f.data, f.ok) == ("HELLO", load, data, True)


def test_kernal_repairs_first_copy_from_second():
    data = payload(300, 2)
    pulses = kernal_file("FIX", 0x0801, data)
    clean = cbmtape.find_files(pulses, "c64")[0]
    # Damage different bytes in the two copies of the data block
    view = cbmtape._make_views(pulses, 4, False)
    first, second = cbmtape._find_kernal_blocks(view, "c64")[2:4]
    pulses[first.sync + 20 * 50 + 4] = 3000
    pulses[second.sync + 20 * 90 + 4] = 3000
    f, = cbmtape.find_files(pulses, "c64")
    assert f.ok and f.data == clean.data == data


def test_kernal_reports_damage():
    data = payload(300, 3)
    pulses = kernal_file("BAD", 0x0801, data)
    view = cbmtape._make_views(pulses, 4, False)
    for block in cbmtape._find_kernal_blocks(view, "c64")[2:4]:
        pulses[block.sync + 20 * 50 + 4] = 3000
    f, = cbmtape.find_files(pulses, "c64")
    assert not f.ok and len(f.data) == 300
    assert f.data[51:] == data[51:]


@pytest.mark.parametrize("speed", [0.9, 1.0, 1.1])
def test_turbotape(speed):
    data = payload(5000, 4)
    pulses = wobble(turbotape_file("TURBO", 0x0801, data), speed, 0.04)
    f, = cbmtape.find_files(pulses, "c64")
    assert (f.loader, f.name, f.load_addr, f.data, f.ok) == \
        ("Turbo Tape", "TURBO", 0x0801, data, True)


@pytest.mark.parametrize("shift", [0, 1])
@pytest.mark.parametrize("speed", [0.93, 1.0, 1.07])
def test_turbotape_c16(tmp_path, shift, speed):
    games = [payload(3000, 50), payload(4000, 51)]
    tape = [900] * shift + [p for n, d in enumerate(games)
                            for p in turbotape_c16_file(f"GAME {n}", 0x1001, d)]
    tape = wobble(tape, speed, 0.03)
    files = cbmtape.find_files(tape, "c16", True)
    assert [(f.loader, f.name, f.ok) for f in files] == [
        ("KERNAL", "GAME 0", True), ("Turbo Tape C16", "GAME 0", True),
        ("KERNAL", "GAME 1", True), ("Turbo Tape C16", "GAME 1", True)]
    assert [f.data for f in files[1::2]] == games
    # The turbo part of a good capture is not "corrected" to the KERNAL's edge
    aligned = cbmtape.align_halfwaves(tape, files)
    assert (aligned is tape) == (shift == 0) and len(aligned) == len(tape) + shift
    side.write_commodore_side(str(tmp_path), aligned, "c16", halfwave=True)
    assert (tmp_path / "prg" / "02_GAME_1.prg").read_bytes() == b"\x01\x10" + games[1]


def test_turbotape_c16_with_lost_pulses(tmp_path):
    tape = turbotape_c16_file("GAME", 0x1001, payload(3000, 52))
    del tape[-20000::500]
    side.write_commodore_side(str(tmp_path), tape, "c16", halfwave=True)
    assert (tmp_path / "prg" / "01_GAME_DAMAGED.prg").exists()
    index = (tmp_path / "index.txt").read_text("utf-8")
    assert "dump the tape again" in index and "unknown turbo" not in index


def test_turbotape_c16_repair(tmp_path, monkeypatch, capsys):
    games = [payload(1500, 53), payload(1600, 54)]
    parts = [turbotape_c16_file(f"GAME {n}", 0x1001, d) for n, d in enumerate(games)]
    size = len(parts[0])
    tape = wobble(weak_spots(parts[0], range(size - 20000, size - 3000, 1500)) + parts[1],
                  1.0, 0.03)
    path = tmp_path / "side.tap"
    path.write_bytes(cbmtape.build_tap([int(p) for p in tape], "c16", halfwave=True))
    assert not any(f.ok for f in cbmtape.find_files(tape, "c16", True)[1:2])

    monkeypatch.setattr(sys, "argv", ["t", "-i", str(path), "--side", str(tmp_path / "out")])
    t.main()
    assert "REPAIRED" in capsys.readouterr().out
    for n, name in enumerate(("01_GAME_0", "02_GAME_1")):
        assert (tmp_path / "out" / "prg" / f"{name}.prg").read_bytes() == b"\x01\x10" + games[n]
        # The new image loads by itself and has the polarity the loader needs
        image = cbmtape.parse_tap((tmp_path / "out" / "tap" / f"{name}.tap").read_bytes())
        files = cbmtape.find_files(image.pulses, "c16", True)
        assert [f.ok for f in files] == [True, True] and files[1].data == games[n]
        assert cbmtape.align_halfwaves(image.pulses, files) is image.pulses


def test_repair_with_a_second_dump():
    data = payload(900, 55)
    clean = turbotape_c16_file("GAME", 0x1001, data)
    dumps = []
    for seed, first in ((1, 12000), (2, 8000)):
        tape = list(clean)
        at = len(tape) - first
        tape[at:at + 90] = [sum(tape[at:at + 90])]           # nothing left to go by
        tape = wobble(tape, 1.0, 0.03, seed)
        dumps.append((tape, cbmtape.find_files(tape, "c16", True)))
    said = []
    pulses, files, count = repair.repair_files(*dumps[0], say=said.append)
    assert count == 0 and pulses is dumps[0][0] and "--also" in said[-1]
    assert not files[-1].ok and files[-1].suffix == "_DAMAGED.prg"
    _, files, count = repair.repair_files(*dumps[0], others=dumps[1:])
    assert count == 1 and files[-1].ok and files[-1].data == data


@pytest.mark.parametrize("model,short,long", [("c64", 288, 688), ("c16", 241, 633)])
def test_novaload(model, short, long):
    data = payload(1000, 5)
    pulses = wobble(novaload_file("NOVA", 0x2000, data, short, long), 1.03, 0.04)
    f, = cbmtape.find_files(pulses, model)
    assert (f.loader, f.name, f.load_addr, f.data, f.ok) == \
        ("Novaload", "NOVA", 0x2000, data, True)


@pytest.mark.parametrize("shift", [0, 1])
def test_half_waves(shift):
    # A lopsided wave only decodes from the right edge: both must be tried
    data = payload(600, 6)
    pulses = [900] * shift + halves(
        kernal_file("BOOT", 0x1001, payload(200, 7), "c16")
        + novaload_file("NOVA", 0x1800, data, 241, 633), 0.35)
    boot, nova = cbmtape.find_files(pulses, "c16", halfwave=True)
    assert boot.ok and nova.ok and nova.data == data


# --------------------------------------------------------------------- sides

def build_side(model="c64"):
    basic = cbmtape.BASIC_START[model]
    noise = wobble([3000] * 300, 1, 0.9)
    return noise + (
        kernal_file("FIRST GAME", basic, payload(500, 10), model)
        + kernal_file("CODE", 0xC000, payload(300, 11), model, ftype=3)
        + noise
        + kernal_file("LOADER", basic, payload(200, 12), model)
        + turbotape_file("SECOND/GAME", basic, payload(3000, 13))
        + turbotape_file("THIRD GAME", basic, payload(2000, 14))
        + kernal_file("FIRST GAME", basic, payload(400, 15), model)
        + noise)


@pytest.mark.parametrize("model", ["c64", "c16"])
@pytest.mark.parametrize("halfwave", [False, True])
def test_side(tmp_path, model, halfwave):
    pulses = build_side(model)
    if halfwave:
        pulses = halves(pulses)
    programs = side.write_commodore_side(str(tmp_path), pulses, model, halfwave=halfwave)
    stems = ["01_FIRST_GAME", "02_LOADER", "03_THIRD_GAME", "04_FIRST_GAME"]
    assert sorted(os.listdir(tmp_path / "tap")) == [s + ".tap" for s in stems]
    assert sorted(p for p in os.listdir(tmp_path / "prg") if p.endswith(".prg")) == \
        [s + ".prg" for s in stems]
    assert os.listdir(tmp_path / "prg" / "01_FIRST_GAME_parts") == ["01_CODE.prg"]
    head = struct.pack("<H", cbmtape.BASIC_START[model])
    # the turbo-loaded game, not the loader in front of it
    assert (tmp_path / "prg" / "02_LOADER.prg").read_bytes() == head + payload(3000, 13)
    assert (tmp_path / "prg" / "03_THIRD_GAME.prg").read_bytes() == head + payload(2000, 14)
    assert not any(p.undecoded for p in programs)

    # Every image decodes on its own to the same files, and the images joined
    # together are the side from the first program on.
    joined = []
    for s, p in zip(stems, programs):
        tape = cbmtape.parse_tap((tmp_path / "tap" / (s + ".tap")).read_bytes())
        again = cbmtape.find_files(tape.pulses, model, tape.halfwave)
        assert [f.data for f in again] == [f.data for f in p.files]
        assert all(f.ok for f in again)
        joined += tape.pulses
    whole = cbmtape.parse_tap(cbmtape.build_tap(pulses, model)).pulses
    assert joined == whole[programs[0].start:]


def test_split_by_file(tmp_path):
    programs = side.write_commodore_side(str(tmp_path), build_side(), "c64", split="file")
    assert [p.name for p in programs] == \
        ["FIRST GAME", "CODE", "LOADER", "THIRD GAME", "FIRST GAME"]


def test_unknown_turbo_is_kept_and_reported(tmp_path):
    turbo = wobble([200, 450] * 20000, 1, 0.3)
    pulses = turbo + [1_000_000] + kernal_file("GAME", 0x0801, payload(200, 1)) + turbo
    unknown, game = side.write_commodore_side(str(tmp_path), pulses, "c64")
    assert unknown.files == [] and game.name == "GAME"
    assert game.undecoded > 30_000
    assert "unknown turbo loader" in (tmp_path / "index.txt").read_text("utf-8")


def test_safe_names():
    assert side.safe_name("../A/B:C") == "A_B_C"
    assert side.safe_name("con") == "_con"
    assert side.safe_name("  ") == "NONAME"


# ------------------------------------------------------------------ Spectrum

@pytest.mark.parametrize("speed", [0.92, 1.0, 1.08])
def test_spectrum(speed):
    data = payload(400, 20) + b"\xff" * 30
    pulses = spectrum_file("SCREEN", data, speed=speed)
    head, body = t.extract_spectrum_blocks(pulses)
    assert head["header_info"]["filename"] == "SCREEN"
    assert head["checksum_ok"] and body["checksum_ok"]
    assert body["payload"] == data


def test_spectrum_bad_checksum_survives():
    pulses = spectrum_file("X", payload(50, 21))
    _, body = t.extract_spectrum_blocks(pulses)
    i = body["start"] + 1002 + 16 * 10
    pulses[i:i + 2] = [977, 977] if pulses[i] < 700 else [489, 489]
    blocks = t.extract_spectrum_blocks(pulses)
    assert not blocks[1]["checksum_ok"]
    assert t.build_spectrum_tap(blocks)[-1] == blocks[1]["checksum"] == body["checksum"]


def test_direct_recording_length():
    # Two seconds of signal, over several blocks, must play for two seconds
    raw = t._tzx_direct_recording([1000] * 4000, max_samples=8 * 5000)
    pos = samples = 0
    while pos < len(raw):
        assert raw[pos] == 0x15
        rate, _pause, used = struct.unpack_from("<HHB", raw, pos + 1)
        size = int.from_bytes(raw[pos + 6:pos + 9], "little")
        samples += (size - 1) * 8 + used
        pos += 9 + size
    assert samples * rate / 3_500_000 == pytest.approx(2.0, abs=0.001)


def test_spectrum_side(tmp_path):
    turbo = [350, 700] * 3000
    pulses = (spectrum_file("ONE", payload(100, 1), ftype=0)
              + spectrum_file("CODE", payload(100, 2))
              + spectrum_file("TWO", payload(100, 3), ftype=0) + turbo)
    t.write_spectrum_side(str(tmp_path), "side", pulses)
    assert sorted(os.listdir(tmp_path / "tap")) == ["01_ONE.tap", "02_TWO.tap", "02_TWO.tzx"]
    assert len(os.listdir(tmp_path / "prg")) == 3
    assert b"\x15" + struct.pack("<H", 79) in (tmp_path / "side.tzx").read_bytes()


# ----------------------------------------------------------------------- MSX

def msx_side():
    code = payload(100, 30)
    body = struct.pack("<HHH", 0x9000, 0x9000 + 99, 0x9000) + code
    return code, (msx_file("LOADER", 0xEA, [b"A" * 256, b"B" * 100 + b"\x1a" * 156])
                  + msx_file("GAME", 0xD0, [body])
                  + msx_file("BASIC", 0xD3, [payload(50, 31)]))


def test_msx():
    code, pulses = msx_side()
    blocks = t.extract_msx_blocks(pulses)
    files = t.msx_files(blocks)
    assert [f[1] for f in files] == ["LOADER", "GAME", "BASIC"]
    assert files[0][2] == b"A" * 256 + b"B" * 100
    assert files[1][2] == code
    cas = t.build_msx_cas(blocks)
    at = [i for i in range(len(cas)) if cas.startswith(t.MSX_CAS_SYNC, i)]
    assert len(at) == 7 and all(i % 8 == 0 for i in at)


def test_msx_side(tmp_path):
    _, pulses = msx_side()
    t.write_msx_side(str(tmp_path), "side", pulses, 1200)
    assert sorted(os.listdir(tmp_path / "tap")) == ["01_LOADER.cas", "02_BASIC.cas"]


# -------------------------------------------------------------------- serial

class FakePort:
    """Plays back what the firmware would send."""

    def __init__(self, frames):
        self.data = bytes(frames)
        self.written = b""

    in_waiting = property(lambda self: min(64, len(self.data)))

    def read(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out

    def write(self, data):
        self.written += data

    def flush(self): pass
    def reset_input_buffer(self): pass
    def close(self): pass


def frame(ticks):
    b = ticks.to_bytes(3, "little")
    return b + bytes([b[0] ^ b[1] ^ b[2]])


def control(cmd):
    return bytes([0, 0, 0, cmd])


def test_reader_resynchronises():
    frames = [frame(1000 + 7 * i) for i in range(200)]
    frames[50] = frames[50][:3]                 # one byte lost
    reader = t.FrameReader(FakePort(b"".join(frames)))
    got = []
    while (f := reader.read_frame())[0] != "timeout":
        got.append(f)
    assert sum(f[0] == "error" for f in got) == 1
    values = [f[1] for f in got if f[0] == "data"]
    assert len(values) >= 198 and values[-140:] == [1000 + 7 * i for i in range(60, 200)]


def run_cli(monkeypatch, stream, *argv):
    port = FakePort(stream)
    monkeypatch.setattr(t, "serial", SimpleNamespace(
        Serial=lambda *a, **k: port, SerialException=OSError))
    monkeypatch.setattr(t.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["tapeosaurus.py", *map(str, argv)])
    t.main()
    return port


def stream_of(cycles, hz):
    return (b"boot" + control(t.CMD_EDGE_ACK) + control(t.CMD_PLAY_PRESSED)
            + b"".join(frame(min(0xFFFFFF, round(c * 2_000_000 / hz))) for c in cycles)
            + control(t.CMD_PLAY_RELEASED))


@pytest.mark.parametrize("works_at", [t.BAUD, t.OLD_BAUD, None])
def test_link_speed(monkeypatch, tmp_path, capsys, works_at):
    tried = []

    def open_port(port, baud, timeout):
        tried.append(baud)
        return FakePort(stream_of([500] * 50, 886_724) if baud == works_at else b"")
    monkeypatch.setattr(t, "serial", SimpleNamespace(Serial=open_port, SerialException=OSError))
    monkeypatch.setattr(t, "EDGE_ACK_TIMEOUT_S", 0.01)
    monkeypatch.setattr(t.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["x", "-p", "X", str(tmp_path / "o.tap")])
    if works_at:
        t.main()
        assert (tmp_path / "o.tap").exists()
    else:
        with pytest.raises(SystemExit):
            t.main()
        assert os.listdir(tmp_path) == []
    assert tried == ([t.BAUD] if works_at == t.BAUD else [t.BAUD, t.OLD_BAUD])
    assert ("old firmware" in capsys.readouterr().out) == (works_at == t.OLD_BAUD)


def test_cli_side(monkeypatch, tmp_path):
    out = tmp_path / "My tape"
    port = run_cli(monkeypatch, stream_of(build_side(), 985_248),
                   "-p", "X", "-model", "c64", "--side", out)
    assert port.written == bytes([255, 255, 255, t.HOST_CMD_FALLING])
    whole = out / "My tape.tap"
    assert whole.exists() and len(os.listdir(out / "tap")) == 4
    # Splitting the saved image again gives the same result, in a new directory
    run_cli(monkeypatch, b"", "-i", whole, "--side", out)
    for sub in ("tap", "prg"):
        for f in (out / sub).glob("*.*"):
            assert f.read_bytes() == (tmp_path / "My tape_2" / sub / f.name).read_bytes()


def test_cli_c16_side_captures_both_edges(monkeypatch, tmp_path):
    out = tmp_path / "s"
    port = run_cli(monkeypatch, stream_of(halves(build_side("c16")), 886_724),
                   "-p", "X", "--side", out)
    assert port.written[-1] == t.HOST_CMD_CHANGE
    assert (out / "s.tap").read_bytes()[12:14] == bytes([2, 2])
    assert len(os.listdir(out / "tap")) == 4


def test_cli_single_capture(monkeypatch, tmp_path):
    data = payload(300, 9)
    run_cli(monkeypatch, stream_of(kernal_file("A/B", 0x1001, data, "c16"), 886_724),
            "-p", "X", "--prg", tmp_path / "out.tap")
    raw = (tmp_path / "out.tap").read_bytes()
    assert struct.unpack("<I", raw[16:20])[0] == len(raw) - 20       # nothing appended
    assert (tmp_path / "A_B.prg").read_bytes() == b"\x01\x10" + data


@pytest.mark.parametrize("shift", [0, 1])
def test_cli_c16_novaload_writes_tap_and_prg(monkeypatch, tmp_path, shift):
    boot, game = payload(400, 40), payload(9000, 41)
    tape = [900] * shift + halves(
        kernal_file("BMX RACERS", 0x1001, boot, "c16")
        + novaload_file("NOVA", 0x1100, game, 241, 633), 0.4)
    port = run_cli(monkeypatch, stream_of(tape, 886_724),
                   "-p", "X", "-model", "c16", "--novaload", "--prg", tmp_path / "bmx.tap")
    assert port.written[-1] == t.HOST_CMD_CHANGE
    image = cbmtape.parse_tap((tmp_path / "bmx.tap").read_bytes())
    # The image always starts with the first half of a wave, so that VICE loads
    # it whichever edge the capture happened to begin with.
    assert image.halfwave and len(image.pulses) == len(tape) + shift
    assert all(f.start % 2 == 0 for f in cbmtape.find_files(image.pulses, "c16", True))
    assert (tmp_path / "BMX_RACERS.prg").read_bytes() == b"\x01\x10" + boot
    assert (tmp_path / "NOVA.prg").read_bytes() == b"\x00\x11" + game


def test_align_repairs_a_flip_in_mid_tape():
    one = halves(kernal_file("ONE", 0x1001, payload(200, 1), "c16"))
    two = halves(kernal_file("TWO", 0x1001, payload(200, 2), "c16"))
    flipped = [900] + one[:-1] + [one[-1] // 2] * 2 + two
    for pulses in ([900] + one + [900] + two, one + two, flipped):
        files = cbmtape.find_files(pulses, "c16", True)
        aligned = cbmtape.align_halfwaves(pulses, files)
        assert abs(sum(aligned) - sum(pulses)) == 0
        again = cbmtape.find_files(aligned, "c16", True)
        assert [f.name for f in again] == ["ONE", "TWO"]
        assert all(phase == 0 for f in again for _, phase in f.waves)
        assert [f.start for f in files] == [f.start for f in again]


def test_align_without_decodable_files():
    turbo = halves([300, 700, 300, 300, 700] * 2000, 0.45)
    assert cbmtape.align_halfwaves(turbo, []) is turbo
    assert cbmtape.align_halfwaves([400] + turbo, []) == [200, 200] + turbo


def test_cli_repairs_an_inverted_tap(monkeypatch, tmp_path):
    good = halves(kernal_file("X", 0x1001, payload(200, 1), "c16"))
    bad = tmp_path / "bad.tap"
    bad.write_bytes(cbmtape.build_tap([4000] + good, "c16", halfwave=True))
    run_cli(monkeypatch, b"", "-i", bad, tmp_path / "fixed.tap")
    f, = cbmtape.find_files(
        cbmtape.parse_tap((tmp_path / "fixed.tap").read_bytes()).pulses, "c16", True)
    assert f.ok and f.start % 2 == 0


def test_cli_nothing_captured_leaves_nothing(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, stream_of([], 1), "-p", "X", "--side", tmp_path / "s")
    assert os.listdir(tmp_path) == []


def test_generator_matches_decoder_table():
    for v in (0, 1, 0x55, 0xFF):
        names = {384: "S", 528: "M", 688: "L"}
        text = "".join(names[p] for p in kernal_byte(v, "c64")).encode()
        assert text == cbmtape.kernal_byte_symbols(v)
