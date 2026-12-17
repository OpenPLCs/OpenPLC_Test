"""Case P22: what every OpenPLC repository's tracked files must never carry.

Six rules, each written down somewhere as a convention and each broken at
least once before it was a check. A report line starts with the rule's tag.
They read only the files git tracks (and files added to the index), in every
OpenPLC_* repository beside this one, so a rule holds across all of them:

  control-char   no control character other than TAB, CR and LF in a text
                 file. Editors and diffs show such a byte as nothing at all (a
                 literal U+0001 sat in a PortTool web file for eight weeks).
                 Write it as an escape.
  machine-value  nothing tied to one machine: a concrete user's home folder,
                 an absolute workspace location, this computer's name or login,
                 and every value of this machine's generated local records
                 ($TEST config/machine.py, $PORTTOOL tools/local.json, the SWD
                 speed record keyed by ST-Link serial, the bench board's UID).
                 Those values belong in the generated files only; anywhere else
                 they are wrong on the next computer. The tool discovery code
                 that lists standard install folders is exempt by name, and
                 captured tool output in tests may carry a real serial.
  scratch-cite   a document does not cite a scratch file. TMP/ and .scratch/
                 are never committed, so a path into them (deeper than the
                 folder itself) points at nothing on any other machine. Write
                 "a scratch file, not committed" instead.
  line-ending    shell scripts are LF in the repository, and a file that
                 .gitattributes pins to LF is LF in the work tree too: bash on
                 Linux and macOS stops at a CR.
  leftover       no editor or copy leftovers (*.bak, *.orig, *.rej, *.swp, *~,
                 "- Copy", "(1).", .DS_Store, Thumbs.db).
  dead-link      every relative markdown link points at a file that exists.
                 Links into the retired repositories (no longer cloned
                 anywhere) are history, not links.

Third-party trees (HAL, CMSIS, middleware, vendored libraries) are not ours to
edit and are skipped by machine-value, scratch-cite and dead-link.

    python tools/check_repo_hygiene.py                 every OpenPLC_* repo beside this one
    python tools/check_repo_hygiene.py --repo ../X     only these (repeatable; a pre-commit hook uses it)
    python tools/check_repo_hygiene.py --list          also print what each repo was checked for

Exit 0 = clean, 1 = at least one violation, 2 = setup problem.
"""

import argparse
import getpass
import json
import re
import runpy
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# platform_info, not common: common needs config/machine.py, and this check also
# runs from other repositories' commit hooks on machines that may not have one.
from platform_info import Fail, Ok, Section, Warn  # noqa: E402

TEST_REPO = HERE.parent
WORKSPACE = TEST_REPO.parent

# Third-party code, per repository: path prefixes not held to machine-value, scratch-cite, dead-link.
THIRD_PARTY = {
    "OpenPLC_BootLoader": ("Drivers/", "Middlewares/", "IAPServer/uecc/", "TestCase/common/ff",
                           "TestCase/common/stm32h7xx_hal", "TestCase/common/diskio"),
    "OpenPLC_Arduino_PKG": ("system/", "CI/", "cmake/", "libraries/"),
    "OpenPLC_Arduino_Tool": ("",),   # STM32Tools as distributed upstream, plus our binaries
}
# Our own libraries inside the board package are held to every rule.
OWN_INSIDE_THIRD_PARTY = ("libraries/OpenPLC_",)

# machine-value exemption: the code whose job is to look in standard install folders.
DISCOVERY = {
    "OpenPLC_Test": ("tools/init_machine.py",),
    "OpenPLC_PortsTestingTool": ("tools/ptbuild/local.go", "src/stlink/stlink.go",
                                 "tools/delivery/start.cmd"),
}
# Test data may carry a real board's UID or a real probe's serial: it is a
# captured answer, not a setting.
TEST_DATA = re.compile(r"(_test\.go|_test\.py|(^|/)test_[^/]*\.py|golden[^/]*)$")

# Repositories retired before this layout; links into them are history.
RETIRED = ("open_plc_cube_ide", "IAPTranfer_Tool", "OpenPLC_Docs", "Arduino_Tools",
           "open_plc_arduino", "package_index_json")

CONTROL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# A home folder with a real name in it. Placeholders ("you", "<user>", "%USERNAME%",
# "$USER") and the system's own folders are fine.
_PLACEHOLDER_USER = r"(?!(?:you|user|username|name|me|runner|runneradmin|public|default|shared|all users)\b)(?![<%$])"
HOME = re.compile(r"(?i)(?:\b[a-z]:[\\/]+users[\\/]+|(?<![\w.])/c/users/|(?<![\w.])/home/|(?<![\w.:])/Users/)"
                  + _PLACEHOLDER_USER + r"[\w.-]{2,}")
