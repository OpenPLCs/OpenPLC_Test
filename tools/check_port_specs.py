"""The port spec table and its description name the same keys.

Case P21 (decision 255 in $PROD/docs/tables/DECISIONS.md). Every pass/fail
number of a port lives in one file, compiled into PortTool:
$PORTTOOL/src/ptspec/port-specs.json. What each key judges, where its number
comes from and whether it is signed off is written in
$PROD/docs/tables/PORT-SPECS.md, without the numbers. Two repositories, no
shared build, so nothing else notices when a key is added on one side only.

    python tools/check_port_specs.py

Checks: every key of the table appears in the description's key column exactly
once, and the description names no key the table does not have; every key
T3-27 takes its tolerances from (compare_fixture_and_demo_readings.py
SPEC_KEYS) is in the table and applies to the user-level firmware. PortTool's
own test excuses those keys from "every key is used" (externalUse), so this is
the check that notices one going missing.

Not checked here, and where it is: that the plans and PortTool's own code write
no numbers and use every key ($PORTTOOL `go test ./src/ptspec/`).

Exit 0 = the two agree, 1 = they differ, 2 = a file is missing.
"""

import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import cfg, prod_docs, Section, Ok, Fail, read_text  # noqa: E402
from compare_fixture_and_demo_readings import SPEC_KEYS as T327_KEYS  # noqa: E402

KEY = re.compile(r"`([a-z0-9]+(?:\.[a-z0-9_]+)+)`")


def table_keys(path):
    data = json.loads(read_text(path))
    return [s["key"] for s in data.get("specs", [])], data.get("version", "?")


def table_firmware(path):
    return {s["key"]: s.get("firmware") or [] for s in json.loads(read_text(path)).get("specs", [])}


def doc_keys(path):
    """Keys in the first cell of each table row; that column is where a key is
    described. A key quoted elsewhere in the text is not a description."""
    keys = []
    for line in read_text(path).splitlines():
        if not line.startswith("| `"):
            continue
        first = line.split("|")[1]
        keys += KEY.findall(first)
    return keys


def main():
    porttool = Path(getattr(cfg, "PORTTOOL_REPO", "") or "")
    table = porttool / "src" / "ptspec" / "port-specs.json"
    docs = prod_docs()
    doc = docs / "docs" / "tables" / "PORT-SPECS.md" if docs else None

    Section("P21  port spec table and its description")
    missing = [str(p) for p in (table, doc) if p is None or not Path(p).is_file()]
    if missing:
        Fail("MISSING  " + ", ".join(missing))
        return 2

    tkeys, version = table_keys(table)
    dkeys = doc_keys(doc)
    failed = 0
    for k, n in Counter(tkeys).items():
        if n > 1:
            Fail("TWICE in the table  %s" % k)
            failed += 1
    count = Counter(dkeys)
    for k in tkeys:
        if count[k] == 0:
            Fail("NOT DESCRIBED  %s  (in port-specs.json, not in PORT-SPECS.md)" % k)
            failed += 1
        elif count[k] > 1:
            Fail("DESCRIBED %d TIMES  %s" % (count[k], k))
            failed += 1
    for k in sorted(set(dkeys) - set(tkeys)):
        Fail("NOT IN THE TABLE  %s  (in PORT-SPECS.md, not in port-specs.json)" % k)
        failed += 1
    firmware = table_firmware(table)
    for kind, k in sorted(T327_KEYS.items()):
        if k not in firmware:
            Fail("T3-27 USES A MISSING KEY  %s  (its %s tolerance, not in port-specs.json)" % (k, kind))
            failed += 1
        elif "user" not in firmware[k]:
            Fail("T3-27 KEY NOT USER-LEVEL  %s  (firmware %s, T3-27 judges the user-level demo)"
                 % (k, ",".join(firmware[k])))
            failed += 1
    if failed:
        return 1
    Ok("OK    %d keys, table version %s, each described once; T3-27's %d keys present"
       % (len(tkeys), version, len(T327_KEYS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
