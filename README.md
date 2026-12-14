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

## Stap 1: API-sleutel aanmaken

1. Log in op je Firefly III installatie.
2. Ga naar **Options** (rechtsonder bij je profiel) → **OAuth** → **Personal Access Tokens**.
   (`/profile` → tab *OAuth*; rechtstreeks: `/oauth/personal-access-tokens`.)
3. Klik **Create New Token**, geef het een naam (bijv. "csv-import").
4. Kopieer de token **direct** — hij wordt daarna niet meer getoond.
5. Zet de token in een omgevingsvariabele (niet in je shell-history):

```bash
read -rs FF_TOKEN
# plak de token en druk Enter
export FF_TOKEN
```

## Stap 2: CSV mappen op Firefly III-velden

Met `--mapping` koppel je Firefly III-rollen aan de kolomkoppen van jouw CSV:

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

Sla dit op als `mapping.json` (of geef het inline mee met `--mapping '...'`).
Niet-genoemde velden worden genegeerd. Zonder `type`-kolom worden alle
rijen als `withdrawal` geïmporteerd (`withdrawal`, `deposit` of `transfer`).

Is de datum in een ander formaat, geef dan het PHP-formaat op:

```bash
--date-format "d-m-Y"      # 15-01-2024
--date-format "d/m/Y"      # 15/01/2024
--date-format "Y-m-d"      # 2024-01-15 (standaard)
```

## Stap 3: Eerst een dry-run

Zonder `--apply` gebeurt er niets in Firefly III; er wordt alleen
gecontroleerd of datums en bedragen kloppen. Aanraders: doe dit altijd eerst.

```bash
python3 firefly_csv_import.py ~/Downloads/bank.csv \
  --url https://jouw-firefly.local \
  --token "$FF_TOKEN" \
  --mapping mapping.json \
  --date-format "d-m-Y"
```

Rijen met een ongeldige datum of zonder bedrag worden geskipt en
beschreven in `~/Downloads/bank.csv.errors.json`. Herstel die rijen (of
je mapping) en draai opnieuw tot de dry-run schoon is.

## Stap 4: Echte import

```bash
python3 firefly_csv_import.py ~/Downloads/bank.csv \
  --url https://jouw-firefly.local \
  --token "$FF_TOKEN" \
  --mapping mapping.json \
  --date-format "d-m-Y" \
  --apply
```

Voortgang verschijnt live in de terminal. Na afloop:

- `<csv>.state.json` — voortgang (na elke batch van 50 weggeschreven)
- `<csv>.errors.json` — geweigerde batches/rijen inclusief foutmelding

### Hervatten na een onderbreking

```bash
python3 firefly_csv_import.py ... --apply --resume
```

Het script slaat de al verwerkte rijen over en gaat verder waar het was
gestopt. Dubbele transacties worden door Firefly III geweigerd
(`error_if_duplicate_hash`), dus twee keer dezelfde rij leidt niet tot
duplicaten.

## Settingsfile (aanbevolen)

Zet alle instellingen — inclusief de Firefly III API-key — in eenmalig in
een JSON-bestand, zodat je niet elke keer de URL, token en mapping hoeft
mee te geven:

```json
{
  "url": "https://jouw-firefly.local",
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

Kopieer het meegeleverde voorbeeldbestand als startpunt:

```bash
cp default.settings.json settings.json
chmod 600 settings.json
```

Pas `url`, `token` en de kolomkoppen uit jouw CSV aan. Sla het op als
`settings.json` **naast je CSV-bestand** — dan wordt het
automatisch gevonden — of geef het expliciet mee:

```bash
python3 firefly_csv_import.py bank.csv --settings settings.json
```

Commandline-argumenten gaan vóór de settingsfile: met
`--settings settings.json --apply` forceer je bijvoorbeeld een echte
import terwijl de file `false` zegt.

De `mapping` in de settingsfile mag drie vormen hebben:

```json
"mapping": { "date": "Boekdatum" }                                  // 1. direct object
"mapping": "{ \"date\": \"Boekdatum\" }"                             // 2. inline JSON-tekst
"mapping": "/pad/naar/mapping.json"                                 // 3. pad naar een JSON-bestand
```

Bij een pad wordt het bestand ingelezen; bij inline JSON direct gebruikt.
Ook `--mapping` op de commandline ondersteunt deze drie vormen.

> **Let op:** de API-key staat in dit bestand. Zet `settings.json` dus
> nooit in een publieke map of git-repository, en beperk de
> bestandsrechten (bijv. `chmod 600 settings.json`).

## Alle commandline opties

| Optie | Default | Betekenis |
|---|---|---|
| `csv_file` | — | Positie-argument: pad naar het CSV-bestand |
| `--settings` | auto | JSON-settingsfile met alle opties hieronder (auto: `settings.json` naast de CSV). CLI-argumenten hebben voorrang |
| `--url` | — | Basis-URL van Firefly III, bijv. `https://firefly.local` |
| `--token` | — | Persoonlijke API-token (Options → OAuth → Personal Access Tokens) |
| `--mapping` | — | Kolommapping: inline JSON (`'{"date":"Boekdatum"}'`) of pad naar JSON-bestand |
| `--date-format` | `Y-m-d` | PHP-datumformaat van de datumkolom, bijv. `d-m-Y` of `d/m/Y` |
| `--delimiter` | `,` | Scheidingsteken van het CSV-bestand |
| `--encoding` | `utf-8` | Tekencodering van het CSV-bestand, bijv. `iso-8859-1` |
| `--error-file` | `<csv>.errors.json` | Pad waar geweigerde rijen/batches heen worden geschreven |
| `--apply` | uit | Voer de echte import uit; zonder deze vlag is het een dry-run |
| `--resume` | uit | Sla de rijen over die de vorige run al verwerkte (state-file) |
| `--retry-errors` | uit | Stuur alleen de mislukte batches uit het errors-bestand opnieuw en werk het bij |
| `--help` | — | Toon alle opties in de terminal |

Instellingen die in de settingsfile een andere naam hebben: `mapping`
mag een object zijn (in plaats van een pad), en `date_format`,
`error_file` heten daar met underscores (`--date-format` ↔ `"date_format"`).

## Tips bij problemen

- **HTTP 500/502 tussendoor**: het script probeert zelf 5x opnieuw met
  toenemende wachttijd; onderbreek je het alsnog (Ctrl-C), dan gaat het
  daarna met `--resume` verder.
- **Veel rijen met "bad date"**: je `--date-format` klopt niet met de
  kolom; check de eerste fout in het errors-bestand.
- **Grote bestanden**: de CSV wordt streamed; het geheugengebruik blijft
  laag, ook bij bestanden van honderden MB's.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Er draait automatisch een GitHub Actions-workflow (`.github/workflows/tests.yml`)
bij elke push en pull request.
