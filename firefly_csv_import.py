#!/usr/bin/env python3
"""Chunked CSV importer for Firefly III.

Reads a (very large) CSV file as a stream and pushes the rows to the
Firefly III API in chunked POSTs (up to 20 transactions per call; Firefly
requires a group_title for multi-transaction calls). Rows are buffered in
batches of at most 50 for progress reporting and state saving. Progress is
saved to a state file, so an interrupted run resumes where it stopped.
With --fast (and --apply) all rules are deactivated during the import and
categories are set client-side, which is much faster because the server-side
rule engine costs several seconds per transaction.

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

BATCH_SIZE = 50          # rows buffered between state saves / progress prints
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
                    if "duplicate" in detail.lower():
                        return True, "duplicate skipped"
                    return False, "HTTP %d: %s" % (e.code, detail[:500])
                if attempt >= RETRY_MAX:
                    return False, "HTTP %d after %d retries: %s" % (e.code, RETRY_MAX, detail[:500])
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt >= RETRY_MAX:
                    return False, "connection error: %s" % e
            attempt += 1
            time.sleep(RETRY_WAIT * (2 ** (attempt - 1)))

    def request(self, method, path, payload=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.base + path, data=body,
                                     headers=self.headers, method=method)
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def ensure_account(self, name, iban, currency):
        """Resolve the own ASSET account: by IBAN, else by name, else create it.

        Returns (id, name). Only asset accounts are eligible (a revenue or
        expense account that happens to carry the IBAN is never used). The
        transaction API resolves accounts by id/name only (source_iban is
        not part of TransactionSplitStore), so splits should reference the
        returned id.
        """
        page = 1
        asset_by_iban = asset_by_name = None
        other_with_iban = None
        while page <= 50:
            data = self.request("GET", "/api/v1/accounts?type=asset&limit=50&page=%d" % page)
            for acc in data.get("data", []):
                attrs = acc.get("attributes", {})
                acc_iban = (attrs.get("iban") or "").replace(" ", "")
                if acc_iban == iban and attrs.get("type") != "asset":
                    other_with_iban = acc
                if attrs.get("type") != "asset":
                    continue
                if acc_iban == iban:
                    asset_by_iban = acc
                if attrs.get("name") == name:
                    asset_by_name = acc
            if len(data.get("data", [])) < 50:
                break
            page += 1
        if other_with_iban:
            print("Warning: IBAN %s staat op non-asset account id=%s (%s); wordt genegeerd"
                  % (iban, other_with_iban["id"], other_with_iban["attributes"].get("type")),
                  file=sys.stderr)
        if asset_by_iban:
            return asset_by_iban["id"], asset_by_iban["attributes"]["name"]
        if asset_by_name:
            return asset_by_name["id"], asset_by_name["attributes"]["name"]
        try:
            res = self.request("POST", "/api/v1/accounts", {
                "name": name, "type": "asset", "iban": iban,
                "currency_code": currency or "EUR",
            })
        except urllib.error.HTTPError as e:
            raise SystemExit("Kan asset-account %r (%s) niet aanmaken: HTTP %d %s. "
                             "Naam/IBAN is al in gebruik door een bestaand of verwijder (soft-deleted) "
                             "account; purge het in Firefly III (Profile > Purge) of kies een andere naam."
                             % (name, iban, e.code, e.read()[:200]))
        acc = res.get("data", {})
        return acc.get("id"), acc.get("attributes", {}).get("name")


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


# Extra TransactionSplitStore fields, passed through to the API when mapped in settings
OPTIONAL_SPLIT_FIELDS = [
    "internal_reference", "external_url", "reconciled",
    "interest_date", "book_date", "process_date", "due_date", "payment_date", "invoice_date",
    "sepa_cc", "sepa_ct_op", "sepa_ct_id", "sepa_db", "sepa_country", "sepa_ep", "sepa_ci", "sepa_batch_id",
]


def normalize_nl_amount(raw):
    """Convert Dutch amount notation ('-1.234,56') to Firefly notation ('1234.56').

    Returns (amount, sign) where sign is -1 or +1.
    """
    s = raw.strip()
    sign = 1
    if s.startswith("-"):
        sign, s = -1, s[1:]
    elif s.startswith("+"):
        s = s[1:]
    return s.replace(".", "").replace(",", "."), sign


def build_split(row, headers, mapping, date_fmt, number_format="standard", own_name="", own_id=None,
                resolve_cp=None, own_ibans=None):
    """Convert one CSV row to a Firefly III transaction-split dict."""
    rec = dict(zip(headers, row))

    def get(k):
        cols = mapping.get(k, k)
        if isinstance(cols, list):   # join several CSV columns into one field
            parts = [(rec.get(c) or "").strip() for c in cols]
            return " ".join(p for p in parts if p)
        return (rec.get(cols or "") or "").strip()

    amount = get("amount")
    sign = 1
    if number_format == "nl" and amount:
        amount, sign = normalize_nl_amount(amount)

    raw_type = get("type").lower()
    if raw_type in ("withdrawal", "deposit", "transfer"):
        ttype = raw_type
    elif number_format == "nl" and raw_type == "tb":   # Rabobank code for transfer
        ttype = "transfer"
    elif number_format == "nl" and amount:
        ttype = "withdrawal" if sign < 0 else "deposit"  # derive from the sign
    else:
        ttype = "withdrawal"

    # a row whose counterparty IBAN is one of our own asset accounts is always
    # an internal transfer, whatever the bank's code column says
    dst_iban_raw = get("destination_account_iban")
    if own_ibans and dst_iban_raw.replace(" ", "") in own_ibans:
        ttype = "transfer"

    famount = get("foreign_amount")
    if number_format == "nl" and famount:
        famount = normalize_nl_amount(famount)[0]

    split = {
        "type": ttype,
        "date": get("date"),
        "amount": amount,
        "description": get("description") or "(no description)",
        "currency_code": get("currency_code") or None,
        "foreign_currency_code": get("foreign_currency_code") or None,
        "foreign_amount": famount or None,
        "category_name": get("category_name") or None,
        "budget_name": get("budget_name") or None,
        "bill_name": get("bill_name") or None,
        "tags": [t for t in get("tags").split(",") if t],
        "notes": get("notes") or None,
    }
    # Firefly defines source/destination by direction: for a withdrawal the own
    # account is the source, for a deposit the destination. Transfers follow the
    # sign too (+ amount: own account is the destination). The transaction API has
    # no iban fields on TransactionSplitStore, so the own account is referenced by
    # id; the counterparty by name (auto-created for withdrawal/deposit) unless a
    # transfer resolves it to an existing asset account via IBAN.
    cp = get("destination_account") or get("description")
    own = own_name or get("source_account")
    dst_iban = get("destination_account_iban")
    if ttype == "deposit" or (ttype == "transfer" and sign > 0):
        own_field, cp_field = "destination", "source"
    else:
        own_field, cp_field = "source", "destination"
    if own_id:
        split[own_field + "_id"] = str(own_id)
    elif own:
        split[own_field + "_name"] = own
    if ttype == "transfer" and dst_iban and resolve_cp:
        cp_id = resolve_cp(dst_iban, cp)
        if cp_id:
            split[cp_field + "_id"] = str(cp_id)
        elif cp:
            split[cp_field + "_name"] = cp
    elif cp:
        split[cp_field + "_name"] = cp
    ext = get("external_id")
    if ext:
        split["external_id"] = ext
    for f in OPTIONAL_SPLIT_FIELDS:
        v = get(f)
        if v:
            split[f] = v
    split = {k: v for k, v in split.items() if v is not None and v != []}
    return split, get("transaction_journal_id") or None


def validate_date(split, py_fmt):
    import datetime
    try:
        datetime.datetime.strptime(split["date"], py_fmt)
        return True
    except ValueError:
        return False


# ------------------------------------------------------- client-side rules

def list_rules(ff):
    rules = []
    page = 1
    while True:
        data = ff.request("GET", "/api/v1/rules?limit=50&page=%d" % page)
        rules.extend(data.get("data", []))
        if len(data.get("data", [])) < 50:
            break
        page += 1
    return rules


def set_rule_active(ff, rule_id, active):
    ff.request("PUT", "/api/v1/rules/%s" % rule_id, {"active": active})


def _trig_matches(trig, view):
    t = trig.get("type")
    v = (trig.get("value") or "").lower()
    if t == "description_contains":
        return v in (view.get("description") or "").lower()
    if t == "source_account_contains":
        return v in (view.get("source_name") or "").lower()
    if t == "destination_account_contains":
        return v in (view.get("destination_name") or "").lower()
    if t in ("amount_more", "amount_less"):
        try:
            amount = abs(float(view.get("amount") or 0))
            bound = float(v)
        except ValueError:
            return False
        return amount > bound if t == "amount_more" else amount < bound
    return False


def evaluate_rules(rules, split, own_name=""):
    """Client-side approximation of the Firefly rule engine, used by --fast:
    rules run in ascending order; a rule fires when its triggers match (AND when
    strict, OR otherwise) and no prohibited trigger matches; actions of later
    rules override earlier ones."""
    src = split.get("source_name") or (own_name if split.get("source_id") else "")
    dst = split.get("destination_name") or (own_name if split.get("destination_id") else "")
    view = {"description": split.get("description") or "",
            "source_name": src, "destination_name": dst,
            "amount": split.get("amount") or "0"}
    category = None
    for r in sorted(rules, key=lambda r: r["attributes"].get("order") or 0):
        a = r["attributes"]
        if not a.get("active"):
            continue
        trigs = a.get("triggers") or []
        if not trigs:
            continue
        must = [t for t in trigs if not t.get("prohibited")]
        forb = [t for t in trigs if t.get("prohibited")]
        if any(_trig_matches(t, view) for t in forb):
            continue
        hits = [_trig_matches(t, view) for t in must]
        if hits and (all(hits) if a.get("strict") else any(hits)):
            for act in a.get("actions") or []:
                if act.get("type") == "set_category":
                    category = act.get("value")
    return category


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
    "number_format": "number_format",
    "account_name": "account_name", "account_iban": "account_iban",
    "account_currency": "account_currency",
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
    ap.add_argument("--number-format", help="Amount number format: 'standard' (pass-through, default) "
                                          "or 'nl' (Dutch notation +1.234,56 -> 1234.56; the sign sets the transaction type)")
    ap.add_argument("--account-name", help="Name of the own asset account in Firefly III (created if missing)")
    ap.add_argument("--account-iban", help="IBAN of the own asset account, used to find/create it before import")
    ap.add_argument("--account-currency", help="Currency code for the own account when it must be created (default EUR)")
    ap.add_argument("--error-file", help="JSON file to write rejected rows to (default <csv>.errors.json)")
    ap.add_argument("--apply", action="store_true", help="Actually POST to Firefly III (default: dry-run to stderr only)")
    ap.add_argument("--fast", action="store_true",
                    help="With --apply: deactivate all rules during the import and set categories "
                         "client-side instead (the rule engine costs ~10s per transaction server-side); "
                         "rules are reactivated afterwards")
    ap.add_argument("--skip-own-transfers", action="store_true",
                    help="Skip rows whose counterparty IBAN belongs to one of your own asset accounts. "
                         "Internal transfers appear in both account statements (with different "
                         "reference numbers), so importing both would book them twice. Use this when "
                         "importing the statement of a second own account.")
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
    args.number_format = args.number_format or "standard"
    py_fmt = php_date_to_python(args.date_format)
    state = State((args.error_file or args.csv_file) + ".state.json")
    err_path = args.error_file or (args.csv_file + ".errors.json")

    ff = Firefly(args.url, args.token, dry_run=not args.apply)

    rules = None
    reactivate = None
    if args.fast and args.apply:
        import signal
        from concurrent.futures import ThreadPoolExecutor

        def _sigterm(signum, frame):
            raise SystemExit(128 + signum)  # triggers the finally -> rules restored
        signal.signal(signal.SIGTERM, _sigterm)
        rules = list_rules(ff)
        active_ids = [r["id"] for r in rules if r["attributes"].get("active")]

        # Firefly heeft geen bulk-endpoint voor rules: PUT per regel, maar parallel
        def _toggle(active):
            def one(rid, tries=3):
                for i in range(tries):
                    try:
                        set_rule_active(ff, rid, active)
                        return True
                    except Exception:
                        time.sleep(1 + i)
                return False
            from concurrent.futures import as_completed
            t0 = time.time()
            label = "aan" if active else "uit"
            n = len(active_ids)
            done_n = 0
            with ThreadPoolExecutor(max_workers=8) as ex:
                futs = [ex.submit(one, rid) for rid in active_ids]
                results = []
                for f in as_completed(futs):
                    results.append(f.result())
                    done_n += 1
                    if done_n % 25 == 0 or done_n == n:
                        print("\rFast mode: rules %szetten %d/%d..." % (label, done_n, n),
                              end="", file=sys.stderr)
            print(file=sys.stderr)
            failed = results.count(False)
            if failed and not active:
                print("Fast mode: WAARSCHUWING: %d rules niet uitgezet" % failed, file=sys.stderr)
            print("Fast mode: %d rules %sgezet in %.0fs"
                  % (n, label, time.time() - t0), file=sys.stderr)
            if active:
                # verificatie: herlaad de rules en controleer welke echt actief zijn
                check = {r["id"]: bool(r["attributes"].get("active")) for r in list_rules(ff)}
                still_off = [rid for rid in active_ids if not check.get(rid)]
                if still_off:
                    print("Fast mode: WAARSCHUWING: %d rules NIET hersteld (%s) - "
                          "reactiveer ze handmatig in Firefly III"
                          % (len(still_off), ", ".join(str(r) for r in still_off[:10])),
                          file=sys.stderr)
                else:
                    print("Fast mode: OK - alle %d rules zijn weer actief" % n, file=sys.stderr)

        _toggle(False)

        def reactivate():
            _toggle(True)

    try:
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

        own_name = args.account_name or ""
        own_id = None
        if args.account_iban and args.account_name:
            if ff.dry_run:
                print("Dry-run: asset account %s (%s) would be resolved/created" % (args.account_name, args.account_iban),
                      file=sys.stderr)
            else:
                own_id, name = ff.ensure_account(args.account_name, args.account_iban,
                                                 args.account_currency or "EUR")
                own_name = name
                print("Account OK: id=%s name=%r" % (own_id, name), file=sys.stderr)
        # Resolver for transfer counterparties: Firefly requires both sides of a
        # transfer to be asset accounts, so look the destination up by IBAN (then by
        # name) among asset accounts and create one if missing. Dry-run: no lookups.
        cp_cache = {}

        def resolve_cp(iban, name):
            iban = (iban or "").replace(" ", "")
            key = iban or (name or "").lower()
            if key in cp_cache:
                return cp_cache[key]
            acc_id = None
            page = 1
            while page <= 50:
                data = ff.request("GET", "/api/v1/accounts?type=asset&limit=50&page=%d" % page)
                items = data.get("data", [])
                for acc in items:
                    attrs = acc.get("attributes", {})
                    if attrs.get("type") != "asset":
                        continue
                    if iban and (attrs.get("iban") or "").replace(" ", "") == iban:
                        acc_id = acc.get("id")
                        break
                    if not iban and name and (attrs.get("name") or "").lower() == name.lower():
                        acc_id = acc.get("id")
                        break
                if acc_id or len(items) < 50:
                    break
                page += 1
            if not acc_id and iban:
                try:
                    res = ff.request("POST", "/api/v1/accounts", {
                        "name": name or iban,
                        "type": "asset",
                        "iban": iban,
                        "currency_code": args.account_currency or "EUR",
                        "account_role": "defaultAsset",
                    })
                    acc_id = (res.get("data") or {}).get("id")
                except urllib.error.HTTPError as e:
                    print("Warning: kon tegenrekening %r (%s) niet aanmaken: HTTP %d %s"
                          % (name, iban, e.code, e.read()[:200]), file=sys.stderr)
                    acc_id = None
            cp_cache[key] = acc_id
            return acc_id

        resolver = None if ff.dry_run else resolve_cp

        # IBANs of all own asset accounts: used to recognise internal transfers
        # (counterparty = own account) and optionally to skip them on request
        own_ibans = set()
        own_iban = args.account_iban.replace(" ", "") if args.account_iban else None
        if not ff.dry_run:
            if args.account_iban:
                own_ibans.add(args.account_iban.replace(" ", ""))
            page = 1
            while page <= 50:
                data = ff.request("GET", "/api/v1/accounts?type=asset&limit=50&page=%d" % page)
                for acc in data.get("data", []):
                    ib = (acc["attributes"].get("iban") or "").replace(" ", "")
                    if ib:
                        own_ibans.add(ib)
                if len(data.get("data", [])) < 50:
                    break
                page += 1
            print("Eigen asset-IBANs geladen: %d" % len(own_ibans), file=sys.stderr)
        # rows to an own IBAN are forced to transfers, except to the account's own IBAN
        transfer_ibans = own_ibans - ({own_iban} if own_iban else set())
        if args.skip_own_transfers:
            print("--skip-own-transfers actief: interne overboekingen worden overgeslagen", file=sys.stderr)

        errors = list(state.errors)
        buffers = {}          # type -> [(row_idx, split), ...]; grows until POST_CHUNK per type
        skipped = 0
        own_skipped = 0
        done = 0
        total_pushed = 0

        POST_CHUNK = 20  # server-side limiet: bij 50 tx per POST loopt PHP in max_execution_time

        def post_chunk(chunk):
            nonlocal total_pushed
            # one HTTP call per chunk instead of per row; group_title is verplicht
            # door Firefly bij meer dan 1 transactie per POST, en alle transacties
            # in een POST moeten hetzelfde type hebben ( handled by per-type buffers)
            payload = {"error_if_duplicate_hash": True,
                       "group_title": "csv-import-row-%d" % chunk[0][0],
                       "transactions": [split for _, split in chunk]}
            ok, msg = ff.push_batch(payload)
            if ok:
                total_pushed += len(chunk)
                print("\ruploaded %d/%d rows (%.0f%%)   " % (total_pushed, done, 100.0 * total_pushed / max(done, 1)),
                      end="", file=sys.stderr)
                return
            # chunk rejected as a whole: retry row by row to find the offenders
            for row_idx, split in chunk:
                ok, msg = ff.push_batch({"error_if_duplicate_hash": True, "transactions": [split]})
                if ok:
                    total_pushed += 1
                elif msg.startswith("HTTP 422"):
                    # 422 = duplicate/validatiefout: niet in error.json, wel melden
                    print("row %d skipped (HTTP 422): %s" % (row_idx, msg[:200]), file=sys.stderr)
                else:
                    errors.append({"row": row_idx, "error": msg, "rows": [split]})

        def flush(all=False):
            # post per type in chunks of POST_CHUNK; all=True also posts partial chunks
            for ttype in list(buffers):
                buf = buffers[ttype]
                while len(buf) >= POST_CHUNK or (all and buf):
                    take = min(POST_CHUNK, len(buf))
                    chunk = buf[:take]
                    del buf[:take]
                    post_chunk(chunk)

        with open(args.csv_file, newline="", encoding=args.encoding) as fh:
            total_rows = sum(1 for _ in fh) - 1  # minus header
        t_start = time.time()
        with open(args.csv_file, newline="", encoding=args.encoding) as fh:
            reader = csv.reader(fh, delimiter=args.delimiter)
            headers = next(reader)
            for idx, row in enumerate(reader, start=2):
                if args.resume and skipped < state.done_rows:
                    skipped += 1
                    continue
                if not any(cell.strip() for cell in row):
                    continue
                if own_ibans and args.skip_own_transfers:
                    cols = mapping.get("destination_account_iban", "destination_account_iban")
                    if isinstance(cols, list):
                        cols = cols[0] if cols else ""
                    dst_iban = (dict(zip(headers, row)).get(cols) or "").replace(" ", "")
                    if dst_iban in own_ibans:
                        own_skipped += 1
                        continue
                try:
                    split, journal_id = build_split(row, headers, mapping, py_fmt, args.number_format, own_name,
                                                     own_id, resolver, transfer_ibans)
                except Exception as e:
                    # one bad row must not kill the whole import
                    errors.append({"row": idx, "error": "build_split failed: %s" % e})
                    continue
                if not validate_date(split, py_fmt):
                    errors.append({"row": idx, "error": "bad date %r (expected %s)" % (split.get("date"), args.date_format)})
                    continue
                if not split.get("amount"):
                    errors.append({"row": idx, "error": "missing amount"})
                    continue
                if journal_id:
                    split["transaction_journal_id"] = journal_id
                if rules is not None:
                    cat = evaluate_rules(rules, split, own_name)
                    if cat:
                        split["category_name"] = cat
                buffers.setdefault(split.get("type"), []).append((idx, split))
                done += 1
                if len(buffers[split.get("type")]) >= POST_CHUNK or done % BATCH_SIZE == 0:
                    flush()
                    state.save(done, errors)
                    seen = done + skipped
                    pct = (100.0 * seen / total_rows) if total_rows else 100.0
                    rate = seen / max(time.time() - t_start, 0.001)
                    eta = int((total_rows - seen) / rate) if rate > 0 else 0
                    print("\r%d/%d rows (%.0f%%) - %.1f rows/s - ETA %dm%02ds   "
                          % (seen, total_rows, pct, rate, eta // 60, eta % 60), end="", file=sys.stderr)
        flush(all=True)
        state.save(done, errors)
    finally:
        if reactivate is not None:
            reactivate()
    print(file=sys.stderr)

    err_file = args.error_file or (args.csv_file + ".errors.json")
    with open(err_file, "w", encoding="utf-8") as fh:
        json.dump(errors, fh, indent=2, ensure_ascii=False)

    print("Done: %d rows processed, %d transactions pushed%s."
          % (done, total_pushed, " (DRY RUN)" if not args.apply else ""))
    if own_skipped:
        print("%d own-transfer rows skipped (--skip-own-transfers)" % own_skipped)
    if errors:
        print("%d batch/row errors written to %s" % (len(errors), err_file))
        sys.exit(1)


if __name__ == "__main__":
    main()
