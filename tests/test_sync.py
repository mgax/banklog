import json
import subprocess
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from banklog.cli import wait_and_backfill
from banklog.gocardless import BASE_URL, GoCardless
from banklog.ledger import Ledger
from banklog.state import State
from banklog.sync import Syncer, account_key

ACCOUNT_ID = "acc-uuid-1"
IBAN = "RO49AAAA1B31007593840000"
KEY = f"{IBAN}-RON"


class FakeGoCardless:
    """Minimal stand-in for the Bank Account Data API."""

    def __init__(self):
        self.requisitions = {}  # requisition id -> status
        self.booked = []
        self.requests = []
        self.rate_limited = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v2/")
        if path == "token/new/":
            return httpx.Response(200, json={"access": "tok", "refresh": "ref"})
        assert request.headers["Authorization"] == "Bearer tok"
        if path == "institutions/":
            assert request.url.params["country"] == "ro"
            return httpx.Response(
                200,
                json=[
                    {"id": "BANK_RO", "name": "Bank", "transaction_total_days": "730"},
                    {
                        "id": "LIBRA_INTERNET_BANK_BRELROBU",
                        "name": "Libra Internet Bank",
                        "transaction_total_days": "540",
                    },
                ],
            )
        if path == "institutions/BANK_RO/":
            return httpx.Response(
                200,
                json={
                    "id": "BANK_RO",
                    "transaction_total_days": "730",
                    "max_access_valid_for_days": "180",
                },
            )
        if path == "agreements/enduser/":
            body = json.loads(request.content)
            assert body["max_historical_days"] == 730
            assert body["access_valid_for_days"] == 180
            return httpx.Response(201, json={"id": "agr-1"})
        if path == "requisitions/":
            requisition_id = f"req-{len(self.requisitions) + 1}"
            self.requisitions[requisition_id] = "CR"
            return httpx.Response(
                201,
                json={
                    "id": requisition_id,
                    "status": "CR",
                    "link": f"https://consent/{requisition_id}",
                    "accounts": [],
                },
            )
        if path.startswith("requisitions/"):
            requisition_id = path.split("/")[1]
            status = self.requisitions[requisition_id]
            accounts = [ACCOUNT_ID] if status == "LN" else []
            return httpx.Response(200, json={"id": requisition_id, "status": status, "accounts": accounts})
        if path == f"accounts/{ACCOUNT_ID}/details/":
            return httpx.Response(200, json={"account": {"iban": IBAN, "currency": "RON", "name": "Current"}})
        if path == f"accounts/{ACCOUNT_ID}/transactions/":
            if self.rate_limited:
                return httpx.Response(429, json={"detail": "limit"})
            date_from = request.url.params.get("date_from", "0000-00-00")
            booked = [t for t in self.booked if t["bookingDate"] >= date_from]
            return httpx.Response(
                200,
                json={"transactions": {"booked": booked, "pending": []}},
                headers={"HTTP_X_RATELIMIT_ACCOUNT_SUCCESS_REMAINING": "3"},
            )
        raise AssertionError(f"unexpected request {request.method} {path}")


def tx(id, date, amount):
    return {"transactionId": id, "bookingDate": date, "transactionAmount": {"amount": amount, "currency": "RON"}}


@pytest.fixture
def clock():
    return {"now": datetime(2026, 11, 13, 8, 0, tzinfo=UTC)}


@pytest.fixture
def fake():
    return FakeGoCardless()


@pytest.fixture
def syncer(tmp_path, fake, clock):
    client = httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(fake.handle))
    ledger = Ledger(tmp_path / "ledger")
    ledger.ensure_repo()
    return Syncer(
        GoCardless("id", "key", client),
        State(tmp_path / "state.json"),
        ledger,
        tmp_path / "raw",
        now=lambda: clock["now"],
    )


def link_bank(syncer, fake):
    """Run the link flow with immediate consent, without the backfill."""
    pending = syncer.start_link("bank", "BANK_RO", "https://localhost")
    fake.requisitions[pending["requisition_id"]] = "LN"
    assert syncer.check_link("bank", pending) == "LN"
    syncer.complete_link("bank", pending)
    return pending


def transaction_requests(fake):
    return [r for r in fake.requests if r.url.path.endswith("/transactions/")]


def test_link_backfills_full_history_and_commits(syncer, fake, tmp_path):
    fake.booked = [tx("t1", "2024-12-01", "-10"), tx("t2", "2026-11-01", "250")]
    pending = syncer.start_link("bank", "BANK_RO", "https://localhost")
    assert pending["link"] == "https://consent/req-1"

    presses = []

    def press_enter(_message):
        # First press is too early; consent is given before the second.
        presses.append(_message)
        assert not (tmp_path / "state.json").exists()
        if len(presses) == 2:
            fake.requisitions["req-1"] = "LN"

    assert wait_and_backfill(syncer, "bank", pending, prompt=press_enter) == 0
    assert len(presses) == 2
    assert "date_from" not in transaction_requests(fake)[-1].url.params
    assert (tmp_path / f"ledger/bank/{KEY}/2024.jsonl").exists()
    assert (tmp_path / f"ledger/bank/{KEY}/2026.jsonl").exists()
    assert list((tmp_path / "raw/bank/2026-11").glob("*-transactions.json"))
    for repo in ("ledger", "raw"):
        log = subprocess.run(
            ["git", "log", "--format=%s"], cwd=tmp_path / repo, capture_output=True, text=True, check=True
        )
        assert log.stdout.startswith("Link bank ("), repo

    state = State(tmp_path / "state.json")
    assert state.links["bank"]["status"] == "LN"
    assert state.links["bank"]["expires"].startswith("2027-05-12")


