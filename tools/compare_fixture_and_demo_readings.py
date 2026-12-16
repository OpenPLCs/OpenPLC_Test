"""T3-27: does the board package read the hardware the way the fixture firmware does?

Compares, in PortTool full-test records, step 2 (functional test, fixture
firmware) with step 6 (user-level test, FixtureDemo built with the board package)
item by item. Criteria: $PROD/docs/engineering/HOW-TO-RUN-TESTS.md "T3-27".
The tolerances are keys of the port spec table (decision 255),
$PORTTOOL/src/ptspec/port-specs.json, or the copy beside a PortTool given with
--specs; their meaning and basis are in $PROD/docs/tables/PORT-SPECS.md. P21
($TEST tools/check_port_specs.py) fails when the table lacks one of SPEC_KEYS.

    python tools/compare_fixture_and_demo_readings.py RECORD
    python tools/compare_fixture_and_demo_readings.py STEP2_RECORD STEP6_RECORD

The record format is $PORTTOOL/src/ptreport/ptreport.go (Report, StepResult,
ItemRun, Attempt).

Exit 0 = every compared reading is consistent, 1 = some differ, 2 = bad input.
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import cfg  # noqa: E402

FIXTURE_STEP = "2"
DEMO_STEP = "6"

# Tolerance kind -> port spec key: the window the demo's reading minus the
# fixture's must fall in. P21 imports this to check the keys exist.
SPEC_KEYS = {
    "ai": "ain.same_as_fixture.diff_pct",         # % FS, per AI test point
    "ao": "aout.same_as_fixture.diff_pct",        # % FS, per AO test point
    "temp": "temp.same_as_fixture.diff_c",        # deg C
    "vdda": "temp.same_as_fixture.vdda_diff_mv",  # mV
}

# Value fields compared numerically: item -> {field: (tolerance key, scale to the tolerance's unit)}.
# ch<n>[1] is deci-Celsius (plan step "temperature").
VALUE_FIELDS = {
    "temp.read": {"vdda": ("vdda", 1.0), "ch1[1]": ("temp", 0.1), "ch2[1]": ("temp", 0.1)},
}

UNITS = {"ai": "% FS", "ao": "% FS", "temp": "C", "vdda": "mV"}


class BadInput(Exception):
    pass


def default_specs():
    """$PORTTOOL's table: the initial values every PortTool is built with."""
    root = getattr(cfg, "PORTTOOL_REPO", "") or ""
    return Path(root) / "src" / "ptspec" / "port-specs.json" if root else None


def load_tolerances(path):
    """kind -> (min, max) from the spec table; every SPEC_KEYS entry must be a range with both ends."""
    if path is None:
        raise BadInput("no port spec table: PORTTOOL_REPO is not set (tools/init_machine.py); give --specs")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        specs = {s["key"]: s for s in data["specs"]}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise BadInput("port spec table %s: %s" % (path, e))
    tol = {}
    for kind, key in SPEC_KEYS.items():
        s = specs.get(key)
        if s is None:
            raise BadInput("port spec table %s has no %s (T3-27's %s tolerance)" % (path, key, kind))
        if s.get("op") != "range" or not isinstance(s.get("min"), (int, float)) \
                or not isinstance(s.get("max"), (int, float)):
            raise BadInput("port spec %s in %s is not a range with min and max" % (key, path))
        tol[kind] = (float(s["min"]), float(s["max"]))
    return tol


def tol_text(t):
    lo, hi = t
    return "\u00b1%g" % hi if lo == -hi else "%g..%g" % (lo, hi)


def within(d, t):
    return t[0] <= d <= t[1]


def load(path):
    try:
        rep = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BadInput("%s: %s" % (path, e))
    if not isinstance(rep, dict) or not isinstance(rep.get("steps"), list):
        raise BadInput("%s: not a PortTool record (no steps)" % path)
    return rep


def find_step(rep, path, typ, name):
    for st in rep["steps"]:
        if str(st.get("type")) != typ:
            continue
        if st.get("outcome") == "SKIPPED":
            raise BadInput("%s: step %s (%s) was not run: %s" % (path, typ, name, st.get("reason", "")))
        if not [it for it in st.get("items") or [] if it.get("item")]:
            raise BadInput("%s: step %s (%s) ran no item: %s" % (path, typ, name, st.get("reason", "")))
        return st
    raise BadInput("%s: has no step %s (%s)" % (path, typ, name))


