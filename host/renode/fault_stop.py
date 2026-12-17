"""A fault stops the board, and a watchdog reset does not restart the sketch, in Renode. Case T1-41.

    python fault_stop.py [--only bootloader,fixture,sketch,watchdog]

Decision 208: every image stops on a fault the way a PLC does. Four runs:

  bootloader  the real bootloader alone (upload mode: no application); a fault in it
  fixture     the fixture image with every DO and relay switched on; a fault in it
  sketch      bootloader + onboard/fault_record/FaultRecord (every output on); a fault in the sketch
  watchdog    the same flash, but the reset is reported as an IWDG reset

The fault is an undefined instruction: the program counter is put on erased
flash (0x08100000 reads 0xFFFF). Renode does not fault on an unmapped address,
so the BusFault the board case T3-26 uses cannot be raised here.

After the fault each run must show: the last-fault record in SRAM4 (UsageFault,
that address); the [sys][FAULT] line in the boot log; DO1-8, AO VIN and RY1-6
push-pull outputs driven low (they were high before in the fixture and sketch
runs) and KNX_TX driven high, its bus idle level; LED3 on a minority of the time and off the rest; the core inside
fault_stop(); and no second pass through the reset handler. The watchdog run
must show the bootloader's three lines, the Watchdog record and the sketch's
setup() never entered.

Criteria and what this cannot see: $PROD/docs/modules/M1-firmware-upgrade.md, T1-41.
Exit 0 = pass, 1 = fail, 2 = prerequisites missing.
"""

import argparse
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "tools"))
from build_image import build_copy  # noqa: E402
from common import EXE, Fail, Ok, Section, cfg, get_iap_tool, get_scratch_dir, read_text, run_capture  # noqa: E402
from run import (FQBN, PLATFORM, TIM6_SCALE_HOOK, boot_log_commands,  # noqa: E402
                 boot_log_text, flash_banks, symbols)

GPIO_BASE = {c: 0x58020000 + 0x400 * i for i, c in enumerate("ABCDEFGHI")}
MODER, ODR = 0x00, 0x14
FAULT_SLOT = 0x38000018            # SRAM4 handoff bytes 24..31 ($BOOT IAPServer/boot_fault.h)
KIND_USAGE, KIND_WATCHDOG = 4, 5
ERASED = 0x08100000                # bank 2, sector 0: erased in every layout used here
RSR_PORRSTF, RSR_IWDG1RSTF = 1 << 23, 1 << 26
LED3 = ("E", 2)
LED_SAMPLES, LED_STEP_MS = 50, 100
BANK = 1 << 20
RENODE_TIMEOUT = 900
# Virtual seconds before the fault. The TIM6 tick is scaled (run.TIM6_SCALE_HOOK)
# so the 2 s start window is its real length, not 6 s; at 10 MIPS the signature
# check still takes several seconds of its own (CPU-bound, the scaling does not
# touch it), which is why the sketch and watchdog runs keep a margin.
BOOT_S = {"bootloader": 8, "fixture": 4, "sketch": 26, "watchdog": 14}


# R1-39, not the table: every output low, KNX_TX high (its bus idle level).
KNX_TX = ("B", 14)


def stop_pins():
    """(name, port letter, pin, level) from k_off[] in fault_stop.c: what a fault
    must put at its safe level. The level is the one R1-39 asks for; a table
    row that says otherwise is reported by main() before any run."""
    src = read_text(Path(cfg.BOOT_REPO) / "IAPServer" / "fault_stop.c")
    return [(m.group(4).strip(), m.group(1), int(m.group(2)), int(m.group(3)))
            for m in re.finditer(r"\{\s*GPIO([A-I]),\s*(\d+)U,\s*([01])U\s*\},\s*/\*\s*(.+?)\s*\*/", src)]


def safe_level(port, pin):
    return 1 if (port, pin) == KNX_TX else 0


def read_lines(tag, addrs):
    return ['echo "%s"' % tag] + ["sysbus ReadDoubleWord 0x%08X" % a for a in addrs]


def values(out, tag, n):
    """The n words read after the marker tag, or None."""
    m = re.search(r"(?m)^%s\s*$" % re.escape(tag), out)
    if not m:
        return None
    got = re.findall(r"(?m)^\s*(0x[0-9A-Fa-f]{1,8})\s*$", out[m.end():])
    return [int(v, 16) for v in got[:n]] if len(got) >= n else None


def uart_line(text):
    return ["sysbus.uart4 WriteChar 0x%02X" % b for b in (text + "\r\n").encode()]


