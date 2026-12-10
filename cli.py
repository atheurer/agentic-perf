#!/usr/bin/env python3
"""Agentic Perf CLI — interact with tickets and agents."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from paths import DEFAULT_STATE_STORE_URL, resolve_state_store
from providers.iteration_budget import STATUS_AGENT_MAP

DEFAULT_STORE_URL = DEFAULT_STATE_STORE_URL


def show_disclaimer():
    """Show AI safety disclaimer once per session."""
    if os.environ.get("AGENTIC_PERF_DISCLAIMER_SHOWN"):
        return

    print(
        "\n⚠️  AI-generated content may contain errors. Always verify before acting.\n",
        file=sys.stderr,
    )
    os.environ["AGENTIC_PERF_DISCLAIMER_SHOWN"] = "1"


def _iteration_target(ticket: dict) -> str:
    status = (
        ticket.get("previous_status")
        if ticket.get("status") == "awaiting_customer_guidance"
        else ticket.get("status")
    )
    agent_type = STATUS_AGENT_MAP.get(status)
    if agent_type is None:
        raise ValueError("ticket has no known agent to receive the iteration allowance")
    return agent_type


def _extend_iterations(
    client: httpx.Client,
    ticket_id: str,
    additional: int,
    ticket: dict,
    *,
    make_unlimited: bool = False,
) -> None:
    """Pin each retryable grant to the agent the user actually replied to."""
    response = client.post(
        f"/api/v1/tickets/{ticket_id}/iteration-extensions",
        json={
            "additional_iterations": additional,
            "request_id": uuid.uuid4().hex,
            "agent_type": _iteration_target(ticket),
            "make_unlimited": make_unlimited,
        },
    )
    response.raise_for_status()


def _apply_iteration_override(args, client: httpx.Client, ticket: dict) -> None:
    additional = getattr(args, "max_iterations", None)
    if additional is not None and not args.abort:
        _extend_iterations(
            client, args.ticket_id, additional, ticket, make_unlimited=additional == 0
        )


def get_client(args) -> tuple[httpx.Client, str]:
    url = args.store_url.rstrip("/")
    headers = {}
    token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
    if not token:
        from state_store.auth import read_token_from_file

        token = read_token_from_file()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=url, timeout=10.0, headers=headers), url


def get_default_store_url() -> str:
    """Return the configured instance's state-store URL."""
    return resolve_state_store()[0]


def _check_403(r: httpx.Response) -> bool:
    """Handle 403 responses with a friendly message. Returns True if 403."""
    if r.status_code != 403:
        return False
    detail = r.json().get("detail", "Access denied")
    print(f"Permission denied: {detail}", file=sys.stderr)
    return True


def _check_429(r: httpx.Response) -> bool:
    """Handle 429 responses with Retry-After. Returns True if 429."""
    if r.status_code != 429:
        return False
    retry = r.headers.get("retry-after", "5")
    print(f"Rate limited — retry after {retry}s", file=sys.stderr)
    return True


def _resolve_description(args) -> str:
    """Resolve ticket description from -d, -f, or summary fallback."""
    desc_file = getattr(args, "description_file", None)
    if desc_file:
        if desc_file == "-":
            content = sys.stdin.read()
        else:
            path = Path(desc_file)
            if not path.exists():
                print(f"Error: file not found: {desc_file}", file=sys.stderr)
                sys.exit(1)
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as e:
                print(f"Error reading file: {e}", file=sys.stderr)
                sys.exit(1)
        if not content.strip():
            print("Error: description file is empty", file=sys.stderr)
            sys.exit(1)
        return content.strip()
    return args.description or args.summary


def cmd_submit(args):
    client, url = get_client(args)
    description = _resolve_description(args)
    body: dict = {
        "summary": args.summary,
        "description": description,
    }
    owners = getattr(args, "owners", None)
    if owners:
        body["owners"] = [o.strip() for o in owners.split(",")]

    r = client.post("/api/v1/tickets", json=body)
    r.raise_for_status()
    ticket = r.json()
    tid = ticket["id"]

    if getattr(args, "stop_after", None):
        r = client.patch(
            f"/api/v1/tickets/{tid}/fields",
            json={"fields": {"stop_after_step": args.stop_after}},
        )
        r.raise_for_status()

    r = client.post(
        f"/api/v1/tickets/{tid}/transition", json={"status": "triage_pending"}
    )
    r.raise_for_status()

    print(f"Created ticket: {tid}")
    print("Status: triage_pending")
    print(f"Summary: {args.summary}")
    if ticket.get("created_by"):
        print(f"Created by: {ticket['created_by']}")
    if ticket.get("owners"):
        print(f"Owners: {', '.join(ticket['owners'])}")
    if getattr(args, "stop_after", None):
        print(f"Stop after: {args.stop_after}")


def cmd_list(args):
    client, url = get_client(args)
    params = {}
    if args.status:
        params["status"] = args.status
    r = client.get("/api/v1/tickets", params=params)
    r.raise_for_status()
    tickets = r.json()

    if not tickets:
        print("No tickets found.")
        return

    for t in tickets:
        status = t["status"]
        summary = t["summary"][:60]
        print(f"  {t['id']}  {status:30s}  {summary}")


def cmd_correct_hosts(args: argparse.Namespace) -> None:
    """Replace the single-user ticket registry against an operator-reviewed snapshot."""
    client, _ = get_client(args)
    with client:
        response = client.patch(
            f"/api/v1/tickets/{args.ticket_id}/host-bindings",
            json={
                "source": "authorized_operator_correction",
                "bindings": args.bindings_json,
                "expected_bindings": args.expected,
            },
        )
    if not response.is_success:
        sys.exit(f"Host correction failed ({response.status_code}): {response.text}")
    print(f"Host registry updated for {args.ticket_id}")


def cmd_show(args):
    client, url = get_client(args)
    r = client.get(f"/api/v1/tickets/{args.ticket_id}")
    r.raise_for_status()
    t = r.json()

    print()
    print("=" * 80)
    print(f"  {t['id']}  —  {t['status'].upper()}")
    print("=" * 80)
    print()
    print(f"  Summary: {t['summary']}")
    if t.get("created_by"):
        print(f"  Created by: {t['created_by']}")
    if t.get("owners"):
        print(f"  Owners: {', '.join(t['owners'])}")
    print()

    cf = t.get("custom_fields", {})
    if cf:
        print("— Fields " + "—" * 70)
        for key, val in sorted(cf.items()):
            if isinstance(val, (dict, list)):
                s = json.dumps(val, indent=2)
                if len(s) > 300:
                    s = s[:300] + "\n  ...(truncated)"
                print(f"  {key}:")
                for line in s.split("\n"):
                    print(f"    {line}")
            elif isinstance(val, str):
                if "\n" in val:
                    print(f"  {key}:")
                    for line in val.split("\n"):
                        print(f"    {line}")
                else:
                    print(f"  {key}: {val}")
            else:
                print(f"  {key}: {val}")
        print()

    comments = t.get("comments", [])
    if comments:
        print("— Comments " + "—" * 68)
        for i, c in enumerate(comments, 1):
            print(f"  [{i}] {c['author']}:")
            for line in c["body"].split("\n"):
                print(f"      {line}")
            print()


EVENT_ICONS = {
    "agent_started": "+",
    "agent_finished": "-",
    "agent_error": "!",
    "llm_request": ">",
    "llm_response": "<",
    "tool_called": "~",
    "tool_result": "=",
    "tool_skipped": "x",
    "transition": "->",
    "comment": "#",
}


