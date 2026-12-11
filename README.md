# banklog

Downloads bank transactions daily via [GoCardless Bank Account Data](https://bankaccountdata.gocardless.com/)
into a JSONL ledger that lives in its own git repo.

## Setup

```sh
uv sync
cp secrets.example.toml secrets.toml   # fill in GoCardless secret_id / secret_key
chmod 600 secrets.toml
```

Environment variables (the `justfile` sets them, defaulting to paths next to it;
`just link`, `just sync`, `just status`, `just test` and `just lint` wrap the
commands below):

- `BANKLOG_SECRETS` – path to `secrets.toml` (default `./secrets.toml`)
- `BANKLOG_DATA` – data directory (default `./data`), containing:
  - `ledger/` – git repo, `<bank>/<IBAN>-<currency>/<year>.jsonl`, committed after each update
    and pushed if it has a remote (with an upstream branch set); each account folder may hold a
    hand-edited `account.toml` with a `label = "..."` (banklog never writes it);
    `warnings.log` at its root records changed and ambiguous transactions and sync errors;
    `state.json` at its root holds the bank links (requisitions), accounts and consent expiry
  - `raw/` – every API response, `<bank>/<YYYY-MM>/<time>-<what>.json`, including errors
    (`*-error.json`), for inspection; a git repo, committed and pushed like `ledger/`

## Usage

```sh
uv run banklog link procredit PROCREDIT_RO_MIROROBU   # prints consent URL, waits, backfills
uv run banklog sync                                   # daily: fetch last 14 days since newest row
uv run banklog status
```

`link` requests the maximum history the bank allows and backfills it right after
consent, because many banks only release more than 90 days of history immediately
after authentication. Running `link` again with the same name re-authorizes the
bank; the ledger is keyed by IBAN and currency
(e.g. `RO49AAAA1B31007593840000-RON`; Revolut shares one IBAN between currency wallets)
so history continues in the same files. The new
link replaces the old one in `state.json` only once consent is complete, so an
abandoned renewal leaves the existing link working.

`sync` exits 1 when any bank fails (expired consent, rate limit, ...) or a push fails.
Otherwise it exits 2 when a consent expires within 14 days (and warns on stderr), and 0
when all is well.

Only booked transactions are recorded. A transaction is identified by the bank's
`transactionId` (when it gives one), its date and its amount, and rows with the same
identity are told apart by their content; identical transactions on the same day are
kept as long as each fetch returns them all. When the bank changes other details of a
booked transaction (description, timestamps, ...), the stored row is replaced. Each
replacement, and each case too ambiguous to pair up (the new rows are then added
alongside the old ones), is printed as a warning and appended to `warnings.log` at the
root of the ledger repo, along with sync errors (expired consent, rate limits, ...),
so they can be reviewed after weeks of unattended syncs.

## Importing django-nordigen history

```sh
uv run banklog import-nordigen path/to/db.sql.gz   # or: just import-nordigen path/to/db.sql.gz
```

Reads the `django_nordigen_*` tables straight from a `pg_dump` (no Postgres needed)
and merges the transactions into the ledger with `source: "nordigen"`, keyed by the
IBAN and currency the account had at the time. The ledger stays authoritative: an old
row is imported only if it predates the account's first ledger row, or if the ledger
has no row with its transaction id nor its date and amount. Repeated Wise copies
(same id and booking time) collapse to the last one stored. Running it again adds nothing.

## Deployment

Run `banklog sync` once a day (systemd timer, cron, ...) from a checkout with
`secrets.toml` and `data/` in place, or with `BANKLOG_SECRETS` and `BANKLOG_DATA` set.
Before the first run, clone the `ledger/` and `raw/` repos into the data directory, so
that `sync` can push them. Alert on a non-zero exit code. Only one machine should
sync: banklog never pulls, so syncs from two clones would make their pushes diverge.
Run `link` on that same machine, since it updates `state.json` in the ledger.

## Development

```sh
uv run pytest
uv run prek install          # once: ruff check, ruff format and ty on every commit
uv run prek run --all-files
```