def test_failed_backfill_saves_error_response(syncer, fake, tmp_path):
    fake.rate_limited = True
    pending = syncer.start_link("bank", "BANK_RO", "https://localhost")
    fake.requisitions["req-1"] = "LN"
    assert wait_and_backfill(syncer, "bank", pending, prompt=lambda _: None) == 1
    [dump] = (tmp_path / "raw/bank/2026-11").glob("*-error.json")
    assert json.loads(dump.read_text())["status"] == 429
    log = subprocess.run(
        ["git", "log", "--format=%s"], cwd=tmp_path / "raw", capture_output=True, text=True, check=True
    )
    assert log.stdout.startswith("Link bank failed (")


def test_renewal_replaces_link_only_when_complete(syncer, fake, tmp_path):
    link_bank(syncer, fake)

    # Abandoned renewal (rejected at the bank): the old link stays in place.
    pending = syncer.start_link("bank", "BANK_RO", "https://localhost")
    fake.requisitions[pending["requisition_id"]] = "RJ"
    assert wait_and_backfill(syncer, "bank", pending, prompt=lambda _: None) == 1
    assert State(tmp_path / "state.json").links["bank"]["requisition_id"] == "req-1"
    _, _, errors = syncer.sync_all()
    assert errors == []

    link_bank(syncer, fake)
    assert State(tmp_path / "state.json").links["bank"]["requisition_id"] == "req-3"


def test_daily_sync_uses_lookback_and_dedups(syncer, fake, clock):
    fake.booked = [tx("t1", "2026-11-01", "-10")]
    link_bank(syncer, fake)
    syncer.sync_link("bank", full=True)

    fake.booked.append(tx("t2", "2026-11-12", "-20"))
    summary, warnings, errors = syncer.sync_all()
    assert errors == [] and warnings == []
    assert transaction_requests(fake)[-1].url.params["date_from"] == "2026-10-18"
    assert summary == [f"bank/{KEY}: +1 (from 2026-10-18)"]

    summary, _, _ = syncer.sync_all()
    assert summary == [f"bank/{KEY}: +0 (from 2026-10-29)"]


def test_changed_transaction_is_echoed_and_logged_in_ledger(syncer, fake, tmp_path):
    fake.booked = [tx("t1", "2026-11-01", "-10")]
    link_bank(syncer, fake)
    syncer.sync_link("bank", full=True)
    echoed = []
    syncer.echo = lambda message, err=False: echoed.append((message, err))

    fake.booked[0]["remittanceInformationUnstructured"] = "late detail"
    summary, _, _ = syncer.sync_all()
    assert summary == [f"bank/{KEY}: +0, 1 changed (from 2026-10-18)"]
    warning = (
        f"bank/{KEY}: 2026-11-01 -10 RON id:t1 changed (remittanceInformationUnstructured); replaced the stored row"
    )
    assert echoed[0] == (f"WARNING: {warning}", True)
    assert (tmp_path / "ledger/warnings.log").read_text().endswith(f" {warning}\n")


def test_warns_before_expiry_and_fails_after(syncer, fake, clock):
    link_bank(syncer, fake)

    clock["now"] += timedelta(days=170)
    _, warnings, errors = syncer.sync_all()
    assert errors == []
    assert warnings == ["bank: consent expires in 10 days, run `banklog link` again"]

    clock["now"] += timedelta(days=11)
    _, _, errors = syncer.sync_all()
    assert errors == ["bank: consent expired, run `banklog link` again"]


def test_rate_limit_is_an_error(syncer, fake, tmp_path):
    link_bank(syncer, fake)
    fake.rate_limited = True
    _, _, errors = syncer.sync_all()
    assert len(errors) == 1 and "rate limited" in errors[0]
    assert (tmp_path / "ledger/warnings.log").read_text().endswith(f" ERROR: {errors[0]}\n")
    [dump] = (tmp_path / "raw/bank/2026-11").glob("*-error.json")
    error = json.loads(dump.read_text())
    assert error["error"].startswith("RateLimited: GET accounts/")
    assert error["request"] == f"GET /api/v2/accounts/{ACCOUNT_ID}/transactions/"
    assert (error["status"], error["body"]) == (429, {"detail": "limit"})


def test_institutions_by_country(syncer):
    assert [i["id"] for i in syncer.gc.institutions("ro")] == ["BANK_RO", "LIBRA_INTERNET_BANK_BRELROBU"]


def test_progress_is_echoed_as_it_happens(syncer, fake):
    link_bank(syncer, fake)
    echoed = []
    syncer.echo = lambda message, err=False: echoed.append((message, err))
    syncer.sync_all()
    assert echoed == [(f"bank/{KEY}: +0 (from start)", False)]

    fake.rate_limited = True
    echoed.clear()
    syncer.sync_all()
    assert len(echoed) == 1 and echoed[0][0].startswith("ERROR: bank: ") and echoed[0][1] is True


def test_account_key_includes_currency():
    # Revolut gives every currency wallet of an account the same IBAN.
    ron = account_key({"iban": IBAN, "currency": "RON"}, "a1")
    eur = account_key({"iban": IBAN, "currency": "EUR"}, "a2")
    assert (ron, eur) == (KEY, f"{IBAN}-EUR")
    assert account_key({"resourceId": "r1"}, "a3") == "r1"
    assert account_key({}, "a4") == "a4"
