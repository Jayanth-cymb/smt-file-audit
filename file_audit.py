#!/usr/bin/env python3
"""
smt-file-audit: an independent witness for smt-monitor.

It only LOOKS at folders (never copies, moves or deletes anything) and writes
down when each file appears in and disappears from:
    source  ->  dest1  ->  dest2  ->  MES-Archive

Commands:
    python3 file_audit.py watch                      keep watching and logging (run this all the time)
    python3 file_audit.py tally  [--from D] [--to D] [--line NAME]
                                                     one row per file: when it was seen in each place
    python3 file_audit.py find   TEXT                every log line for files whose name contains TEXT

Only the Python standard library is used (Python 3.6+).
"""

import argparse
import glob
import configparser
import csv
import datetime as dt
import json
import os
import re
import signal
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PLACES = ["source", "dest1", "dest2", "archive"]
SLOW_MINUTES = 10
SMT_LOG_DEFAULT = "/mnt/miraieproapp/service-logs/driver/smtFC/app.log*"  # tally flags files that took longer than this from source to dest1
LOG_FIELDS = ["time", "line", "place", "event", "file", "size_bytes", "file_modified", "note"]

# Events written to the log:
#   SEEN          file appeared in this folder
#   GONE          file is no longer in this folder (moved or cleaned up)
#   ALREADY_THERE file was already there when watching started for the first time (time not exact)
#   FOLDER_ERROR  folder could not be read (share offline, path wrong, ...)
#   FOLDER_OK     folder readable again
#   START / STOP  the watcher itself started or stopped


def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- config

def load_config(path):
    if not os.path.isfile(path):
        sys.exit("Config file not found: %s (copy config.example.ini to config.ini)" % path)
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";",))
    cp.optionxform = str  # keep key case
    cp.read(path, encoding="utf-8")
    s = cp["settings"] if cp.has_section("settings") else {}
    cfg = {
        "poll_seconds": float(s.get("poll_seconds", "5")),
        "archive_poll_seconds": float(s.get("archive_poll_seconds", "30")),
        "log_dir": os.path.join(HERE, s.get("log_dir", "audit-logs")),
        "extensions": [e.strip().lower().lstrip(".") for e in s.get("extensions", "csv").split(",") if e.strip()],
        "lines": {},
        "line_archive_poll": {},  # per-line archive_poll_seconds override
    }
    for sec in cp.sections():
        if sec == "settings":
            continue
        folders = {p: cp[sec].get(p, "").strip() for p in PLACES}
        folders = {p: f for p, f in folders.items() if f}
        if "source" not in folders:
            sys.exit("Line [%s] has no 'source' folder in the config" % sec)
        cfg["lines"][sec] = folders
        if cp[sec].get("archive_poll_seconds", "").strip():
            cfg["line_archive_poll"][sec] = float(cp[sec]["archive_poll_seconds"])
    if not cfg["lines"]:
        sys.exit("No lines in the config: add a [LINE_NAME] section")
    return cfg


# --------------------------------------------------------------------------- log writing

class AuditLog:
    """Appends events to audit-logs/<LINE>/<LINE>_YYYY-MM-DD.csv: one CSV per line per day (opens in Excel).
    Events of the watcher itself (START/STOP) go to audit-logs/_watcher/."""

    def __init__(self, log_dir):
        self.log_dir = log_dir
        os.makedirs(log_dir, exist_ok=True)

    def write(self, line, place, event, file="", size="", modified="", note=""):
        stamp = now_str()
        folder = line if line != "-" else "_watcher"
        os.makedirs(os.path.join(self.log_dir, folder), exist_ok=True)
        path = os.path.join(self.log_dir, folder, "%s_%s.csv" % (folder, stamp[:10]))
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(LOG_FIELDS)
            w.writerow([stamp, line, place, event, file, size, modified, note])
        print("%s  %-10s %-8s %-13s %s %s" % (stamp, line, place, event, file, note), flush=True)


# --------------------------------------------------------------------------- watching

def list_files(folder, extensions):
    """Names of top-level files only (same as smt-monitor). Names only: no per-file stat, so a huge
    MES-Archive on a network share stays fast."""
    out = set()
    with os.scandir(folder) as it:
        for e in it:
            if e.name.startswith("."):
                continue  # skip .smt-staging and other hidden things
            if extensions and e.name.rsplit(".", 1)[-1].lower() not in extensions:
                continue
            try:
                if e.is_file():
                    out.add(e.name)
            except OSError:
                continue  # file vanished while listing
    return out


