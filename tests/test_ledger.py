import json
import subprocess
from datetime import UTC, datetime

from banklog.cli import save_ledger
from banklog.ledger import Ledger, Merge, dedup_key, normalize


def tx(date, amount, text="coffee", **extra):
    return {
        "bookingDate": date,
        "transactionAmount": {"amount": amount, "currency": "RON"},
        "remittanceInformationUnstructured": text,
        **extra,
    }


def rows(*txs):
    return [normalize(t, "test") for t in txs]


def read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_key_prefers_transaction_id():
    assert dedup_key(tx("2026-01-01", "-5", transactionId="abc")) == "id:abc"


def test_hash_key_ignores_volatile_fields():
    a = tx("2026-01-01", "-5", internalTransactionId="one")
    b = tx("2026-01-01", "-5", internalTransactionId="two")
    assert dedup_key(a) == dedup_key(b)
    assert dedup_key(a) != dedup_key(tx("2026-01-01", "-6"))


def test_normalize_picks_counterparty_by_direction():
    out = normalize(tx("2026-01-01", "-5", creditorName="Shop", creditorAccount={"iban": "RO1"}), "test")
    assert (out["counterparty"], out["counterparty_iban"]) == ("Shop", "RO1")
    inc = normalize(tx("2026-01-01", "5", debtorName="Boss"), "test")
    assert inc["counterparty"] == "Boss"


def test_add_splits_by_year_and_sorts(tmp_path):
    ledger = Ledger(tmp_path)
    added = ledger.add(
        "bank",
        "RO49",
        rows(
            tx("2026-01-02", "-2"),
            tx("2025-12-31", "-1"),
            tx("2026-01-01", "-3"),
        ),
    )
    assert added.added == 3
    assert [r["date"] for r in read(tmp_path / "bank/RO49/2026.jsonl")] == ["2026-01-01", "2026-01-02"]
    assert [r["date"] for r in read(tmp_path / "bank/RO49/2025.jsonl")] == ["2025-12-31"]
    assert ledger.latest_date("bank", "RO49") == "2026-01-02"


def test_add_is_idempotent_and_keeps_identical_transactions(tmp_path):
    ledger = Ledger(tmp_path)
    same = tx("2026-03-01", "-100", "to savings")
    assert ledger.add("bank", "RO49", rows(same, same)).added == 2
    # Overlapping fetch: same two rows plus one new identical payment the next day.
    assert ledger.add("bank", "RO49", rows(same, same, tx("2026-03-02", "-100", "to savings"))).added == 1
    assert ledger.add("bank", "RO49", rows(same, same)).added == 0
    assert len(read(tmp_path / "bank/RO49/2026.jsonl")) == 3


def test_add_keeps_every_transaction_sharing_an_id(tmp_path):
    # Libra gives a payment and its fee the same transactionId.
    ledger = Ledger(tmp_path)
    payment = tx("2026-01-01", "-50", transactionId="FT1")
    fee = tx("2026-01-02", "-2", "fee", transactionId="FT1")
    assert ledger.add("bank", "RO49", rows(payment)).added == 1
    # A later fetch whose window only covers the fee.
    assert ledger.add("bank", "RO49", rows(fee)).added == 1
    # A fetch with both, fee first, adds nothing.
    assert ledger.add("bank", "RO49", rows(fee, payment)).added == 0
    assert sorted(r["amount"] for r in read(tmp_path / "bank/RO49/2026.jsonl")) == ["-2", "-50"]


