set dotenv-load

# Paths can be overridden in .env or the environment, e.g. `BANKLOG_DATA=/srv/banklog just sync`.
export BANKLOG_SECRETS := env("BANKLOG_SECRETS", justfile_directory() / "secrets.toml")
export BANKLOG_DATA := env("BANKLOG_DATA", justfile_directory() / "data")

default:
    @just --list

# Link (or re-link) a bank and backfill its full history
link name institution_id:
    uv run banklog link {{ name }} {{ institution_id }}

# Fetch recent transactions for all linked banks
sync:
    uv run banklog sync

# Show linked banks and consent expiry
status:
    uv run banklog status

test *args:
    uv run pytest {{ args }}

lint:
    uv run prek run --all-files

# List GoCardless institution ids for a country
institutions country:
    uv run banklog institutions {{ country }}

# Import history from a django-nordigen Postgres dump (.sql or .sql.gz)
import-nordigen dump:
    uv run banklog import-nordigen {{ dump }}
