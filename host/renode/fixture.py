"""The real fixture image in Renode, driven by PortTool. Case T4-10.

    python fixture.py             run the plan (the case)
    python fixture.py --survey    every fixture command once: answered or not, how long
    python fixture.py --serve     keep Renode up and print its port name (--panel: start a panel on it)

Loads $PORTTOOL/Output/fixture/OpenPLC_BootLoader.bin -- the image that goes onto
a board, not the host build the simulated board is made of -- into Renode, puts
its command port (UART4) on a TCP socket, and has PortTool run the shipped
station plan ($PORTTOOL/src/plans/station6-poweron.json) over the port name
"tcp:127.0.0.1:<port>": the steps Renode can run, with the plan's own checks.

Criteria, what Renode shows and what it cannot:
$PROD/docs/engineering/HOW-TO-RUN-PORTTOOL-TESTS.md, "Renode 里的工装固件".

Exit 0 = pass, 1 = fail, 2 = prerequisites missing.
"""

import argparse
import json
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "tools"))
from common import EXE, Fail, Ok, Section, cfg, get_scratch_dir, read_text, run_capture  # noqa: E402
from run import PLATFORM, TIM6_SCALE_HOOK  # noqa: E402
import nettcp  # noqa: E402

BOARD = HERE / "fixture_board.repl"
VREFINT_V = 1.212
ADC3_VREFINT_HOOK = ("value = ((value & ~(0x1F << 6)) | (18 << 6)) if (offset == 0x30 and ((value >> 6) & 0x1F) == 19) "
                     "else (((value & ~(1 << 19)) | (1 << 18)) if (offset == 0x1C and ((value >> 19) & 1)) else value)")
SHIPPED_PLAN = Path(getattr(cfg, "PORTTOOL_REPO", "")) / "src" / "plans" / "station6-poweron.json"
# The shipped plan's steps that run here, and a timeout in ms where the emulated
# CPU needs longer than a board (None = the plan's own). What is left out and
# why: HOW-TO-RUN-PORTTOOL-TESTS.md, "Renode 里的工装固件".
RENODE_STEPS = {
    "identity": None, "reset-cause": None, "sdram-buses": None, "sdram-stress": 240000, "sdram-refresh": None,
    "sd-detect": None, "sd-card": None, "sd-integrity": None, "sd-speed": None,
    "eth-link": None, "rtc": None, "indicator-drive": None, "high-side-out": None,
    "dout-blink": None, "relays": None, "temperature": None, "analog-in": None,
    "analog-out": None, "rs232-loopback": None, "rs485-pins": None, "teardown": None,
    # The Ethernet session: the board leases an address from nettcp.py (DHCP over
    # the frame bridge) and listens on it; PortTool dials the loopback-range
    # address through nettcp.py's user-space TCP relay. DHCP plus a TCP handshake
    # take longer than a board, so these get more than the plan's 30 s.
    "eth-down": 60000, "eth-up": 60000, "eth-throughput": 90000,
    # The reference board (a second machine, same image) drives its DO n, the
    # board under test reads DI n: the plan's eight pairs.
    "digital-in-ref-1": None, "digital-in": None, "digital-in-ref-2": None, "digital-in-2": None,
    "digital-in-ref-3": None, "digital-in-3": None, "digital-in-ref-4": None, "digital-in-4": None,
    "digital-in-ref-5": None, "digital-in-5": None, "digital-in-ref-6": None, "digital-in-6": None,
    "digital-in-ref-7": None, "digital-in-7": None, "digital-in-ref-8": None, "digital-in-8": None,
    # The reference board echoes on CAN, the board under test counts the answers.
    "can-peer-ref": None, "can-peer": None,
}
# Not a real board's: nothing on this PC is found by this UID (board USB, records).
UID_WORDS = (0x00520045, 0x4E4F4445, 0x00000001)
UID = "%08X%08X%08X" % UID_WORDS
REF_UID_WORDS = (0x00520045, 0x4E4F4445, 0x00000002)
REF_UID = "%08X%08X%08X" % REF_UID_WORDS
# (port letter, pin), channel 1..8: $BOOT IAPServer/fault_stop.c and TestCase/common/port_din.c.
DO_PINS = (("B", 13), ("B", 0), ("H", 15), ("E", 4), ("A", 8), ("A", 9), ("I", 7), ("E", 5))
DI_PINS = (("C", 6), ("B", 5), ("B", 6), ("B", 7), ("H", 10), ("H", 11), ("I", 5), ("I", 6))
# RY1..RY6 ($BOOT IAPServer/fault_stop.c). DO7, DO8 reach the reference DI
# directly (PortTool's default registration, refboard.Default), so six relays.
RY_PINS = (("I", 8), ("I", 10), ("I", 11), ("G", 7), ("G", 3), ("D", 3))
AND_GATE_CS = HERE / "gpio_and_gate.cs"
BRIDGE_CS = HERE / "udp_frame_bridge.cs"
# The board's eth listener, matching station6-poweron.json's eth steps (port=5000).
ETH_TCP_PORT = 5000
BANK = 1 << 20
SD_SECTORS, SD_SPC, SD_FATSZ, SD_ROOT = 131072, 4, 128, 512   # 64 MiB, FAT16
RENODE_START_S = 60