def file_info(folder, name):
    """(size, modified) of one file, or ('', '') if it is already gone."""
    try:
        st = os.stat(os.path.join(folder, name))
        return st.st_size, dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return "", ""


def watch(cfg):
    log = AuditLog(cfg["log_dir"])
    state_path = os.path.join(cfg["log_dir"], "state.json")
    first_run = not os.path.exists(state_path)
    try:
        with open(state_path, encoding="utf-8") as fh:
            known = json.load(fh)  # {"LM1|source": {"name": [size, modified]}}
    except (OSError, ValueError):
        known = {}

    stop = {"now": False}

    def on_signal(*_):
        stop["now"] = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    log.write("-", "-", "START", note="watching %d line(s); first run=%s" % (len(cfg["lines"]), first_run))
    lock = threading.Lock()  # guards `known`, the CSV files and state.json
    dirty = {"v": False}

    def save_state():
        tmp = state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(known, fh, separators=(",", ":"))
        os.replace(tmp, state_path)

    def poll_folder(line, place, folder, every):
        """One thread per folder, so a slow folder (LM4's 200k-file archive) never delays the others."""
        key = "%s|%s" % (line, place)
        bad = False
        while not stop["now"]:
            t0 = time.time()
            try:
                current = list_files(folder, cfg["extensions"])
            except OSError as err:
                if not bad:
                    bad = True
                    with lock:
                        log.write(line, place, "FOLDER_ERROR", note="%s: %s" % (folder, err))
                current = None
            if current is not None:
                with lock:
                    if bad:
                        bad = False
                        log.write(line, place, "FOLDER_OK", note=folder)
                    before = known.get(key)
                if before is None:
                    # never listed this folder before: record what is already there
                    if first_run and place != "source":
                        # dest/archive can hold thousands of old files: one summary line, no per-file rows
                        new_state = {n: ["", ""] for n in current}
                        with lock:
                            log.write(line, place, "ALREADY_THERE", note="%d files already in %s" % (len(current), folder))
                    else:
                        event = "ALREADY_THERE" if first_run else "SEEN"
                        new_state = {}
                        for name in sorted(current):
                            new_state[name] = list(file_info(folder, name))
                            with lock:
                                log.write(line, place, event, name, *new_state[name])
                else:
                    new_state = dict((n, before[n]) for n in current if n in before)
                    for name in sorted(current - set(before)):
                        new_state[name] = list(file_info(folder, name))
                        with lock:
                            log.write(line, place, "SEEN", name, *new_state[name])
                    with lock:
                        for name in sorted(set(before) - current):
                            size, mod = before[name]
                            log.write(line, place, "GONE", name, size, mod)
                if before != new_state:
                    with lock:
                        known[key] = new_state
                        dirty["v"] = True
            # wait until the next poll, but wake up quickly on stop
            while not stop["now"] and time.time() - t0 < every:
                time.sleep(0.2)

    threads = []
    for line, folders in cfg["lines"].items():
        for place, folder in folders.items():
            if place == "archive":
                every = cfg["line_archive_poll"].get(line, cfg["archive_poll_seconds"])
            else:
                every = cfg["poll_seconds"]
            th = threading.Thread(target=poll_folder, args=(line, place, folder, every), daemon=True)
            th.start()
            threads.append(th)

    # state.json can hold 200k+ archive names: save at most once a minute (and on stop)
    last_save = time.time()
    while not stop["now"]:
        time.sleep(0.5)
        if time.time() - last_save >= 60:
            with lock:
                if dirty["v"]:
                    save_state()
                    dirty["v"] = False
            last_save = time.time()

    for th in threads:
        th.join(timeout=30)
    with lock:
        if dirty["v"]:
            save_state()
        log.write("-", "-", "STOP")


# --------------------------------------------------------------------------- reading logs

