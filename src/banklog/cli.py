import sys
from datetime import date

import click

from .config import load_config
from .gocardless import GoCardless
from .ledger import Ledger
from .state import State
from .sync import DEAD, LINKED, Syncer


def make_gocardless() -> GoCardless:
    secrets = load_config().secrets["gocardless"]
    return GoCardless(secrets["secret_id"], secrets["secret_key"])


def make_syncer() -> Syncer:
    config = load_config()
    ledger = Ledger(config.ledger_dir)
    ledger.ensure_repo()
    return Syncer(make_gocardless(), State(config.state_path), ledger, config.raw_dir)


def press_enter(message: str) -> None:
    click.prompt(message, default="", show_default=False, prompt_suffix="")


def wait_and_backfill(syncer: Syncer, name: str, link: dict, prompt=press_enter) -> int:
    """Wait for the user to confirm consent, then fetch the full history straight away.

    Many banks only release history older than 90 days right after SCA,
    so the backfill can't wait for the next scheduled sync.
    """
    while True:
        prompt("Press Enter once you've given consent... ")
        status = syncer.check_link(name, link)
        if status == LINKED:
            break
        if status in DEAD:
            click.echo(f"{name}: giving up, requisition status {status}", err=True)
            return 1
        click.echo(f"Not linked yet (status {status}).")
    syncer.complete_link(name, link)
    for line in syncer.sync_link(name, full=True):
        click.echo(line)
    syncer.ledger.commit(f"Link {name} ({date.today()})")
    return 0


@click.group(help="Download bank transactions into a JSONL ledger")
def main():
    pass


@main.command()
@click.argument("name")
@click.argument("institution_id")
@click.option(
    "--redirect",
    default="https://localhost/banklog-linked",
    show_default=True,
    help="Where the bank sends you after consent; any URL works.",
)
def link(name, institution_id, redirect):
    """Link (or re-link) a bank and backfill its full history.

    NAME is the ledger folder for this bank, e.g. procredit; INSTITUTION_ID is
    the GoCardless institution id, e.g. PROCREDIT_RO_MIROROBU.
    """
    syncer = make_syncer()
    pending = syncer.start_link(name, institution_id, redirect)
    click.echo(f"Open this link to give consent, then come back here:\n\n  {pending['link']}\n")
    click.echo("(Ctrl-C to abandon; an existing link with this name stays as it is.)")
    sys.exit(wait_and_backfill(syncer, name, pending))


@main.command()
def sync():
    """Fetch recent transactions for all linked banks."""
    syncer = make_syncer()
    summary, warnings, errors = syncer.sync_all()
    for line in summary:
        click.echo(line)
    for line in warnings:
        click.echo(f"WARNING: {line}", err=True)
    for line in errors:
        click.echo(f"ERROR: {line}", err=True)
    if syncer.ledger.commit(f"Sync {date.today()}\n\n" + "\n".join(summary) + "\n"):
        click.echo("Committed ledger changes")
    sys.exit(1 if errors else 0)


@main.command()
def status():
    """Show linked banks and consent expiry."""
    state = State(load_config().state_path)
    if not state.links:
        click.echo("No banks linked yet; run `banklog link NAME INSTITUTION_ID`")
    for name, link in sorted(state.links.items()):
        click.echo(f"{name}: {link['institution_id']} status={link['status']} expires={link['expires'] or '-'}")
        for account in link["accounts"].values():
            click.echo(f"  {account['key']} {account['currency'] or ''} {account['name'] or ''}".rstrip())


@main.command()
@click.argument("country")
def institutions(country):
    """List GoCardless institution ids for a COUNTRY code (e.g. ro)."""
    for institution in make_gocardless().institutions(country):
        click.echo(f"{institution['id']}\t{institution['name']}\t{institution['transaction_total_days']} days")
