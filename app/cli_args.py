import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    callback_query = commands.add_parser("callback-query", help="Query trial-card callback counts by column and day")
    callback_query.add_argument("input")
    callback_roster = commands.add_parser("callback-roster", help="List one deduplicated scheduling slot per reader")
    callback_roster.add_argument("input")
    callback_audit = commands.add_parser("callback-term-audit", help="Compare wrong current-term replay with printed terms")
    callback_audit.add_argument("input")
    callback_cards = commands.add_parser("callback-cards", help="Import issued trial cards as a JSON batch")
    callback_cards.add_argument("input")
    callback_click = commands.add_parser("callback-click", help="Record one late column click receipt")
    callback_click.add_argument("input")
    callback_click.add_argument("--key", help="Optional retry key for HTTP-style idempotent replay")
    callback_appointment = commands.add_parser("callback-appointment", help="Schedule one callback slot for a reader")
    callback_appointment.add_argument("input")
    callback_appointment.add_argument("--key", help="Optional retry key for appointment replay")
    commands.add_parser("callback-seed", help="Load the fixed North Street / North Station story data")
    commands.add_parser("callback-demo", help="Run and assert the trial-card callback story")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")
    return root