def _read_events(ticket_id, last_seq):
    from providers.events import EventBus

    bus = EventBus()
    try:
        events = bus.get_events(ticket_id, since=last_seq, limit=100_000)
    finally:
        bus.close()
    new_seq = max((event["seq"] for event in events), default=last_seq)
    return events, new_seq


def _format_event(evt):
    etype = evt["event_type"]
    icon = EVENT_ICONS.get(etype, "?")
    agent = evt.get("agent", "")
    data = evt.get("data", {})
    ts = evt.get("timestamp", "")
    if "T" in ts:
        ts = ts.split("T")[1][:8]

    if etype == "agent_started":
        return f"  [{ts}] {icon} {agent} started"
    elif etype == "agent_finished":
        return f"  [{ts}] {icon} {agent} finished"
    elif etype == "agent_error":
        return f"  [{ts}] {icon} {agent} ERROR: {data.get('reason', '?')}"
    elif etype == "llm_request":
        return f"  [{ts}] {icon} {agent} LLM request (iteration {data.get('iteration', '?')})"
    elif etype == "llm_response":
        tools = data.get("tool_calls", [])
        stop = data.get("stop_reason", "?")
        if tools:
            return f"  [{ts}] {icon} {agent} LLM -> {stop}, tools: {', '.join(tools)}"
        return f"  [{ts}] {icon} {agent} LLM -> {stop} (text: {data.get('text_length', 0)} chars)"
    elif etype == "tool_called":
        return f"  [{ts}] {icon} {agent} calling {data.get('tool', '?')}"
    elif etype == "tool_result":
        err = " ERROR" if data.get("is_error") else ""
        return f"  [{ts}] {icon} {agent} {data.get('tool', '?')}{err} ({data.get('content_length', 0)} bytes)"
    elif etype == "tool_skipped":
        return f"  [{ts}] {icon} {agent} skipped {data.get('tool', '?')}: {data.get('reason', '')}"
    elif etype == "transition":
        return f"  [{ts}] {icon} {agent} -> {data.get('to', '?')}"
    elif etype == "comment":
        body = data.get("body", "")[:80]
        return f"  [{ts}] {icon} {agent}: {body}"
    return f"  [{ts}] {icon} {agent} {etype}: {data}"


def cmd_watch(args):
    client, url = get_client(args)
    last_comment_count = 0
    last_status = None
    last_event_seq = 0
    verbose = getattr(args, "verbose", False)

    print(f"Watching ticket {args.ticket_id} (Ctrl+C to stop)")
    if verbose:
        print("  Verbose mode: reading events from ~/.agentic-perf/logs/")
    print()

    try:
        while True:
            r = client.get(f"/api/v1/tickets/{args.ticket_id}")
            if _check_429(r):
                try:
                    retry = min(int(r.headers.get("retry-after", "5")), 60)
                except (ValueError, OverflowError):
                    retry = 5
                time.sleep(max(retry, 1))
                continue
            r.raise_for_status()
            t = r.json()

            status = t["status"]
            comments = t.get("comments", [])

            if verbose:
                events, last_event_seq = _read_events(args.ticket_id, last_event_seq)
                for evt in events:
                    print(_format_event(evt))
            else:
                if status != last_status:
                    print(f"  [{time.strftime('%H:%M:%S')}] Status: {status}")
                    last_status = status

                while last_comment_count < len(comments):
                    c = comments[last_comment_count]
                    first_line = c["body"].split("\n")[0][:80]
                    print(
                        f"  [{time.strftime('%H:%M:%S')}] {c['author']}: {first_line}"
                    )
                    last_comment_count += 1

            if status in ("closed",):
                print()
                print("  Ticket closed.")
                break

            if status == "awaiting_customer_guidance":
                print()
                print("  >>> Agent is waiting for your input.")
                print(f'  >>> Use: agentic-perf reply {args.ticket_id} "your response"')
                print(
                    f"  >>> Or:  agentic-perf abort {args.ticket_id} to skip to cleanup"
                )
                if not args.follow:
                    break

            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n  Stopped watching.")


# Slash commands handled directly by the CLI without LLM involvement.
# Agent-specific commands (e.g. /submit) are passed through to the agent
# via the normal reply path, where _request_human_input() intercepts them.
_CLI_SLASH_COMMANDS = {
    "/abort": "Move to teardown (retrospective still runs).",
    "/close": "Skip teardown and retrospective — close immediately.",
    "/model": "/model <model-id>  — Switch the LLM model for this ticket.",
    "/extend-iterations": "/extend-iterations <n>  — Add N more LLM iterations.",
}

# Commands that require an argument
_CLI_SLASH_COMMANDS_WITH_ARGS = {"/model", "/extend-iterations"}

# All known slash commands across CLI and agents (for validation)
_ALL_KNOWN_SLASH_COMMANDS = {
    "/abort",
    "/close",
    "/model",
    "/extend-iterations",
    "/submit",  # review agent: force submission
}


def _print_slash_help():
    print("Available slash commands:")
    for cmd, desc in _CLI_SLASH_COMMANDS.items():
        print(f"  {cmd:<30} {desc}")
    print("  /submit                        (review agent) Force-submit the review.")
    print("\nUnknown commands are rejected rather than passed to the agent.")


def _handle_cli_slash_command(args, client, ticket) -> bool:
    """Handle slash commands that are resolved directly by the CLI.

    Returns True if the command was fully handled (caller should return),
    False if the message should be passed through as a normal reply.
    Prints an error and returns True for unrecognised commands.
    """
    message = args.message.strip()
    if not message.startswith("/"):
        return False

    parts = message.split(maxsplit=1)
    cmd = parts[0].lower()
    cmd_arg = parts[1] if len(parts) > 1 else ""
    ticket_id = args.ticket_id

    if cmd not in _ALL_KNOWN_SLASH_COMMANDS:
        print(f"Unknown slash command: {cmd}")
        _print_slash_help()
        return True

    if cmd == "/abort":
        r = client.post(
            f"/api/v1/tickets/{ticket_id}/abort",
            json={"reason": "User /abort command"},
        )
        if r.status_code == 409:
            print(f"Cannot abort: {r.json().get('detail', '')}")
            return True
        r.raise_for_status()
        print("Ticket aborted — moving to teardown.")
        return True

    if cmd == "/close":
        # Skip teardown and retrospective — transition directly to closed.
        r = client.post(
            f"/api/v1/tickets/{ticket_id}/comments",
            json={"author": "user", "body": message},
        )
        r.raise_for_status()
        _emit_user_reply(client, ticket_id, message)
        r = client.post(
            f"/api/v1/tickets/{ticket_id}/transition",
            json={"status": "awaiting_teardown", "comment": "User /close command"},
        )
        r.raise_for_status()
        r = client.post(
            f"/api/v1/tickets/{ticket_id}/transition",
            json={
                "status": "closed",
                "comment": "User /close — skipping retrospective",
            },
        )
        r.raise_for_status()
        print("Ticket closed (teardown and retrospective skipped).")
        return True

    if cmd == "/model":
        if not cmd_arg:
            print("Usage: /model <model-id>")
            return True
        _apply_iteration_override(args, client, ticket)
        r = client.patch(
            f"/api/v1/tickets/{ticket_id}/fields",
            json={"fields": {"llm_override": {"model": cmd_arg}}},
        )
        r.raise_for_status()
        r = client.post(
            f"/api/v1/tickets/{ticket_id}/comments",
            json={"author": "user", "body": message},
        )
        r.raise_for_status()
        _emit_user_reply(client, ticket_id, message)
        resumed = _resume_ticket(client, ticket, ticket_id)
        if resumed:
            print(f"Model switched to {cmd_arg} — ticket resumed.")
        else:
            print(
                f"Model switched to {cmd_arg} — ticket has no previous status, still paused."
            )
        return True

    if cmd == "/extend-iterations":
        if not cmd_arg or not cmd_arg.strip().isdigit() or int(cmd_arg.strip()) == 0:
            print("Usage: /extend-iterations <positive n>")
            return True
        if getattr(args, "max_iterations", None) is not None:
            raise ValueError(
                "use either /extend-iterations or --max-iterations, not both"
            )
        n = int(cmd_arg.strip())
        _extend_iterations(client, ticket_id, n, ticket)
        r = client.post(
            f"/api/v1/tickets/{ticket_id}/comments",
            json={"author": "user", "body": message},
        )
        r.raise_for_status()
        _emit_user_reply(client, ticket_id, message)
        resumed = _resume_ticket(client, ticket, ticket_id)
        if resumed:
            print(
                f"Agent and ticket iteration allowances extended by {n} — ticket resumed."
            )
        else:
            print(
                f"Agent and ticket iteration allowances extended by {n} — ticket has no previous status, still paused."
            )
        return True

    # Agent-specific command (e.g. /submit) — fall through to normal reply
    return False


