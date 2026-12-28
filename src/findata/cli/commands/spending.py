"""`spending`: summarize monthly spending by currency and category."""

from __future__ import annotations

import json

import typer

from findata.cli import session
from findata.cli.output import JsonOpt


def _format_excluded(pending: int, transfers: int, income: int) -> str:
    parts = [
        f"{count} {label}"
        for label, count in (
            ("pending", pending),
            ("transfers", transfers),
            ("income", income),
        )
        if count
    ]
    return ", ".join(parts)


def spending(
    month: str | None = typer.Option(
        None,
        "--month",
        "-m",
        help="Calendar month in YYYY-MM format (defaults to the daemon's current month).",
    ),
    account_id: str | None = typer.Option(
        None, "--account-id", help="Limit summary to a single account id."
    ),
    include_pending: bool = typer.Option(
        False, "--include-pending", help="Include pending transactions."
    ),
    include_transfers: bool = typer.Option(
        False,
        "--include-transfers",
        help="Include TRANSFER_IN and TRANSFER_OUT transactions.",
    ),
    as_json: bool = JsonOpt,
) -> None:
    """Summarize monthly spending by currency and category."""
    client = session.connect(as_json)
    with session.daemon_errors(as_json):
        summary = client.monthly_spending(
            month=month,
            account_id=account_id,
            include_pending=include_pending,
            include_transfers=include_transfers,
        )
    if as_json:
        typer.echo(json.dumps(summary.model_dump(mode="json")))
        return

    typer.echo(f"Monthly spending: {summary.month} ({summary.start} to {summary.end})")
    if summary.account_id:
        typer.echo(f"Account: {summary.account_id}")
    excluded_text = _format_excluded(
        summary.excluded.pending, summary.excluded.transfers, summary.excluded.income
    )
    if excluded_text:
        typer.echo(f"Excluded: {excluded_text}")

    if not summary.currencies:
        typer.echo(
            f"No spending transactions for {summary.month}.",
            err=True,
        )
        return

    for cur in summary.currencies:
        typer.echo("")
        typer.echo(f"{cur.currency} ({cur.transaction_count} txns)")
        typer.echo(f"  {'Category':<28}  {'Count':>5}  {'Gross':>10}  {'Refunds':>10}  {'Net':>10}")
        for cat in cur.categories:
            typer.echo(
                f"  {cat.category:<28}  {cat.transaction_count:>5}  "
                f"{cat.gross_spent:>10}  {cat.refunds:>10}  {cat.net_spent:>10}"
            )
        typer.echo(
            f"  {'Total':<28}  {cur.transaction_count:>5}  "
            f"{cur.gross_spent:>10}  {cur.refunds:>10}  {cur.net_spent:>10}"
        )
