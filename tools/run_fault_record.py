"""T3-26 on the real board (requirements R3-22, R1-46) -- a fault stops the board, the record survives RESET.

    python tools/run_fault_record.py [--key <owner.pem>]

Decision 208: a fault does not restart anything. Uploads
onboard/fault_record/FaultRecord over USB CDC; the sketch switches DO1..DO8 and
RY1..RY6 on. 'F' then makes it write to an unmapped address (BusFault).
Checked over SWD, without halting the core:

  stopped   no new boot-log line for STOP_S seconds (nothing reset)
  outputs   DO1..DO8 and RY1..RY6 are push-pull outputs driven low
  LED3      PE2 is an output and toggles, lit a minority of the time
  record    SRAM4 handoff bytes 24..31 hold BusFault and a PC in flash

Then RESET over the ST-Link (the NRST line, like the button): the sketch runs
again, and USB port 1 opened the plain way must show the [sys][FAULT] line
followed by this boot's [sys][BL] lines.

Exit 0 = pass, 1 = fail, 2 = setup problem.
"""

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (cfg, Section, Ok, Fail, BoardLog, find_board_log_ports,  # noqa: E402
                    boot_log_next, get_iap_tool, get_programmer_cli, get_scratch_dir,
                    read_boot_log_swd, run_capture, press_reset)
from reset_board_to_factory_state import read_words  # noqa: E402

FQBN = "OpenPLC_Alpha:stm32:OPEN-PLC:pnum=PLC_H743,usb=CDCgen"
NAME = "FaultRecord"
STOP_S = 6

GPIO = {c: 0x58020000 + 0x400 * i for i, c in enumerate("ABCDEFGHI")}
# DO1..DO8 then RY1..RY6 ($BOOT IAPServer/fault_stop.c, $HW GPIO assignment).
OUTPUTS = [("DO1", "B", 13), ("DO2", "B", 0), ("DO3", "H", 15), ("DO4", "E", 4),
           ("DO5", "A", 8), ("DO6", "A", 9), ("DO7", "I", 7), ("DO8", "E", 5),
           ("RY1", "I", 8), ("RY2", "I", 10), ("RY3", "I", 11), ("RY4", "G", 7),
           ("RY5", "G", 3), ("RY6", "D", 3)]
FAULT_SLOT = 0x38000018          # SRAM4 handoff bytes 24..31
KIND_BUS = 3


def gpio(cli, port):
    """(MODER, ODR) of one GPIO port, or None."""
    w = read_words(cli, GPIO[port], 0x18)
    return (w[0], w[5]) if w and len(w) >= 6 else None


