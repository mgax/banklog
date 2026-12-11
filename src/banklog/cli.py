import subprocess
import sys
from datetime import date
from pathlib import Path

import click

from .config import load_config
from .gocardless import GoCardless
from .ledger import Ledger
from .nordigen_import import import_dump
from .repo import GitRepo
from .state import State
from .sync import DEAD, LINKED, Syncer

# `sync` exit codes: a bank failed or a push failed, or else a consent is about to expire.
EXIT_FAILED = 1
EXIT_EXPIRING = 2


def make_gocardless() -> GoCardless:
    secrets = load_config().secrets["gocardless"]
    return GoCardless(secrets["secret_id"], secrets["secret_key"])


def make_syncer() -> Syncer:
    config = load_config()
    ledger = Ledger(config.ledger_dir)
    ledger.ensure_repo()
    return Syncer(make_gocardless(), State(config.state_path), ledger, config.raw_dir, echo=click.echo)


def save(repo: GitRepo, message: str) -> bool:
    """Commit a repo's changes and push them if it has a remote; return False if the push failed."""
    if not repo.commit(message):
        return True
    click.echo(f"Committed {repo.root.name} changes")
    try:
        if repo.push():
            click.echo(f"Pushed {repo.root.name}")
    except subprocess.CalledProcessError as e:
        click.echo(
            f"ERROR: git push of {repo.root.name} failed, will retry after the next commit: {e.stderr.strip()}",
            err=True,
        )
        return False
    return True


def save_all(syncer: Syncer, message: str) -> bool:
    """Commit and push the ledger and the raw API responses; return False if a push failed."""
    pushed = [save(syncer.ledger, message), save(GitRepo(syncer.raw_dir), message)]
    return all(pushed)


def press_enter(message: str) -> None:
    click.prompt(message, default="", show_default=False, prompt_suffix="")


def wait_and_backfill(syncer: Syncer, name: str, link: dict, prompt=press_enter) -> int:
    """Wait for the user to confirm consent, then fetch the full history straight away.

    Many banks only release history older than 90 days right after SCA,
    so the backfill can't wait for the next scheduled sync.
    """
    try:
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
        syncer.sync_link(name, full=True)
    except Exception as e:  # noqa: BLE001 - save the error response before giving up
        return link_failed(syncer, name, e)
    return 0 if save_all(syncer, f"Link {name} ({date.today()})") else 1


def link_failed(syncer: Syncer, name: str, e: Exception) -> int:
    """Report a failed link, saving the error response and whatever was fetched before it."""
    click.echo(f"ERROR: {name}: {e}", err=True)
    syncer.dump_error(name, e)
    save_all(syncer, f"Link {name} failed ({date.today()})\n\n{e}\n")
    return 1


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
    try:
        pending = syncer.start_link(name, institution_id, redirect)
    except Exception as e:  # noqa: BLE001 - save the error response before giving up
        sys.exit(link_failed(syncer, name, e))
    click.echo(f"Open this link to give consent, then come back here:\n\n  {pending['link']}\n")
    click.echo("(Ctrl-C to abandon; an existing link with this name stays as it is.)")
    sys.exit(wait_and_backfill(syncer, name, pending))


@main.command()
def sync():
    """Fetch recent transactions for all linked banks."""
    syncer = make_syncer()
    summary, warnings, errors = syncer.sync_all()
    for line in warnings:
        click.echo(f"WARNING: {line}", err=True)
    pushed = save_all(syncer, f"Sync {date.today()}\n\n" + "\n".join(summary) + "\n")
    if errors or not pushed:
        sys.exit(EXIT_FAILED)
    sys.exit(EXIT_EXPIRING if warnings else 0)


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


@main.command("import-nordigen")
@click.argument("dump", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def import_nordigen(dump):
    """Import history from a django-nordigen Postgres DUMP (.sql or .sql.gz)."""
    ledger = Ledger(load_config().ledger_dir)
    ledger.ensure_repo()
    accounts = import_dump(dump, ledger, echo=click.echo)
    total = sum(account.added for account in accounts)
    click.echo(f"Imported {total} transactions")
    summary = "\n".join(f"{a.bank}/{a.key}: +{a.added}" for a in accounts if a.added)
    pushed = save(ledger, f"Import django-nordigen history from {dump.name}\n\n{summary}\n")
    sys.exit(0 if pushed else 1)


@main.command()
@click.argument("country")
def institutions(country):
    """List GoCardless institution ids for a COUNTRY code (e.g. ro)."""
    for institution in make_gocardless().institutions(country):
        click.echo(f"{institution['id']}\t{institution['name']}\t{institution['transaction_total_days']} days")
