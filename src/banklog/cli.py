import argparse
import sys
import time
from datetime import date

from .config import load_config
from .gocardless import GoCardless
from .ledger import Ledger
from .state import State
from .sync import DEAD, LINKED, Syncer

POLL_SECONDS = 5
POLL_TIMEOUT_SECONDS = 30 * 60


def make_syncer() -> Syncer:
    config = load_config()
    gc = GoCardless(config.secrets["gocardless"]["secret_id"], config.secrets["gocardless"]["secret_key"])
    ledger = Ledger(config.ledger_dir)
    ledger.ensure_repo()
    return Syncer(gc, State(config.state_path), ledger, config.raw_dir)


def wait_and_backfill(syncer: Syncer, name: str, sleep=time.sleep) -> int:
    """Poll until consent is given, then fetch the full history straight away.

    Many banks only release history older than 90 days right after SCA,
    so the backfill can't wait for the next scheduled sync.
    """
    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    while (status := syncer.refresh(name)) != LINKED:
        if status in DEAD or time.monotonic() > deadline:
            print(f"{name}: giving up, requisition status {status}", file=sys.stderr)
            return 1
        sleep(POLL_SECONDS)
    for line in syncer.sync_link(name, full=True):
        print(line)
    syncer.ledger.commit(f"Link {name} ({date.today()})")
    return 0


def cmd_link(args) -> int:
    syncer = make_syncer()
    url = syncer.start_link(args.name, args.institution_id, args.redirect)
    print(f"Open this link to give consent, then come back here:\n\n  {url}\n")
    print("Waiting for consent (Ctrl-C to stop; `banklog sync` will pick it up later)...")
    return wait_and_backfill(syncer, args.name)


def cmd_sync(args) -> int:
    syncer = make_syncer()
    summary, warnings, errors = syncer.sync_all()
    for line in summary:
        print(line)
    for line in warnings:
        print(f"WARNING: {line}", file=sys.stderr)
    for line in errors:
        print(f"ERROR: {line}", file=sys.stderr)
    if syncer.ledger.commit(f"Sync {date.today()}\n\n" + "\n".join(summary) + "\n"):
        print("Committed ledger changes")
    return 1 if errors else 0


def cmd_status(args) -> int:
    config = load_config()
    state = State(config.state_path)
    if not state.links:
        print("No banks linked yet; run `banklog link NAME INSTITUTION_ID`")
    for name, link in sorted(state.links.items()):
        print(f"{name}: {link['institution_id']} status={link['status']} expires={link['expires'] or '-'}")
        for account in link["accounts"].values():
            print(f"  {account['key']} {account['currency'] or ''} {account['name'] or ''}".rstrip())
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="banklog", description="Download bank transactions into a JSONL ledger")
    sub = parser.add_subparsers(dest="command", required=True)

    link = sub.add_parser("link", help="link (or re-link) a bank and backfill its full history")
    link.add_argument("name", help="ledger folder name for this bank, e.g. procredit")
    link.add_argument("institution_id", help="GoCardless institution id, e.g. PROCREDIT_RO_MIROROBU")
    link.add_argument("--redirect", default="https://localhost/banklog-linked",
                      help="where the bank sends you after consent; any URL works")
    link.set_defaults(func=cmd_link)

    sub.add_parser("sync", help="fetch recent transactions for all linked banks").set_defaults(func=cmd_sync)
    sub.add_parser("status", help="show linked banks and consent expiry").set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