WORKSPACE_ABS = re.compile(r"(?i)\b[a-z]:[\\/]+workspace\b|documents[\\/]+workspaces\b")
SCRATCH = re.compile(r"(?<![\w.])(?:\.\./)*(?:TMP|\.scratch)/(?:[^\s/`)'\"|]+/[^\s`)'\"|]+|[^\s/`)'\"|]+\.\w+)")
LEFTOVER = re.compile(r"(?i)(\.(bak|orig|rej|swp|swo)|~| - copy(\.\w+)?|\(\d\)\.\w+)$|(^|/)(\.ds_store|thumbs\.db|desktop\.ini)$")
MD_LINK = re.compile(r"\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
CODE_FENCE = re.compile(r"^\s*(```|~~~).*?^\s*\1", re.S | re.M)
CODE_SPAN = re.compile(r"`[^`\n]*`")


def repos(named):
    if named:
        out = [Path(r).resolve() for r in named]
    else:
        out = sorted(p for p in WORKSPACE.glob("OpenPLC_*") if (p / ".git").exists())
    missing = [r for r in out if not (r / ".git").exists()]
    return out, missing


def tracked(repo):
    """(path, index eol, worktree eol, attributes) for every file in the index."""
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "--eol", "-z"],
                         stdout=subprocess.PIPE, check=True).stdout.decode("utf-8", "replace")
    rows = []
    for rec in out.split("\0"):
        if "\t" not in rec:
            continue
        info, path = rec.split("\t", 1)
        parts = info.split()
        i_eol = parts[0][2:] if parts else ""
        w_eol = parts[1][2:] if len(parts) > 1 and parts[1].startswith("w/") else ""
        attr = info.split("attr/", 1)[1].strip() if "attr/" in info else ""
        rows.append((path, i_eol, w_eol, attr))
    return rows


def under(path, prefixes):
    return any(path.startswith(p) for p in prefixes)


def third_party(repo_name, path):
    return under(path, THIRD_PARTY.get(repo_name, ())) and not under(path, OWN_INSIDE_THIRD_PARTY)


def _path_variants(value):
    """A path as it may be written: either slash, any case is handled by the caller."""
    v = value.rstrip("\\/")
    return {v, v.replace("\\", "/"), v.replace("\\", "\\\\")}


def machine_values():
    """(literal, where it comes from) for everything this machine's local records hold."""
    vals = []
    me = getpass.getuser()
    host = socket.gethostname().split(".")[0]
    for v, src in ((me, "this login"), (host, "this computer's name")):
        if v and len(v) >= 4:
            vals.append((v, src))
    cfg_file = TEST_REPO / "config" / "machine.py"
    if cfg_file.is_file():
        for k, v in runpy.run_path(str(cfg_file)).items():
            if k.isupper() and isinstance(v, str) and len(v) >= 6 and ("\\" in v or "/" in v or k == "BOARD_UID"):
                vals += [(x, "$TEST config/machine.py %s" % k) for x in _path_variants(v)]
    porttool = WORKSPACE / "OpenPLC_PortsTestingTool"
    local = porttool / "tools" / "local.json"
    if local.is_file():
        for k, v in json.loads(local.read_text(encoding="utf-8")).items():
            if isinstance(v, str) and ("\\" in v or "/" in v):
                vals += [(x, "$PORTTOOL tools/local.json %s" % k) for x in _path_variants(v)]
    for rec in porttool.glob("Output/bin/*/stlink_swd.json"):
        try:
            for sn in json.loads(rec.read_text(encoding="utf-8")):
                vals.append((sn, "an ST-Link serial in this machine's SWD speed record"))
        except (OSError, ValueError):
            pass
    # Longest first, so a whole path is reported rather than the user name in it.
    seen, out = set(), []
    for v, src in sorted(vals, key=lambda t: -len(t[0])):
        if v.lower() not in seen:
            seen.add(v.lower())
            out.append((v, src))
    return out


