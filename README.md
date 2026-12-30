# Response Audit

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/mindroom-ai/response-audit-plugin/actions/workflows/plugin-ci.yml/badge.svg)](https://github.com/mindroom-ai/response-audit-plugin/actions/workflows/plugin-ci.yml)
[![Docs](https://img.shields.io/badge/docs-plugins-blue)](https://docs.mindroom.chat/plugins/)
[![Hooks](https://img.shields.io/badge/docs-hooks-blue)](https://docs.mindroom.chat/hooks/)

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="https://raw.githubusercontent.com/mindroom-ai/mindroom/main/assets/logo/logo-mark-animated.svg" />
  <img src="https://raw.githubusercontent.com/mindroom-ai/mindroom/main/assets/logo/logo-mark.svg" alt="MindRoom Logo" align="right" width="120" />
</picture>

A [MindRoom](https://github.com/mindroom-ai/mindroom) hook plugin that audits an agent's reply after delivery and, when a claim isn't backed by any tool lookup, posts a follow-up asking the agent to double-check it.
It can also catch premature stops **before** an opted-in standalone agent finishes its reply.

## After-delivery audits

- **Opt-in per agent:** only agents listed in `agents:` are audited after delivery; teams and non-human turns are skipped.
- **Checks real tool activity:** inspects recorded tool calls and shared file names rather than taking the agent's prose at face value.
- **One targeted follow-up:** tags the agent once in the same thread, quotes the start of the audited reply, and skips audit-triggered turns to prevent loops.
- **Configurable checks and backends:** ships with a `research` check, supports custom checks, and can use OpenAI Decisions, **System One JEV** (`typesafe`), or a MindRoom `llm` backend.

```text
@research — response audit flagged the following for review:
- research: Verify the specific facts with your tools, such as search, browsing, or documents you can read; correct or withdraw anything that does not hold up, name the sources you checked, and say which facts remain unverified.
Please verify these findings in your reply that starts "Cafe Sol opens at 8 AM on Sundays and charges $18 for brunch." and correct that reply where needed; later replies are not part of this audit.
```

## Quick start

```bash
mindroom plugins install response-audit-plugin
```

To enable after-delivery audits, add to `config.yaml`:

```yaml
judgments:
  audit:
    provider: openai_decisions  # needs OPENAI_API_KEY or the dashboard's OpenAI credential
    timeout_seconds: 5
plugins:
  - path: plugins/response-audit-plugin
    settings:
      agents: [research]
      judgment: audit
```

No agent tools are needed; this plugin is hooks-only.
Both agent lists default to `[]`, and neither enables the other.

Update later with `mindroom plugins update response-audit-plugin`.
Requires MindRoom `v2026.12.644` or later (plugin API `1.73`).

## Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `agents` | `[]` | Agents to audit after delivery (up to 100); no teams. |
| `premature_stop_agents` | `[]` | Standalone agents to check before they finish a reply (up to 100). |
| `judgment` | `judgments.default` | Optional alias under top-level [`judgments:`](https://docs.mindroom.chat/configuration/threads/#judgment-backends); `"disabled"` is rejected, and an unknown alias or missing default skips the audit without an implicit OpenAI fallback. |
| `threshold` | `0.8` | Minimum probability for `openai_decisions` and `typesafe`; ignored by `llm`. |
| `checks` | `[research]` | 1 to 8 after-delivery checks (`id`, `instructions`, optional `when_true` / `when_false`, `feedback`), replacing the default `research` check. |

See [`docs/configuration.md`](docs/configuration.md) for custom checks, backend options, and benchmarks.

## Catch premature stops

Set `premature_stop_agents: [bookkeeper]` under the plugin's `settings` to enable it for an agent named `bookkeeper`.
Leave `agents` unset if you do not want research or custom checks after delivery.

For example, if an agent answers “Check the sample ledger and fix the incorrect total” with only a progress report, the judge can suggest taking the next safe, already authorized step in the same reply.
A later “Is it ready?” can trigger the check when the same conversation contains the earlier assignment paired with a verified completed reply from that agent.
It uses at most the three newest complete pairs, ignoring thread summaries that are not replies to those requests.
An explicit status-only request, a hold, or a genuine blocker is not a reason to continue.
The check does not carry an earlier assignment across an unpaired request or a missing, unreadable, or cancelled reply that could change its meaning.

The check does not fetch history or inspect model replay, but it sends recent visible requester and agent prose and the proposed answer to your configured judgment provider.
This can add latency and model cost, including a spare model request even if the agent has no tool calls left.
With streaming, some prose may already be visible before the check runs.
See [In-turn evidence and limits](docs/configuration.md#in-turn-evidence-and-limits) before enabling it.

<details>
<summary><b>How after-delivery audits work</b></summary>

1. When an enabled agent receives a person's prompt (skipping teams, other agents, and audit-triggered follow-ups), `begin-response-audit` begins capturing the turn without modifying its prompt.
2. `record-audit-tool` records each completed tool call's name, arguments, result, and status (`succeeded`, `failed`, or `blocked`).
3. If the reply is cancelled or fails, `discard-response-audit` drops the capture.
4. After a non-empty AI reply is delivered, `audit-response` serializes the request, reply, recorded tool calls, and non-audio room-scoped shared file names, resolves the backend, claims `(agent, room, response_event_id)` in a local SQLite ledger (`audit-attempts.sqlite3`) so each reply is audited at most once across replays and restarts, and runs each check sequentially.
5. When all configured checks finish within the 30-second hook deadline and at least one flags a violation, the plugin posts one combined follow-up in the same thread mentioning `@<agent>`, quoting up to 80 characters of the audited reply, and attaching `com.mindroom.response_audit` metadata (`response_event_id`, `checks`).
   If later checks exhaust the hook deadline, no follow-up is posted.

</details>

<details>
<summary><b>After-delivery privacy and limits</b></summary>

- **External provider transfer:** Request, reply, tool arguments/results, and shared file names are sent to the configured judgment provider.
  Secrets matched by MindRoom's redaction rules skip the entire audit rather than sending altered evidence, though redaction is not a general PII filter.
- **Current-turn scope only:** The judge sees only the audited message, room-scoped shared file names, and instrumented tool calls from that turn — not earlier history, system prompts, memory, provider-native tools, or delegated work.
  Audits request verification; they do not prove an answer wrong.
- **Bounded, fail-quiet, best-effort:** Audits are skipped on missing/evicted captures (cap: 128 captures, 1-hour TTL), non-JSON tool results, more than 32 tool calls, inputs over 16 KB, restarts/reloads, timeouts, or backend errors.
  Follow-ups are not retried on send failure.
- **Internal MindRoom imports:** The plugin uses judgment and Matrix projection helpers outside `mindroom.plugin_api`, so `mindroom plugins check` warns about them.
  Re-run it after upgrades.

See [Evidence and Limits](docs/configuration.md#evidence-and-limits) for full details.

</details>

## Hooks

| Hook | Event | Timeout | Purpose |
|------|-------|---------|---------|
| `begin-response-audit` | `message:enrich` | `1000 ms` | Start observing an eligible turn without changing its prompt |
| `record-audit-tool` | `tool:after_call` | `300 ms` | Capture completed tool calls, arguments, results, and statuses |
| `catch-premature-stop` | `turn:after_answer` | `6000 ms` | Request another step in an eligible reply when the fixed check flags a premature stop |
| `audit-response` | `message:after_response` | `30000 ms` | Evaluate configured checks on the delivered reply and post one follow-up if flagged |
| `discard-response-audit` | `message:cancelled` | `1000 ms` | Discard captured evidence for cancelled or failed replies |
