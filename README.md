# firefly-robust-import
Robust import routine for FireFly iii. No timeouts anymore

Import large CSV files into [Firefly III](https://github.com/firefly-iii/firefly-iii/)
without the timeouts that break the built-in importer on big files.
The script runs from the command line, streams the CSV, and pushes it to the
Firefly III API in batches of at most 50 transactions per HTTP call.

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
  "date": "Boekdatum",
  "description": "Omschrijving",
  "amount": "Bedrag",
  "source_account": "Rekening",
  "destination_account": "Tegenrekening",
  "source_account_iban": "IBAN",
  "currency_code": "Munt",
  "category_name": "Categorie",
  "tags": "Tag",
  "notes": "Notitie",
  "budget_name": "Budget",
  "bill_name": "Contract",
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

Progress is shown live in the terminal. Afterwards:

- `<csv>.state.json` — progress (written after every batch of 50)
- `<csv>.errors.json` — rejected batches/rows including the error message

### Resuming after an interruption

```bash
python3 firefly_csv_import.py ... --apply --resume
```

The script skips the rows the previous run already processed and continues
where it stopped. Duplicate transactions are rejected by Firefly III
(`error_if_duplicate_hash`), so running the same row twice does not create
duplicates.

## Settings file (recommended)

Put all settings — including the Firefly III API key — in a JSON file once,
so you don't have to pass the URL, token and mapping every time:

```json
{
  "url": "https://your-firefly.local",
  "token": "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiIs...",
  "mapping": {
    "date": "Boekdatum",
    "description": "Omschrijving",
    "amount": "Bedrag",
    "source_account": "Rekening",
    "destination_account": "Tegenrekening"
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
"mapping": { "date": "Boekdatum" }                                  // 1. direct object
"mapping": "{ \"date\": \"Boekdatum\" }"                             // 2. inline JSON text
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
| `--mapping` | — | Column mapping: inline JSON (`'{\"date\":\"Boekdatum\"}'`) or path to a JSON file |
| `--date-format` | `Y-m-d` | PHP date format of the date column, e.g. `d-m-Y` or `d/m/Y` |
| `--delimiter` | `,` | Field separator of the CSV file |
| `--encoding` | `utf-8` | Character encoding of the CSV file, e.g. `iso-8859-1` |
| `--error-file` | `<csv>.errors.json` | Path where rejected rows/batches are written |
| `--apply` | off | Perform the real import; without this flag it is a dry-run |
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
- **Many rows with "bad date"**: your `--date-format` does not match the
  column; check the first error in the errors file.
- **Large files**: the CSV is streamed; memory usage stays low, even for
  files of hundreds of MBs.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

A GitHub Actions workflow (`.github/workflows/tests.yml`) runs
automatically on every push and pull request.