def _resume_ticket(client, ticket, ticket_id: str) -> bool:
    """Transition the ticket back to its previous status.

    Returns True if the ticket was successfully resumed, False if there was
    no previous_status to resume to (ticket remains paused).
    """
    previous = ticket.get("previous_status")
    if not previous:
        return False
    r = client.post(
        f"/api/v1/tickets/{ticket_id}/transition",
        json={"status": previous, "comment": "User slash command — resuming pipeline"},
    )
    r.raise_for_status()
    return True


def cmd_archive(args):
    client, url = get_client(args)

    if not args.ticket_ids and not args.all_closed:
        print("Specify ticket IDs or use --all-closed.")
        return

    ids = list(args.ticket_ids)
    if args.all_closed:
        r = client.get("/api/v1/tickets")
        r.raise_for_status()
        ids += [t["id"] for t in r.json() if t.get("status") == "closed"]
        ids = list(dict.fromkeys(ids))  # deduplicate, preserve order

    if not ids:
        print("No tickets to archive.")
        return

    archived = failed = 0
    for tid in ids:
        r = client.delete(f"/api/v1/tickets/{tid}")
        if r.status_code == 200:
            result = r.json()
            files = ", ".join(result.get("archived_files", []))
            print(f"  Archived {tid} → {files or '(no files moved)'}")
            archived += 1
        elif r.status_code == 409:
            print(f"  Skipped {tid}: {r.json().get('detail', 'not closed')}")
            failed += 1
        else:
            print(f"  Failed  {tid}: {r.status_code} {r.text[:60]}")
            failed += 1

    print(f"\nArchived: {archived}  Skipped/failed: {failed}")


def cmd_reply(args):
    additional = getattr(args, "max_iterations", None)
    if additional is not None and (
        isinstance(additional, bool)
        or not isinstance(additional, int)
        or additional < 0
    ):
        raise ValueError("--max-iterations must be a non-negative integer")
    client, url = get_client(args)

    r = client.get(f"/api/v1/tickets/{args.ticket_id}")
    r.raise_for_status()
    t = r.json()

    if t["status"] != "awaiting_customer_guidance":
        print(f"Ticket is not waiting for input (status: {t['status']})")
        return

    # Handle CLI-resolved slash commands before posting the message
    if args.message.strip().startswith("/") and not args.abort:
        if _handle_cli_slash_command(args, client, t):
            return

    # Benchmark approvals are durable capabilities, not generic guidance.
    # Resolve the one pending request before any resume transition; the state
    # store intentionally cancels unresolved approvals on a normal resume.
    normalized = args.message.strip().lower()
    decision = {
        "approve": "approved",
        "approved": "approved",
        "reject": "rejected",
        "rejected": "rejected",
        "request changes": "changes_requested",
        "changes_requested": "changes_requested",
    }.get(normalized)
    if decision and not args.abort:
        approvals = client.get(f"/api/v1/tickets/{args.ticket_id}/approvals")
        approvals.raise_for_status()
        pending = [
            item
            for item in approvals.json().get("approvals", [])
            if item.get("status") == "pending"
        ]
        if len(pending) > 1:
            ids = ", ".join(item["approval_request_id"] for item in pending)
            print(
                "Multiple benchmark approvals are pending; "
                f"specify one explicitly: {ids}",
                file=sys.stderr,
            )
            return
        if len(pending) == 1:
            if additional is not None:
                _iteration_target(t)
            comment = client.post(
                f"/api/v1/tickets/{args.ticket_id}/comments",
                json={"author": "user", "body": args.message},
            )
            comment.raise_for_status()
            _emit_user_reply(client, args.ticket_id, args.message)
            comment_id = comment.json().get("id")
            resolved = client.post(
                f"/api/v1/tickets/{args.ticket_id}/approvals/"
                f"{pending[0]['approval_request_id']}/resolve",
                json={"decision": decision, "comment_id": comment_id},
            )
            resolved.raise_for_status()
            _apply_iteration_override(args, client, t)
            print(f"Benchmark approval {pending[0]['approval_request_id']} {decision}.")
            previous = t.get("previous_status")
            if previous:
                resumed = client.post(
                    f"/api/v1/tickets/{args.ticket_id}/transition",
                    json={
                        "status": previous,
                        "comment": "Benchmark approval resolved; resuming pipeline",
                    },
                )
                resumed.raise_for_status()
            return

    _apply_iteration_override(args, client, t)
    r = client.post(
        f"/api/v1/tickets/{args.ticket_id}/comments",
        json={
            "author": "user",
            "body": args.message,
        },
    )
    r.raise_for_status()
    _emit_user_reply(client, args.ticket_id, args.message)

    if args.abort:
        r = client.post(
            f"/api/v1/tickets/{args.ticket_id}/abort",
            json={"reason": "User requested abort via reply --abort"},
        )
        r.raise_for_status()
        print("Reply added and ticket aborted — moving to teardown.")
        return

    model = getattr(args, "model", None)
    provider = getattr(args, "provider", None)
    effort = getattr(args, "effort", None)
    if model or provider or effort:
        override = t.get("custom_fields", {}).get("llm_override") or {}
        if provider:
            override["provider"] = provider
        if model:
            override["model"] = model
        if effort:
            override["reasoning_effort"] = effort
        r = client.patch(
            f"/api/v1/tickets/{args.ticket_id}/fields",
            json={"fields": {"llm_override": override}},
        )
        r.raise_for_status()

    remember = getattr(args, "remember", False)
    if remember:
        r = client.patch(
            f"/api/v1/tickets/{args.ticket_id}/fields",
            json={"fields": {"remember_previous": True}},
        )
        r.raise_for_status()

    previous = t.get("previous_status")
    if not previous:
        print("Warning: no previous_status recorded, cannot resume automatically.")
        return

    r = client.post(
        f"/api/v1/tickets/{args.ticket_id}/transition",
        json={
            "status": previous,
            "comment": "User responded, resuming pipeline",
        },
    )
    r.raise_for_status()

    msg = f"Reply added and ticket resumed to: {previous}"
    overrides = []
    if provider:
        overrides.append(f"provider={provider}")
    if model:
        overrides.append(f"model={model}")
    if additional is not None:
        overrides.append(f"additional_iterations={additional}")
    if remember:
        overrides.append("remember")
    if overrides:
        msg += f" ({', '.join(overrides)})"
    print(msg)