def platform_dir():
    return {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")


def fat16_image():
    """A blank 64 MiB FAT16 card, no partition table: what the SD targets mount."""
    bs = bytearray(512)
    bs[0:3] = b"\xEB\x3C\x90"
    bs[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBHBHHBHHHII", bs, 11, 512, SD_SPC, 1, 2, SD_ROOT, 0, 0xF8, SD_FATSZ, 63, 255, 0, SD_SECTORS)
    struct.pack_into("<BBBI11s8s", bs, 36, 0x80, 0, 0x29, 0x4F504C43, b"OPENPLC    ", b"FAT16   ")
    bs[510:512] = b"\x55\xAA"
    img = bytearray(SD_SECTORS * 512)
    img[0:512] = bs
    for n in range(2):
        off = (1 + n * SD_FATSZ) * 512
        img[off:off + 4] = b"\xF8\xFF\xFF\xFF"
    return bytes(img)


def free_port(kind=socket.SOCK_STREAM):
    # Ask for the kind the caller binds: Windows reserves TCP and UDP separately.
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def machine_lines(name, uid_words, port, w, card):
    """One board as Renode has to be told it: the chip model knows neither the
    board's wiring nor what the firmware made of the clock tree."""
    lines = [
        'mach create "%s"' % name,
        "machine LoadPlatformDescription @%s" % PLATFORM.as_posix(),
        "machine LoadPlatformDescription @%s" % BOARD.as_posix(),
        "sysbus WriteDoubleWord 0x1FF1E800 0x%08X" % uid_words[0],
        "sysbus WriteDoubleWord 0x1FF1E804 0x%08X" % uid_words[1],
        "sysbus WriteDoubleWord 0x1FF1E808 0x%08X" % uid_words[2],
        "sysbus LoadBinary @%s/bank1.bin 0x08000000" % w,
        "sysbus LoadBinary @%s/bank2.bin 0x08100000" % w,
        "cpu VectorTableOffset 0x08000000",
        # Wall-clock pace, so PortTool's timeouts mean what they mean on a board:
        # at the default 100 MIPS this host runs the firmware about 7x slower
        # than real time, at 10 Renode keeps virtual time on the wall clock.
        "cpu PerformanceInMips 10",
        # The HAL tick is TIM6; scale the prescaler the firmware writes to the
        # model's clock so every HAL_Delay lasts its real time. One helper shared
        # with the bootloader Renode cases (run.TIM6_SCALE_HOOK).
        TIM6_SCALE_HOOK,
        # VREFINT is ADC3 channel 19, and the ADC model has channels 0..18: sampling
        # 19 takes Renode down (IndexOutOfRange in STM32_ADC_Common). What the
        # firmware writes for channel 19 -- its place in the sequence (SQR1 SQ1)
        # and its preselection bit (PCSEL) -- goes to channel 18 instead, which
        # the firmware never uses on ADC3.
        'sysbus SetHookBeforePeripheralWrite sysbus.adc3 "%s"' % ADC3_VREFINT_HOOK,
        # The analog inputs, as a healthy bench has them. VREFINT is 1.212 V and
        # its factory calibration word says so at 3.3 V, so the firmware works out
        # vdda = 2500 mV, the VREFBUF level. Both LM50s read 30 C (500 mV +
        # 10 mV/C; ADC1 INP16 and INP15). AI1 (ADC3 INP1) and AI2 (ADC1 INP3) sit
        # at 1 V on the pin.
        "sysbus WriteWord 0x1FF1E860 %d" % round(VREFINT_V / 3.3 * 65535),
        "sysbus.adc3 SetVoltage %d 18" % int(VREFINT_V * 1e6),
        "sysbus.adcM1S2 SetVoltage 800000 16",
        "sysbus.adcM1S2 SetVoltage 800000 15",
        "sysbus.adc3 SetVoltage 1000000 1",
        "sysbus.adcM1S2 SetVoltage 1000000 3",
    ]
    if card:
        # A card in the slot: SDIO1_CD (PE6) reads low = inserted, as it does here by default.
        lines.append('machine SdCardFromFile @%s/sdcard.img sysbus.sdmmc 0x%X False "sd"' % (w, SD_SECTORS * 512))
    return lines + ['emulation CreateServerSocketTerminal %d "pt-%s" false' % (port, name),
                    "connector Connect sysbus.uart4 pt-%s" % name]


def wiring_lines():
    """The reference board's DO1..DO8 on the board under test's DI1..DI8 and
    CAN on CAN, rows 1 and 6 of the reference board's wiring table
    ($PROD PORTTOOL-FLOW.md C.3.7); the pins are $BOOT's (fault_stop.c, port_din.c)."""
    lines = []
    for n, ((dp, dn), (ip, in_)) in enumerate(zip(DO_PINS, DI_PINS), 1):
        lines += ['emulation CreateGPIOConnector "do%d"' % n,
                  'mach set "ref"',
                  "connector Connect sysbus.gpioPort%s do%d" % (dp, n),
                  "do%d SelectSourcePin sysbus.gpioPort%s %d" % (n, dp, dn),
                  'mach set "plc"',
                  "connector Connect sysbus.gpioPort%s do%d" % (ip, n),
                  "do%d SelectDestinationPin sysbus.gpioPort%s %d" % (n, ip, in_)]
    # The other direction: the board under test's DO n reaches the reference
    # DI n only through relay RY n's contact (n = 1..6), DO7 / DO8 go straight
    # there (PORTTOOL-FLOW.md C.3.6 "DO、继电器一条链", C.3.7 reference wiring).
    # gpio_and_gate.cs ANDs the DO and the relay, both outputs on "plc", onto a
    # DI input on "ref"; a plain connector carries DO7 / DO8. This is what the
    # panel's dout.load and relay.cycle with the reference board exercise.
    lines += ["include @%s" % AND_GATE_CS.as_posix()]
    for n, ((dp, dn), (ip, in_)) in enumerate(zip(DO_PINS, DI_PINS), 1):
        if n <= len(RY_PINS):
            rp, rn = RY_PINS[n - 1]
            lines += ['emulation CreateGpioAndGate "chain%d"' % n,
                      'mach set "plc"',
                      "chain%d AddSource sysbus.gpioPort%s %d 0" % (n, dp, dn),
                      "chain%d AddSource sysbus.gpioPort%s %d 1" % (n, rp, rn),
                      'mach set "ref"',
                      "chain%d SelectDestinationPin sysbus.gpioPort%s %d" % (n, ip, in_)]
        else:
            lines += ['emulation CreateGPIOConnector "chain%d"' % n,
                      'mach set "plc"',
                      "connector Connect sysbus.gpioPort%s chain%d" % (dp, n),
                      "chain%d SelectSourcePin sysbus.gpioPort%s %d" % (n, dp, dn),
                      'mach set "ref"',
                      "connector Connect sysbus.gpioPort%s chain%d" % (ip, n),
                      "chain%d SelectDestinationPin sysbus.gpioPort%s %d" % (n, ip, in_)]
    # CAN to CAN (FDCAN1 on PB9 / PI9), the two boards alone on the bus.
    lines += ['emulation CreateCANHub "canbus"',
              'mach set "ref"', "connector Connect sysbus.fdcan1 canbus",
              'mach set "plc"', "connector Connect sysbus.fdcan1 canbus"]
    return lines


def eth_bridge_lines(bridge_port, peer_port):
    """The board under test's Ethernet on a Renode switch with a host process on
    the other side (nettcp.py), through udp_frame_bridge.cs: one UDP datagram per
    frame over 127.0.0.1, no TAP and no admin. Same path T3-11's Ethernet_IP uses;
    only the board under test ('plc') is wired -- the eth session runs there."""
    return ["include @%s" % BRIDGE_CS.as_posix(),
            'emulation CreateUdpFrameBridge "ethbr" %d %d' % (bridge_port, peer_port),
            'emulation CreateSwitch "ethsw"',
            "connector Connect ethbr ethsw",
            'mach set "plc"',
            "connector Connect sysbus.ethernet ethsw"]


def resc_lines(work, image, port, ref_port, bridge_port, peer_port):
    w = work.as_posix()
    bank1 = bytearray(b"\xFF" * BANK)
    bank1[:len(image)] = image
    (work / "bank1.bin").write_bytes(bank1)
    (work / "bank2.bin").write_bytes(b"\xFF" * BANK)
    (work / "sdcard.img").write_bytes(fat16_image())
    lines = ["logLevel 3"]   # errors only: the cache-maintenance warnings alone slow the run several times
    lines += machine_lines("plc", UID_WORDS, port, w, True)
    if ref_port:
        lines += machine_lines("ref", REF_UID_WORDS, ref_port, w, False) + wiring_lines()
    lines += eth_bridge_lines(bridge_port, peer_port)
    return lines + ["start"]


def answers(tcp, uid, end):
    """True once the firmware on tcp answers pt.id with uid. Asking rather than
    waiting for the banner: it may have gone out before anyone connected. The
    socket is closed again so PortTool can have it (the terminal takes one client)."""
    want = b"OK uid=" + uid.encode()
    while time.monotonic() < end:
        try:
            s = socket.create_connection(("127.0.0.1", tcp), timeout=1)
        except OSError:
            time.sleep(0.5)
            continue
        s.settimeout(0.3)
        buf, asked = b"", 0.0
        while time.monotonic() < end and want not in buf:
            if time.monotonic() - asked > 1.0:
                s.sendall(b"pt.id\r\n")
                asked = time.monotonic()
            try:
                buf += s.recv(4096)
            except socket.timeout:
                pass
        time.sleep(0.5)   # let a second answer, if one was asked for, drain away
        s.close()
        return want in buf
    return False


class Renode(object):
    """Renode running the fixture image; .port_name is what PortTool opens.
    With ref a second board runs the same image as the reference board, its DO
    wired to the first one's DI, on .ref_name."""

    def __init__(self, work, image, ref=False):
        self.work = work
        self.tcp = free_port()
        self.port_name = "tcp:127.0.0.1:%d" % self.tcp
        self.ref_tcp = free_port() if ref else 0
        self.ref_name = "tcp:127.0.0.1:%d" % self.ref_tcp if ref else ""
        # UDP ports for the Ethernet frame bridge (nettcp.py <-> udp_frame_bridge.cs).
        self.eth_bridge_port = free_port(socket.SOCK_DGRAM)
        self.eth_peer_port = free_port(socket.SOCK_DGRAM)
        (work / "run.resc").write_text("\n".join(
            resc_lines(work, image, self.tcp, self.ref_tcp, self.eth_bridge_port, self.eth_peer_port)) + "\n")
        self.console = (work / "console.txt").open("w", encoding="utf-8")
        # stdin stays open until Renode quits (see run.py). --console opens no port.
        self.p = subprocess.Popen([cfg.RENODE, "--disable-gui", "--console", "-e",
                                   "include @%s/run.resc" % work.as_posix()],
                                  cwd=str(Path(cfg.RENODE).parent), stdin=subprocess.PIPE,
                                  stdout=self.console, stderr=subprocess.STDOUT, text=True)

    def wait_up(self):
        end = time.monotonic() + RENODE_START_S
        if not answers(self.tcp, UID, end):
            return False
        return not self.ref_tcp or answers(self.ref_tcp, REF_UID, end)

    def close(self):
        try:
            self.p.stdin.write("q\n")
            self.p.stdin.flush()
            self.p.wait(timeout=15)
        except Exception:
            self.p.kill()
        self.console.close()


class Line(object):
    """The command port by hand, for the survey."""

    def __init__(self, tcp):
        self.s = socket.create_connection(("127.0.0.1", tcp), timeout=5)
        self.s.settimeout(0.2)

    def close(self):
        self.s.close()

    def send(self, cmd):
        self.s.sendall((cmd + "\r\n").encode())

    def drain(self, seconds):
        end, buf = time.monotonic() + seconds, ""
        while time.monotonic() < end:
            try:
                buf += self.s.recv(65536).decode("ascii", errors="replace")
            except socket.timeout:
                pass
        return buf

    def wait(self, pattern, limit):
        t0, buf = time.monotonic(), ""
        while time.monotonic() - t0 < limit:
            try:
                buf += self.s.recv(65536).decode("ascii", errors="replace")
            except socket.timeout:
                pass
            m = re.search(pattern, buf, re.M)
            if m:
                return time.monotonic() - t0, m.group(0).strip(), buf
        return time.monotonic() - t0, None, buf


def _run(name, limit):
    return ("pt.run " + name, r"^(OK|ERR) %s\b[^\r\n]*\r?\n" % re.escape(name.split()[0]), limit, None)


def _session(port, args, limit):
    return (("pt.start %s %s" % (port, args)).strip(), r"^!%s [^\r\n]*\r?\n|^ERR[^\r\n]*\r?\n" % port, limit, "pt.stop " + port)


# Every run target and every session the firmware lists in pt.caps.
SURVEY = [
    _run("reset.cause", 10), _run("rtc.read", 20), _run("rs485.pins", 20), _run("eth.link", 30),
    _run("vref", 20), _run("led.blink", 30), _run("lse", 60), _run("lse.freq", 60),
    _run("knx.edges", 30), _run("knx.hist", 30), _run("knx.pullup", 30),
    _run("sd.probe", 60), _run("sd.integrity", 90), _run("sd.speed", 90), _run("sd.ls", 30),
    _run("sdram.probe", 60), _run("sdram.sweep", 400), _run("sdram.crc", 120), _run("match ms=3000", 30),
    _session("din", "period=200", 15), _session("din", "mode=quad period=200", 15),
    _session("dout", "ch=1,2 duty=255", 15), _session("dout", "mode=quad cycles=5 period=100", 20),
    _session("relay", "ch=1,2 mode=hold on=1", 15),
    _session("relay", "ch=1 mode=cycle close=1000 open=1000 count=2", 20),
    _session("ain", "period=200", 20), _session("aout", "ch=1,2 mv=1000 period=500", 20),
    _session("temp", "ch=1,2 period=200", 20), _session("rs232", "period=500", 20),
    _session("rs485", "period=300", 20), _session("can", "mode=loopback period=300", 30),
    _session("can", "mode=normal period=300", 30), _session("knx", "period=500", 30),
    _session("usb", "mode=echo period=500", 30), _session("sd", "period=500", 60),
    _session("sdram", "period=1000", 60), _session("eth", "mode=echo period=500", 60),
]


def clock_ratio(line):
    """Firmware milliseconds per wall-clock second, from din frames over ten seconds."""
    line.send("pt.start din period=200")
    seen, buf, end = [], "", time.monotonic() + 10
    while time.monotonic() < end:
        buf += line.drain(0.2)
        ts = [int(x) for x in re.findall(r"^!din t=(\d+)", buf, re.M)]
        if ts and (not seen or ts[-1] != seen[-1][1]):
            seen.append((time.monotonic(), ts[-1]))
    line.send("pt.stop din")
    line.drain(1)
    if len(seen) < 2:
        return None
    return (seen[-1][1] - seen[0][1]) / 1000.0 / (seen[-1][0] - seen[0][0])


def survey(work, image):
    """Every command once. A command that leaves the firmware silent gets a fresh
    Renode, so one hang does not hide what comes after it. Not a verdict: this is
    how fixture_plan.json's steps were chosen, and how to choose them again."""
    Section("survey: every fixture command, in Renode")
    r = Renode(work, image)
    if not r.wait_up():
        Fail("the firmware did not answer pt.id; Renode's console is %s" % (work / "console.txt"))
        r.close()
        return 1
    line = Line(r.tcp)
    ratio = clock_ratio(line)
    print("  firmware clock: %s of wall-clock pace" % ("%.2fx" % ratio if ratio else "unreadable"))
    for cmd, pattern, limit, stop in SURVEY:
        line.drain(0.3)
        line.send(cmd)
        dt, got, raw = line.wait(pattern, limit)
        more = ""
        if stop:
            if got and not got.startswith("ERR"):
                more = "  (+%d frames in 3 s)" % len(re.findall(r"^!", line.drain(3.0), re.M))
            line.send(stop)
            line.wait(r"^(OK|ERR)[^\r\n]*\r?\n", 10)
        if got is None:
            tail = [x for x in raw.strip().splitlines() if x.strip()]
            print("  NO ANSWER  %-46s %5.1f s  last seen: %s" % (cmd, dt, tail[-1][:120] if tail else "(nothing)"))
            line.drain(0.3)
            line.send("pt.id")
            if line.wait(r"^OK uid=[^\r\n]*\r?\n", 10)[1] is None:
                print("             ^ the firmware stopped answering: Renode started afresh")
                line.close()
                r.close()
                r = Renode(work, image)
                if not r.wait_up():
                    Fail("Renode did not come back")
                    r.close()
                    return 1
                line = Line(r.tcp)
        else:
            print("  %s  %-46s %5.1f s  %s%s" % ("REFUSED  " if got.startswith("ERR") else "answered ",
                                                 cmd, dt, got[:200], more))
        sys.stdout.flush()
    line.close()
    r.close()
    return 0


# Time limits that only a real board's clock can meet: the main loop's longest
# gap between Ethernet passes (decision 254).
TIMING_KEYS = ("eth.wait_max_us",)


def is_timing(check):
    """A transfer-rate or loop-time limit (decision 255: *.rate_min, *.write_min,
    *.read_min, and TIMING_KEYS). Renode's emulated CPU and bridged network set
    no real speed, so T4-10 leaves these out; the rest of each step is judged by
    the plan's own checks."""
    spec = check.get("spec", "")
    return spec in TIMING_KEYS or spec.rsplit(".", 1)[-1] in ("rate_min", "write_min", "read_min")


def renode_plan(work, only=()):
    """The shipped station plan cut down to RENODE_STEPS, written into work.
    Checks are the plan's own, so a limit changed there is the limit judged here."""
    plan = json.loads(read_text(SHIPPED_PLAN))
    have = {s["id"] for s in plan["steps"]}
    gone = [i for i in RENODE_STEPS if i not in have]
    if gone:
        Fail("%s no longer has the step(s) %s -- update RENODE_STEPS" % (SHIPPED_PLAN.name, ", ".join(gone)))
        return None
    plan["name"] += " - the steps Renode can run (T4-10)"
    plan["steps"] = [dict(s, timeout_ms=RENODE_STEPS[s["id"]] or s.get("timeout_ms"),
                          checks=[c for c in s.get("checks", []) if not is_timing(c)])
                     for s in plan["steps"] if s["id"] in RENODE_STEPS and (not only or s["id"] in only)]
    out = work / "plan.json"
    out.write_text(json.dumps(plan, indent=1, ensure_ascii=False), encoding="utf-8")
    return out


def last_din(line, seconds):
    """The reference board's DI1..DI8 from its latest complete din frame
    (ch1..ch8), as {'1': '0', ...}; None if none arrived in the window. Only
    frames with all eight channels count, so a trailing half-read line (the
    newest recv can cut one mid-way) is never mistaken for an all-low reading."""
    last = None
    for f in line.drain(seconds).splitlines():
        if not f.startswith("!din"):
            continue
        chans = {k: v for k, v in re.findall(r"ch(\d)=(\d)", f)}
        if len(chans) == 8:
            last = chans
    return last


def chain_check(r):
    """Drive the two boards over their command ports and confirm the board under
    test's DO n reaches the reference DI n only when relay RY n is also closed
    (n = 1..6), DO7 / DO8 straight through: the DO -> relay -> reference DI chain
    gpio_and_gate.cs models (the other direction from the plan's din steps). This
    is a direct, fast proof the wiring is there -- the panel's dout.load and
    relay.cycle with the reference board are what judge it against the plan's
    limits; those limits are not duplicated here."""
    Section("the DO -> relay -> reference DI chain")
    plc, ref = Line(r.tcp), Line(r.ref_tcp)
    allch = "1,2,3,4,5,6,7,8"
    expect = lambda bits: {str(n): b for n, b in zip(range(1, 9), bits)}
    relays_on = "pt.start relay ch=1,2,3,4,5,6 mode=hold on=1"
    try:
        ref.send("pt.start din ch=%s period=100" % allch)
        plc.send(relays_on)
        plc.drain(0.5)
        plc.send("pt.start dout mode=hold ch=%s duty=%s" % (allch, ",".join("%d:255" % n for n in range(1, 9))))
        plc.drain(0.6)
        phases = [("relays closed, all DO high", expect("11111111"), last_din(ref, 1.5))]
        # Relays open, DO still high: DO1..6 gated off, DO7 / DO8 still through.
        plc.send("pt.stop relay")
        plc.drain(0.6)
        phases.append(("relays open,   all DO high", expect("00000011"), last_din(ref, 1.5)))
        # Relays closed again, every DO low: nothing reaches the reference DI.
        plc.send(relays_on)
        plc.drain(0.3)
        plc.send("pt.set dout duty=" + ",".join("%d:0" % n for n in range(1, 9)))
        plc.drain(0.6)
        phases.append(("relays closed, all DO low ", expect("00000000"), last_din(ref, 1.5)))
        # One DO (with its relay) at a time: only its own reference DI reads 1,
        # so a swapped or shorted wire would show.
        for n in (1, 4, 6, 7):
            plc.send("pt.set dout duty=" + ",".join("%d:%d" % (c, 255 if c == n else 0) for c in range(1, 9)))
            plc.drain(0.6)
            phases.append(("only DO%d high (+ its relay)" % n,
                           expect("".join("1" if c == n else "0" for c in range(1, 9))), last_din(ref, 1.5)))
        ok = True
        for name, want, got in phases:
            good = got == want
            ok = ok and good
            (Ok if good else Fail)("  %-26s %s" % (name, "reference DI as expected" if good
                                                   else "got %s, want %s" % (got, want)))
        return ok
    finally:
        plc.send("pt.stop dout")
        plc.drain(0.2)
        plc.send("pt.stop relay")
        plc.drain(0.2)
        ref.send("pt.stop din")
        ref.drain(0.2)
        plc.close()
        ref.close()


def run_plan(work, image, porttool, only=()):
    plan = renode_plan(work, only)
    if plan is None:
        return 2
    Section("Renode")
    r = Renode(work, image, ref=True)
    chain_ok = bool(only)   # the chain check runs for the whole case, not a subset
    peer = None
    try:
        if not r.wait_up():
            Fail("the firmware did not answer pt.id in %d s; Renode's console is %s"
                 % (RENODE_START_S, work / "console.txt"))
            return 1
        Ok("the fixture image is up twice: board under test on %s, reference board on %s" % (r.port_name, r.ref_name))
        # The host on the board's Ethernet: answers DHCP/ARP and relays PortTool's
        # TCP to the board's listener, so the eth-down/up/throughput steps run.
        peer = nettcp.EthPeer(r.eth_peer_port, r.eth_bridge_port, ETH_TCP_PORT)
        peer.start()

        Section("PortTool runs %s, the steps Renode can run" % SHIPPED_PLAN.name)
        report = work / "report.json"
        out, rc = run_capture([porttool, "run", plan, "--port", r.port_name, "--ref", r.ref_name, "--json", report])
        print(out.rstrip())
        for line in peer.log:
            print("  eth peer: %s" % line)
        if not only:
            chain_ok = chain_check(r)
    finally:
        if peer is not None:
            peer.close()
        r.close()

    Section("verdict")
    if not report.exists():
        Fail("PortTool wrote no report (exit %d)" % rc)
        return 1
    rep = json.loads(report.read_text(encoding="utf-8"))
    steps = rep.get("steps") or []
    bad = [s for s in steps if s.get("outcome") != "PASS"]
    for s in steps:
        (Ok if s.get("outcome") == "PASS" else Fail)("  %-18s %s %s" % (s.get("id"), s.get("outcome"), s.get("reason") or ""))
    if not only:
        (Ok if chain_ok else Fail)("  %-18s %s" % ("do-relay-di chain", "PASS" if chain_ok else "FAIL"))
    want = len([i for i in RENODE_STEPS if not only or i in only])
    if rc != 0 or bad or len(steps) != want or not chain_ok:
        Fail("FAIL - %d of %d steps did not pass (PortTool exit %d)%s; files in %s"
             % (len(bad), want, rc, "" if chain_ok else ", and the DO/relay/DI chain did not hold", work))
        return 1
    Ok("PASS - PortTool ran all %d steps against the fixture image in Renode, and the DO -> relay -> reference DI chain holds" % want)
    import os
    if not os.environ.get("PT_KEEP_WORK"):
        shutil.rmtree(str(work), ignore_errors=True)   # the card image alone is 64 MiB
    return 0


def serve(work, image, porttool, panel):
    """Renode stays up for a person: both boards (board under test and reference)
    with their whole wiring, the port name for porttool run, and with panel a
    PortTool panel that lists the board under test in its control-port menu. The
    reference port name is printed so it can be given to the panel (/api/ref) or
    driven by hand, which is how the DO -> relay -> reference DI chain is checked."""
    import os
    r = Renode(work, image, ref=True)
    child = None
    peer = None
    try:
        if not r.wait_up():
            Fail("the firmware did not answer pt.id; Renode's console is %s" % (work / "console.txt"))
            return 1
        # So a person's panel can run the eth steps too (DHCP + TCP relay).
        peer = nettcp.EthPeer(r.eth_peer_port, r.eth_bridge_port, ETH_TCP_PORT)
        peer.start()
        addr = r.port_name.split(":", 1)[1]
        print("The fixture image is running in Renode twice (UID %s)." % UID)
        print("  board under test:  %s" % r.port_name)
        print("  reference board:   %s  (UID %s)" % (r.ref_name, REF_UID))
        print("  plan run:  %s run <plan> --port %s --ref %s" % (porttool.name, r.port_name, r.ref_name))
        if panel:
            # A test instance (decision 214): it stands beside a person's running
            # PortTool without joining the single-instance lock, opens only sim and
            # tcp boards, and keeps its state in its own data directory so this
            # session's stations.json etc. never mix with a bench's. The panel is
            # not hidden - its console goes to a log whose path is printed, with
            # the start (time, pid) and, on stop, the end.
            data_dir = work / "panel-data"
            data_dir.mkdir(exist_ok=True)
            log_path = work / "panel.log"
            log_fh = open(log_path, "w")
            child = subprocess.Popen([str(porttool), "--test-instance", "--data-dir", str(data_dir)],
                                     cwd=str(work),
                                     env=dict(os.environ, PORTTOOL_TCP_BOARD=addr),
                                     stdout=log_fh, stderr=subprocess.STDOUT, text=True)
            print("  panel:     started  %s  pid %d  log %s" % (time.strftime("%H:%M:%S"), child.pid, log_path))
            print("             data dir %s" % data_dir)
            # A test instance never collides with a running PortTool; an early
            # exit here means a real startup failure, so point at the log.
            time.sleep(1.0)
            if child.poll() is not None:
                child = None
                print("  panel:     the fixture panel did not start. See %s" % log_path)
                Fail("could not start the fixture panel; see %s" % log_path)
                return 1
            print("             in the wiring registration pick the control port")
            print("             \"Fixture firmware in Renode (%s)\"" % addr)
        else:
            print("  panel:     start PortTool with PORTTOOL_TCP_BOARD=%s set; the control-port" % addr)
            print("             menu then lists the board (or pass --panel here)")
        print("Ctrl+C stops it.")
        sys.stdout.flush()
        while r.p.poll() is None:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        if child is not None:
            print("  panel:     stopping %s  pid %d" % (time.strftime("%H:%M:%S"), child.pid))
            child.terminate()
        if peer is not None:
            peer.close()
        r.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--survey", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--panel", action="store_true", help="with --serve: also start a PortTool panel on it")
    ap.add_argument("--only", default="", help="comma-separated step ids: run just these (not the case)")
    args = ap.parse_args()

    renode = getattr(cfg, "RENODE", "")
    porttool_repo = Path(getattr(cfg, "PORTTOOL_REPO", ""))
    fixture = porttool_repo / "Output" / "fixture"
    image = fixture / "OpenPLC_BootLoader.bin"
    porttool = porttool_repo / "Output" / "bin" / platform_dir() / ("PortTool" + EXE)
    missing = [
        (not renode or not Path(renode).exists(), "Renode not found. Set $RENODE in config/machine.py"),
        (not image.exists(), "no fixture image at %s -- run start.sh fixture in $PORTTOOL" % image),
        (not porttool.exists(), "no PortTool at %s -- run start.sh tool in $PORTTOOL" % porttool),
    ]
    if any(bad for bad, _ in missing):
        for bad, why in missing:
            if bad:
                Fail(why)
        return 2
    # The image must be the source's: a stale one would be judged in its place.
    src = re.search(r'#define\s+PORTTOOL_VERSION\s+"([^"]+)"',
                    read_text(Path(cfg.BOOT_REPO) / "TestCase" / "porttool" / "porttool.c"))
    built = read_text(fixture / "VERSION").strip() if (fixture / "VERSION").exists() else ""
    if not src or src.group(1) != built:
        Fail("the fixture image is %s, $BOOT's source is %s -- run start.sh fixture in $PORTTOOL"
             % (built or "unversioned", src.group(1) if src else "unreadable"))
        return 2

    # Unique per run: other Renode runs may be going on at the same time.
    work = Path(tempfile.mkdtemp(prefix="renode_t4-10_", dir=str(get_scratch_dir())))
    data = image.read_bytes()
    if args.survey or args.serve:
        try:
            return survey(work, data) if args.survey else serve(work, data, porttool, args.panel)
        finally:
            shutil.rmtree(str(work), ignore_errors=True)
    return run_plan(work, data, porttool, tuple(x for x in args.only.split(",") if x))


if __name__ == "__main__":
    sys.exit(main())
