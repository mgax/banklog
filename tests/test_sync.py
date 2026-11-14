import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from banklog.cli import wait_and_backfill
from banklog.gocardless import BASE_URL, GoCardless
from banklog.ledger import Ledger
from banklog.state import State
from banklog.sync import Syncer

ACCOUNT_ID = "acc-uuid-1"
IBAN = "RO49AAAA1B31007593840000"


class FakeGoCardless:
    """Minimal stand-in for the Bank Account Data API."""

    def __init__(self):
        self.requisition_status = "CR"
        self.booked = []
        self.requests = []
        self.rate_limited = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v2/")
        body = json.loads(request.content) if request.content else None
        if path == "token/new/":
            return httpx.Response(200, json={"access": "tok", "refresh": "ref"})
        assert request.headers["Authorization"] == "Bearer tok"
        if path == "institutions/BANK_RO/":
            return httpx.Response(200, json={
                "id": "BANK_RO", "transaction_total_days": "730", "max_access_valid_for_days": "180",
            })
        if path == "agreements/enduser/":
            assert body["max_historical_days"] == 730
            assert body["access_valid_for_days"] == 180
            return httpx.Response(201, json={"id": "agr-1"})
        if path == "requisitions/":
            return httpx.Response(201, json={"id": "req-1", "status": "CR", "link": "https://consent", "accounts": []})
        if path == "requisitions/req-1/":
            accounts = [ACCOUNT_ID] if self.requisition_status == "LN" else []
            return httpx.Response(200, json={"id": "req-1", "status": self.requisition_status, "accounts": accounts})
        if path == f"accounts/{ACCOUNT_ID}/details/":
            return httpx.Response(200, json={"account": {"iban": IBAN, "currency": "RON", "name": "Current"}})
        if path == f"accounts/{ACCOUNT_ID}/transactions/":
            if self.rate_limited:
                return httpx.Response(429, json={"detail": "limit"})
            date_from = request.url.params.get("date_from", "0000-00-00")
            booked = [t for t in self.booked if t["bookingDate"] >= date_from]
            return httpx.Response(
                200, json={"transactions": {"booked": booked, "pending": []}},
                headers={"HTTP_X_RATELIMIT_ACCOUNT_SUCCESS_REMAINING": "3"},
            )
        raise AssertionError(f"unexpected request {request.method} {path}")


def tx(id, date, amount):
    return {"transactionId": id, "bookingDate": date, "transactionAmount": {"amount": amount, "currency": "RON"}}


@pytest.fixture
def clock():
    return {"now": datetime(2026, 11, 13, 8, 0, tzinfo=timezone.utc)}


@pytest.fixture
def fake():
    return FakeGoCardless()


@pytest.fixture
def syncer(tmp_path, fake, clock):
    client = httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(fake.handle))
    ledger = Ledger(tmp_path / "ledger")
    ledger.ensure_repo()
    return Syncer(
        GoCardless("id", "key", client), State(tmp_path / "state.json"), ledger,
        tmp_path / "raw", now=lambda: clock["now"],
    )


def transaction_requests(fake):
    return [r for r in fake.requests if r.url.path.endswith("/transactions/")]


def test_link_backfills_full_history_and_commits(syncer, fake, tmp_path):
    fake.booked = [tx("t1", "2024-12-01", "-10"), tx("t2", "2026-11-01", "250")]
    assert syncer.start_link("bank", "BANK_RO", "https://localhost") == "https://consent"

    presses = []

    def press_enter(_message):
        # First press is too early; consent is given before the second.
        presses.append(_message)
        if len(presses) == 2:
            fake.requisition_status = "LN"

    assert wait_and_backfill(syncer, "bank", prompt=press_enter) == 0
    assert len(presses) == 2
    assert "date_from" not in transaction_requests(fake)[-1].url.params
    assert (tmp_path / f"ledger/bank/{IBAN}/2024.jsonl").exists()
    assert (tmp_path / f"ledger/bank/{IBAN}/2026.jsonl").exists()
    assert list((tmp_path / "raw/bank").glob("*-transactions.json"))

    state = State(tmp_path / "state.json")
    assert state.links["bank"]["status"] == "LN"
    assert state.links["bank"]["expires"].startswith("2027-05-12")


def test_daily_sync_uses_lookback_and_dedups(syncer, fake, clock):
    fake.booked = [tx("t1", "2026-11-01", "-10")]
    syncer.start_link("bank", "BANK_RO", "https://localhost")
    fake.requisition_status = "LN"
    syncer.sync_link("bank", full=True)

    fake.booked.append(tx("t2", "2026-11-12", "-20"))
    summary, warnings, errors = syncer.sync_all()
    assert errors == [] and warnings == []
    assert transaction_requests(fake)[-1].url.params["date_from"] == "2026-10-18"
    assert summary == [f"bank/{IBAN}: +1 (from 2026-10-18)"]

    summary, _, _ = syncer.sync_all()
    assert summary == [f"bank/{IBAN}: +0 (from 2026-10-29)"]


def test_warns_before_expiry_and_fails_after(syncer, fake, clock):
    syncer.start_link("bank", "BANK_RO", "https://localhost")
    fake.requisition_status = "LN"
    syncer.refresh("bank")

    clock["now"] += timedelta(days=170)
    _, warnings, errors = syncer.sync_all()
    assert errors == []
    assert warnings == ["bank: consent expires in 10 days, run `banklog link` again"]

    clock["now"] += timedelta(days=11)
    _, _, errors = syncer.sync_all()
    assert errors == ["bank: consent expired, run `banklog link` again"]


def test_pending_and_failing_links_are_errors(syncer, fake):
    syncer.start_link("bank", "BANK_RO", "https://localhost")
    _, _, errors = syncer.sync_all()
    assert errors == ["bank: not linked yet (status CR), finish consent at https://consent"]

    fake.requisition_status = "LN"
    fake.rate_limited = True
    _, _, errors = syncer.sync_all()
    assert len(errors) == 1 and "rate limited" in errors[0]