def value_fields(text):
    """ItemRun.value is "k=v, k=v, ..." with free text mixed in; keep the numeric pairs."""
    out = {}
    for part in (text or "").split(", "):
        k, sep, v = part.partition("=")
        if not sep:
            continue
        try:
            out[k.strip()] = float(v.strip().split()[0])
        except (ValueError, IndexError):
            pass
    return out


def analog_kind(item):
    if item.startswith("ain.read"):
        return "ai"
    if item.startswith("aout.out"):
        return "ao"
    return None


def collect(step):
    """Per (item, channel): port, outcome, numeric value fields and analog points by set value."""
    rows = {}
    for it in step.get("items") or []:
        if not it.get("item"):
            continue  # a whole-step line carries no reading
        key = (it["item"], int(it.get("channel") or 0))
        rows[key] = {"port": it.get("port", ""), "outcome": it.get("outcome", ""),
                     "values": value_fields(it.get("value")), "points": {}}
    # A point is one attempt carrying set and dev_pct_fs; extra.item names its item (one channel per analog item).
    for att in step.get("attempts") or []:
        extra = att.get("extra") or {}
        if "set" not in extra or "dev_pct_fs" not in extra:
            continue
        key = (extra.get("item", ""), 0)
        if key in rows and analog_kind(key[0]):
            rows[key]["points"][extra["set"]] = {
                "dev": float(extra["dev_pct_fs"]),
                "raw": extra.get("raw", extra.get("ref_raw", "")),
            }
    return rows


def label(key):
    item, ch = key
    return "%s ch%d" % (item, ch) if ch else item


def compare(fx, dm, tol):
    """Rows of (port, what, fixture, demo, note, verdict); verdict is same / DIFF / one side."""
    out = []
    for key in sorted(set(fx) | set(dm)):
        a, b = fx.get(key), dm.get(key)
        port = (a or b)["port"]
        if a is None or b is None:
            side = "fixture only" if b is None else "demo only"
            out.append((port, label(key), (a or {}).get("outcome", "-"), (b or {}).get("outcome", "-"),
                        "item ran in one step only", side))
            continue
        out.append((port, label(key) + " outcome", a["outcome"], b["outcome"], "",
                    "same" if a["outcome"] == b["outcome"] else "DIFF"))
        kind = analog_kind(key[0])
        if kind:
            for s in sorted(set(a["points"]) | set(b["points"]), key=float):
                pa, pb = a["points"].get(s), b["points"].get(s)
                what = "%s set=%s dev" % (label(key), s)
                if pa is None or pb is None:
                    out.append((port, what, "-" if pa is None else "%.3f" % pa["dev"],
                                "-" if pb is None else "%.3f" % pb["dev"], "point in one step only",
                                "fixture only" if pb is None else "demo only"))
                    continue
                d = pb["dev"] - pa["dev"]
                note = "diff %+.3f %s, tol %s; raw %s / %s" % (d, UNITS[kind], tol_text(tol[kind]),
                                                                 pa["raw"], pb["raw"])
                out.append((port, what, "%.3f" % pa["dev"], "%.3f" % pb["dev"], note,
                            "same" if within(d, tol[kind]) else "DIFF"))
        for field, (tkey, scale) in VALUE_FIELDS.get(key[0], {}).items():
            m = re.match(r"ch(\d+)\[", field)
            if m and key[1] and int(m.group(1)) != key[1]:
                continue  # temp.read is one item per channel, each carrying both channels' fields
            va, vb = a["values"].get(field), b["values"].get(field)
            what = "%s %s" % (label(key), field)
            if va is None or vb is None:
                out.append((port, what, "-" if va is None else "%g" % va, "-" if vb is None else "%g" % vb,
                            "field in one step only", "fixture only" if vb is None else "demo only"))
                continue
            d = (vb - va) * scale
            note = "diff %+g %s, tol %s" % (d, UNITS[tkey], tol_text(tol[tkey]))
            out.append((port, what, "%g" % va, "%g" % vb, note, "same" if within(d, tol[tkey]) else "DIFF"))
    return out


