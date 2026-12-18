# firefly-robust-import
Robust import routine for FireFly iii. No timeouts anymore

Import large CSV files into [Firefly III](https://github.com/firefly-iii/firefly-iii/)
without the timeouts that break the built-in importer on big files.
The script runs from the command line, streams the CSV, and pushes it to the
Firefly III API in chunked HTTP calls of at most 20 transactions each.
Because Firefly III requires all transactions in one call to share the same
type (they are stored as one group, which is why each call also carries a
`group_title`), rows are buffered per transaction type and a full chunk is
posted as soon as a type buffer fills up.

## Installation

Requires only Python 3.8 or newer — no dependencies, no `pip install`.

```bash
git clone https://github.com/pofomodr/firefly-robust-import.git
cd firefly-robust-import
python3 firefly_csv_import.py --help
```

## Step 1: Create an API key

1. Log in to your Firefly III instance.
2. Go to **Options** (bottom right of your profile) → **OAuth** → **Personal Access Tokens**.
   (`/profile` → *OAuth* tab; directly: `/oauth/personal-access-tokens`.)
3. Click **Create New Token**, give it a name (e.g. "csv-import").
4. Copy the token **immediately** — it is not shown again afterwards.
5. Store the token in an environment variable (not in your shell history):

```bash
read -rs FF_TOKEN
# paste the token and press Enter
export FF_TOKEN
```

## Step 2: Map CSV columns to Firefly III fields

With `--mapping` you link Firefly III roles to the column headers of your CSV:

```json
{
  "date": "Date",
  "description": "Description",
  "amount": "Amount",
  "source_account": "Account",
  "destination_account": "Counterparty",
  "source_account_iban": "IBAN",
  "currency_code": "Currency",
  "category_name": "Category",
  "tags": "Tag",
  "notes": "Notes",
  "budget_name": "Budget",
  "bill_name": "Bill",
  "type": "Type"
}
```

Save this as `mapping.json` (or pass it inline with `--mapping '...'`).
Fields that are not mentioned are ignored. Without a `type` column, all
rows are imported as `withdrawal` (`withdrawal`, `deposit` or `transfer`).

If the date is in a different format, specify the PHP format:

```bash
--date-format "d-m-Y"      # 15-01-2024
--date-format "d/m/Y"      # 15/01/2024
--date-format "Y-m-d"      # 2024-01-15 (default)
```

## Step 3: Run a dry-run first

Without `--apply`, nothing happens in Firefly III; only dates and amounts
are validated. Recommended: always do this first.

```bash
python3 firefly_csv_import.py ~/Downloads/bank.csv \
  --url https://your-firefly.local \
  --token "$FF_TOKEN" \
  --mapping mapping.json \
  --date-format "d-m-Y"
```

Rows with an invalid date or without an amount are skipped and described
in `~/Downloads/bank.csv.errors.json`. Fix those rows (or your mapping)
and rerun until the dry-run is clean.

## Step 4: The real import

```bash
python3 firefly_csv_import.py ~/Downloads/bank.csv \
  --url https://your-firefly.local \
  --token "$FF_TOKEN" \
  --mapping mapping.json \
  --date-format "d-m-Y" \
  --apply
```

Progress is shown live in the terminal (rows read with percentage/ETA, and
rows uploaded per posted chunk). Afterwards:

- `<csv>.state.json` — progress (written after every batch of 50 rows)
- `<csv>.errors.json` — rejected rows including the error message.
  HTTP 422 responses (duplicates and validation errors) are **not** written
  here; they are only reported on stderr, because they are not retryable.

### Fast mode (`--fast`)

The server-side rule engine costs several seconds per transaction. With
`--fast` (combined with `--apply`) the script therefore:

1. deactivates all rules in parallel (Firefly III has no bulk endpoint for
   this; ~30s for 300 rules instead of minutes sequentially),
2. applies the rules **client-side** to every row (the rules are fetched live
   from the API, so they remain the single source of truth) and sets the
   resulting category on the transaction before posting,
3. reactivates all rules afterwards and verifies that all of them are active
   again (a warning with the affected rule IDs is printed otherwise).

```bash
python3 firefly_csv_import.py bank.csv --settings settings.json --apply --fast
```

Without `--fast` the rules stay active and Firefly III applies them
server-side (slower, but the reference behavior).

### Resuming after an interruption

```bash
python3 firefly_csv_import.py ... --apply --resume
```

The script skips the rows the previous run already processed and continues
where it stopped. Duplicate transactions are rejected by Firefly III
(`error_if_duplicate_hash`), so running the same row twice does not create
duplicates.

### Multiple own accounts (e.g. checking + savings)

An internal transfer between your own accounts appears in **both** account
statements — as a debit on one side and a credit on the other, each with its own
reference number. The importer recognises such rows automatically: when the
counterparty IBAN (`destination_account_iban`) belongs to one of your own asset
accounts, the row is always booked as a `transfer` between the two accounts,
regardless of the bank's code column. When importing the statement of a
second own account, also pass `--skip-own-transfers`: those rows are then
skipped, because they were already imported from the other account's
statement (importing both would book every transfer twice, since the reference
numbers differ per statement). Point `--account-name`/`--account-iban` at the
account the CSV belongs to.

```bash
python3 firefly_csv_import.py savings.csv --settings settings.json --apply --fast \
  --account-name "Rabobank spaarrekening" --account-iban NL13RABO1399187864 \
  --skip-own-transfers
```

## Settings file (recommended)

Put all settings — including the Firefly III API key — in a JSON file once,
so you don't have to pass the URL, token and mapping every time:

```json
{
  "url": "https://your-firefly.local",
  "token": "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiIs...",
  "mapping": {
    "date": "Date",
    "description": "Description",
    "amount": "Amount",
    "source_account": "Account",
    "destination_account": "Counterparty"
  },
  "date_format": "d-m-Y",
  "delimiter": ";",
  "encoding": "utf-8",
  "apply": false
}
```

Copy the included example file as a starting point:

```bash
cp default.settings.json settings.json
chmod 600 settings.json
```

Adjust `url`, `token` and the column headers of your CSV. Save it as
`settings.json` **next to your CSV file** — it will then be found
automatically — or pass it explicitly:

```bash
python3 firefly_csv_import.py bank.csv --settings settings.json
```

Command-line arguments take precedence over the settings file: with
`--settings settings.json --apply` you can force a real import even if the
file says `false`.

The `mapping` in the settings file may take three forms:

```json
"mapping": { "date": "Date" }                                  // 1. direct object
"mapping": "{ \"date\": \"Date\" }"                             // 2. inline JSON text
"mapping": "/path/to/mapping.json"                                  // 3. path to a JSON file
```

For a path, the file is read; for inline JSON it is used directly.
`--mapping` on the command line supports these same three forms.

> **Note:** the API key is stored in this file. Never put `settings.json`
> in a public folder or a git repository, and restrict the file
> permissions (e.g. `chmod 600 settings.json`).

## All command-line options

| Option | Default | Meaning |
|---|---|---|
| `csv_file` | — | Positional argument: path to the CSV file |
| `--settings` | auto | JSON settings file with all options below (auto: `settings.json` next to the CSV). CLI arguments take precedence |
| `--url` | — | Base URL of Firefly III, e.g. `https://firefly.local` |
| `--token` | — | Personal API token (Options → OAuth → Personal Access Tokens) |
| `--mapping` | — | Column mapping: inline JSON (`'{\"date\":\"Date\"}'`) or path to a JSON file |
| `--date-format` | `Y-m-d` | PHP date format of the date column, e.g. `d-m-Y` or `d/m/Y` |
| `--delimiter` | `,` | Field separator of the CSV file |
| `--encoding` | `utf-8` | Character encoding of the CSV file, e.g. `iso-8859-1` |
| `--error-file` | `<csv>.errors.json` | Path where rejected rows/batches are written |
| `--apply` | off | Perform the real import; without this flag it is a dry-run |
| `--fast` | off | With `--apply`: deactivate rules during the import and set categories client-side (much faster), reactivate + verify rules afterwards |
| `--skip-own-transfers` | off | Skip rows whose counterparty IBAN is one of your own asset accounts (see "Multiple own accounts" below) |
| `--resume` | off | Skip the rows the previous run already processed (state file) |
| `--retry-errors` | off | Re-push only the failed batches from the errors file and update it |
| `--help` | — | Show all options in the terminal |

Settings that have a different name in the settings file: `mapping`
may be an object (instead of a path), and `date_format`,
`error_file` use underscores there (`--date-format` ↔ `"date_format"`).

## Troubleshooting

- **HTTP 500/502 in between**: the script retries 5 times itself with
  increasing wait time; if you still interrupt it (Ctrl-C), it continues
  afterwards with `--resume`.
- **HTTP 422 rows**: duplicates (`error_if_duplicate_hash`) and validation
  errors are skipped with a message on stderr and are deliberately not
  written to the errors file. After deleting transactions in Firefly III,
  purge them first (Profile → Purge), otherwise re-importing is rejected as
  duplicates because soft-deleted transactions keep their hash.
- **"This account name is already in use" when creating the own account**: the
  name/IBAN is still held by a soft-deleted account; purge it in Firefly III.
  (The account lookup itself uses `?type=asset`, so thousands of auto-created
  counterparty accounts do not hide the asset accounts.)
- **HTTP 500 "Maximum execution time" on large chunks**: the server limits
  processing time per POST; the script therefore posts at most 20 transactions
  per call. Do not raise this chunk size.
- **Many rows with "bad date"**: your `--date-format` does not match the
  column; check the first error in the errors file.
- **Large files**: the CSV is streamed; memory usage stays low, even for
  files of hundreds of MBs.
- **Slow import (~10s per transaction)**: that is the server-side rule
  engine. Use `--fast` (see above) to set categories client-side instead.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

A GitHub Actions workflow (`.github/workflows/tests.yml`) runs
automatically on every push and pull request.