def test_commit_only_when_changed(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    ledger.ensure_repo()
    assert ledger.commit("empty") is False
    ledger.add("bank", "RO49", rows(tx("2026-01-01", "-1")))
    assert ledger.commit("first") is True
    assert ledger.commit("again") is False
    log = subprocess.run(["git", "log", "--format=%s"], cwd=ledger.root, capture_output=True, text=True, check=True)
    assert log.stdout.splitlines() == ["first"]


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def test_push_without_remote_does_nothing(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    ledger.ensure_repo()
    assert ledger.push() is False


def test_save_ledger_pushes_to_remote(tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--quiet", "--bare", str(remote))
    ledger = Ledger(tmp_path / "ledger")
    ledger.ensure_repo()
    ledger.add("bank", "RO49", rows(tx("2026-01-01", "-1")))
    ledger.commit("first")
    git(ledger.root, "remote", "add", "origin", str(remote))
    git(ledger.root, "push", "--quiet", "--set-upstream", "origin", "HEAD")

    ledger.add("bank", "RO49", rows(tx("2026-01-02", "-2")))
    assert save_ledger(ledger, "second") is True
    assert git(remote, "log", "--format=%s").splitlines() == ["second", "first"]

    assert save_ledger(ledger, "nothing changed") is True


def test_save_ledger_reports_failed_push(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    ledger.ensure_repo()
    ledger.add("bank", "RO49", rows(tx("2026-01-01", "-1")))
    ledger.commit("first")
    git(ledger.root, "remote", "add", "origin", str(tmp_path / "missing.git"))
    git(ledger.root, "config", "branch." + git(ledger.root, "branch", "--show-current").strip() + ".remote", "origin")

    ledger.add("bank", "RO49", rows(tx("2026-01-02", "-2")))
    assert save_ledger(ledger, "second") is False
    assert git(ledger.root, "log", "--format=%s").splitlines() == ["second", "first"]


def ledger_at(root):
    return Ledger(root, now=lambda: datetime(2026, 12, 11, 8, 0, tzinfo=UTC))


def test_changed_transaction_replaces_stored_row_and_logs(tmp_path):
    ledger = ledger_at(tmp_path)
    ledger.add("bank", "RO49", rows(tx("2026-01-01", "-50", "card", transactionId="T1")))
    changed = tx("2026-01-01", "-50", "card payment Shop", transactionId="T1", bookingDateTime="2026-01-01T10:00")
    merge = ledger.add("bank", "RO49", rows(changed))
    assert (merge.added, merge.updated) == (0, 1)
    stored = read(tmp_path / "bank/RO49/2026.jsonl")
    assert [r["description"] for r in stored] == ["card payment Shop"]
    assert merge.warnings == [
        (
            "bank/RO49: 2026-01-01 -50 RON id:T1 changed (bookingDateTime, remittanceInformationUnstructured);"
            " replaced the stored row"
        )
    ]
    assert (tmp_path / "warnings.log").read_text() == f"2026-12-11 08:00:00+0000 {merge.warnings[0]}\n"
    # Fetching the new version again changes nothing and logs nothing more.
    assert ledger.add("bank", "RO49", rows(changed)) == Merge()
    assert len((tmp_path / "warnings.log").read_text().splitlines()) == 1


def test_changed_transaction_without_id_replaces_stored_row(tmp_path):
    ledger = ledger_at(tmp_path)
    ledger.add("bank", "RO49", rows(tx("2026-01-01", "-5", "coffee")))
    merge = ledger.add("bank", "RO49", rows(tx("2026-01-01", "-5", "coffee shop")))
    assert (merge.added, merge.updated) == (0, 1)
    assert [r["description"] for r in read(tmp_path / "bank/RO49/2026.jsonl")] == ["coffee shop"]


def test_new_transaction_alongside_returned_ones_is_added_quietly(tmp_path):
    ledger = ledger_at(tmp_path)
    a = tx("2026-01-01", "-5", "coffee")
    ledger.add("bank", "RO49", rows(a))
    merge = ledger.add("bank", "RO49", rows(a, tx("2026-01-01", "-5", "tea")))
    assert (merge.added, merge.updated, merge.warnings) == (1, 0, [])
    assert not (tmp_path / "warnings.log").exists()


def test_ambiguous_changes_add_rows_and_warn(tmp_path):
    ledger = ledger_at(tmp_path)
    ledger.add("bank", "RO49", rows(tx("2026-01-01", "-5", "a"), tx("2026-01-01", "-5", "b")))
    merge = ledger.add("bank", "RO49", rows(tx("2026-01-01", "-5", "a2"), tx("2026-01-01", "-5", "b2")))
    assert (merge.added, merge.updated) == (2, 0)
    assert len(read(tmp_path / "bank/RO49/2026.jsonl")) == 4
    assert merge.warnings == [
        (
            "bank/RO49: 2026-01-01 -5 RON (no id): 2 stored rows no longer returned and 2 new ones;"
            " added the new ones, check for duplicates"
        )
    ]
