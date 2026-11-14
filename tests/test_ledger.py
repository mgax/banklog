import json
import subprocess

from banklog.ledger import Ledger, dedup_key, normalize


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
    assert added == 3
    assert [r["date"] for r in read(tmp_path / "bank/RO49/2026.jsonl")] == ["2026-01-01", "2026-01-02"]
    assert [r["date"] for r in read(tmp_path / "bank/RO49/2025.jsonl")] == ["2025-12-31"]
    assert ledger.latest_date("bank", "RO49") == "2026-01-02"


def test_add_is_idempotent_and_keeps_identical_transactions(tmp_path):
    ledger = Ledger(tmp_path)
    same = tx("2026-03-01", "-100", "to savings")
    assert ledger.add("bank", "RO49", rows(same, same)) == 2
    # Overlapping fetch: same two rows plus one new identical payment the next day.
    assert ledger.add("bank", "RO49", rows(same, same, tx("2026-03-02", "-100", "to savings"))) == 1
    assert ledger.add("bank", "RO49", rows(same, same)) == 0
    assert len(read(tmp_path / "bank/RO49/2026.jsonl")) == 3


def test_commit_only_when_changed(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    ledger.ensure_repo()
    assert ledger.commit("empty") is False
    ledger.add("bank", "RO49", rows(tx("2026-01-01", "-1")))
    assert ledger.commit("first") is True
    assert ledger.commit("again") is False
    log = subprocess.run(["git", "log", "--format=%s"], cwd=ledger.root, capture_output=True, text=True, check=True)
    assert log.stdout.splitlines() == ["first"]
