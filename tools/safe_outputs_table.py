"""The pin table k_pins[] in $BOOT/IAPServer/safe_outputs.c, as T1-37 and R3-02 read it.

Each row is { GPIO<port>, <pin>U, <level> },   /* <name> */ where <level> is the
safe level the bootloader drives at boot: 0U or 1U (only KNX_TX, PB14, is high:
its bus idle level).
"""

import re
from pathlib import Path

from common import cfg, read_text

ROW = re.compile(r"\{\s*GPIO([A-K]),\s*(\d+)U\s*,\s*(\w+)\s*\},\s*/\*\s*(.+?)\s*\*/")
LEVELS = {"0U": 0, "0": 0, "1U": 1, "1": 1}


def safe_pins():
    """[(name, port letter, pin, level)] in table order.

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
