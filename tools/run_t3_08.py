"""T3-08 on the real board (requirements R3-11, R1-46) -- a watchdog reset stops the board in upload mode.

    python tools/run_t3_08.py [--key <owner.pem>]

Decision 208: after a watchdog reset the bootloader does not start the sketch
again. Uploads onboard/reset_cause/T3_08_Watchdog over USB CDC; the sketch
prints why it started on RS232 (C05/C06) and stops feeding the IWDG after 3 s.
Checked:

  stopped   after "WDT not feeding", the sketch does not print again for
            QUIET_S seconds (it was not restarted)
  boot log  read over SWD: "Reset cause: IWDG" and the bootloader's
            "Watchdog reset: the application is not restarted" line
  record    SRAM4 handoff bytes 24..31 hold a Watchdog stop with PC 0

Then RESET over the ST-Link (the NRST line, like the button): the sketch must
start again and print "WDT cause=PIN". It stops feeding again after that and
the board stops again -- which is where this leaves it.

Exit 0 = pass, 1 = fail, 2 = setup problem.
"""

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (cfg, Section, Ok, Fail, boot_log_next, get_iap_tool,  # noqa: E402
                    get_programmer_cli, get_scratch_dir, open_rs232_ports,
                    read_boot_log_swd, read_log_ports, run_capture, press_reset)
from reset_board_to_factory_state import read_words  # noqa: E402

FQBN = "OpenPLC_Alpha:stm32:OPEN-PLC:pnum=PLC_H743,usb=CDCgen"
NAME = "T3_08_Watchdog"
QUIET_S = 10
FAULT_SLOT = 0x38000018          # SRAM4 handoff bytes 24..31
KIND_WATCHDOG = 5


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cdc", default=getattr(cfg, "CDC_PORT", ""))
    ap.add_argument("--port", default=getattr(cfg, "RS232_PORT", ""),
                    help="RS232 adapter port (C05/C06), where the sketch prints")
    ap.add_argument("--key", default="")
    args = ap.parse_args()
    cli = get_programmer_cli()
    ok = True

    sketch = Path(cfg.TEST_REPO) / "onboard" / "reset_cause" / NAME
    build = get_scratch_dir() / ("t3_08_" + NAME)
    Section("build")
    out, rc = run_capture([cfg.ARDUINO_CLI, "compile", "--config-file",
                           cfg.ARDUINO_CLI_CONFIG, "--fqbn", FQBN,
                           "--build-path", build, sketch])
    if rc:
        print("\n".join(out.splitlines()[-5:]))
        Fail("compile failed")
        return 2

    ports = open_rs232_ports([args.port])
    if not ports:
        return 2
    Section("upload")
    argv = [get_iap_tool(), "cdc", str(build / (NAME + ".ino.bin")), args.cdc]
    if args.key:
        argv.append("--key=%s" % args.key)
    out, rc = run_capture(argv)
    if rc:
        print("\n".join(out.splitlines()[-8:]))
        Fail("upload failed")
        return 2
    mark = boot_log_next(read_boot_log_swd(cli) or [])

    Section("the sketch stops feeding")
    log = "".join(read_log_ports(ports, 20, until=r"WDT not feeding").values())
    for line in log.splitlines():
        if re.search(r"WDT cause", line):
            print("    | " + line.strip())
    if "WDT not feeding" not in log:
        Fail("never saw the sketch stop feeding")
        return 1

    Section("after the watchdog reset: not restarted")
    # read_log_ports() closes what it read: every window opens the port again.
    ports = open_rs232_ports([args.port])
    if not ports:
        return 2
    later = "".join(read_log_ports(ports, QUIET_S).values())
    if "WDT cause" in later:
        Fail("the sketch started again after the watchdog reset: "
             + later.split("WDT cause", 1)[1].splitlines()[0])
        ok = False
    else:
        Ok("the sketch did not start again in %d s" % QUIET_S)

    new = [t for _, t in (read_boot_log_swd(cli, since=mark) or [])]
    for t in new:
        if re.search(r"Reset cause|Watchdog|UPLOAD|APP Mod", t):
            print("  " + t)
    if any("Reset cause: IWDG" in t for t in new):
        Ok("the bootloader saw the IWDG reset")
    else:
        Fail("no 'Reset cause: IWDG' in the boot log")
        ok = False
    if any("Watchdog reset: the application is not restarted" in t for t in new):
        Ok("and kept the application stopped")
    else:
        Fail("no 'Watchdog reset: the application is not restarted' line")
        ok = False
    wdg = [i for i, t in enumerate(new) if "Reset cause: IWDG" in t]
    if wdg and any("APP Mod" in t for t in new[wdg[-1]:]):
        Fail("the bootloader logged APP Mod after the watchdog reset")
        ok = False

    w = read_words(cli, FAULT_SLOT, 8)
    if w and len(w) >= 2:
        pc, meta = w[0], w[1]
        print("  record pc=0x%08X meta=0x%08X" % (pc, meta))
        if meta >> 24 == 0xFA and (meta >> 8) & 0xFF == KIND_WATCHDOG and pc == 0:
            Ok("last fault stop recorded as Watchdog")
        else:
            Fail("the last-fault record is not a Watchdog stop")
            ok = False
    else:
        Fail("SRAM4 handoff bytes 24..31 unreadable")
        ok = False

    Section("RESET runs the sketch again")
    ports = open_rs232_ports([args.port])   # open before RESET: the sketch prints within 3 s
    if not ports:
        return 2
    if not press_reset(cli):
        Fail("RESET over the ST-Link did not restart the board")
        return 1
    again = "".join(read_log_ports(ports, 15, until=r"WDT cause=\w+").values())
    m = re.search(r"WDT cause=(\w+)", again)
    if m:
        print("    | " + m.group(0))
    if m and m.group(1) == "PIN":
        Ok("the sketch started after RESET and read PIN")
    else:
        Fail("the sketch did not start with cause PIN after RESET")
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
