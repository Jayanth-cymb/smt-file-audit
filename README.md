# smt-file-audit

A small, **read-only** witness that runs next to smt-monitor. It never copies, moves or
deletes anything. It only lists folders and writes down when each file:

- appears in **source** (the machine share),
- appears in **dest1** and **dest2**,
- appears in **MES-Archive**,
- disappears from any of them.

With this log you can show the plant team, file by file, what the machine produced and
where it went. **If a file is not in the log, it never reached the source folder.**

Needs only Python 3.6+ (no pip install).

## Set up on the server

For LM1–LM4 on 3001-sr-mesgw a ready config exists: `cp config.lm.ini config.ini`, then `check` and `watch`.


```bash
# 1. copy this folder to the server, e.g. ~/smt-file-audit
# 2. make config.ini from smt-monitor's own config (find it with: sudo docker inspect <container> | grep config)
python3 file_audit.py import /path/to/smt-monitor/config.yaml
# 3. test that every folder can be read (needs the same /mnt shares the host has)
python3 file_audit.py check
# 4. try it; Ctrl+C to stop
python3 file_audit.py watch
```

Or write `config.ini` by hand from `config.example.ini` (use HOST paths).

Keep it running all the time with systemd (starts again after a reboot). First set
`User=` and the two paths in `smt-file-audit.service` to your user and folder:

```bash
sudo cp smt-file-audit.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now smt-file-audit
journalctl -u smt-file-audit -f      # watch it live
```

## Logs

One folder per line, one CSV per day (opens in Excel):

```
audit-logs/
  LMM2/LMM2_2026-12-15.csv                    every event for that line that day
  LMM2/tally_LMM2_2026-12-15_2026-12-15.csv   one row per file (made by `tally`)
  _watcher/_watcher_2026-12-15.csv            watcher START / STOP
  state.json                                  what is in each folder now (so a restart does not log everything again)
```

| column | meaning |
|---|---|
| time | when the audit saw it |
| line | line name from config.ini |
| place | source / dest1 / dest2 / archive |
| event | SEEN, GONE, ALREADY_THERE (was there at first start), FOLDER_ERROR / FOLDER_OK (share offline/back) |
| file, size_bytes, file_modified | the file (file_modified = when the machine wrote it) |

## Tally (for the plant team)

```bash
python3 file_audit.py tally                               # today, all lines
python3 file_audit.py tally --from 2026-12-14 --to 2026-12-15 --line LM1
```

This prints a summary and writes one table per line, `audit-logs/<LINE>/tally_<LINE>_<from>_<to>.csv`,
with one row per file: when it was seen in source, dest1, dest2 and archive, `minutes_source_to_dest1`,
and a status of `OK` or `MISSING: ...`. Files slower than 10 minutes are listed as `SLOW` on screen.

How to read it:
- **OK**: the file went everywhere.
- **"source not seen, but it is in archive"**: smt-monitor moved it before the next look. That is still fine, because only files from source end up in the archive.
- **MISSING: dest1, dest2**: the file was in source or archive but was never copied. That is our problem, so check it.
- **A file not in the tally at all**: it never appeared in source, so the machine did not write it.
- Files that are still waiting in source at the end of the range show as missing. Use a range that ends a bit later.

Find one file the plant team is asking about (part of the name is enough):

```bash
python3 file_audit.py find 20261214_0930
```

## Notes

- Polls source/dest1/dest2 every 5 s and MES-Archive every 30 s (`config.ini`). smt-monitor waits 60 s after copying before it archives, so 5 s is enough to catch files in source.
- Top-level files only, hidden files skipped (`.smt-staging`), same as smt-monitor.

## Change log

- 2026-12-14: first version: watch, tally, find; systemd unit.
- 2026-12-14: `import` (config.ini from smt-monitor config.yaml), `check` (test folders); fix: comments after values in config.ini.
- 2026-12-14: state.json saved at most once a minute (and on stop); LM archive polled every 60 s.
- 2026-12-14: fast on huge folders (names only, stat only new files); first start writes one ALREADY_THERE summary per dest/archive folder; check shows time per folder.
- 2026-12-14: one CSV per line per day (`audit-logs/<LINE>/`), tally per line with `minutes_source_to_dest1` and SLOW flag, `config.lm.ini` for LM1–LM4, import skips `enabled: false`.
- 2026-12-15: each folder is checked in its own thread (LM4's slow archive no longer delays the others); `archive_poll_seconds` can be set per line; LM config: poll 2 s, LMM1–LMM3 archive every 5 s (those archives are emptied within ~1 min, so 60 s missed about half the files).