def _emit_user_reply(client: httpx.Client, ticket_id: str, message: str) -> None:
    """Best-effort feed event after the reply comment has been accepted."""
    try:
        response = client.post(
            f"/api/v1/tickets/{ticket_id}/user-reply",
            json={"message": message},
        )
        response.raise_for_status()
    except Exception:
        print(
            "Warning: reply was accepted but its activity event could not be recorded.",
            file=sys.stderr,
        )


def cmd_approve(args):
    client, _ = get_client(args)

    r = client.get(f"/api/v1/tickets/{args.ticket_id}")
    r.raise_for_status()
    t = r.json()

    pa = t.get("custom_fields", {}).get("pending_approval")
    if not pa or pa.get("status") != "pending":
        print("No pending approval request on this ticket.")
        return

    print(f"  Agent:   {pa.get('agent', '?')}")
    print(f"  Host:    {pa.get('host', '?')}")
    print(f"  Binary:  {pa.get('binary', '?')}")
    print(f"  Command: {pa.get('command', '?')}")

    if args.ticket:
        decision = "approved_ticket"
        label = f"Approved '{pa['binary']}' on '{pa.get('host', '*')}' for this ticket"
    else:
        decision = "approved_once"
        label = "Approved (once)"

    pa["status"] = decision
    fields = {"pending_approval": pa}

    if args.ticket:
        approvals = t.get("custom_fields", {}).get("command_approvals", [])
        binary = pa.get("binary", "")
        host = pa.get("host", "*")
        new_entry = {
            "binary": binary,
            "host": host,
            "command": pa.get("command", "")[:500],
            "approved_at": datetime.now(timezone.utc).isoformat(),
        }
        already = any(
            isinstance(a, dict) and a.get("binary") == binary and a.get("host") == host
            for a in approvals
        )
        if binary and not already:
            approvals.append(new_entry)
        fields["command_approvals"] = approvals

    r = client.patch(
        f"/api/v1/tickets/{args.ticket_id}/fields",
        json={"fields": fields},
    )
    r.raise_for_status()
    print(f"{label}")


def cmd_deny(args):
    client, _ = get_client(args)

    r = client.get(f"/api/v1/tickets/{args.ticket_id}")
    r.raise_for_status()
    t = r.json()

    pa = t.get("custom_fields", {}).get("pending_approval")
    if not pa or pa.get("status") != "pending":
        print("No pending approval request on this ticket.")
        return

    print(f"  Denied: {pa.get('binary', '?')} — {pa.get('command', '?')[:80]}")

    pa["status"] = "denied"
    r = client.patch(
        f"/api/v1/tickets/{args.ticket_id}/fields",
        json={"fields": {"pending_approval": pa}},
    )
    r.raise_for_status()
    print("Command denied.")


def cmd_abort(args):
    client, url = get_client(args)

    reason = args.reason or "User requested abort"
    r = client.post(
        f"/api/v1/tickets/{args.ticket_id}/abort",
        json={"reason": reason},
    )
    if r.status_code == 404:
        print(f"Ticket {args.ticket_id} not found.")
        return
    if r.status_code == 409:
        detail = r.json().get("detail", "Cannot abort")
        print(detail)
        return
    if _check_403(r):
        return
    r.raise_for_status()

    print(f"Ticket {args.ticket_id} aborted — moving to teardown.")


def cmd_stop(args):
    client, url = get_client(args)

    mode = "hard" if args.hard else "graceful"
    r = client.post(
        f"/api/v1/tickets/{args.ticket_id}/stop",
        json={"mode": mode},
    )
    if r.status_code == 404:
        print(f"Ticket {args.ticket_id} not found.")
        return
    if _check_403(r):
        return
    if r.status_code == 409:
        print(r.json().get("detail", "Ticket is already in a terminal state."))
        return
    r.raise_for_status()

    label = "Hard stop" if args.hard else "Graceful stop"
    print(f"{label} requested for ticket {args.ticket_id}.")


def cmd_stop_all(args: argparse.Namespace) -> None:
    client, url = get_client(args)

    mode = "hard" if args.hard else "graceful"

    if not args.yes:
        r = client.get("/api/v1/health")
        r.raise_for_status()
        total = r.json().get("total", 0)
        label = "hard-stop" if args.hard else "stop"
        confirm = input(
            f"Request a {label} for dispatchable tickets ({total} tickets in store). Continue? [y/N] "
        )
        if confirm.lower() not in ("y", "yes"):
            print("Cancelled.")
            return

    r = client.post("/api/v1/stop-all", json={"mode": mode})
    if _check_403(r):
        return
    r.raise_for_status()
    data = r.json()
    count = data.get("count", 0)
    label = "Hard stop" if args.hard else "Graceful stop"
    print(f"{label} requested for {count} dispatchable ticket(s).")
    skipped = data.get("skipped", [])
    if skipped:
        print("Warning: the following tickets were NOT stopped:")
        for entry in skipped:
            reason = entry["reason"]
            if "approval_request_id" in entry:
                reason += f", approval_request_id={entry['approval_request_id']}"
            print(f"  {entry['id']} ({reason})")


def _load_aws_config() -> dict:
    from paths import SECRETS_DIR

    config_path = SECRETS_DIR / "aws" / "config.json"
    if not config_path.exists():
        print(f"AWS config not found: {config_path}")
        sys.exit(1)
    return json.loads(config_path.read_text())


def _get_tag(inst: dict, key: str) -> str:
    for tag in inst.get("Tags", []):
        if tag["Key"] == key:
            return tag["Value"]
    return ""


def _format_age(launch_time) -> str:
    delta = datetime.now(timezone.utc) - launch_time
    hours = delta.total_seconds() / 3600
    if hours < 1:
        return f"{int(delta.total_seconds() / 60)}m"
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours / 24:.1f}d"


