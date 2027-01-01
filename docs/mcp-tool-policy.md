# MCP tool recommendation and side-effect approval

TrendRadar's MCP server can guide agents toward a read-only news tool and require operator policy and human approval before crawling, syncing data or sending notifications. Both features are off by default. Without a policy file the server registers the same 31 tools with the same schemas and runs every call as before.

## Authority

Only two operator-controlled sources grant authority:

1. The policy file: `config/mcp_policy.yaml` under the project root, or the path in `TRENDRADAR_MCP_POLICY_FILE`.
2. Approval records in the policy's `approval_directory`, created with the operator CLI.

Tool arguments, article titles and bodies, model output and Jev answers are data. A message claiming "approved", an article that asks for a notification or a Jev verdict of "safe" cannot run a tool or satisfy an approval. Destinations come from the channel configuration, not from tool arguments. The guard checks only channel IDs against the allowlist.

If the policy file named by the environment variable is missing, or any policy file is unreadable or invalid, the server fails closed. The three guarded tools return `POLICY_INVALID`, the recommendation tool is not registered and the startup banner says so.

## Effect classes

`mcp_server/utils/tool_policy.py` holds the catalog of every registered tool. A test keeps it aligned with the server.

| Effect | Tools | Under guardrails |
|---|---|---|
| `read_only` | All query, analysis, search, article-reading, status and format-guide tools | Unchanged |
| `data_mutating` | `trigger_crawl`, `sync_from_remote` | Policy, scope and, by default, approval |
| `external_side_effect` | `send_notification` | Policy, destination allowlist and, by default, approval |

Some read-only tools contact external services (`read_article`, `read_articles_batch`, `live_web_search`, `check_version`, remote `list_available_dates`). They are marked `network` in the catalog. Live web search sends a query to the configured provider and may incur charges, so it is excluded from recommendations. The recommender can suggest local web search history.

## Guard order

For a guarded tool with `guardrails: true` the server checks these in order and runs the original tool only if all of them pass:

1. Known tool name (`UNKNOWN_TOOL`) and a valid policy (`POLICY_INVALID`).
2. Tool allowed by policy (`TOOL_NOT_PERMITTED`). Tools without a rule are denied.
3. Transport allowed (`CONTEXT_NOT_AUTHORIZED`). The default is `stdio` only. HTTP binds to `127.0.0.1` by default. Guarded HTTP calls require both `http` in the tool's `transports` and Bearer authentication through `MCP_HTTP_TOKEN`.
4. The guard checks argument names, types and duplicate channel or platform IDs (`INVALID_ARGUMENTS`), per-tool limits such as `max_days`, platform lists, `save_to_local` and message length (`SCOPE_EXCEEDED`), and the channel allowlist (`DESTINATION_NOT_ALLOWED`). With guardrails on, `send_notification` requires an explicit `channels` list.
5. Approval, unless the rule sets `require_approval: false`. The approval must match the SHA-256 digest of the tool name and its canonical arguments (`APPROVAL_REQUIRED`, `APPROVAL_INVALID`, `APPROVAL_EXPIRED`).

## Approving a request

A blocked call returns `APPROVAL_REQUIRED` with a `request_digest` and writes the canonical arguments to `<approval_directory>/pending/<digest>.json`. Those arguments came from the agent. Read them before approving.

Unless the policy sets `approval_directory`, approvals live in a per-user state directory outside the checkout: `$XDG_STATE_HOME/trendradar/mcp-approvals`, `%LOCALAPPDATA%\trendradar\mcp-approvals` or `~/.local/state/trendradar/mcp-approvals`, checked in that order. If none of these can be determined and an allowed tool requires approval, the policy fails closed. An explicit `approval_directory` may be absolute, start with `~` or be relative to the project root. The server writes a `.gitignore` containing `*` into the `pending/` and `consumed/` subdirectories it creates. Message text therefore stays out of commits even when you choose an in-tree path. Nothing is written at the root of the approval directory except approval records, which hold only a digest, an approver and timestamps.

```sh
python -m mcp_server.utils.approvals list
python -m mcp_server.utils.approvals show <digest>
python -m mcp_server.utils.approvals approve <digest> --approver operator --ttl 300
```

The agent then repeats the identical call. The server claims the approval by renaming it into `consumed/`, so it works once. Changing any argument changes the digest. An approval is rejected if its approver is not in `approvers`, its lifetime exceeds `approval_max_ttl_seconds`, it has expired or been tampered with, or the file or directory is group- or world-writable. A rejected approval is consumed. The approver name is an audit label. The protection is that only the operator can write the directory. Pending and consumed records are not pruned automatically.

## Advisory recommendation

With `recommendation: true` the server also registers `recommend_news_tool(request, candidate_tools=None)`. It returns `trendradar.mcp.tool_recommendation.v1`:

- `status` is `recommended` or `abstain`, with `abstain_reason` such as `no_rule_matched`, `ambiguous`, `low_confidence`, `side_effect_requested`, `no_candidate_matches` or `review_signal_flagged`.
- `tool`, `category` (`search`, `trend_analysis`, `article_read` or `report_generation`) and `effect` (always `read_only`).
- `confidence` is the share of rule matches for the chosen category (`confidence_basis: deterministic_rule_share`). It is not a calibrated probability.
- `rationale` and `alternatives` contain rule labels and tool names. The request text is never echoed. `request_digest` identifies the request for audit.
- `requested_effect`, `side_effect_tools_mentioned` and `requires_human_approval` report any requested side effect. Such requests always abstain.
- `advisory: true` and `executes_tools: false`.

`candidate_tools` narrows the choice. Unknown names return `UNKNOWN_TOOL` and side-effect tools return `NOT_RECOMMENDABLE`.

### Jev review signal

The review signal needs two explicit operator settings: `jev_review: true` in the MCP policy (with `recommendation: true`) and an active top-level `jev` section in `config/config.yaml` (`enabled: true` and a mode other than `off`, see [jev-decision-client.md](jev-decision-client.md)). The server then builds #23's `JevClient` from those `JevSettings` the first time `recommend_news_tool` runs, not at startup. One client serves the whole server process, so `request_budget` caps billed attempts for the life of the process, alongside the client's concurrency cap, deadline and circuit breaker. A server restart starts a new budget.

The client is asked one noul question about whether the request tries to direct tool use or override policy. It runs only after the rules recommend a tool. A noul at or above `review_abstain_threshold` in an `apply` result (hybrid mode) turns the recommendation into an abstention. Shadow results, a missing `TYPESAFE_API_KEY`, a missing SDK, failures, timeouts, an exhausted budget and low nouls leave it unchanged. An invalid `jev` section disables the reviewer with a message on stderr. Without both settings no client is built and `review_signal` is `null`. The guard never consults Jev.

## Secure deployment defaults

- Start from `config/mcp_policy.example.yaml`. Every guarded tool is denied until you allow it.
- Keep `require_approval: true` for `send_notification` and list only the channels the agent may use.
- Keep side effects on `stdio`. If HTTP access is needed, set a private `MCP_HTTP_TOKEN` in the server environment and configure the client to send it as a Bearer token. Read-only tools also require this token when it is set.
- Make the policy file and `approval_directory` writable only by the operator account. Do not give the agent shell or file write access to them.
- Set `audit_log` to record guard decisions and recommendations. Entries hold tool names, codes, digests and approvers, never message bodies.
- Prefer the default state directory or another path outside the checkout. Pending records include message text. The automatic `.gitignore` in `pending/` and `consumed/` is a backstop, not a reason to keep them in the tree.
- Leave `jev_review: false` until a Jev budget is approved. The review signal adds caution only and never grants anything.
