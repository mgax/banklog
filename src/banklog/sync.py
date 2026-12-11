import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .gocardless import GoCardless, GoCardlessError
from .ledger import Ledger, normalize, safe_name
from .state import State

SOURCE = "gocardless"
LOOKBACK_DAYS = 14
EXPIRY_WARNING_DAYS = 14
DEFAULT_ACCESS_DAYS = 90
LINKED = "LN"
# Requisition statuses that will never become LN.
DEAD = {"RJ", "EX", "SU"}


class LinkError(Exception):
    pass


def account_key(details: dict, account_id: str) -> str:
    """Stable ledger folder name; GoCardless account ids change on every re-link.

    The currency is part of the key because some banks (Revolut) give every
    currency wallet of an account the same IBAN.
    """
    base = details.get("iban") or details.get("bban") or details.get("resourceId") or account_id
    currency = details.get("currency")
    return f"{base}-{currency}" if currency else base


class Syncer:
    def __init__(self, gc: GoCardless, state: State, ledger: Ledger, raw_dir: Path, now=None, echo=None):
        self.gc = gc
        self.state = state
        self.ledger = ledger
        self.raw_dir = raw_dir
        self.now = now or (lambda: datetime.now(UTC))
        # Progress output, called as echo(message, err=False); click.echo in the CLI.
        self.echo = echo or (lambda message, err=False: None)

    def dump_raw(self, bank: str, label: str, data: dict) -> None:
        now = self.now()
        path = self.raw_dir / safe_name(bank) / f"{now:%Y-%m}" / f"{now:%Y%m%dT%H%M%S}-{safe_name(label)}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n")

    def dump_error(self, bank: str, e: Exception) -> None:
        """Save an error, with the GoCardless response when there is one, next to the raw responses."""
        details = e.dump() if isinstance(e, GoCardlessError) else {}
        self.dump_raw(bank, "error", {"error": f"{type(e).__name__}: {e}", **details})

    def start_link(self, name: str, institution_id: str, redirect: str) -> dict:
        """Create an agreement for the maximum history and access period; return the pending link.

        The pending link is not saved to state until consent is complete, so an
        abandoned renewal leaves the existing link in place.
        """
        institution = self.gc.institution(institution_id)
        history_days = int(institution["transaction_total_days"])
        access_days = int(institution.get("max_access_valid_for_days") or DEFAULT_ACCESS_DAYS)
        agreement = self.gc.create_agreement(institution_id, history_days, access_days)
        requisition = self.gc.create_requisition(
            institution_id, agreement["id"], redirect, f"{name}-{self.now():%Y%m%d%H%M%S}"
        )
        self.dump_raw(name, "requisition", requisition)
        return {
            "institution_id": institution_id,
            "requisition_id": requisition["id"],
            "access_valid_for_days": access_days,
            "max_historical_days": history_days,
            "status": requisition["status"],
            "link": requisition["link"],
            "created": self.now().isoformat(),
            "expires": None,
            "accounts": {},
        }

    def check_link(self, name: str, link: dict) -> str:
        """Check a pending link's requisition; once linked, record its accounts and expiry."""
        requisition = self.gc.requisition(link["requisition_id"])
        self.dump_raw(name, "requisition", requisition)
        link["status"] = requisition["status"]
        if link["status"] == LINKED:
            link["expires"] = (self.now() + timedelta(days=link["access_valid_for_days"])).isoformat()
            for account_id in requisition["accounts"]:
                details = self.gc.account_details(account_id)
                self.dump_raw(name, f"{account_id}-details", details)
                account = details["account"]
                link["accounts"][account_id] = {
                    "key": account_key(account, account_id),
                    "currency": account.get("currency"),
                    "name": account.get("name") or account.get("product"),
                }
        return link["status"]

    def complete_link(self, name: str, link: dict) -> None:
        """Save a linked link, replacing any previous link with the same name."""
        self.state.links[name] = link
        self.state.save()

    def days_left(self, name: str) -> int | None:
        expires = self.state.links[name]["expires"]
        if expires is None:
            return None
        return (datetime.fromisoformat(expires) - self.now()).days

    def sync_link(self, name: str, full: bool = False) -> list[str]:
        """Fetch transactions for every account of a link, echoing and returning one summary line per account."""
        days_left = self.days_left(name)
        if days_left is not None and days_left < 0:
            raise LinkError("consent expired, run `banklog link` again")

        summary = []
        for account_id, account in self.state.links[name]["accounts"].items():
            date_from = None
            latest = None if full else self.ledger.latest_date(name, account["key"])
            if latest:
                date_from = (date.fromisoformat(latest) - timedelta(days=LOOKBACK_DAYS)).isoformat()
            data = self.gc.transactions(account_id, date_from)
            self.dump_raw(name, f"{account_id}-transactions", data)
            rows = [normalize(tx, SOURCE) for tx in data["transactions"]["booked"]]
            merge = self.ledger.add(name, account["key"], rows)
            for warning in merge.warnings:
                self.echo(f"WARNING: {warning}", err=True)
            changed = f", {merge.updated} changed" if merge.updated else ""
            line = f"{name}/{account['key']}: +{merge.added}{changed} (from {date_from or 'start'})"
            self.echo(line)
            summary.append(line)
        return summary

    def sync_all(self) -> tuple[list[str], list[str], list[str]]:
        """Sync every link, echoing progress and errors as they happen; return (summary, warnings, errors)."""
        summary, warnings, errors = [], [], []
        for name in sorted(self.state.links):
            try:
                summary.extend(self.sync_link(name))
            except Exception as e:  # noqa: BLE001 - one failing bank must not stop the others
                errors.append(f"{name}: {e}")
                self.echo(f"ERROR: {errors[-1]}", err=True)
                self.ledger.log([f"ERROR: {errors[-1]}"])
                self.dump_error(name, e)
                continue
            days_left = self.days_left(name)
            if days_left is not None and days_left <= EXPIRY_WARNING_DAYS:
                warnings.append(f"{name}: consent expires in {days_left} days, run `banklog link` again")
        return summary, warnings, errors
