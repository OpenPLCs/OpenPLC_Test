"""The pin table k_pins[] in $BOOT/IAPServer/safe_outputs.c, as T1-37 and R3-02 read it.

Each row is { GPIO<port>, <pin>U, <level> },   /* <name> */ where <level> is the
safe level the bootloader drives at boot: 0U, 1U, or KNX_TX_IDLE_LEVEL (KNX_TX,
PB14), which follows the build switch KNX_TX_IDLE_HIGH in
$BOOT/IAPServer/knx_tx_level.h. Its default there is what a build without
--define gets; pass knx_tx_idle_high to read the table for a switched build.
"""

import re
from pathlib import Path

from common import cfg, read_text

ROW = re.compile(r"\{\s*GPIO([A-K]),\s*(\d+)U\s*,\s*(\w+)\s*\},\s*/\*\s*(.+?)\s*\*/")
LEVELS = {"0U": 0, "0": 0, "1U": 1, "1": 1}


def knx_tx_idle_high_default():
    """The default of KNX_TX_IDLE_HIGH in knx_tx_level.h (0 or 1)."""
    src = read_text(Path(cfg.BOOT_REPO) / "IAPServer" / "knx_tx_level.h")
    m = re.search(r"#ifndef\s+KNX_TX_IDLE_HIGH\s*\n\s*#define\s+KNX_TX_IDLE_HIGH\s+([01])\b", src)
    if not m:
        raise ValueError("no default for KNX_TX_IDLE_HIGH in knx_tx_level.h")
    return int(m.group(1))


def safe_pins(knx_tx_idle_high=None):
    """[(name, port letter, pin, level)] in table order.

    knx_tx_idle_high None = the build default from knx_tx_level.h.
    Raises ValueError on a level token it does not know, so a new form of the
    table fails loudly instead of parsing to fewer rows.
    """
    src = read_text(Path(cfg.BOOT_REPO) / "IAPServer" / "safe_outputs.c")
    body = re.search(r"k_pins\[\]\s*=\s*\{(.*?)\n\};", src, re.S)
    if not body:
        raise ValueError("no k_pins[] table in safe_outputs.c")
    pins = []
    for m in ROW.finditer(body.group(1)):
        token = m.group(3)
        if token in LEVELS:
            level = LEVELS[token]
        elif token == "KNX_TX_IDLE_LEVEL":
            level = knx_tx_idle_high_default() if knx_tx_idle_high is None else int(bool(knx_tx_idle_high))
        else:
            raise ValueError("unknown level %r in k_pins[] row %s" % (token, m.group(0)))
        pins.append((m.group(4).split(",")[0].strip(), m.group(1), int(m.group(2)), level))
    rows = len(re.findall(r"\{\s*GPIO", body.group(1)))
    if rows != len(pins):
        raise ValueError("k_pins[] has %d rows, only %d match { GPIOx, nU, level }, /* name */"
                         % (rows, len(pins)))
    return pins


if __name__ == "__main__":
    for row in safe_pins():
        print("%-10s P%s%-2d level %d" % row)
