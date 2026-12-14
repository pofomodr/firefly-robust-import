#!/usr/bin/env python3
"""Chunked CSV importer for Firefly III.

Reads a (very large) CSV file as a stream, groups transactions into
batches of at most 50 and pushes each batch to the Firefly III API.
Because each HTTP call is small and the script runs from the CLI,
web-server timeouts (the reason the built-in importer fails on big
files) no longer apply. Progress is saved to a state file, so an
interrupted run resumes where it stopped.

Requires: Python 3.8+ (stdlib only, requests not needed: urllib is used).

Usage:
    python3 firefly_csv_import.py import.csv --url http://ff3.local --token XXX \
        --date-format "d/m/Y" --mapping mapping.json
    python3 firefly_csv_import.py import.csv ... --resume
    python3 firefly_csv_import.py import.csv ... --dry-run
"""

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request

BATCH_SIZE = 50          # Firefly III hard limit: max 50 transaction "splits" per call
RETRY_MAX = 5
RETRY_WAIT = 2           # seconds, doubles each retry
API_PATH = "/api/v1/transactions"


# ---------------------------------------------------------------- API client

class Firefly:
    def __init__(self, base_url, token, dry_run=False, verify=None):
        self.base = base_url.rstrip("/")
        self.dry_run = dry_run
        self.headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def push_batch(self, payload):
        """POST one batch. Returns (ok, message)."""
        if self.dry_run:
            return True, "dry-run"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base + API_PATH, data=body,
                                     headers=self.headers, method="POST")
        attempt = 0
        while True:
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    json.loads(resp.read().decode("utf-8"))
                return True, "ok"
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")
                if 400 <= e.code < 500 and e.code not in (408, 429):
                    return False, "HTTP %d: %s" % (e.code, detail[:500])
                if attempt >= RETRY_MAX:
                    return False, "HTTP %d after %d retries: %s" % (e.code, RETRY_MAX, detail[:500])
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt >= RETRY_MAX:
                    return False, "connection error: %s" % e
            attempt += 1
            time.sleep(RETRY_WAIT * (2 ** (attempt - 1)))


# ------------------------------------------------------------ row -> payload

def php_date_to_python(fmt):
    """Translate a PHP date format string to Python strftime."""
    table = {
        "d": "%d", "j": "%-d", "m": "%m", "n": "%-m", "Y": "%Y", "y": "%y",
        "H": "%H", "G": "%-H", "i": "%M", "s": "%S",
    }
    out, i = [], 0
    while i < len(fmt):
        c = fmt[i]
        if c == "\\":            # escaped literal in PHP formats
            i += 1
            if i < len(fmt):
                out.append(fmt[i])
        elif c in table:
            out.append(table[c])
        else:
            out.append(c)
        i += 1
    return "".join(out)


def build_split(row, headers, mapping, date_fmt):
    """Convert one CSV row to a Firefly III transaction-split dict."""
    rec = dict(zip(headers, row))
    get = lambda k: (rec.get(mapping.get(k, k) or "") or "").strip()

    ttype = (get("type") or "withdrawal").lower()
    if ttype not in ("withdrawal", "deposit", "transfer"):
        ttype = "withdrawal"

    split = {
        "type": ttype,
        "date": get("date"),
        "amount": get("amount"),
        "description": get("description") or "(no description)",
        "currency_code": get("currency_code") or None,
        "foreign_currency_code": get("foreign_currency_code") or None,
        "foreign_amount": get("foreign_amount") or None,
        "category_name": get("category_name") or None,
        "budget_name": get("budget_name") or None,
        "bill_name": get("bill_name") or None,
        "tags": [t for t in get("tags").split(",") if t],
        "notes": get("notes") or None,
    }
    src = get("source_account")
    dst = get("destination_account")
    if src:
        split["source_name"] = src
    if dst:
        split["destination_name"] = dst
    src_iban = get("source_account_iban")
    dst_iban = get("destination_account_iban")
    if src_iban:
        split["source_iban"] = src_iban
    if dst_iban:
        split["destination_iban"] = dst_iban
    split = {k: v for k, v in split.items() if v is not None and v != []}
    return split, get("transaction_journal_id") or None


def validate_date(split, py_fmt):
    import datetime
    try:
        datetime.datetime.strptime(split["date"], py_fmt)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- state file

class State:
    def __init__(self, path):
        self.path = path
        self.done_rows = 0
        self.errors = []
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                self.done_rows = data.get("done_rows", 0)
                self.errors = data.get("errors", [])
            except (json.JSONDecodeError, OSError):
                pass

    def save(self, done_rows, errors):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"done_rows": done_rows, "errors": errors}, fh)
        os.replace(tmp, self.path)


SETTINGS_KEYS = {
    "url": "url", "token": "token", "mapping": "mapping",
    "mapping_file": "mapping", "date_format": "date_format",
    "delimiter": "delimiter", "encoding": "encoding",
    "error_file": "error_file", "apply": "apply", "resume": "resume",
}