def line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def check_repo(repo, local_values, problems):
    name = repo.name
    rows = tracked(repo)
    counts = dict.fromkeys(("control-char", "machine-value", "scratch-cite", "line-ending", "leftover", "dead-link"), 0)
    source = {v.lower(): src for v, src in local_values}
    local_re = re.compile(r"(?i)(?<![\w])(?:%s)(?![\w])" % "|".join(re.escape(v) for v, _ in local_values)) \
        if local_values else None

    def report(rule, path, line, what):
        problems.append("%-13s %s/%s%s: %s" % (rule, name, path, ":%d" % line if line else "", what))

    for path, i_eol, w_eol, attr in rows:
        full = repo / path
        if LEFTOVER.search(path):
            report("leftover", path, 0, "an editor or copy leftover is tracked")
        counts["leftover"] += 1
        if not full.is_file():
            continue
        try:
            data = full.read_bytes()
        except OSError:
            continue
        # Binary is what git calls binary for diffs: a NUL early on. Not git's
        # "-text" from ls-files --eol, which also counts a short file with one
        # control character as binary -- the very thing control-char is looking for.
        if b"\0" in data[:8000]:
            continue
        # line-ending: line endings
        is_script = path.endswith(".sh") or data.startswith(b"#!")
        if is_script and i_eol not in ("lf", "none", ""):
            report("line-ending", path, 0, "a shell script is %s in the repository; it must be LF" % i_eol.upper())
        if "eol=lf" in attr and w_eol not in ("lf", "none", ""):
            report("line-ending", path, 0, ".gitattributes pins it to LF but the work tree copy is %s "
                   "(git rm --cached it and check it out again)" % w_eol.upper())
        counts["line-ending"] += is_script or "eol=lf" in attr
        # control-char: control characters
        m = CONTROL.search(data)
        counts["control-char"] += 1
        if m:
            report("control-char", path, line_of(data.decode("utf-8", "replace"), m.start()),
                   "control character 0x%02X; write it as an escape" % data[m.start()])
        if third_party(name, path):
            continue
        text = data.decode("utf-8", "replace")
        # machine-value: machine-specific values
        if not under(path, DISCOVERY.get(name, ())):
            counts["machine-value"] += 1
            for rx, what in ((HOME, "a concrete user's home folder"),
                             (WORKSPACE_ABS, "an absolute workspace location")):
                for m in rx.finditer(text):
                    report("machine-value", path, line_of(text, m.start()), "%s: %s" % (what, m.group(0)))
            if local_re and not TEST_DATA.search(path):
                for m in local_re.finditer(text):
                    report("machine-value", path, line_of(text, m.start()),
                           "%s (%s)" % (m.group(0), source.get(m.group(0).lower(), "a local record")))
        if not path.lower().endswith((".md", ".txt")):
            continue
        # scratch-cite: scratch citations
        counts["scratch-cite"] += 1
        for m in SCRATCH.finditer(text):
            report("scratch-cite", path, line_of(text, m.start()), "cites a scratch file: %s" % m.group(0))
        # dead-link: relative markdown links
        if not path.lower().endswith(".md"):
            continue
        counts["dead-link"] += 1
        prose = CODE_FENCE.sub(lambda mm: re.sub(r"[^\n]", " ", mm.group(0)), text)
        prose = CODE_SPAN.sub(lambda mm: " " * len(mm.group(0)), prose)
        for m in MD_LINK.finditer(prose):
            url = m.group(1)
            if re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I) or url.startswith(("#", "/")):
                continue
            target = unquote(url.split("#", 1)[0].split("?", 1)[0])
            if not target or re.search(r"[<>*{}]", target):
                continue
            dest = (full.parent / target)
            if dest.exists():
                continue
            try:
                rel = dest.resolve().relative_to(WORKSPACE.resolve())
                if rel.parts and rel.parts[0] in RETIRED:
                    continue
            except ValueError:
                pass
            report("dead-link", path, line_of(text, m.start()), "link to a file that does not exist: %s" % url)
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", action="append", default=[], help="check only this repository (repeatable)")
    ap.add_argument("--list", action="store_true", help="print how many files each rule read, per repo")
    args = ap.parse_args()

    Section("P22  repository hygiene")
    targets, missing = repos(args.repo)
    if missing:
        for r in missing:
            Fail("not a git repository: %s" % r)
        return 2
    if not targets:
        Fail("no OpenPLC_* repository found beside %s" % TEST_REPO)
        return 2
    local_values = machine_values()
    problems = []
    for repo in targets:
        counts = check_repo(repo, local_values, problems)
        if args.list:
            print("  %-28s %s" % (repo.name, "  ".join("%s %d" % kv for kv in counts.items())))
    print("  %d repositories, %d machine-local values looked for" % (len(targets), len(local_values)))
    if problems:
        for p in problems:
            Fail("  " + p)
        Fail("%d violation(s); the rules are in this file's docstring and in "
             "$PROD/docs/engineering/HOW-TO-RUN-TESTS.md (P22)" % len(problems))
        return 1
    Ok("PASS - no control characters, machine values, scratch citations, CR in scripts, "
       "leftovers or dead links")
    return 0


if __name__ == "__main__":
    sys.exit(main())
