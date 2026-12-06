"""JSONL ledger: one file per account per calendar year, in its own git repo.

Layout: <root>/<bank>/<account>/<year>.jsonl, rows sorted by date.

Dedup matches rows on their key plus a hash of their content, as a multiset: if a
fetch returns N identical rows for a given account, the ledger ends up with N such
rows. That keeps genuinely identical transactions (same day, amount and description)
when the bank gives no transaction id, because overlapping fetches return the same
booked rows. Matching on content as well as the id matters because some banks give
one id to several transactions (Libra: a payment and its fee; Wise: both legs of a
transfer), and a fetch may return only some of them.
"""

import hashlib
import json
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

# Fields some banks regenerate on every fetch; they must not affect the hash key.
VOLATILE_FIELDS = {"internalTransactionId"}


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


def match_key(row: dict) -> tuple[str, str]:
    """What makes two ledger rows the same transaction."""
    return row["key"], content_hash(row["raw"])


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
    def __init__(self, root: Path):
        self.root = root

    def account_dir(self, bank: str, account: str) -> Path:
        return self.root / safe_name(bank) / safe_name(account)

    def latest_date(self, bank: str, account: str) -> str | None:
        years = sorted(self.account_dir(bank, account).glob("*.jsonl"))
        for path in reversed(years):
            rows = read_rows(path)
            if rows:
                return max(row["date"] for row in rows)
        return None

    def add(self, bank: str, account: str, rows: list[dict]) -> int:
        """Merge rows into the ledger; return how many were new."""
        by_year: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_year[row["date"][:4]].append(row)

        added = 0
        for year, incoming in by_year.items():
            path = self.account_dir(bank, account) / f"{year}.jsonl"
            existing = read_rows(path)
            have = Counter(match_key(row) for row in existing)
            by_key: dict[tuple[str, str], list[dict]] = defaultdict(list)
            for row in incoming:
                by_key[match_key(row)].append(row)

            new = []
            for key, candidates in by_key.items():
                new.extend(candidates[have[key] :])
            if not new:
                continue

            merged = sorted(existing + new, key=lambda row: row["date"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in merged))
            added += len(new)
        return added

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