def load_settings(path):
    """Load a settings JSON file and return a dict of option name -> value."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise SystemExit("Settings file %s must contain a JSON object" % path)
    settings = {}
    for key, arg in SETTINGS_KEYS.items():
        if key in data:
            settings[arg] = data[key]
    unknown = sorted(set(data) - set(SETTINGS_KEYS))
    if unknown:
        print("Warning: unknown settings ignored: %s" % ", ".join(unknown), file=sys.stderr)
    return settings


def load_mapping(value):
    """Value may be inline JSON, a mapping object (from settings) or a file path."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if value.strip().startswith("{"):
        return json.loads(value)
    with open(value, encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Chunked CSV importer for Firefly III")
    ap.add_argument("csv_file")
    ap.add_argument("--settings", help="JSON settings file with any of the options below "
                                       "(command-line arguments take precedence)")
    ap.add_argument("--url", help="Firefly III base URL, e.g. http://firefly.local")
    ap.add_argument("--token", help="Personal access token (OAuth > personal access tokens)")
    ap.add_argument("--mapping", help="Inline JSON or JSON file: maps Firefly roles to CSV column headers")
    ap.add_argument("--date-format", help="PHP-style date format of the date column (default Y-m-d)")
    ap.add_argument("--delimiter", help="CSV delimiter (default ,)")
    ap.add_argument("--encoding", help="CSV file encoding (default utf-8)")
    ap.add_argument("--error-file", help="JSON file to write rejected rows to (default <csv>.errors.json)")
    ap.add_argument("--apply", action="store_true", help="Actually POST to Firefly III (default: dry-run to stderr only)")
    ap.add_argument("--resume", action="store_true", help="Skip the first N rows recorded in the state file")
    ap.add_argument("--retry-errors", action="store_true",
                    help="Re-push only the failed batches from the errors file, then update it")
    args = ap.parse_args()

    settings = {}
    if args.settings:
        settings = load_settings(args.settings)
    else:
        # look for settings.json next to the CSV as a convenience default
        default_settings = os.path.join(os.path.dirname(os.path.abspath(args.csv_file)), "settings.json")
        if os.path.exists(default_settings):
            settings = load_settings(default_settings)

    for arg, value in settings.items():
        if getattr(args, arg) in (None, False):
            setattr(args, arg, value)

    if not args.url or not args.token:
        ap.error("--url and --token are required (directly or via a settings file)")

    mapping = load_mapping(args.mapping)
    args.date_format = args.date_format or "Y-m-d"
    args.delimiter = args.delimiter or ","
    args.encoding = args.encoding or "utf-8"
    py_fmt = php_date_to_python(args.date_format)
    state = State((args.error_file or args.csv_file) + ".state.json")
    err_path = args.error_file or (args.csv_file + ".errors.json")

    ff = Firefly(args.url, args.token, dry_run=not args.apply)

    if args.retry_errors:
        if not os.path.exists(err_path):
            print("No errors file found at %s" % err_path)
            return
        with open(err_path, encoding="utf-8") as fh:
            old_errors = json.load(fh)
        retry = [e for e in old_errors if e.get("rows")]
        kept = [e for e in old_errors if not e.get("rows")]
        print("Retrying %d failed batches (%d rows) from %s"
              % (len(retry), sum(len(e["rows"]) for e in retry), err_path))
        still_failed = []
        pushed = 0
        for e in retry:
            payload = {"error_if_duplicate_hash": True, "transactions": e["rows"]}
            ok, msg = ff.push_batch(payload)
            if ok:
                pushed += len(e["rows"])
            else:
                still_failed.append(e)
        with open(err_path, "w", encoding="utf-8") as fh:
            json.dump(kept + still_failed, fh, indent=2, ensure_ascii=False)
        print("Done: %d transactions pushed, %d batches still failing%s."
              % (pushed, len(still_failed), " (DRY RUN)" if not args.apply else ""))
        if still_failed:
            print("Remaining failures written to %s" % err_path)
            sys.exit(1)
        return

    errors = list(state.errors)
    batch, batch_first = [], None
    skipped = 0
    done = 0
    total_pushed = 0

    def flush():
        nonlocal batch, batch_first, total_pushed
        if not batch:
            return
        payload = {"error_if_duplicate_hash": True, "transactions": batch}
        ok, msg = ff.push_batch(payload)
        if ok:
            total_pushed += len(batch)
        else:
            errors.append({"first_row": batch_first, "error": msg, "rows": batch})
        batch, batch_first = [], None

    with open(args.csv_file, newline="", encoding=args.encoding) as fh:
        reader = csv.reader(fh, delimiter=args.delimiter)
        headers = next(reader)
        for idx, row in enumerate(reader, start=2):
            if args.resume and skipped < state.done_rows:
                skipped += 1
                continue
            if not any(cell.strip() for cell in row):
                continue
            split, journal_id = build_split(row, headers, mapping, py_fmt)
            if not validate_date(split, py_fmt):
                errors.append({"row": idx, "error": "bad date %r (expected %s)" % (split.get("date"), args.date_format)})
                continue
            if not split.get("amount"):
                errors.append({"row": idx, "error": "missing amount"})
                continue
            if journal_id:
                split["transaction_journal_id"] = journal_id
            if batch_first is None:
                batch_first = idx
            batch.append(split)
            done += 1
            if len(batch) >= BATCH_SIZE:
                flush()
                state.save(done, errors)
                print("\r%d rows processed..." % done, end="", file=sys.stderr)
    flush()
    state.save(done, errors)
    print(file=sys.stderr)

    err_file = args.error_file or (args.csv_file + ".errors.json")
    with open(err_file, "w", encoding="utf-8") as fh:
        json.dump(errors, fh, indent=2, ensure_ascii=False)

    print("Done: %d rows processed, %d transactions pushed%s."
          % (done, total_pushed, " (DRY RUN)" if not args.apply else ""))
    if errors:
        print("%d batch/row errors written to %s" % (len(errors), err_file))
        sys.exit(1)


if __name__ == "__main__":
    main()
