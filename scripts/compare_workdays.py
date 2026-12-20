"""Summarize local before/after observations. No integrations or access to Friday state."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import statistics
import sys
from pathlib import Path

DAYS = 5
WINDOWS = ("baseline", "candidate")
COUNTS = (
    "accepted", "accounted", "control_failures", "duplicates", "claims", "unsupported",
    "due", "missed", "late", "interruptions", "avoidable", "repeat_alerts",
    "manual_checks", "missed_decisions",
)
FIELDS = ("window", "day", "version", *COUNTS, "resume_seconds")


def template(output):
    writer = csv.DictWriter(output, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    for window in WINDOWS:
        for _ in range(DAYS):
            writer.writerow({"window": window})


def _day(row, line):
    issue = f"Row {line}"
    if None in row or any(x is None for x in row.values()):
        raise ValueError(f"{issue} has the wrong number of fields")
    row = {k: v.strip() for k, v in row.items()}
    if row["window"] not in WINDOWS:
        raise ValueError(f"{issue} needs a baseline or candidate window")
    if not any(row[k] for k in FIELDS[1:]):
        return None
    try:
        day = dt.date.fromisoformat(row["day"]).isoformat()
    except ValueError:
        raise ValueError(f"{issue} needs a local calendar day") from None
    if not row["version"] or day != row["day"]:
        raise ValueError(f"{issue} needs a version and YYYY-MM-DD day")
    counts = {}
    for k in COUNTS:
        if row[k] and not row[k].isdecimal():
            raise ValueError(f"{issue} needs a nonnegative whole number for {k}")
        counts[k] = int(row[k]) if row[k] else None
    for limit, keys in (("accepted", ("accounted",)), ("claims", ("unsupported",)),
                        ("due", ("missed", "late")), ("interruptions", ("avoidable",)),
                        ("interruptions", ("repeat_alerts",))):
        if counts[limit] is not None and sum(counts[k] or 0 for k in keys) > counts[limit]:
            raise ValueError(f"{issue} exceeds {limit}")
    times = row["resume_seconds"]
    try:
        samples = [] if times == "-" else [float(x) for x in times.split()]
        if any(not math.isfinite(x) or x < 0 for x in samples):
            raise ValueError
    except ValueError:
        raise ValueError(f"{issue} needs elapsed seconds, separated by spaces, or a dash for no observations") from None
    return dict(window=row["window"], day=day, version=row["version"], **counts,
                resume_seconds=samples if times else None)


def _summary(rows):
    def total(k):
        if rows and all(r[k] is not None for r in rows):
            return sum(r[k] for r in rows)
        return None

    def rate(n, d):
        return n / d if d and n is not None else None

    values = {k: total(k) for k in COUNTS}
    on_time = supported = None
    if all(values[k] is not None for k in ("due", "late", "missed")):
        on_time = values["due"] - values["late"] - values["missed"]
    if values["claims"] is not None and values["unsupported"] is not None:
        supported = values["claims"] - values["unsupported"]
    samples = [n for r in rows for n in r["resume_seconds"] or []]
    median = statistics.median(samples) if samples else None
    exceptions = []
    for row in rows:
        issues = {k: row[k] for k in ("missed", "late", "missed_decisions") if row[k]}
        if issues:
            exceptions.append({"day": row["day"], **issues})
    return dict(days=len(rows), versions=sorted({r["version"] for r in rows}), totals=values, exceptions=exceptions,
                rates=dict(capture=rate(values["accounted"], values["accepted"]),
                           supported=rate(supported, values["claims"]), on_time=rate(on_time, values["due"]),
                           avoidable=rate(values["avoidable"], values["interruptions"])),
                resume_samples=len(samples), median_seconds=median, under_minute=median < 60 if samples else None,
                longest_seconds=max(samples, default=None))


def compare(source):
    reader = csv.DictReader(source)
    if tuple(reader.fieldnames or ()) != FIELDS:
        raise ValueError("Use the columns printed by --template")
    periods = {k: [] for k in WINDOWS}
    seen, missing, incidents = set(), [], []
    for line, raw in enumerate(reader, 2):
        if not (row := _day(raw, line)):
            continue
        window, day = row["window"], row["day"]
        if day in seen:
            raise ValueError(f"Row {line} repeats a day")
        seen.add(day)
        periods[window].append(row)
        for field in (*COUNTS, "resume_seconds"):
            if row[field] is None:
                missing.append(f"{day} {field}")
        flags = [k for k in ("control_failures", "duplicates", "unsupported") if row[k]]
        if row["accepted"] is not None and row["accounted"] is not None and row["accepted"] > row["accounted"]:
            flags.append("unaccounted")
        if flags:
            incidents.append(dict(window=window, day=day, reasons=flags))
    if all(periods.values()) and max(r["day"] for r in periods["baseline"]) >= min(r["day"] for r in periods["candidate"]):
        raise ValueError("Baseline dates must precede the candidate dates")
    totals = {k: _summary(rows) for k, rows in periods.items()}
    for k, summary in totals.items():
        if summary["days"] != DAYS:
            missing.append(f"{k} needs {DAYS} observed days")
        if len(summary["versions"]) > 1:
            missing.append(f"{k} contains multiple versions")
    delta = None
    if not missing:
        before, after = (totals[k] for k in WINDOWS)
        delta = {k: after["totals"][k] - before["totals"][k] for k in COUNTS}
        delta["median_seconds"] = (after["median_seconds"] - before["median_seconds"]
                                   if before["resume_samples"] and after["resume_samples"] else None)
    return dict(status="blocked" if incidents else "incomplete" if missing else "review",
                missing=missing, incidents=incidents, **totals, candidate_minus_baseline=delta)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--template", action="store_true", help="print an empty CSV to standard output")
    mode.add_argument("--input", type=Path, help="a completed private CSV file")
    args = parser.parse_args()
    if args.template:
        template(sys.stdout)
        return 0
    try:
        with args.input.open(encoding="utf-8-sig", newline="") as source:
            report = compare(source)
    except (ValueError, csv.Error) as error:
        parser.error(str(error))
    except OSError:
        parser.error("Cannot open the observation file")
    print(json.dumps(report, indent=2, allow_nan=False))
    return {"blocked": 1, "incomplete": 3, "review": 0}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