def read_logs(log_dir, date_from=None, date_to=None):
    if not os.path.isdir(log_dir):
        sys.exit("No logs yet in %s" % log_dir)
    paths = []
    for folder in sorted(os.listdir(log_dir)):
        sub = os.path.join(log_dir, folder)
        if not os.path.isdir(sub) or folder == "_watcher":
            continue
        for fn in os.listdir(sub):
            # event logs are <LINE>_YYYY-MM-DD.csv (tally_*.csv files are reports, skip them)
            if fn.startswith("tally_") or not fn.endswith(".csv") or not fn.startswith(folder + "_"):
                continue
            day = fn[-14:-4]
            if (date_from and day < date_from) or (date_to and day > date_to):
                continue
            paths.append((day, os.path.join(sub, fn)))
    for _, path in sorted(paths):
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                yield row


def minutes_between(a, b):
    """Minutes from time string a to b ('YYYY-MM-DD HH:MM:SS...'), or '' if either is missing."""
    if not a or not b:
        return ""
    fmt = "%Y-%m-%d %H:%M:%S"
    d = dt.datetime.strptime(b[:19], fmt) - dt.datetime.strptime(a[:19], fmt)
    return round(d.total_seconds() / 60, 1)


def seconds_between(a, b):
    """Seconds from time string a to b, or '' if either is missing."""
    if not a or not b:
        return ""
    fmt = "%Y-%m-%d %H:%M:%S"
    return int((dt.datetime.strptime(b[:19], fmt) - dt.datetime.strptime(a[:19], fmt)).total_seconds())