def run_for(ms):
    return 'emulation RunFor "00:00:%02d.%03d"' % (ms // 1000, ms % 1000)


def run_renode(work, kind, ports, reset_handler, app_setup):
    w = work.as_posix()
    regs = [GPIO_BASE[p] + off for p in ports for off in (MODER, ODR)]
    lines = [
        "logLevel 3",
        'mach create "plc"',
        "machine LoadPlatformDescription @%s" % PLATFORM.as_posix(),
        "sysbus WriteDoubleWord 0x1FF1E800 0",
        "sysbus WriteDoubleWord 0x1FF1E804 0",
        "sysbus WriteDoubleWord 0x1FF1E808 0",
        "sysbus LoadBinary @%s/bank1.bin 0x08000000" % w,
        "sysbus LoadBinary @%s/bank2.bin 0x08100000" % w,
        "cpu VectorTableOffset 0x08000000",
        "cpu PerformanceInMips 10",   # wall-clock pace instead of a seventh of it
        TIM6_SCALE_HOOK,
        'cpu AddHook 0x%08X "self.ErrorLog(\'HIT reset\')"' % reset_handler,
    ]
    if app_setup:
        lines.append('cpu AddHook 0x%08X "self.ErrorLog(\'HIT setup\')"' % app_setup)
        # The card-detect pin reads "present" in Renode; without a card the
        # SDMMC model never answers and a sketch that mounts it hangs (run.py).
        lines.append("machine SdCardFromFile @%s/sd.img sysbus.sdmmc 0x400000 false" % w)
    if kind == "watchdog":
        # Renode reports power-on in RCC_RSR after every reset (boot_entry.py):
        # what the bootloader latches reads as an independent-watchdog reset.
        lines.append('sysbus SetHookAfterPeripheralRead sysbus.rcc "if offset == 0xD0: value = (value & ~0x%X) | 0x%X"'
                     % (RSR_PORRSTF, RSR_IWDG1RSTF))
    lines.append(run_for(BOOT_S[kind] * 1000))
    if kind == "fixture":
        lines += uart_line("pt.start dout ch=1,2,3,4,5,6,7,8 mode=hold duty=255") + [run_for(1000)]
        lines += uart_line("pt.start relay ch=1,2,3,4,5,6 mode=hold on=1") + [run_for(1000)]
    lines += read_lines("BEFORE", regs + [FAULT_SLOT, FAULT_SLOT + 4])
    if kind != "watchdog":
        lines += ["sysbus.cpu PC 0x%08X" % ERASED, run_for(500)]
        lines += read_lines("AFTER", regs + [FAULT_SLOT, FAULT_SLOT + 4])
        for i in range(LED_SAMPLES):
            lines += [run_for(LED_STEP_MS)] + read_lines("LED%02d" % i, [GPIO_BASE[LED3[0]] + ODR])
    lines += ['echo "END PC"', "sysbus.cpu PC"] + boot_log_commands() + ["q"]
    (work / "run.resc").write_text("\n".join(lines) + "\n")
    # stdin stays open until Renode quits (see run.py). --console opens no port.
    p = subprocess.Popen([cfg.RENODE, "--disable-gui", "--console", "-e", "include @%s/run.resc" % w],
                         cwd=str(Path(cfg.RENODE).parent), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace")
    # A failing command in the script leaves Renode at its prompt for good.
    timer = threading.Timer(RENODE_TIMEOUT, p.kill)
    timer.start()
    out = p.stdout.read()
    p.wait()
    timer.cancel()
    out = re.sub(r"\x1b\[[0-9;]*m", "", out)
    (work / "console.txt").write_text(out, encoding="utf-8")
    log = boot_log_text(out)
    (work / "bootlog.txt").write_text(log, encoding="utf-8")
    return out, log


def pin_state(words, ports, port, pin):
    """(mode, level) of one pin from the words read for ports."""
    i = ports.index(port) * 2
    return (words[i] >> (2 * pin)) & 3, (words[i + 1] >> pin) & 1


def judge_fault(kind, out, log, pins, ports, stop_addr):
    """[(what, ok)] for a run that was made to fault."""
    n = len(ports) * 2 + 2
    before, after = values(out, "BEFORE", n), values(out, "AFTER", n)
    if before is None or after is None:
        return [("Renode ran the whole script (see console.txt)", False)]
    checks = []
    if kind in ("fixture", "sketch"):
        on = [name for name, port, pin, _ in pins
              if name.startswith(("DO", "RY")) and pin_state(before, ports, port, pin) == (1, 1)]
        checks.append(("before the fault DO1-8 and RY1-6 are on (%d of 14)" % len(on), len(on) == 14))
    checks.append(("no fault on record before it", before[-1] >> 24 != 0xFA))
    off = [name for name, port, pin, _ in pins if pin_state(after, ports, port, pin) != (1, safe_level(port, pin))]
    checks.append(("all %d outputs are push-pull at their safe level after it (low; KNX_TX high)%s"
                   % (len(pins), "" if not off else " (not: %s)" % ", ".join(off)), not off))
    pc, meta = after[-2], after[-1]
    # The stacked PC is the undefined instruction's or the one after it.
    checks.append(("last-fault record: UsageFault on the erased flash (pc=0x%08X meta=0x%08X)" % (pc, meta),
                   meta >> 24 == 0xFA and (meta >> 8) & 0xFF == KIND_USAGE and ERASED <= pc < ERASED + 8))
    line = re.search(r"\[sys\]\[FAULT\] UsageFault pc=0x%08x .*" % pc, log)
    checks.append(("boot log: %s" % (line.group(0)[:70] if line else "no [sys][FAULT] UsageFault line"), bool(line)))
    lit = []
    for i in range(LED_SAMPLES):
        v = values(out, "LED%02d" % i, 1)
        if v is not None:
            lit.append((v[0] >> LED3[1]) & 1)
    checks.append(("LED3 blinks the fault pattern: lit in %d of %d samples" % (sum(lit), len(lit)),
                   len(lit) == LED_SAMPLES and 0 < sum(lit) < len(lit) / 2))
    end = re.search(r"END PC\s+(0x[0-9A-Fa-f]+)", out)
    end_pc = int(end.group(1), 16) if end else 0
    checks.append(("the core is inside fault_stop() (pc=0x%08X)" % end_pc, stop_addr <= end_pc < stop_addr + 0x200))
    resets = out.count("HIT reset")
    checks.append(("no reset after the fault (reset handler entered %d time(s))" % resets, resets == 1))
    return checks


def judge_watchdog(out, log, ports):
    n = len(ports) * 2 + 2
    before = values(out, "BEFORE", n)
    if before is None:
        return [("Renode ran the whole script (see console.txt)", False)]
    pc, meta = before[-2], before[-1]
    end = re.search(r"END PC\s+(0x[0-9A-Fa-f]+)", out)
    end_pc = int(end.group(1), 16) if end else 0
    return [
        ("the bootloader saw the watchdog reset", "Reset cause: IWDG" in log),
        ("and says the application is not restarted", "Watchdog reset: the application is not restarted" in log),
        ("it stays in upload mode for that reason", "UPLOAD Mod ... (watchdog reset)" in log),
        ("no APP Mod line", "APP Mod" not in log),
        ("last-fault record: Watchdog, pc 0 (pc=0x%08X meta=0x%08X)" % (pc, meta),
         meta >> 24 == 0xFA and (meta >> 8) & 0xFF == KIND_WATCHDOG and pc == 0),
        ("the sketch's setup() was never entered", "HIT setup" not in out),
        ("the core is still in the bootloader (pc=0x%08X)" % end_pc, 0x08000000 <= end_pc < 0x08020000),
    ]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", default="", help="comma-separated runs: bootloader, fixture, sketch, watchdog")
    args = ap.parse_args()
    runs = [r for r in ("bootloader", "fixture", "sketch", "watchdog") if not args.only or r in args.only.split(",")]

    renode = getattr(cfg, "RENODE", "")
    arduino_cli = getattr(cfg, "ARDUINO_CLI", "")
    cli_config = getattr(cfg, "ARDUINO_CLI_CONFIG", "")
    tools = Path(cfg.A15) / "packages" / "OpenPLC_Alpha" / "tools"
    nm = sorted(tools.glob("xpack-arm-none-eabi-gcc/*/bin/arm-none-eabi-nm" + EXE))
    sketch = Path(cfg.TEST_REPO) / "onboard" / "fault_record" / "FaultRecord"
    fixture = Path(getattr(cfg, "PORTTOOL_REPO", "")) / "Output" / "fixture"
    need_fixture = "fixture" in runs
    missing = [
        (not renode or not Path(renode).exists(), "Renode not found. Set $RENODE in config/machine.py"),
        (not arduino_cli or not Path(arduino_cli).exists(), "arduino-cli not found. Set $ARDUINO_CLI in config/machine.py"),
        (not cli_config or not Path(cli_config).exists(), "arduino-cli config not found at %s" % cli_config),
        (not nm, "arm-none-eabi-nm not found under %s" % tools),
        (need_fixture and not (fixture / "OpenPLC_BootLoader.bin").exists(),
         "no fixture image in %s -- run start.sh fixture in $PORTTOOL" % fixture),
    ]
    if any(bad for bad, _ in missing):
        for bad, why in missing:
            if bad:
                Fail(why)
        return 2
    if need_fixture:
        # The image must be the source's: a stale one would be judged in its place.
        src = re.search(r'#define\s+PORTTOOL_VERSION\s+"([^"]+)"',
                        read_text(Path(cfg.BOOT_REPO) / "TestCase" / "porttool" / "porttool.c"))
        built = read_text(fixture / "VERSION").strip() if (fixture / "VERSION").exists() else ""
        if not src or src.group(1) != built:
            Fail("the fixture image is %s, $BOOT's source is %s -- run start.sh fixture in $PORTTOOL"
                 % (built or "unversioned", src.group(1) if src else "unreadable"))
            return 2
    pins = stop_pins()
    if len(pins) != 17:
        Fail("expected 17 pins in fault_stop.c k_off[], parsed %d" % len(pins))
        return 2
    wrong = ["%s P%s%d: %d, want %d" % (name, port, pin, level, safe_level(port, pin))
             for name, port, pin, level in pins if level != safe_level(port, pin)]
    if wrong:
        Fail("fault_stop.c k_off[] has the wrong safe level: %s" % "; ".join(wrong))
        return 1
    ports = sorted({port for _, port, _, _ in pins} | {LED3[0]})

    # Unique per run: other Renode runs may be going on at the same time.
    root = Path(tempfile.mkdtemp(prefix="renode_t1-41_", dir=str(get_scratch_dir())))
    boot_bin = boot_sym = None
    if set(runs) - {"fixture"}:
        boot_bin = build_copy(root / "boot")
        if boot_bin is None:
            Fail("FAIL - the bootloader does not build; files in %s" % root)
            return 1
        boot_sym = symbols(nm[-1], boot_bin.with_suffix(".elf"))
    app_bin = app_sym = None
    if set(runs) & {"sketch", "watchdog"}:
        Section("Build: %s" % sketch.name)
        build = root / "app"
        out, rc = run_capture([arduino_cli, "compile", "--config-file", cli_config, "--fqbn", FQBN,
                               "--build-path", build, sketch])
        if rc != 0:
            Fail("FAIL - %s does not compile:\n%s" % (sketch.name, out[-2000:]))
            return 1
        app_bin = build / (sketch.name + ".ino.bin")
        app_sym = symbols(nm[-1], build / (sketch.name + ".ino.elf"))

    failed = False
    for kind in runs:
        Section("Renode: %s" % kind)
        work = root / kind
        work.mkdir()
        if kind in ("sketch", "watchdog"):
            flash_banks(boot_bin, app_bin, get_iap_tool(), work)
            (work / "sd.img").write_bytes(bytes(4 << 20))
            sym, stop_addr = boot_sym, app_sym["fault_stop"]
        else:
            image = boot_bin.read_bytes() if kind == "bootloader" else (fixture / "OpenPLC_BootLoader.bin").read_bytes()
            bank1 = bytearray(b"\xFF" * BANK)
            bank1[:len(image)] = image
            (work / "bank1.bin").write_bytes(bank1)
            (work / "bank2.bin").write_bytes(b"\xFF" * BANK)
            sym = boot_sym if kind == "bootloader" else symbols(nm[-1], fixture / "OpenPLC_BootLoader.elf")
            stop_addr = sym["fault_stop"]
        out, log = run_renode(work, kind, ports, sym["Reset_Handler"],
                              app_sym["setup"] if kind in ("sketch", "watchdog") else 0)
        checks = judge_watchdog(out, log, ports) if kind == "watchdog" \
            else judge_fault(kind, out, log, pins, ports, stop_addr)
        for name, ok in checks:
            (Ok if ok else Fail)("  %s %s" % ("ok  " if ok else "FAIL", name))
            failed |= not ok

    Section("result")
    if failed:
        Fail("FAIL - Renode output in %s" % root)
        return 1
    Ok("PASS - a fault stops every image with its outputs off, and a watchdog reset does not restart the sketch")
    return 0


if __name__ == "__main__":
    sys.exit(main())