def check_stopped(cli, mark):
    ok = True
    Section("stopped, not reset")
    time.sleep(STOP_S)
    new = read_boot_log_swd(cli, since=mark) or []
    boots = [t for _, t in new if "Checking Starting Mod" in t]
    faults = [t for _, t in new if "[sys][FAULT]" in t]
    for _, t in new:
        print("  " + t)
    if boots:
        Fail("the board started again after the fault: %d boot(s) in %d s" % (len(boots), STOP_S))
        ok = False
    else:
        Ok("no boot in %d s after the fault" % STOP_S)
    if faults:
        Ok("boot log: " + faults[0])
    else:
        Fail("no [sys][FAULT] line in the boot log")
        ok = False

    Section("outputs off")
    regs = {p: gpio(cli, p) for p in "ABDEGHI"}
    for name, port, pin in OUTPUTS:
        r = regs[port]
        if r is None:
            Fail("%s: GPIO%s unreadable" % (name, port))
            ok = False
            continue
        mode, level = (r[0] >> (2 * pin)) & 3, (r[1] >> pin) & 1
        if mode == 1 and level == 0:
            Ok("%s (P%s%d) output, low" % (name, port, pin))
        else:
            Fail("%s (P%s%d) mode=%d level=%d, want output low" % (name, port, pin, mode, level))
            ok = False

    Section("LED3 fault blink")
    lit = samples = 0
    end = time.monotonic() + 6
    while time.monotonic() < end:
        r = gpio(cli, "E")
        if r and (r[0] >> 4) & 3 == 1:
            samples += 1
            lit += (r[1] >> 2) & 1
    if samples and 0 < lit < samples / 2:
        Ok("LED3 lit in %d of %d samples (on about 0.2 s of every 2 s)" % (lit, samples))
    else:
        Fail("LED3 lit in %d of %d samples: not the fault blink" % (lit, samples))
        ok = False

    Section("last-fault record")
    w = read_words(cli, FAULT_SLOT, 8)
    if not w or len(w) < 2:
        Fail("SRAM4 handoff bytes 24..31 unreadable")
        return False
    pc, meta = w[0], w[1]
    print("  pc=0x%08X meta=0x%08X" % (pc, meta))
    if meta >> 24 == 0xFA and (meta >> 8) & 0xFF == KIND_BUS and 0x08020000 <= pc < 0x081E0000:
        Ok("BusFault at 0x%08X, in the application" % pc)
    else:
        Fail("record is not a BusFault with a PC in the application")
        ok = False
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cdc", default=getattr(cfg, "CDC_PORT", ""))
    ap.add_argument("--key", default="")
    args = ap.parse_args()
    cli = get_programmer_cli()

    sketch = Path(cfg.TEST_REPO) / "onboard" / "fault_record" / NAME
    build = get_scratch_dir() / ("t3_26_" + NAME)
    Section("build")
    out, rc = run_capture([cfg.ARDUINO_CLI, "compile", "--config-file",
                           cfg.ARDUINO_CLI_CONFIG, "--fqbn", FQBN,
                           "--build-path", build, sketch])
    if rc:
        print("\n".join(out.splitlines()[-5:]))
        Fail("compile failed")
        return 2

    Section("upload")
    argv = [get_iap_tool(), "cdc", str(build / (NAME + ".ino.bin")), args.cdc]
    if args.key:
        argv.append("--key=%s" % args.key)
    out, rc = run_capture(argv)
    if rc:
        print("\n".join(out.splitlines()[-8:]))
        Fail("upload failed (a newer app on the board is refused by the version gate)")
        return 2

    Section("fault")
    import serial
    # The port goes away and comes back as the bootloader hands over to the
    # sketch: a port opened during that is dead, so retry until 'F' is written.
    time.sleep(3.0)
    sent = False
    mark = None
    end = time.monotonic() + 30
    while not sent and time.monotonic() < end:
        hits = find_board_log_ports()
        if hits:
            try:
                port = serial.Serial(hits[0], 115200, timeout=0.2)
                time.sleep(2.0)   # the sketch has switched every output on
                mark = boot_log_next(read_boot_log_swd(cli) or [])
                port.write(b"F")
                sent = True
                time.sleep(0.5)
                port.close()
            except Exception:
                pass
        if not sent:
            time.sleep(0.5)
    if not sent:
        Fail("could not send 'F' on board USB port 1 after the upload")
        return 2

    ok = check_stopped(cli, mark)

    Section("RESET, then the record on USB port 1")
    if not press_reset(cli):
        Fail("RESET over the ST-Link did not restart the board")
        return 1
    log = BoardLog(sys_only=True)
    fault = after = None
    for ln in log.lines(20, until=re.compile(r"\[sys\]\[BL\].*(APP|UPLOAD) Mod")):
        print("  " + ln)
        if fault is None and "[sys][FAULT]" in ln:
            fault = ln
        elif fault is not None and "[sys][BL]" in ln:
            after = ln
    log.close()
    if fault is None:
        Fail("no [sys][FAULT] line on USB port 1 after RESET")
        ok = False
    elif after is None:
        Fail("[sys][FAULT] came out, but not this boot's [sys][BL] lines after it")
        ok = False
    else:
        Ok("fault record survived RESET: " + fault)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