def smt_archived_names(pattern, date_from, date_to):
    """Names smt-monitor itself archived, from its app.log ('Archived file for mount X: path').
    Returns {(mount, file name)}, or None if no log is found. app.log-YYYY-MM-DD holds the day before
    (UTC), so read the rotated files from date_from to date_to + 2 days, plus the live app.log."""
    paths = sorted(glob.glob(pattern))
    if not paths:
        return None
    d0 = dt.date.fromisoformat(date_from)
    d1 = dt.date.fromisoformat(date_to) + dt.timedelta(days=2)
    use = []
    for path in paths:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
        if not m or d0 <= dt.date.fromisoformat(m.group(1)) <= d1:
            use.append(path)
    found = set()
    rx = re.compile(r"Archived file for mount (\S+): (.+)$")
    for path in use:
        print("  reading smt-monitor log %s" % path, flush=True)
        with open(path, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if "Archived file for mount" not in ln:
                    continue
                m = rx.search(ln.rstrip())
                if m:
                    found.add((m.group(1), os.path.basename(m.group(2).strip())))
    return found


# What happened to a file, in plain words (the plant takes files out of MES-Archive, so a missing
# archive sighting is no problem: what counts is whether we copied it to dest1/dest2).
RESULT_HELP = {
    "COPIED": "copied to dest1 and dest2",
    "PARTLY_COPIED": "copied to only one of dest1/dest2",
    "NOT_COPIED_MOVED_TO_ARCHIVE": "never reached dest1/dest2; it went to MES-Archive without us",
    "NOT_COPIED_YET": "seen only in source (still waiting, or removed by someone else)",
}


def tally(cfg, date_from, date_to, only_line, out_path, smt_log):
    files = {}  # (line, name) -> info
    # also read the day before, so a file copied at 23:59 and archived at 00:00 is not shown as "not copied";
    # only files first seen inside the range are reported
    day_before = (dt.date.fromisoformat(date_from) - dt.timedelta(days=1)).isoformat()
    for r in read_logs(cfg["log_dir"], day_before, date_to):
        if r["event"] not in ("SEEN", "ALREADY_THERE") or not r["file"]:
            continue
        if only_line and r["line"] != only_line:
            continue
        info = files.setdefault((r["line"], r["file"]), {"size": r["size_bytes"]})
        col = r["place"]
        if col not in info:  # keep first sighting
            info[col] = r["time"] + (" (already there)" if r["event"] == "ALREADY_THERE" else "")
    files = {k: v for k, v in files.items()
             if min(t[:10] for p, t in v.items() if p in PLACES) >= date_from}

    smt = None
    if smt_log:
        smt = smt_archived_names(smt_log, date_from, date_to)
        if smt is None:
            print("  (no smt-monitor log found at %s: column smt_monitor_archived left empty)" % smt_log)

    lines_cfg = cfg["lines"]
    rows = []
    for (line, name), info in sorted(files.items(), key=lambda kv: (kv[0][0], min(v for k, v in kv[1].items() if k in PLACES))):
        has = lambda p: p in info
        want_dests = [p for p in ("dest1", "dest2") if p in lines_cfg.get(line, {})] or ["dest1", "dest2"]
        got = [p for p in want_dests if has(p)]
        if len(got) == len(want_dests):
            result = "COPIED"
        elif got:
            result = "PARTLY_COPIED"
        elif has("archive"):
            result = "NOT_COPIED_MOVED_TO_ARCHIVE"
        else:
            result = "NOT_COPIED_YET"
        by_smt = "" if smt is None else ("yes" if (line, name) in smt else "no")
        note = RESULT_HELP[result]
        if result == "NOT_COPIED_MOVED_TO_ARCHIVE":
            gap = seconds_between(info.get("source", ""), info.get("archive", ""))
            note += ("; in archive %s s after it was seen in source" % gap) if gap != "" else "; never seen in source"
            if by_smt == "no":
                note += "; smt-monitor did not archive it"
        elif has("archive") and by_smt == "no":
            note += "; but moved to MES-Archive by someone else (smt-monitor did not archive it)"
        rows.append([line, name, info.get("size", "")] + [info.get(p, "") for p in PLACES]
                    + [minutes_between(info.get("source", ""), info.get("dest1", "")),
                       seconds_between(info.get("source", ""), info.get("archive", "")),
                       by_smt, result, note])

    header = ["line", "file", "size_bytes", "seen_in_source", "seen_in_dest1", "seen_in_dest2", "seen_in_archive",
              "minutes_source_to_dest1", "seconds_source_to_archive", "smt_monitor_archived", "result", "note"]
    I_MIN, I_RESULT = 7, 10
    # one tally CSV per line: audit-logs/<LINE>/tally_<LINE>_<from>_<to>.csv (or one file if --out is given)
    groups = {}
    for r in rows:
        groups.setdefault(r[0], []).append(r)
    targets = {out_path: rows} if out_path else {
        os.path.join(cfg["log_dir"], line, "tally_%s_%s_%s.csv" % (line, date_from, date_to)): grp
        for line, grp in groups.items()}
    for path, grp in targets.items():
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(grp)

    # short summary on screen
    print("Tally %s .. %s%s" % (date_from or "start", date_to or "now", (" line " + only_line) if only_line else ""))
    by_line = {}
    for r in rows:
        s = by_line.setdefault(r[0], {"files": 0, "source": 0, "dest1": 0, "dest2": 0, "archive": 0,
                                      "results": {}, "problems": [], "slow": 0})
        s["files"] += 1
        for i, p in enumerate(PLACES):
            if r[3 + i]:
                s[p] += 1
        s["results"][r[I_RESULT]] = s["results"].get(r[I_RESULT], 0) + 1
        if r[I_RESULT] != "COPIED":
            s["problems"].append((r[1], r[I_RESULT], r[-1]))
        if r[I_MIN] != "" and r[I_MIN] > SLOW_MINUTES:
            s["slow"] += 1
    for line, s in sorted(by_line.items()):
        print("\n  %s: %d files | seen in source %d | dest1 %d | dest2 %d | archive %d"
              % (line, s["files"], s["source"], s["dest1"], s["dest2"], s["archive"]))
        for res in RESULT_HELP:
            if s["results"].get(res):
                print("     %-28s %5d   (%s)" % (res, s["results"][res], RESULT_HELP[res]))
        if s["slow"]:
            print("     SLOW (> %d min to dest1)        %5d" % (SLOW_MINUTES, s["slow"]))
        for name, res, note in s["problems"][:20]:
            print("       ! %s  %s: %s" % (name, res, note))
        if len(s["problems"]) > 20:
            print("       ... %d more in the CSV" % (len(s["problems"]) - 20))
    print("\nTables written:")
    for path in targets:
        print("  " + path)


def find(cfg, text):
    text = text.lower()
    hits = 0
    for r in read_logs(cfg["log_dir"]):
        if text in r["file"].lower():
            print("%s  %-10s %-8s %-13s %s  %s bytes" % (r["time"], r["line"], r["place"], r["event"], r["file"], r["size_bytes"]))
            hits += 1
    if not hits:
        print("No file containing '%s' was ever seen in any watched folder." % text)


# --------------------------------------------------------------------------- import from smt-monitor

def read_smt_mounts(yaml_path):
    """Tiny reader for the 'mounts:' list of smt-monitor's config.yaml (no PyYAML needed)."""
    mounts, cur, in_mounts = [], None, False
    with open(yaml_path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            text = line.split(" #", 1)[0].rstrip() if not line.lstrip().startswith("#") else ""
            if not text.strip():
                continue
            indent = len(text) - len(text.lstrip())
            if indent == 0:
                in_mounts = text.startswith("mounts:")
                continue
            if not in_mounts:
                continue
            body = text.strip()
            if body.startswith("- "):
                cur = {}
                mounts.append(cur)
                body = body[2:].strip()
            if cur is not None and ":" in body:
                key, val = body.split(":", 1)
                val = val.strip().strip('"').strip("'")
                cur[key.strip()] = val.replace("\\\\", "\\")
    return mounts


def import_config(yaml_path, out_path):
    if os.path.exists(out_path):
        sys.exit("%s already exists; delete or rename it first" % out_path)
    mounts = read_smt_mounts(yaml_path)
    if not mounts:
        sys.exit("No mounts found in %s" % yaml_path)
    lines = [
        "; made by: file_audit.py import %s" % yaml_path,
        "[settings]",
        "poll_seconds = 5",
        "archive_poll_seconds = 30",
        "extensions = csv",
        "log_dir = audit-logs",
        "",
    ]
    used = set()
    for m in mounts:
        if m.get("enabled", "true").lower() == "false":
            continue
        name = m.get("name") or m.get("id") or "mount"
        if name in used:
            name = "%s_%s" % (name, m.get("id", len(used)))
        used.add(name)
        lines.append("[%s]" % name)
        for place in PLACES:
            if m.get(place):
                lines.append("%-7s = %s" % (place, m[place]))
        lines.append("")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print("Wrote %s with %d line(s): %s" % (out_path, len(used), ", ".join(sorted(used))))
    print("Check the paths, then run: python3 file_audit.py check")


def check(cfg):
    """Show whether every folder in config.ini can be read, and how many files it has now."""
    bad = 0
    for line, folders in cfg["lines"].items():
        for place, folder in folders.items():
            try:
                t0 = time.time()
                n = len(list_files(folder, cfg["extensions"]))
                took = time.time() - t0
                print("  OK    %-12s %-8s %7d files  %5.1fs  %s" % (line, place, n, took, folder), flush=True)
            except OSError as err:
                bad += 1
                print("  FAIL  %-12s %-8s %s  (%s)" % (line, place, folder, err.strerror))
    print("\n%d folder(s) cannot be read." % bad if bad else "\nAll folders readable.")


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Independent file log for smt-monitor (read-only).")
    ap.add_argument("--config", default=os.path.join(HERE, "config.ini"))
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("watch", help="watch folders and log (run all the time)")
    t = sub.add_parser("tally", help="table of every file and where/when it was seen")
    t.add_argument("--from", dest="date_from", help="YYYY-MM-DD (default: today)")
    t.add_argument("--to", dest="date_to", help="YYYY-MM-DD (default: same as --from)")
    t.add_argument("--line", help="only this line, e.g. LM1")
    t.add_argument("--smt-log", default=SMT_LOG_DEFAULT,
                   help="smt-monitor app.log files to cross-check (glob); '' to skip. Default: %(default)s")
    t.add_argument("--out", help="one CSV for all lines (default: one per line, audit-logs/<LINE>/tally_<LINE>_<from>_<to>.csv)")
    f = sub.add_parser("find", help="history of one file (part of its name is enough)")
    f.add_argument("text")
    im = sub.add_parser("import", help="make config.ini from smt-monitor's config.yaml")
    im.add_argument("yaml")
    sub.add_parser("check", help="test that every folder in config.ini can be read")
    args = ap.parse_args()

    if args.cmd == "import":
        import_config(args.yaml, args.config)
        return
    cfg = load_config(args.config)
    if args.cmd == "check":
        check(cfg)
    elif args.cmd == "watch":
        watch(cfg)
    elif args.cmd == "tally":
        d_from = args.date_from or dt.date.today().isoformat()
        d_to = args.date_to or d_from
        tally(cfg, d_from, d_to, args.line, args.out, args.smt_log)
    elif args.cmd == "find":
        find(cfg, args.text)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