def cmd_cleanup(args):
    import boto3

    from paths import get_instance_name

    aws_config = _load_aws_config()
    kwargs = {
        "region_name": aws_config["region"],
        "aws_access_key_id": aws_config["access_key_id"],
        "aws_secret_access_key": aws_config["secret_access_key"],
    }
    if aws_config.get("session_token"):
        kwargs["aws_session_token"] = aws_config["session_token"]

    ec2 = boto3.client("ec2", **kwargs)

    filters = [
        {"Name": "tag:agentic-perf", "Values": ["true"]},
        {"Name": "instance-state-name", "Values": ["running", "stopped"]},
    ]

    if args.all_instances:
        scope_label = "all deployments"
    else:
        instance_name = get_instance_name()
        filters.append({"Name": "tag:agentic-perf-instance", "Values": [instance_name]})
        scope_label = f"instance '{instance_name}'"

    response = ec2.describe_instances(Filters=filters)

    instances = []
    for reservation in response["Reservations"]:
        for inst in reservation["Instances"]:
            instances.append(inst)

    if args.older_than:
        cutoff = datetime.now(timezone.utc).timestamp() - (args.older_than * 3600)
        instances = [i for i in instances if i["LaunchTime"].timestamp() < cutoff]

    if not instances:
        print(f"No matching agentic-perf instances found ({scope_label}).")
        return

    print(
        f"Found {len(instances)} agentic-perf instance(s) in "
        f"{aws_config['region']} ({scope_label}):\n"
    )
    print(f"  {'Instance ID':<20} {'State':<10} {'Age':>6}  {'Ticket':<16} {'Name'}")
    print(f"  {'─' * 20} {'─' * 10} {'─' * 6}  {'─' * 16} {'─' * 30}")
    for inst in instances:
        print(
            f"  {inst['InstanceId']:<20} "
            f"{inst['State']['Name']:<10} "
            f"{_format_age(inst['LaunchTime']):>6}  "
            f"{_get_tag(inst, 'ticket-id') or '—':<16} "
            f"{_get_tag(inst, 'Name')}"
        )

    if not args.terminate:
        return

    if not args.yes:
        answer = input(f"\nTerminate {len(instances)} instance(s)? [y/N] ")
        if answer.lower() not in ("y", "yes"):
            print("Aborted.")
            return

    instance_ids = [i["InstanceId"] for i in instances]
    result = ec2.terminate_instances(InstanceIds=instance_ids)
    for i in result.get("TerminatingInstances", []):
        print(
            f"  {i['InstanceId']}: {i['PreviousState']['Name']} → {i['CurrentState']['Name']}"
        )
    print(f"\nTerminated {len(instance_ids)} instance(s).")


def _read_all_events(ticket_id):
    from providers.events import EventBus

    bus = EventBus()
    try:
        return bus.get_events(ticket_id, since=0, limit=100_000)
    finally:
        bus.close()


def _ts_short(ts):
    if "T" in ts:
        return ts.split("T")[1][:8]
    return ts


def _indent(text, prefix="    "):
    return "\n".join(prefix + line for line in text.split("\n"))


def _format_tool_input(input_dict):
    if not input_dict:
        return "()"
    parts = []
    for k, v in input_dict.items():
        if isinstance(v, str) and len(v) > 200:
            v_str = repr(v[:200] + "...")
        elif isinstance(v, (dict, list)):
            s = json.dumps(v, indent=2, default=str)
            if len(s) > 300:
                s = s[:300] + "\n...(truncated)"
            v_str = s
        else:
            v_str = repr(v)
        parts.append(f"{k}={v_str}")
    return "(\n" + _indent(",\n".join(parts)) + "\n  )"


def _render_transcript(events, ticket, agent_filter=None):
    tid = ticket["id"]
    status = ticket["status"]
    created = ticket.get("created_at", "?")

    print()
    print("═" * 70)
    print(f"  {tid} — Full Transcript")
    print(f"  Status: {status.upper()}")
    print(f"  Created: {created}")
    print(f"  Summary: {ticket['summary']}")
    print("═" * 70)
    print()

    print("USER REQUEST:")
    print(_indent(ticket["description"]))
    print()

    current_agent = None

    for evt in events:
        etype = evt["event_type"]
        agent = evt.get("agent", "")
        data = evt.get("data", {})
        ts = _ts_short(evt.get("timestamp", ""))

        if agent_filter and agent != agent_filter:
            continue

        if etype == "agent_started":
            if agent != current_agent:
                current_agent = agent
                print("─" * 70)
                print(f"  {agent.upper()}")
                sys_prompt = data.get("system_prompt", "")
                if sys_prompt:
                    preview = sys_prompt[:200]
                    if len(sys_prompt) > 200:
                        preview += "..."
                    print(f"  System Prompt: {preview}")
                print("─" * 70)
                print()

            initial = data.get("initial_messages", [])
            for msg in initial:
                role = msg.get("role", "?").upper()
                content = msg.get("content", "")
                if isinstance(content, str):
                    print(f"  [{ts}] {role} MESSAGE →")
                    print(_indent(content))
                    print()

        elif etype == "llm_response":
            iteration = data.get("iteration", "?")
            stop = data.get("stop_reason", "?")
            text = data.get("text")
            raw = data.get("raw_content", [])

            print(f"  [{ts}] LLM RESPONSE (iteration {iteration}, stop={stop}) →")
            if text:
                print(_indent(text))

            tool_calls_in_raw = [
                block
                for block in (raw or [])
                if isinstance(block, dict) and block.get("type") == "tool_use"
            ]
            if tool_calls_in_raw:
                for tc_block in tool_calls_in_raw:
                    name = tc_block.get("name", "?")
                    inp = tc_block.get("input", {})
                    print(f"    ┌─ TOOL CALL: {name}{_format_tool_input(inp)}")
            print()

        elif etype == "tool_called":
            tool = data.get("tool", "?")
            inp = data.get("input")
            if inp is not None:
                print(f"  [{ts}] TOOL CALL: {tool}{_format_tool_input(inp)}")
            else:
                keys = data.get("input_keys", [])
                print(f"  [{ts}] TOOL CALL: {tool}({', '.join(keys)})")

        elif etype == "tool_result":
            tool = data.get("tool", "?")
            is_error = data.get("is_error", False)
            content = data.get("content")
            content_length = data.get("content_length", 0)
            err_tag = " ERROR" if is_error else ""

            if content is not None:
                try:
                    parsed = json.loads(content)
                    formatted = json.dumps(parsed, indent=2, default=str)
                except (json.JSONDecodeError, TypeError):
                    formatted = content
                if len(formatted) > 2000:
                    formatted = formatted[:2000] + "\n  ...(truncated)"
                print(f"  [{ts}] TOOL RESULT{err_tag}: {tool} →")
                print(_indent(formatted))
            else:
                print(f"  [{ts}] TOOL RESULT{err_tag}: {tool} ({content_length} bytes)")
            print()

        elif etype == "transition":
            to = data.get("to", "?")
            comment = data.get("comment", "")
            print(f"  [{ts}] TRANSITION → {to}")
            if comment:
                print(f"    Comment: {comment}")
            print()

        elif etype == "comment":
            body = data.get("body", "")
            print(f"  [{ts}] COMMENT ({agent}):")
            print(_indent(body))
            print()

        elif etype == "agent_finished":
            print(f"  [{ts}] {agent} finished")
            print()

        elif etype == "agent_error":
            reason = data.get("reason", "?")
            print(f"  [{ts}] {agent} ERROR: {reason}")
            print()


def cmd_transcript(args):
    client, url = get_client(args)
    r = client.get(f"/api/v1/tickets/{args.ticket_id}")
    r.raise_for_status()
    ticket = r.json()

    events = _read_all_events(args.ticket_id)
    if not events:
        print(f"No event log found for {args.ticket_id}")
        print(f"  (reading the trace-backed event projection for {args.ticket_id})")
        return

    if args.json:
        output = {
            "ticket_id": ticket["id"],
            "summary": ticket["summary"],
            "description": ticket["description"],
            "status": ticket["status"],
            "events": events,
        }
        if args.agent:
            output["events"] = [e for e in events if e.get("agent") == args.agent]
        json.dump(output, sys.stdout, indent=2, default=str)
        print()
        return

    _render_transcript(events, ticket, agent_filter=args.agent)


