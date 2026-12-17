"""Every OpenPLC_Test check that needs no board, in one command.

This repo holds the contract and system layers (decision 78): what needs two or
more repos to run. Each component repo has its own selfcheck for its own logic;
the documents have theirs in OpenPLC_Instruction (tools/check_docs.py). On-board cases
are not here -- they need a person or a board; --list names where they live.

    python tools/selfcheck.py              run everything
    python tools/selfcheck.py --quick      skip the slow ones (every stand-in case and the Renode cases T1-27, T1-37, T3-05, T3-11, T4-01, T4-05, T4-10, T1-41)
    python tools/selfcheck.py --list       say what each step is, run nothing

Every full or --quick run writes its result, dated and with the commit of every
repo it read, to Output/selfcheck/<YYYYMMDD-HHMMSS>.json (the last RESULTS_KEPT
are kept). P7 ($PROD tools/check_status_sync.py) reads them: a case the status
table marks ✅ whose latest run here failed is reported there.

Exit 0 = all pass, 1 = at least one failed. A check whose prerequisite is absent
(no go, no Renode) reports SKIP and does not fail the run -- but the summary
always names it, because a silently skipped check reads as a pass.

Step ids ARE the case ids, so "P2 passed" has exactly one meaning.
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import (Fail, Ok, Section, Warn, cfg,  # noqa: E402
                    have_cmd, probe, python_exe)

TESTTOOL = HERE.parent
results = []

# What each step is, in run order. This is the ONE place the step list lives:
# --list prints it, and run_step() looks up "covers" here and raises if a step is
# missing, so the two can never drift apart.
#
# "covers" is the requirement id in $PROD/docs/tables/STATUS.md that this
# case is the evidence for. A case that covers nothing should not exist.
CATALOG = [
    ("ENV",          "-",                      "this machine has the toolchain"),
    ("H3",           "-",                      "TestCase.exe builds and go vet is clean (imports IAPTool's packages)"),
    ("P1",           "ENG-02",                 "firmware version agrees in all three places, fixture version in all four"),
    ("P2",           "ENG-03 R1-06 R1-07 R2-01 R1-14 R3-04", "cross-repo mirrored code has not diverged (calibration area: three ways)"),
    ("P11",          "ENG-05",                 "the packaged IAPTool is not behind the repository"),
    ("P20",          "R1-20",                  "$BOOT's golden_vectors.h has the shape the shipping IAPTool produces"),
    ("P21",          "R4-04",                  "the port spec table and PORT-SPECS.md name the same keys"),
    ("P22",          "ENG-10",                 "no repo tracks control characters, machine values, scratch citations, CR scripts, leftovers or dead links"),
    ("T1-18a-T1-18g", "R1-21",                 "IAPTool key/certificate match and first-upload claim (T2-28..T2-30) against a stand-in board"),
    ("T1-22",        "R1-27",                  "a power cut in the erase window, then a re-upload, on the stand-in"),
    ("T1-38",        "R1-40",                  "the version gate: older refused, --force once, on the stand-in"),
    ("T2-05",        "R2-01 R2-02",            "factory reset and what follows it (T2-05 T2-09 T2-36) on the stand-in"),
    ("T2-19",        "R2-04",                  "two revocations take effect, a repeat writes nothing (T2-19 T2-20) on the stand-in"),
    ("T1-01",        "R1-08 R1-09 R1-12 R1-15 R1-16 R1-17 R1-18 R1-19 R1-22 R1-23",
     "the protocol Go cases on the stand-in (T1-01 T1-02 T1-05..T1-12 T1-24)"),
    ("T1-13",        "R1-01 R1-03 R1-25 R1-26 R1-28",
     "an upload's verify/erase order, slots, a refused upload and a damaged app (T1-13 T1-14 T1-23 T1-26) on the stand-in"),
    ("T1-28",        "R1-29",                  "a full metadata area is reclaimed, calibration kept, on the stand-in"),
    ("T1-30",        "R1-35",                  "a leaf cannot replace the bootloader, on the stand-in"),
    ("T1-32",        "R1-37",                  "a board with no root refuses flashboot, on the stand-in"),
    ("T2-01",        "R2-02",                  "takeown claims a rootless board, on the stand-in"),
    ("T2-11",        "R2-02 R2-03",
     "leaf upload, bad-signature handover, root change (T2-11 T2-03 T2-12 T2-14) on the stand-in"),
    ("T2-15",        "R2-04",
     "revocation and getapprevoked, setowner --wipe (T2-15 T2-16 T2-17 T2-25 T2-26) on the stand-in"),
    ("T1-37",        "R1-39",                  "outputs held low from reset into the app, and the BOR check, in Renode"),
    ("T1-27",        "R1-04 R1-05",
     "BOOT0 held -> upload mode; a CDC request leaves lwIP down (T1-27 T1-25), in Renode"),
    ("T3-05",        "R3-08",                  "the examples boot through the real bootloader in Renode"),
    ("T3-11",        "R3-09",                  "the examples do what their headers say, in Renode"),
    ("T3-23",        "R3-21",                  "the KNX object map generator: $ETSPROD's own unittest"),
    ("T4-01",        "R4-01",                  "the fixture's protocol contract: real porttool.c on the host against the golden file"),
    ("T4-05",        "R4-01",                  "the step-6 demo speaks the fixture protocol and runs every user-level item"),
    ("T4-10",        "R4-01",                  "PortTool runs a plan against the real fixture image in Renode"),
    ("T1-41",        "R1-46",
     "a fault stops bootloader, fixture image and sketch; a watchdog reset does not restart the sketch, in Renode"),
]
COVERS = {cid: covers for cid, covers, _ in CATALOG}

STATUS_DOC = "$PROD/docs/tables/STATUS.md"
CRITERIA_DOC = "$PROD/docs/engineering/HOW-TO-RUN-TESTS.md"


def print_catalog():
    """--list: what would run, and what each step is evidence for."""
    Section("selfcheck steps")
    print("  step ids are case ids; 'covers' points into %s" % STATUS_DOC)
    print("  pass/fail criteria for each case: %s" % CRITERIA_DOC)
    print("")
    width = max(len(c) for c, _, _ in CATALOG)
    cov = max(len(v) for _, v, _ in CATALOG)
    for cid, covers, name in CATALOG:
        print("  %-*s  covers %-*s  %s" % (width, cid, cov, covers, name))
    print("")
    print("  %d steps. --quick skips the stand-in cases, T1-27, T1-37, T3-05, T3-11, T4-01, T4-05, T4-10 and T1-41." % len(CATALOG))
    print("  On-board cases (tools/run_*.py, TestCase.exe against a board) are not here:")
    print("  each one's command is in %s." % CRITERIA_DOC)


RESULT_DIR = TESTTOOL / "Output" / "selfcheck"
RESULTS_KEPT = 30
# The repos a run reads, for the commit ids in the result file.
RESULT_REPOS = ("TEST_REPO", "BOOT_REPO", "CORE_REPO", "TOOL_REPO", "PORTTOOL_REPO", "ETSPROD_REPO", "DOCS_REPO")

_ID = r"T\d-\d\d[a-z]?"
_RANGE = re.compile(r"(%s)(?:\s*(?:-|–|\.\.)\s*(%s))?" % (_ID, _ID))


def cases_of(step_id, name):
    """The case ids one step stands for: its label and the ids its name lists,
    ranges (T1-18a-T1-18g, T1-05..T1-12) expanded."""
    out = []
    for m in _RANGE.finditer(step_id + " " + name):
        lo, hi = m.group(1), m.group(2)
        out.append(lo)
        if not hi:
            continue
        a, b = re.match(r"(T\d-)(\d\d)([a-z]?)", lo).groups(), re.match(r"(T\d-)(\d\d)([a-z]?)", hi).groups()
        if a[0] == b[0] and a[1] == b[1] and a[2] and b[2]:
            out += ["%s%s%s" % (a[0], a[1], chr(c)) for c in range(ord(a[2]), ord(b[2]) + 1)]
        elif a[0] == b[0] and not a[2] and not b[2] and 0 < int(b[1]) - int(a[1]) < 20:
            out += ["%s%02d" % (a[0], n) for n in range(int(a[1]), int(b[1]) + 1)]
        else:
            out.append(hi)
    return sorted(set(out))


def commit_of(path):
    """HEAD of a repo, "+dirty" when its work tree has changes; "" when it is not a git clone."""
    if not path or not Path(path).is_dir():
        return ""
    try:
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "--short=12", "HEAD"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(path), "status", "--porcelain", "--untracked-files=no"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()
    except OSError:
        return ""
    return head + ("+dirty" if head and dirty else "")


def write_result(started, quick):
    """The dated result file P7 reads; returns its path."""
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = started.strftime("%Y%m%d-%H%M%S")
    doc = {
        "schema": 1,
        "entry": "OpenPLC_Test tools/selfcheck.py" + (" --quick" if quick else ""),
        "started_at": started.isoformat(timespec="seconds"),
        "ended_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "commits": {k: commit_of(getattr(cfg, k, "")) for k in RESULT_REPOS if getattr(cfg, k, "")},
        "steps": [dict(r, cases=cases_of(r["id"], r["name"])) for r in results],
    }
    path = RESULT_DIR / ("%s.json" % stamp)
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for old in sorted(RESULT_DIR.glob("????????-??????.json"))[:-RESULTS_KEPT]:
        old.unlink()
    return path


def bash_exe():
    """The bash that runs $PORTTOOL's TestCase/test.sh. On Windows a bare "bash"
    is looked up in System32 before PATH, which is WSL's launcher (it fails with
    "execvpe(/bin/bash) failed" when no distribution is set up), so take Git for
    Windows' bash next to git.exe instead."""
    if sys.platform != "win32":
        return "bash"
    found = shutil.which("bash")
    if found and "system32" not in found.lower() and "windowsapps" not in found.lower():
        return found
    git = shutil.which("git")
    if git:
        root = Path(git).resolve().parent.parent  # <Git>/cmd/git.exe or <Git>/mingw64/bin/git.exe
        for cand in (root / "bin" / "bash.exe", root.parent / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"):
            if cand.is_file():
                return str(cand)
    return "bash"


def record(step_id, name, state, note=""):
    results.append({"id": step_id, "name": name, "state": state, "note": note})


def run_step(step_id, name, argv, needs=None, cwd=None, indent=0):
    """One step: announce what it is, run it, record PASS/SKIP/FAIL.

    needs is a command name or an absolute path -- a tool installed for one check
    only (HOST_CC) has no business being on PATH.

    indent shifts a child's output so it reads as belonging to the step. The
    Python suites format their own output and are left alone.
    """
    if step_id not in COVERS:
        raise KeyError("step %r is not in CATALOG -- add it there too" % step_id)

    Section("%s  %s" % (step_id, name))
    # Say what this proves before running it. "A12 passed" told nobody anything.
    print("  covers %s   (%s)" % (COVERS[step_id], STATUS_DOC))

    if needs and not have_cmd(str(needs)) and not Path(str(needs)).exists():
        Warn("SKIP - %s not found" % needs)
        record(step_id, name, "SKIP", "%s missing" % needs)
        return

    sys.stdout.flush()
    if indent:
        proc = subprocess.run([str(a) for a in argv],
                              cwd=None if cwd is None else str(cwd),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace")
        for line in (proc.stdout or "").splitlines():
            print("%s%s" % (" " * indent, line))
        code = proc.returncode
    else:
        proc = subprocess.run([str(a) for a in argv],
                              cwd=None if cwd is None else str(cwd))
        code = proc.returncode

    if code == 0:
        Ok("PASS")
        record(step_id, name, "PASS")
    else:
        Fail("FAIL (exit %d)" % code)
        record(step_id, name, "FAIL", "exit %d" % code)


def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--quick", action="store_true",
                    help="skip the slow ones (every stand-in case and the Renode cases T1-27, T1-37, T3-05, T3-11, T4-01, T4-05, T4-10, T1-41)")
    ap.add_argument("--list", action="store_true", dest="list_only",
                    help="say what each step is and what it covers, run nothing")
    args = ap.parse_args()

    if args.list_only:
        print_catalog()
        return 0

    # ------------------------------------------------------------------ ENV
    # What this machine actually has. Runs first because every failure below is
    # easier to read once you know whether the thing was even installed -- and
    # because on a freshly cloned machine this is the check that says what to go
    # and install. Nothing here fails the run: CubeIDE and a serial port are
    # needed to reach the board, not to pass the host-side checks.
    started = datetime.now().astimezone()
    missing = probe()
    if missing:
        record("ENV", "this machine has the toolchain", "SKIP", ", ".join(missing))
    else:
        record("ENV", "this machine has the toolchain", "PASS")

    repo = cfg.TEST_REPO
    run_step("H3", "TestCase.exe builds and go vet is clean (imports IAPTool's packages)",
             ["go", "vet", "./..."], needs="go", cwd=repo, indent=2)
    run_step("P1", "firmware version agrees in all three places, fixture version in all four",
             [python_exe(), HERE / "check_version_sync.py"], cwd=repo)
    run_step("P2", "cross-repo mirrored code has not diverged (calibration area: three ways)",
             [python_exe(), HERE / "check_mirror_sync.py"], cwd=repo)
    run_step("P11", "the packaged IAPTool is not behind the repository",
             [python_exe(), HERE / "check_tool_sync.py"], cwd=repo)
    run_step("P20", "$BOOT's golden_vectors.h has the shape the shipping IAPTool produces",
             [python_exe(), HERE / "check_golden_vectors.py"], cwd=repo)
    run_step("P21", "the port spec table and PORT-SPECS.md name the same keys",
             [python_exe(), HERE / "check_port_specs.py"], cwd=repo)
    run_step("P22", dict((c, n) for c, _, n in CATALOG)["P22"],
             [python_exe(), HERE / "check_repo_hygiene.py"], cwd=repo)
    # $ETSPROD has no selfcheck of its own; its unittest takes well under a second.
    etsprod = getattr(cfg, "ETSPROD_REPO", "") or ""
    if etsprod and Path(etsprod).is_dir():
        run_step("T3-23", dict((c, n) for c, _, n in CATALOG)["T3-23"],
                 [python_exe(), "-m", "unittest", "discover", "tests"], cwd=etsprod)
    else:
        Section("T3-23  " + dict((c, n) for c, _, n in CATALOG)["T3-23"])
        Warn("SKIP - ETSPROD_REPO not cloned (tools/init_machine.py --redetect ETSPROD_REPO)")
        record("T3-23", dict((c, n) for c, _, n in CATALOG)["T3-23"], "SKIP", "ETSPROD_REPO missing")

    if args.quick:
        for cid in ("T1-18a-T1-18g", "T1-22", "T1-38", "T2-05", "T2-19", "T1-01", "T1-13",
                    "T1-28", "T1-30", "T1-32", "T2-01", "T2-11", "T2-15", "T1-37", "T1-27", "T3-05", "T3-11",
                    "T4-01", "T4-05", "T4-10", "T1-41"):
            record(cid, dict((c, n) for c, _, n in CATALOG)[cid], "SKIP", "--quick")
    elif sys.platform != "win32":
        for cid in ("T1-18a-T1-18g", "T1-22", "T1-38", "T2-05", "T2-19", "T1-01", "T1-13",
                    "T1-28", "T1-30", "T1-32", "T2-01", "T2-11", "T2-15"):
            record(cid, dict((c, n) for c, _, n in CATALOG)[cid], "SKIP", "stand-in is Windows only (decision 143)")
    if not args.quick and sys.platform == "win32":
        # The board side is the real bootloader built for the PC, which needs
        # the host compiler (run_cases.py builds it).
        run_step("T1-18a-T1-18g", dict((c, n) for c, _, n in CATALOG)["T1-18a-T1-18g"],
                 [python_exe(), TESTTOOL / "host" / "fakeboard" / "run_cases.py"],
                 needs=getattr(cfg, "HOST_CC", "") or "gcc")
        # Board lifecycle on the stand-in; T2-05 and T2-19 run their follow-on cases too.
        for cid in ("T1-22", "T1-38", "T2-05", "T2-19"):
            run_step(cid, dict((c, n) for c, _, n in CATALOG)[cid],
                     [python_exe(), TESTTOOL / "host" / "fakeboard" / "run_lifecycle.py", "--only", cid],
                     needs=getattr(cfg, "HOST_CC", "") or "gcc")
        # Protocol and ownership cases on the stand-in; each step runs its whole group.
        for cid in ("T1-01", "T1-13", "T1-28", "T1-30", "T1-32", "T2-01", "T2-11", "T2-15"):
            run_step(cid, dict((c, n) for c, _, n in CATALOG)[cid],
                     [python_exe(), TESTTOOL / "host" / "fakeboard" / "run_protocol.py", "--only", cid],
                     needs=getattr(cfg, "HOST_CC", "") or "gcc")
    if not args.quick:
        # Builds its own bootloader in a temporary copy, so $BOOT/Debug does not matter here.
        run_step("T1-37", "outputs held low from reset into the app, and the BOR check, in Renode",
                 [python_exe(), TESTTOOL / "host" / "renode" / "boot_outputs.py"],
                 needs=getattr(cfg, "RENODE", "") or "renode")
        run_step("T1-27", dict((c, n) for c, _, n in CATALOG)["T1-27"],
                 [python_exe(), TESTTOOL / "host" / "renode" / "boot_entry.py"],
                 needs=getattr(cfg, "RENODE", "") or "renode")
        # Both build their own bootloader from the current $BOOT source.
        run_step("T3-05", "the examples boot through the real bootloader in Renode",
                 [python_exe(), TESTTOOL / "host" / "renode" / "run.py"],
                 needs=getattr(cfg, "RENODE", "") or "renode")
        run_step("T3-11", "the examples do what their headers say, in Renode",
                 [python_exe(), TESTTOOL / "host" / "renode" / "behaviour.py"],
                 needs=getattr(cfg, "RENODE", "") or "renode")
        # $PORTTOOL's host contract cases; both build the firmware on the host
        # (gcc / g++), which is why go test ./... skips them: a status table
        # once showed T4-05 passing for two days after it had broken.
        porttool = Path(getattr(cfg, "PORTTOOL_REPO", ""))
        bash = bash_exe()
        for cid in ("T4-01", "T4-05"):
            run_step(cid, dict((c, n) for c, _, n in CATALOG)[cid],
                     [bash, "TestCase/test.sh", cid.lower()], needs=bash, cwd=porttool)
        # Takes $PORTTOOL's built fixture image and PortTool (start.sh fixture, start.sh tool).
        run_step("T4-10", "PortTool runs a plan against the real fixture image in Renode",
                 [python_exe(), TESTTOOL / "host" / "renode" / "fixture.py"],
                 needs=getattr(cfg, "RENODE", "") or "renode")
        # Builds its own bootloader and sketch; the fixture image is $PORTTOOL's built one.
        run_step("T1-41", dict((c, n) for c, _, n in CATALOG)["T1-41"],
                 [python_exe(), TESTTOOL / "host" / "renode" / "fault_stop.py"],
                 needs=getattr(cfg, "RENODE", "") or "renode")

    Section("summary")
    width = max(len(r["name"]) for r in results)
    idw = max(len(r["id"]) for r in results)
    for r in results:
        line = "%-*s %-*s  %s" % (idw, r["id"], width, r["name"], r["state"])
        if r["note"]:
            line += " (%s)" % r["note"]
        {"PASS": Ok, "SKIP": Warn, "FAIL": Fail}[r["state"]](line)

    failed = sum(1 for r in results if r["state"] == "FAIL")
    skipped = sum(1 for r in results if r["state"] == "SKIP")

    print("")
    try:
        print("  result written to %s (P7 compares the status table with it)" % write_result(started, args.quick))
    except OSError as e:
        Warn("could not write the result file: %s" % e)
    if failed > 0:
        Fail("%d failed - do not go to the board until these are green" % failed)
        return 1
    if skipped > 0:
        Warn("%d skipped - those areas are unverified on this machine" % skipped)
    Ok("host-side checks pass; next is ACCEPTANCE-CHECKLIST.md CHK-A4 (build) and CHK-A5 (flash)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
