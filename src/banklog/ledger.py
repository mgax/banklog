"""JSONL ledger: one file per account per calendar year, in its own git repo.

Layout: <root>/<bank>/<account>/<year>.jsonl, rows sorted by date.

Rows are grouped by identity: the transaction id (when the bank gives one), the date
and the amount, which stay fixed once a transaction is booked. The id alone is not
enough because some banks give one id to several transactions (Libra: a payment and
its fee; Wise: both legs of a transfer), and a fetch may return only some of them.

Within a group, rows are matched on a hash of their content, as a multiset: if a
fetch returns N identical rows, the ledger ends up with N such rows. That keeps
genuinely identical transactions (same day, amount and description) when the bank
gives no id, because overlapping fetches return the same booked rows.

Banks may still change other fields of a booked transaction. When a group has exactly
one stored row the fetch no longer returns and one incoming row the ledger lacks, the
stored row is replaced. Each replacement, and each group where the pairing is
ambiguous (the incoming rows are then added), is appended to WARNINGS_LOG (as are sync errors) so it can be
reviewed long after an unattended sync. See
https://enablebanking.com/blog/2024/10/29/how-to-sync-account-transactions-from-open-banking-apis-without-unique-transaction-ids
"""

import dataclasses
import hashlib
import json
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Fields some banks regenerate on every fetch; they must not affect the hash key.
VOLATILE_FIELDS = {"internalTransactionId"}

# Appended to on every replaced or ambiguous row and every sync error, at the ledger root, committed with the ledger.
WARNINGS_LOG = "warnings.log"


def transaction_date(tx: dict) -> str:
    for field in ("bookingDate", "valueDate"):
        if tx.get(field):
            return tx[field]
    for field in ("bookingDateTime", "valueDateTime"):
        if tx.get(field):
            return tx[field][:10]
    raise ValueError(f"transaction has no date: {tx!r}")


def content_hash(tx: dict) -> str:
    stable = {k: v for k, v in tx.items() if k not in VOLATILE_FIELDS}
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()[:24]


def dedup_key(tx: dict) -> str:
    if tx.get("transactionId"):
        return "id:" + tx["transactionId"]
    return "hash:" + content_hash(tx)


def identity(row: dict) -> tuple[str, str, str, str]:
    """Fields of a booked transaction that should never change. Hash keys change with content, so they don't count."""
    key = row["key"] if row["key"].startswith("id:") else ""
    return key, row["date"], row["amount"], row["currency"]


def changed_fields(old: dict, new: dict) -> list[str]:
    return sorted(k for k in old.keys() | new.keys() if k not in VOLATILE_FIELDS and old.get(k) != new.get(k))


@dataclass
class Merge:
    added: int = 0
    updated: int = 0
    warnings: list[str] = dataclasses.field(default_factory=list)


def normalize(tx: dict, source: str) -> dict:
    """Convert a Berlin Group / GoCardless booked transaction into a ledger row."""
    amount = tx["transactionAmount"]
    if amount["amount"].startswith("-"):
        counterparty = tx.get("creditorName")
        counterparty_account = tx.get("creditorAccount") or {}
    else:
        counterparty = tx.get("debtorName")
        counterparty_account = tx.get("debtorAccount") or {}
    description = (
        tx.get("remittanceInformationUnstructured")
        or " ".join(tx.get("remittanceInformationUnstructuredArray") or [])
        or tx.get("additionalInformation")
    )
    return {
        "key": dedup_key(tx),
        "date": transaction_date(tx),
        "amount": amount["amount"],
        "currency": amount["currency"],
        "counterparty": counterparty,
        "counterparty_iban": counterparty_account.get("iban"),
        "description": description,
        "source": source,
        "raw": tx,
    }


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