def cmd_trace(args):
    """Query or export the authenticated causal trace projection."""
    client, _url = get_client(args)
    params = {
        key: value
        for key, value in {
            "ticket_id": args.ticket_id or args.ticket_id_option,
            "trace_id": args.trace_id,
            "action_id": args.action_id,
            "invocation_id": args.invocation,
            "action_type": args.action_type,
            "outcome": args.outcome,
            "parent_action_id": args.parent_action_id,
            "producer_component": args.producer_component,
            "since": args.since,
            "until": args.until,
            "retry_kind": args.retry_kind,
            "idempotency_outcome": args.idempotency_outcome,
            "lifecycle_state": args.lifecycle_state,
            "causal": args.causal or args.tree or bool(args.ticket_id),
            "include_payloads": args.include_payloads,
            "limit": args.limit,
            "cursor": args.cursor,
        }.items()
        if value is not None
    }
    endpoint = "/api/v1/traces/export" if args.export else "/api/v1/traces/query"
    if args.export:
        params["format"] = args.format
        params["manifest"] = "true"
    response = client.get(endpoint, params=params)
    response.raise_for_status()
    if args.export:
        if args.output:
            from providers.execution import AuditedFilesystem

            output = Path(args.output)
            AuditedFilesystem.system(output.parent).write(
                output.name, response.text, mode=None, atomic=False
            )
        else:
            print(response.text, end="" if response.text.endswith("\n") else "\n")
        return
    payload = response.json()
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    elif args.jsonl:
        for event in payload.get("events", []):
            print(json.dumps(event, separators=(",", ":")))
    else:
        events = payload.get("events", [])
        if args.tree or args.ticket_id or args.ticket_id_option:
            children = {}
            for event in events:
                children.setdefault(event.get("parent_action_id"), []).append(event)

            visited = set()

            def render(event, depth=0):
                action_id = event.get("action_id")
                if action_id in visited:
                    print(f"{'  ' * depth}[cycle] action={action_id}")
                    return
                visited.add(action_id)
                action = event.get("action", {})
                life = event.get("lifecycle", {})
                producer = event.get("producer", {})
                mcp = event.get("mcp", {})
                error = event.get("error") or {}
                external = action.get("target") or action.get("target_type") or "-"
                print(
                    f"{'  ' * depth}{action.get('type', '?')} "
                    f"{life.get('state', '?')} attempt={life.get('attempt', 1)} "
                    f"retry={life.get('retry_kind', 'none')} "
                    f"replay_of={life.get('replay_of_action_id') or '-'} "
                    f"action={event.get('action_id', '?')} "
                    f"duration={event.get('duration_ms') or 0}ms external={external} "
                    f"process={producer.get('process_start_id') or '-'} "
                    f"session={mcp.get('session_id') or '-'} "
                    f"request={mcp.get('protocol_request_id') or '-'} "
                    f"correlation={mcp.get('correlation_request_id') or '-'}"
                    + (
                        f" error={error.get('message') or error.get('code')}"
                        if error
                        else ""
                    )
                )
                for child in children.get(event.get("action_id"), []):
                    render(child, depth + 1)

            roots = [event for event in events if not event.get("parent_action_id")]
            roots.extend(
                event
                for event in events
                if event.get("parent_action_id")
                and event.get("parent_action_id") not in children
            )
            for event in roots:
                render(event)
            for event in events:
                if event.get("action_id") not in visited:
                    print("[incomplete component]")
                    render(event)
            diagnostics = payload.get("diagnostics") or {}
            if any(diagnostics.values()):
                print(
                    f"incomplete diagnostics: {json.dumps(diagnostics, sort_keys=True)}"
                )
            return
        for event in payload.get("events", []):
            action = event.get("action", {})
            producer = event.get("producer", {})
            print(
                f"{event.get('global_seq', '?'):>6} {action.get('type', '?'):12} {event.get('lifecycle', {}).get('state', '?'):16} action={event.get('action_id', '?')} parent={event.get('parent_action_id') or '-'} duration={event.get('duration_ms') or 0}ms process={producer.get('process_start_id') or '-'} session={event.get('mcp', {}).get('session_id') or '-'}"
            )


def cmd_health(args):
    client, url = get_client(args)
    r = client.get("/api/v1/health")
    r.raise_for_status()
    h = r.json()
    print(f"State store: {h['status']}")
    print(f"Total tickets: {h['total']}")
    for status, count in h.get("ticket_counts", {}).items():
        if count > 0:
            print(f"  {status}: {count}")


# ------------------------------------------------------------------
# Identity management commands
# ------------------------------------------------------------------


def cmd_user(args):
    """Dispatch user subcommands."""
    client, _url = get_client(args)
    action = args.user_action
    if action == "create":
        body = {"username": args.username, "is_admin": args.admin}
        r = client.post("/api/v1/users", json=body)
        if r.status_code == 403:
            print("Error: admin privileges required")
            sys.exit(1)
        r.raise_for_status()
        data = r.json()
        print(f"Created user: {data['user']['username']}")
        if data["user"].get("is_admin"):
            print("  Role: admin")
        print(f"  Token: {data['token']}")
        print("  (Save this token — it will not be shown again)")
    elif action == "list":
        r = client.get("/api/v1/users")
        r.raise_for_status()
        users = r.json()
        if not users:
            print("No users")
            return
        for u in users:
            flags = []
            if u.get("is_admin"):
                flags.append("admin")
            if u.get("disabled"):
                flags.append("disabled")
            flag_str = f" ({', '.join(flags)})" if flags else ""
            groups = ", ".join(u.get("groups", [])) or "none"
            print(f"  {u['username']}{flag_str}  groups: {groups}")
    elif action == "disable":
        r = client.post(f"/api/v1/users/{args.username}/disable")
        if r.status_code == 403:
            print("Error: admin privileges required")
            sys.exit(1)
        r.raise_for_status()
        print(f"Disabled user: {args.username}")
    elif action == "enable":
        r = client.post(f"/api/v1/users/{args.username}/enable")
        if r.status_code == 403:
            print("Error: admin privileges required")
            sys.exit(1)
        r.raise_for_status()
        print(f"Enabled user: {args.username}")
    elif action == "rotate-token":
        r = client.post(f"/api/v1/users/{args.username}/rotate-token")
        if r.status_code == 403:
            print("Error: you can only rotate your own token (or use an admin account)")
            sys.exit(1)
        r.raise_for_status()
        data = r.json()
        print(f"New token for {args.username}: {data['token']}")
        print("(Save this token — it will not be shown again)")


def cmd_group(args):
    """Dispatch group subcommands."""
    client, _url = get_client(args)
    action = args.group_action
    if action == "create":
        body = {"name": args.name}
        if args.description:
            body["description"] = args.description
        r = client.post("/api/v1/groups", json=body)
        if r.status_code == 403:
            print("Error: admin privileges required")
            sys.exit(1)
        r.raise_for_status()
        print(f"Created group: {r.json()['name']}")
    elif action == "list":
        r = client.get("/api/v1/groups")
        r.raise_for_status()
        groups = r.json()
        if not groups:
            print("No groups")
            return
        for g in groups:
            desc = f" — {g['description']}" if g.get("description") else ""
            print(f"  {g['name']}{desc}")
    elif action == "delete":
        r = client.delete(f"/api/v1/groups/{args.name}")
        if r.status_code == 403:
            print("Error: admin privileges required")
            sys.exit(1)
        r.raise_for_status()
        print(f"Deleted group: {args.name}")
    elif action == "add-member":
        r = client.put(
            f"/api/v1/groups/{args.name}/members/{args.username}",
        )
        if r.status_code == 403:
            print("Error: admin privileges required")
            sys.exit(1)
        r.raise_for_status()
        print(f"Added {args.username} to group {args.name}")
    elif action == "remove-member":
        r = client.delete(
            f"/api/v1/groups/{args.name}/members/{args.username}",
        )
        if r.status_code == 403:
            print("Error: admin privileges required")
            sys.exit(1)
        r.raise_for_status()
        print(f"Removed {args.username} from group {args.name}")


