# firefly-robust-import
Robust import routine for FireFly iii. No timeouts anymore

## Usage

Stream a (very large) CSV into Firefly III without timeouts. Requires only Python 3.8+.

```bash
# 1. dry-run: validates dates, amounts and mapping, writes nothing
python3 firefly_csv_import.py import.csv \
  --url https://your-firefly.local \
  --token "$FF_TOKEN" \
  --date-format "d-m-Y" \
  --mapping '{"date":"Boekdatum","description":"Omschrijving","amount":"Bedrag","source_account":"Rekening","destination_account":"Tegenrekening"}'

# 2. real import
python3 firefly_csv_import.py import.csv ... --apply

# 3. resume after interruption
python3 firefly_csv_import.py import.csv ... --apply --resume
```

- Get a token in Firefly III under Options > OAuth > Personal Access Tokens.
- `--mapping` maps Firefly roles to your CSV column headers; also accepts a JSON file via `--mapping mapping.json`.
- Rows with invalid dates or missing amounts are skipped and reported in `<csv>.errors.json`.
- Progress is saved to `<csv>.state.json` after every batch of 50, so a failed run can be resumed.
- Duplicates are rejected by hash (`error_if_duplicate_hash`).
- Other options: `--delimiter`, `--encoding`, `--error-file`. See `--help`.
