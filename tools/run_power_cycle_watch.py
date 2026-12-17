"""Power-cycle watch: count how often the board fails to come up after a power-on.

    python tools/run_power_cycle_watch.py [--uid <BOARD_UID>] [--up-s 6]

Watches the board while a person switches its 24 V off and on as many times as
wanted; Ctrl+C ends and prints the tally. Written for the fixture image that once
locked up in HardFault after a power cycle (BOR left at level 0); it works for any
image that brings USB up at power-on.

  power     the ST-Link's target-voltage reading (target_voltage): > 2 V on,
            < 1 V off. It is the only signal that speaks about power, not software
  came up   UP_S seconds after a power-on the board's USB port is enumerated
            (VID/PID and the serial number derived from BOARD_UID)
  did not   the core state is read over SWD without halting (DHCSR, with
            S_LOCKUP bit 19; CFSR, HFSR, BFAR), the newest boot-log records from
            SRAM4 are printed, 8 KiB of AXI SRAM from 0x24000000 is saved into the
            scratch folder, then the board is reset over NRST so the next cycle
            starts clean

Prerequisites: an ST-Link on the board, PortTool closed (it polls the same
probe), BOARD_UID in config/machine.py or --uid. Pass: every power-on came up.
"""

import argparse
import datetime
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (cfg, Section, Ok, Fail, find_board_log_ports, get_programmer_cli,  # noqa: E402
                    get_scratch_dir, press_reset, read_boot_log_swd, target_voltage)
from reset_board_to_factory_state import read_words  # noqa: E402

UP_S = 6.0
ON_V, OFF_V = 2.0, 1.0
SCB = {"DHCSR": 0xE000EDF0, "CFSR": 0xE000ED28, "HFSR": 0xE000ED2C, "BFAR": 0xE000ED38}
AXI_SRAM, AXI_DUMP = 0x24000000, 0x2000


def stamp():
    return datetime.datetime.now().strftime("%H:%M:%S")


def say(msg):
    print("%s %s" % (stamp(), msg), flush=True)


def capture(cli, n, out_dir):
    regs = {}
    for name, addr in SCB.items():
        w = read_words(cli, addr, 4)
        regs[name] = w[0] if w else None
    text = " ".join("%s=%s" % (k, "?" if v is None else "0x%08X" % v) for k, v in regs.items())
    if regs["DHCSR"] is not None and regs["DHCSR"] & (1 << 19):
        text += " (S_LOCKUP: core locked up)"
    say("  " + text)
    for _, line in (read_boot_log_swd(cli) or [])[-8:]:
        say("  log " + line)
    words = read_words(cli, AXI_SRAM, AXI_DUMP)
    if words:
        dump = out_dir / ("powercycle-%02d-%s.bin" % (n, datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
        dump.write_bytes(struct.pack("<%dI" % len(words), *words))
        say("  AXI SRAM saved to %s" % dump)
    say("  reset over NRST: %s" % ("done" if press_reset(cli) else "no new boot seen"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--uid", default=getattr(cfg, "BOARD_UID", ""),
                    help="the board's UID (default BOARD_UID from config/machine.py)")
    ap.add_argument("--up-s", type=float, default=UP_S, help="seconds after power-on to wait for USB")
    args = ap.parse_args()
    if not args.uid:
        Fail("no board UID: set BOARD_UID with tools/init_machine.py or pass --uid")
        return 2
    cli = get_programmer_cli()
    out_dir = Path(get_scratch_dir())
    Section("power-cycle watch, board %s; switch its 24 V off and on, Ctrl+C ends" % args.uid)
    cycles = hangs = 0
    v = target_voltage(cli) or 0.0
    powered = v > ON_V
    say("board is %s now (%.2f V)" % ("on" if powered else "off", v))
    try:
        while True:
            v = target_voltage(cli) or 0.0
            if powered and v < OFF_V:
                powered = False
                say("power off (%.2f V)" % v)
            elif not powered and v > ON_V:
                powered = True
                cycles += 1
                say("power on #%d (%.2f V); checking USB in %.0f s" % (cycles, v, args.up_s))
                time.sleep(args.up_s)
                if find_board_log_ports(args.uid):
                    say("  #%d came up (USB enumerated)" % cycles)
                else:
                    hangs += 1
                    say("  #%d DID NOT come up (%d of %d so far)" % (cycles, hangs, cycles))
                    capture(cli, cycles, out_dir)
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    if cycles == 0:
        Fail("no power-on seen")
        return 2
    if hangs:
        Fail("%d of %d power-ons did not come up" % (hangs, cycles))
        return 1
    Ok("all %d power-ons came up" % cycles)
    return 0


if __name__ == "__main__":
    sys.exit(main())