def cmd_whoami(args):
    client, _url = get_client(args)
    r = client.get("/api/v1/whoami")
    r.raise_for_status()
    data = r.json()
    kind = data["kind"]
    username = data["username"]
    admin = " (admin)" if data.get("is_admin") else ""
    print(f"{kind}: {username}{admin}")


def cmd_handoff(args):
    """Add or remove ticket owners."""
    client, _url = get_client(args)
    ticket_id = args.ticket_id

    if args.add:
        r = client.put(f"/api/v1/tickets/{ticket_id}/owners/{args.add}")
        if r.status_code == 403:
            print(f"Error: {r.json().get('detail', 'permission denied')}")
            sys.exit(1)
        if r.status_code == 404:
            print(f"Error: {r.json().get('detail', 'not found')}")
            sys.exit(1)
        r.raise_for_status()
        print(f"Added {args.add} as owner of {ticket_id}")

    if args.remove:
        r = client.delete(f"/api/v1/tickets/{ticket_id}/owners/{args.remove}")
        if r.status_code == 403:
            print(f"Error: {r.json().get('detail', 'permission denied')}")
            sys.exit(1)
        if r.status_code == 409:
            print(f"Error: {r.json().get('detail', 'cannot remove last owner')}")
            sys.exit(1)
        if r.status_code == 404:
            print(f"Error: {r.json().get('detail', 'not found')}")
            sys.exit(1)
        r.raise_for_status()
        print(f"Removed {args.remove} from owners of {ticket_id}")

    r = client.get(f"/api/v1/tickets/{ticket_id}/owners")
    r.raise_for_status()
    owners = r.json().get("owners", [])
    print(f"Current owners: {', '.join(owners) if owners else '(none)'}")


def cmd_claim_ticket(args):
    """Claim an unclaimed ticket (add yourself as owner)."""
    client, _url = get_client(args)
    ticket_id = args.ticket_id

    r = client.get("/api/v1/whoami")
    r.raise_for_status()
    me = r.json()
    if me["kind"] != "user":
        print("Error: claim requires a user token, not the deployment token")
        sys.exit(1)

    r = client.put(f"/api/v1/tickets/{ticket_id}/owners/{me['username']}")
    if r.status_code == 403:
        print(f"Error: {r.json().get('detail', 'permission denied')}")
        sys.exit(1)
    if r.status_code == 404:
        print(f"Error: {r.json().get('detail', 'not found')}")
        sys.exit(1)
    r.raise_for_status()
    print(f"Claimed ticket {ticket_id} as {me['username']}")


def cmd_config(args):
    """Show the effective runtime configuration (redacted)."""
    from orchestrator.config import (
        OrchestratorConfig,
        build_redacted_config,
        read_effective_config,
    )

    # Prefer the snapshot written by the orchestrator.  Constructing a new
    # config here would describe the caller's environment, not a running
    # service that may have different paths or credentials.
    snapshot = read_effective_config()
    if snapshot is None:
        config = OrchestratorConfig()
        snapshot = build_redacted_config(config, source="cli")
    print(json.dumps(snapshot, indent=2))