def report(rows):
    w = max(len(r[1]) for r in rows)
    ports = []
    for r in rows:
        if r[0] not in ports:
            ports.append(r[0])
    differ = []
    for port in ports:
        mine = [r for r in rows if r[0] == port]
        compared = [r for r in mine if r[5] in ("same", "DIFF")]
        bad = [r for r in compared if r[5] == "DIFF"]
        if not compared:
            verdict = "not compared (ran in one step only)"
        elif bad:
            verdict = "DIFFERS"
            differ.append(port)
        else:
            verdict = "consistent"
        print("")
        print("port %s: %s" % (port or "?", verdict))
        print("  %-*s  %-10s  %-10s  %-12s  %s" % (w, "compared", "fixture", "demo", "verdict", "note"))
        for r in mine:
            print("  %-*s  %-10s  %-10s  %-12s  %s" % (w, r[1], r[2], r[3], r[5], r[4]))
    return differ


def main(argv=None):
    ap = argparse.ArgumentParser(description="T3-27: compare a full test's step 2 (fixture firmware) "
                                             "with its step 6 (FixtureDemo), item by item.")
    ap.add_argument("records", nargs="+", metavar="RECORD",
                    help="one record holding steps 2 and 6, or the step-2 record then the step-6 record")
    ap.add_argument("--specs", metavar="PORT_SPECS_JSON",
                    help="port spec table to take the tolerances from, e.g. the port-specs.json beside "
                         "PortTool (default: $PORTTOOL/src/ptspec/port-specs.json)")
    ap.add_argument("--ai-tol", type=float, help="AI point, %% FS, \u00b1 (default: %s)" % SPEC_KEYS["ai"])
    ap.add_argument("--ao-tol", type=float, help="AO point, %% FS, \u00b1 (default: %s)" % SPEC_KEYS["ao"])
    ap.add_argument("--temp-tol", type=float, help="temperature, deg C, \u00b1 (default: %s)" % SPEC_KEYS["temp"])
    ap.add_argument("--vdda-tol", type=float,
                    help="temperature channel reference, mV, \u00b1 (default: %s)" % SPEC_KEYS["vdda"])
    args = ap.parse_args(argv)
    if len(args.records) > 2:
        ap.error("give one record, or two")

    try:
        specs = Path(args.specs) if args.specs else default_specs()
        tol = load_tolerances(specs)
        for kind, given in (("ai", args.ai_tol), ("ao", args.ao_tol), ("temp", args.temp_tol),
                            ("vdda", args.vdda_tol)):
            if given is not None:
                tol[kind] = (-abs(given), abs(given))
        fx_path = args.records[0]
        dm_path = args.records[-1]
        fx_rep, dm_rep = load(fx_path), load(dm_path)
        if fx_rep.get("board_uid", "") != dm_rep.get("board_uid", ""):
            raise BadInput("the records are of different boards: %s, %s"
                           % (fx_rep.get("board_uid") or "?", dm_rep.get("board_uid") or "?"))
        fx = collect(find_step(fx_rep, fx_path, FIXTURE_STEP, "functional, fixture firmware"))
        dm = collect(find_step(dm_rep, dm_path, DEMO_STEP, "user-level, FixtureDemo"))
    except BadInput as e:
        print("bad input: %s" % e, file=sys.stderr)
        return 2

    rows = compare(fx, dm, tol)
    if not any(r[5] in ("same", "DIFF") for r in rows):
        print("bad input: steps 2 and 6 have no item in common", file=sys.stderr)
        return 2
    print("board %s" % (fx_rep.get("board_uid") or "?"))
    print("fixture: step %s of %s (firmware %s)" % (FIXTURE_STEP, fx_path, fx_rep.get("firmware") or "?"))
    print("demo:    step %s of %s" % (DEMO_STEP, dm_path))
    print("tolerances: %s (%s)" % (specs, ", ".join("%s %s" % (SPEC_KEYS[k], tol_text(tol[k])) for k in SPEC_KEYS)))
    differ = report(rows)
    one_side = sorted({r[1] + " (" + r[5] + ")" for r in rows if r[5] not in ("same", "DIFF")})
    print("")
    if one_side:
        print("not compared, ran in one step only: " + ", ".join(one_side))
    if differ:
        print("RESULT: board package differs from the fixture firmware on: " + ", ".join(differ))
        return 1
    print("RESULT: board package consistent with the fixture firmware on every compared port")
    return 0


if __name__ == "__main__":
    sys.exit(main())
