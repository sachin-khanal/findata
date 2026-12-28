"""`findata` command-line interface: assembles one command module per concern."""

from __future__ import annotations

import typer

from findata.cli.commands import (
    audit,
    daemon,
    grants,
    items,
    migrate,
    sandbox_link,
    serve,
    setup,
    spending,
    sync,
    txns,
)

app = typer.Typer(no_args_is_help=True, help="Local-first personal finance data on Plaid.")

app.command()(setup.init)
app.command()(daemon.start)
app.command()(daemon.stop)
app.command()(daemon.status)
app.add_typer(serve.app, name="serve")
app.command("sandbox-link")(sandbox_link.sandbox_link)
app.add_typer(items.app, name="items")
app.command()(migrate.migrate)
app.command()(sync.sync)
app.command()(txns.txns)
app.command()(spending.spending)
app.command()(grants.grant)
app.command()(grants.revoke)
app.command()(grants.approve)
app.command()(audit.audit)

__all__ = ["app"]
