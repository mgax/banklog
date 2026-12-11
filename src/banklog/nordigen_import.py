"""One-off import of history from the earlier django-nordigen app's Postgres dump.

The dump holds the same GoCardless (Nordigen) transaction JSON that `sync` fetches,
so rows go through the same `normalize()` and land in the same <bank>/<account>
folders, keyed by IBAN and currency as the account details were at the time.

The current ledger stays authoritative where it has data. An old row is imported if
it predates the account's first ledger row, or if the ledger has no row with the same
transaction id nor one with the same date and amount (banks sometimes drop rows later,
e.g. Wise hides a refunded card payment; Wise also changed its id format in 2024).

django-nordigen stored rows by `internalTransactionId`, which Wise regenerates on
every fetch, so the dump holds repeated copies of Wise transactions, some with an
amount Wise revised later. Copies share the transaction id and the booking time, so
for Wise we keep one row per (id, booking time to the second), the one stored last.
Wise also gives one id to distinct rows (a card payment and its refund, both legs of
a transfer), but those have different booking times. Other banks share ids between
distinct rows with the same time (Libra: a payment and its fee), so their rows are
kept as they are.
"""

import gzip
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .ledger import Ledger, normalize, read_rows
from .sync import account_key

SOURCE = "nordigen"
BANKS = {
    "LIBRA_BRELROBU": "libra",
    "REVOLUT_REVOGB21": "revolut",
    "REVOLUT_REVOLT21": "revolut",
    "WISE_TRWIGB22": "wise",
}
# Banks whose dump rows with the same id and booking time are copies of a single transaction.
DEDUP_COPIES = {"WISE_TRWIGB22"}

COPY_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "\\": "\\"}


def unescape(value: str) -> str | None:
    """Decode a field of Postgres COPY text format."""
    if value == r"\N":
        return None
    return re.sub(r"\\(.)", lambda m: COPY_ESCAPES.get(m.group(1), m.group(1)), value)


def read_tables(lines, names: set[str]) -> dict[str, list[dict]]:
    """Read the rows of the named tables from the COPY blocks of a pg_dump."""
    tables: dict[str, list[dict]] = {name: [] for name in names}
    rows, columns = None, []
    for line in lines:
        line = line.rstrip("\n")
        if rows is None:
            match = re.match(r"COPY public\.(\w+) \((.*)\) FROM stdin;$", line)
            if match and match.group(1) in names:
                rows, columns = tables[match.group(1)], match.group(2).split(", ")
        elif line == "\\.":
            rows = None
        else:
            rows.append(dict(zip(columns, map(unescape, line.split("\t")), strict=True)))
    return tables


def open_dump(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open(encoding="utf-8")


@dataclass
class AccountImport:
    bank: str
    key: str
    institution_id: str
    rows: list[tuple[str, dict]] = field(default_factory=list)  # (created_at, row)
    copies: int = 0
    before_cutoff: int = 0
    missing: int = 0
    added: int = 0


def load_accounts(path: Path) -> tuple[list[AccountImport], list[str]]:
    """Group the dump's transactions by ledger account; return them and the skipped accounts."""
    with open_dump(path) as f:
        tables = read_tables(
            f, {"django_nordigen_institution", "django_nordigen_account", "django_nordigen_transaction"}
        )
    institutions = {row["id"]: row["nordigen_id"] for row in tables["django_nordigen_institution"]}
    by_account = defaultdict(list)
    for row in tables["django_nordigen_transaction"]:
        by_account[row["account_id"]].append(row)

    accounts: dict[tuple[str, str], AccountImport] = {}
    skipped = []
    for account in tables["django_nordigen_account"]:
        institution_id = institutions[account["institution_id"]]
        details = json.loads(account["api_details"])["account"]
        key = account_key(details, account["nordigen_id"])
        transactions = by_account[account["id"]]
        if institution_id not in BANKS:
            skipped.append(f"{institution_id}/{key} ({len(transactions)} transactions)")
            continue
        bank = BANKS[institution_id]
        target = accounts.setdefault((bank, key), AccountImport(bank, key, institution_id))
        for tx in transactions:
            target.rows.append((tx["created_at"], normalize(json.loads(tx["api_data"]), SOURCE)))
    for target in accounts.values():
        target.rows.sort(key=lambda item: item[0])
    return sorted(accounts.values(), key=lambda a: (a.bank, a.key)), skipped


def copy_key(row: dict) -> tuple[str, str]:
    booked = row["raw"].get("bookingDateTime") or row["date"]
    return row["key"], booked[:19]


def select_rows(account: AccountImport, existing: list[dict]) -> list[dict]:
    """Pick the dump rows to import into an account that already has `existing` ledger rows."""
    rows = [row for _, row in account.rows]
    if account.institution_id in DEDUP_COPIES:
        latest = {copy_key(row): row for row in rows}  # rows are in storage order, so the last one wins
        account.copies = len(rows) - len(latest)
        rows = list(latest.values())

    cutoff = min((row["date"] for row in existing), default=None)
    keys = {row["key"] for row in existing}
    dates_amounts = {(row["date"], row["amount"]) for row in existing}
    selected = []
    for row in rows:
        if cutoff is None or row["date"] < cutoff:
            account.before_cutoff += 1
        elif row["key"] not in keys and (row["date"], row["amount"]) not in dates_amounts:
            account.missing += 1
        else:
            continue
        selected.append(row)
    return selected


def existing_rows(ledger: Ledger, bank: str, key: str) -> list[dict]:
    return [row for path in sorted(ledger.account_dir(bank, key).glob("*.jsonl")) for row in read_rows(path)]


def import_dump(path: Path, ledger: Ledger, echo=print) -> list[AccountImport]:
    accounts, skipped = load_accounts(path)
    for line in skipped:
        echo(f"skipped {line}: unknown institution")
    for account in accounts:
        rows = select_rows(account, existing_rows(ledger, account.bank, account.key))
        merge = ledger.add(account.bank, account.key, rows)
        account.added = merge.added
        for warning in merge.warnings:
            echo(f"WARNING: {warning}")
        echo(
            f"{account.bank}/{account.key}: +{account.added}"
            f" ({account.before_cutoff} before cutoff, {account.missing} missing from ledger,"
            f" {account.copies} repeated copies dropped)"
        )
    return accounts
