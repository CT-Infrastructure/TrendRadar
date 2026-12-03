"""Operator CLI for MCP side-effect approvals. Run by a human, never by the MCP server.

    python -m mcp_server.utils.approvals list [--project-root DIR]
    python -m mcp_server.utils.approvals show DIGEST
    python -m mcp_server.utils.approvals approve DIGEST --approver NAME [--ttl SECONDS]

The approver name is recorded and must appear in the policy's ``approvers``. It is
an audit label: the protection is that only the operator can write the approval
directory.
"""

import argparse
import json
import sys

from .tool_policy import ApprovalStore, load_policy


def main(argv=None, out=sys.stdout) -> int:
    parser = argparse.ArgumentParser(prog="python -m mcp_server.utils.approvals")
    parser.add_argument("--project-root", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List blocked requests awaiting review")
    show = sub.add_parser("show", help="Print one blocked request's exact arguments")
    show.add_argument("digest")
    approve = sub.add_parser("approve", help="Approve one exact request for a single use")
    approve.add_argument("digest")
    approve.add_argument("--approver", required=True)
    approve.add_argument("--ttl", type=int, default=None, help="Seconds; defaults to the policy maximum")
    args = parser.parse_args(argv)

    policy = load_policy(args.project_root)
    if policy.failed_closed:
        print(f"Policy failed closed: {policy.error}", file=sys.stderr)
        return 2
    if policy.approval_directory is None:
        print("The policy has no approval_directory.", file=sys.stderr)
        return 2
    store = ApprovalStore(policy.approval_directory, policy.approvers, policy.approval_max_ttl_seconds)
    pending = policy.approval_directory / "pending"
    try:
        if args.command == "list":
            for path in sorted(pending.glob("*.json")) if pending.is_dir() else ():
                record = json.loads(path.read_text(encoding="utf-8"))
                print(f"{record['request_digest']}  {record['tool']}  {record.get('requested_at', '')}", file=out)
        elif args.command == "show":
            print((pending / f"{args.digest}.json").read_text(encoding="utf-8"), file=out)
        else:
            ttl = policy.approval_max_ttl_seconds if args.ttl is None else args.ttl
            path = store.approve(args.digest, args.approver, ttl)
            print(f"Approved once for {ttl}s: {path}", file=out)
    except (OSError, ValueError, KeyError) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
