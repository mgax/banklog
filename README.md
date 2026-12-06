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
    and pushed if it has a remote (with an upstream branch set)
  - `raw/` – every API response, unversioned, for inspection
  - `state.json` – bank links (requisitions), accounts and consent expiry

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

`sync` exits non-zero when any bank fails (expired consent, rate limit, ...) and
warns on stderr 14 days before a consent expires.

Only booked transactions are recorded. Rows are deduplicated by the bank's
`transactionId`, or by a hash of the transaction when the bank gives none; identical
transactions on the same day are kept as long as each fetch returns them all.

## Deployment

See `deploy/` for a systemd service and timer. Install as user units:

```sh
cp deploy/banklog.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now banklog.timer
loginctl enable-linger "$USER"   # run without being logged in
```

## Development

```sh
uv run pytest
uv run prek install          # once: ruff check, ruff format and ty on every commit
uv run prek run --all-files
```