def main():
    show_disclaimer()

    parser = argparse.ArgumentParser(
        prog="agentic-perf",
        description="Agentic Performance Testing CLI",
    )
    parser.add_argument(
        "--store-url",
        default=get_default_store_url(),
        help=(
            "State store URL (default: STATE_STORE_URL environment variable, "
            "state_store.url in config.json, or the configured local port)"
        ),
    )
    sub = parser.add_subparsers(dest="command")

    p_submit = sub.add_parser("submit", help="Create a new test ticket")
    p_submit.add_argument("summary", help="Test request summary")
    desc_group = p_submit.add_mutually_exclusive_group()
    desc_group.add_argument(
        "-d", "--description", help="Detailed description (defaults to summary)"
    )
    desc_group.add_argument(
        "-f",
        "--description-file",
        help="Read description from file (use - for stdin)",
    )
    p_submit.add_argument(
        "--owners",
        help="Comma-separated list of owners (multi-user mode)",
    )
    p_submit.add_argument(
        "--stop-after",
        choices=["triage", "resource", "provision", "benchmark", "review"],
        metavar="STEP",
        help=(
            "Halt after this step completes "
            "(triage, resource, provision, benchmark, review). "
            "For debugging."
        ),
    )

    p_list = sub.add_parser("list", help="List tickets")
    p_list.add_argument("-s", "--status", help="Filter by status")

    p_show = sub.add_parser("show", help="Show ticket details")
    p_show.add_argument("ticket_id", help="Ticket ID")

    p_correct = sub.add_parser(
        "correct-hosts", help="Correct a single-user ticket host registry"
    )
    p_correct.add_argument("ticket_id", help="Ticket ID")
    p_correct.add_argument(
        "--bindings-json",
        required=True,
        type=json.loads,
        help="Complete replacement registry as JSON",
    )
    p_correct.add_argument(
        "--expected",
        required=True,
        type=json.loads,
        help="Exact current registry as JSON",
    )

    p_watch = sub.add_parser("watch", help="Watch ticket progress")
    p_watch.add_argument("ticket_id", help="Ticket ID")
    p_watch.add_argument(
        "-i", "--interval", type=float, default=3.0, help="Poll interval (seconds)"
    )
    p_watch.add_argument(
        "-f", "--follow", action="store_true", help="Keep watching after HITL pause"
    )
    p_watch.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show agent events (tool calls, LLM interactions)",
    )

    p_reply = sub.add_parser("reply", help="Reply to an agent's question")
    p_reply.add_argument("ticket_id", help="Ticket ID")
    p_reply.add_argument("message", help="Your response")
    p_reply.add_argument(
        "--abort",
        action="store_true",
        help="Abort the ticket after replying (skip to cleanup)",
    )
    p_reply.add_argument(
        "--model",
        help="Override LLM model for the next agent (e.g., claude-haiku-4-5)",
    )
    p_reply.add_argument(
        "--provider",
        help="Override LLM provider for the next agent (e.g., claude, gemini)",
    )
    p_reply.add_argument(
        "--max-iterations",
        type=int,
        help="Grant additional agent and ticket iterations (e.g., 40); 0 makes the agent unlimited",
    )
    p_reply.add_argument(
        "--remember",
        action="store_true",
        help="Resume with conversation context from the previous attempt",
    )
    p_reply.add_argument(
        "--effort",
        choices=["low", "medium", "high"],
        help="Override LLM reasoning effort for the next agent",
    )

    p_approve = sub.add_parser("approve", help="Approve a pending command execution")
    p_approve.add_argument("ticket_id", help="Ticket ID")
    p_approve.add_argument(
        "--ticket",
        action="store_true",
        help="Approve this binary for the entire ticket",
    )

    p_deny = sub.add_parser("deny", help="Deny a pending command execution")
    p_deny.add_argument("ticket_id", help="Ticket ID")

    p_abort = sub.add_parser("abort", help="Abort a paused ticket and skip to cleanup")
    p_abort.add_argument("ticket_id", help="Ticket ID")
    p_abort.add_argument("reason", nargs="?", help="Reason for aborting (optional)")

    p_stop = sub.add_parser("stop", help="Stop a running agent on a ticket")
    p_stop.add_argument("ticket_id", help="Ticket ID")
    p_stop.add_argument(
        "--hard",
        action="store_true",
        help="Kill the agent immediately instead of waiting for it to finish",
    )

    p_stop_all = sub.add_parser(
        "stop-all",
        help="Request a stop for all dispatchable nonterminal tickets",
    )
    p_stop_all.add_argument(
        "--hard",
        action="store_true",
        help="Kill all agents immediately",
    )
    p_stop_all.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip confirmation prompt",
    )

    p_transcript = sub.add_parser(
        "transcript", help="Show full agent conversation transcript"
    )
    p_transcript.add_argument("ticket_id", help="Ticket ID")
    p_transcript.add_argument(
        "--json", action="store_true", help="Output raw events as JSON"
    )

    p_trace = sub.add_parser("trace", help="Query or export causal trace events")
    p_trace.add_argument("ticket_id", nargs="?", help="Ticket ID")
    p_trace.add_argument("--ticket-id", dest="ticket_id_option")
    p_trace.add_argument("--trace-id", help="Restrict results to a trace")
    p_trace.add_argument(
        "--action",
        "--action-id",
        dest="action_id",
        help="Restrict results to an action",
    )
    p_trace.add_argument("--invocation")
    p_trace.add_argument("--type", dest="action_type")
    p_trace.add_argument("--outcome")
    p_trace.add_argument("--parent", dest="parent_action_id")
    p_trace.add_argument("--producer", dest="producer_component")
    p_trace.add_argument("--since")
    p_trace.add_argument("--until")
    p_trace.add_argument("--retry-kind")
    p_trace.add_argument("--idempotency-outcome")
    p_trace.add_argument("--lifecycle-state")
    p_trace.add_argument(
        "--causal", action="store_true", help="Include ancestors and descendants"
    )
    p_trace.add_argument("--tree", action="store_true")
    p_trace.add_argument("--include-payloads", action="store_true")
    p_trace.add_argument("--limit", type=int, default=1000)
    p_trace.add_argument("--cursor", default=None)
    p_trace.add_argument(
        "--json", action="store_true", help="Print query response as JSON"
    )
    p_trace.add_argument("--jsonl", action="store_true")
    p_trace.add_argument(
        "--export", action="store_true", help="Export instead of querying"
    )
    p_trace.add_argument("--format", choices=("json", "jsonl", "csv"), default="json")
    p_trace.add_argument("--output", help="Write export to a file")
    p_transcript.add_argument(
        "--agent", help="Filter to a single agent (e.g. triage-agent)"
    )

    sub.add_parser("health", help="Check state store health")

    # Identity management
    p_user = sub.add_parser("user", help="Manage users (multi-user mode)")
    user_sub = p_user.add_subparsers(dest="user_action")
    p_user_create = user_sub.add_parser("create", help="Create a user")
    p_user_create.add_argument("username", help="Username")
    p_user_create.add_argument(
        "--admin",
        action="store_true",
        help="Grant admin privileges",
    )
    user_sub.add_parser("list", help="List users")
    p_user_disable = user_sub.add_parser("disable", help="Disable a user")
    p_user_disable.add_argument("username", help="Username")
    p_user_enable = user_sub.add_parser("enable", help="Enable a user")
    p_user_enable.add_argument("username", help="Username")
    p_user_rotate = user_sub.add_parser(
        "rotate-token",
        help="Rotate a user's token",
    )
    p_user_rotate.add_argument("username", help="Username")

    p_group = sub.add_parser("group", help="Manage groups (multi-user mode)")
    group_sub = p_group.add_subparsers(dest="group_action")
    p_group_create = group_sub.add_parser("create", help="Create a group")
    p_group_create.add_argument("name", help="Group name")
    p_group_create.add_argument(
        "-d",
        "--description",
        help="Group description",
    )
    group_sub.add_parser("list", help="List groups")
    p_group_delete = group_sub.add_parser("delete", help="Delete a group")
    p_group_delete.add_argument("name", help="Group name")
    p_group_add = group_sub.add_parser(
        "add-member",
        help="Add a user to a group",
    )
    p_group_add.add_argument("name", help="Group name")
    p_group_add.add_argument("username", help="Username")
    p_group_rm = group_sub.add_parser(
        "remove-member",
        help="Remove a user from a group",
    )
    p_group_rm.add_argument("name", help="Group name")
    p_group_rm.add_argument("username", help="Username")

    sub.add_parser("whoami", help="Show your identity")

    p_handoff = sub.add_parser(
        "handoff",
        help="Add or remove ticket owners",
    )
    p_handoff.add_argument("ticket_id", help="Ticket ID")
    p_handoff.add_argument(
        "--add",
        metavar="USER",
        help="Add a user as owner",
    )
    p_handoff.add_argument(
        "--remove",
        metavar="USER",
        help="Remove a user from owners",
    )

    p_claim = sub.add_parser(
        "claim",
        help="Claim an unclaimed ticket (add yourself as owner)",
    )
    p_claim.add_argument("ticket_id", help="Ticket ID")

    p_archive = sub.add_parser(
        "archive",
        help="Archive closed tickets (remove from active service, move files to archive dir)",
    )
    p_archive.add_argument(
        "ticket_ids",
        nargs="*",
        metavar="TICKET_ID",
        help="Ticket IDs to archive (omit to use --all-closed)",
    )
    p_archive.add_argument(
        "--all-closed",
        action="store_true",
        help="Archive all closed tickets",
    )
    p_archive.set_defaults(func=cmd_archive)

    p_config = sub.add_parser(
        "config", help="Show effective runtime configuration (redacted)"
    )
    config_sub = p_config.add_subparsers(dest="config_action")
    config_sub.add_parser(
        "show",
        help="Print the effective config as JSON (secrets redacted)",
    )
    p_config.set_defaults(func=cmd_config)

    p_cleanup = sub.add_parser("cleanup", help="Find/terminate orphaned AWS instances")
    p_cleanup.add_argument(
        "--older-than",
        type=float,
        metavar="HOURS",
        help="Only instances older than N hours",
    )
    p_cleanup.add_argument(
        "--terminate", action="store_true", help="Terminate matched instances"
    )
    p_cleanup.add_argument(
        "--yes", "-y", action="store_true", help="Skip confirmation prompt"
    )
    p_cleanup.add_argument(
        "--all-instances",
        action="store_true",
        help="Include instances from all deployments, not just this one",
    )

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return

    commands = {
        "submit": cmd_submit,
        "list": cmd_list,
        "show": cmd_show,
        "correct-hosts": cmd_correct_hosts,
        "watch": cmd_watch,
        "reply": cmd_reply,
        "approve": cmd_approve,
        "deny": cmd_deny,
        "abort": cmd_abort,
        "stop": cmd_stop,
        "stop-all": cmd_stop_all,
        "transcript": cmd_transcript,
        "trace": cmd_trace,
        "health": cmd_health,
        "archive": cmd_archive,
        "cleanup": cmd_cleanup,
        "user": cmd_user,
        "group": cmd_group,
        "whoami": cmd_whoami,
        "handoff": cmd_handoff,
        "claim": cmd_claim_ticket,
        "config": cmd_config,
    }
    commands[args.command](args)


if __name__ == "__main__":
    main()