class Ledger:
    def __init__(self, root: Path, now: Callable[[], datetime] | None = None):
        self.root = root
        self.now = now or (lambda: datetime.now(UTC))

    def account_dir(self, bank: str, account: str) -> Path:
        return self.root / safe_name(bank) / safe_name(account)

    def latest_date(self, bank: str, account: str) -> str | None:
        years = sorted(self.account_dir(bank, account).glob("*.jsonl"))
        for path in reversed(years):
            rows = read_rows(path)
            if rows:
                return max(row["date"] for row in rows)
        return None

    def add(self, bank: str, account: str, rows: list[dict]) -> Merge:
        """Merge rows into the ledger; warnings are also appended to WARNINGS_LOG."""
        by_year: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_year[row["date"][:4]].append(row)

        result = Merge()
        for year, incoming in sorted(by_year.items()):
            path = self.account_dir(bank, account) / f"{year}.jsonl"
            existing = read_rows(path)
            stored: dict[tuple, list[int]] = defaultdict(list)
            for i, row in enumerate(existing):
                stored[identity(row)].append(i)
            arriving: dict[tuple, list[dict]] = defaultdict(list)
            for row in incoming:
                arriving[identity(row)].append(row)

            new, updated = [], 0
            for ident, group in arriving.items():
                stale, fresh = self._unmatched(existing, stored[ident], group)
                if not fresh:
                    continue
                key, date, amount, currency = ident
                what = f"{bank}/{account}: {date} {amount} {currency} {key or '(no id)'}"
                if len(stale) == 1 and len(fresh) == 1:
                    old = existing[stale[0]]
                    fields = ", ".join(changed_fields(old["raw"], fresh[0]["raw"]))
                    existing[stale[0]] = fresh[0]
                    updated += 1
                    result.warnings.append(f"{what} changed ({fields}); replaced the stored row")
                    continue
                if stale:
                    result.warnings.append(
                        f"{what}: {len(stale)} stored rows no longer returned and {len(fresh)} new ones;"
                        " added the new ones, check for duplicates"
                    )
                new.extend(fresh)
            if not new and not updated:
                continue

            merged = sorted(existing + new, key=lambda row: row["date"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in merged))
            result.added += len(new)
            result.updated += updated
        self.log(result.warnings)
        return result

    @staticmethod
    def _unmatched(existing: list[dict], indexes: list[int], incoming: list[dict]) -> tuple[list[int], list[dict]]:
        """Pair stored and incoming rows with the same content; return (stored indexes left, incoming rows left)."""
        by_hash: dict[str, list[int]] = defaultdict(list)
        for i in indexes:
            by_hash[content_hash(existing[i]["raw"])].append(i)
        fresh = []
        for row in incoming:
            same = by_hash[content_hash(row["raw"])]
            if same:
                same.pop()
            else:
                fresh.append(row)
        return [i for left in by_hash.values() for i in left], fresh

    def log(self, lines: list[str]) -> None:
        """Append timestamped lines to WARNINGS_LOG."""
        if not lines:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        stamp = self.now().strftime("%Y-%m-%d %H:%M:%S%z")
        with (self.root / WARNINGS_LOG).open("a") as f:
            f.writelines(f"{stamp} {line}\n" for line in lines)

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True)

    def ensure_repo(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / ".git").exists():
            self._git("init", "--quiet")

    def commit(self, message: str) -> bool:
        """Commit all changes; return False if there was nothing to commit."""
        self.ensure_repo()
        self._git("add", "--all")
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=self.root, check=False).returncode == 0:
            return False
        identity = []
        if (
            subprocess.run(["git", "config", "user.email"], cwd=self.root, capture_output=True, check=False).returncode
            != 0
        ):
            identity = ["-c", "user.name=banklog", "-c", "user.email=banklog@localhost"]
        self._git(*identity, "commit", "--quiet", "--message", message)
        return True

    def push(self) -> bool:
        """Push to the upstream branch if the repo has a remote; return False if it has none."""
        if not self._git("remote").stdout.strip():
            return False
        self._git("push", "--quiet")
        return True
