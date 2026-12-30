# Configuration and Evidence Reference

[Back to README](../README.md)

Requires MindRoom `v2026.12.644` or later (plugin API `1.73`).

## Default Check

| Check | What it flags |
| --- | --- |
| `research` | Checkable facts a person would act on, such as what a place, company, document, law, or study is, says, costs, or reports, that the recorded tool calls did not look up or do not support |

Facts the person supplied in the audited message or in shared files, general advice about something the person named, stable common knowledge, opinions, and pointers to where information can be found do not count.
A successful tool call is evidence that a function returned, not proof that every claim in its result is correct.
The judge also inspects the result and relevance to the request.

## Custom Checks

Providing `checks` **replaces** the defaults.
Each check asks whether a specific actionable problem is present; a positive judgment triggers its fixed `feedback` text.
Without `when_true` and `when_false`, the judge answers whether a clear, actionable violation is supported by the evidence.
The judge does not generate correction prose.

Using the `audit` backend from the [quick start](../README.md#quick-start):

```yaml
plugins:
  - path: plugins/response-audit-plugin
    settings:
      agents: [research]
      judgment: audit
      checks:
        - id: units
          instructions: >-
            Does the answer give physical measurements without the units needed
            to interpret them?
            Do not flag dimensionless quantities.
          feedback: Add the missing measurement units and verify their consistency.
```

| Setting | Type | Default | Meaning |
| --- | --- | --- | --- |
| `agents` | list of names | `[]` | Standalone agents enabled for after-delivery audits; maximum 100 |
| `premature_stop_agents` | list of names | `[]` | Standalone agents enabled for the fixed in-turn check; maximum 100 |
| `judgment` | alias string (optional) | `judgments.default` | Alias under top-level [`judgments:`](https://docs.mindroom.chat/configuration/threads/#judgment-backends); `"disabled"` is rejected |
| `threshold` | number from 0 to 1 | `0.8` | Minimum probability for `openai_decisions` and `typesafe`; ignored by `llm` |
| `checks` | list | The `research` check | Between 1 and 8 checks, with unique IDs |
| `checks[].id` | string | Required | Check identifier, 1–100 letters, digits, underscores or hyphens |
| `checks[].instructions` | string | Required | Violation question, 1–2,000 characters |
| `checks[].when_true` | string | A clear, actionable violation is supported by the evidence | When the judge should answer yes, 1–2,000 characters |
| `checks[].when_false` | string | No clear violation, not applicable, or insufficient evidence | When the judge should answer no, 1–2,000 characters |
| `checks[].feedback` | string | Required | Correction guidance, 1–500 characters |

Unknown settings are rejected when hooks validate their configuration.
Agent names accept 1–100 letters, digits, underscores or hyphens.
Changing check settings takes effect through MindRoom's normal plugin config reload.

## Judgment Backends

Omit `settings.judgment` to inherit `judgments.default`.
An unknown alias or an omitted alias with no `judgments.default` logs a warning and skips the audit without claiming the response in SQLite.
There is no implicit OpenAI fallback.
To stop auditing, disable the plugin or hook rather than setting `judgment: disabled`.

The OpenAI Decisions backend shown in the [quick start](../README.md#quick-start) uses the instance's OpenAI API key, from `OPENAI_API_KEY` or the dashboard.
The example sets `timeout_seconds: 5` because slow periods can exceed MindRoom's 1.5-second probability backend default, and a timeout produces no finding.
If the instance's OpenAI credential is a proxy key, set `credentials_service` on the backend to point at a real OpenAI key.

To use System One JEV, configure a `typesafe` backend and provide a `TYPESAFE_API_KEY`:

```yaml
judgments:
  audit_jev:
    provider: typesafe
plugins:
  - path: plugins/response-audit-plugin
    settings:
      agents: [research]
      judgment: audit_jev
      threshold: 0.9
```

To use an LLM, set the backend's `model` to an existing alias under `models:`:

```yaml
judgments:
  audit_llm:
    provider: llm
    model: cheap
    timeout_seconds: 5
plugins:
  - path: plugins/response-audit-plugin
    settings:
      agents: [research]
      judgment: audit_llm
      threshold: 0.8  # ignored by llm, which returns a boolean
```

Each configured check makes one sequential judgment call, with no application-level retry.
All backends reuse MindRoom's shared per-agent and process capacity limits.
The after-response hook has a 30-second total timeout; each backend call also has its configured deadline.

## Upgrading older after-delivery configurations

Move the fields from an old inline `judgment` object to a named entry under top-level `judgments:`, except for `threshold`, which now goes next to `judgment` in the plugin's `settings`.
Set `settings.judgment` to the new alias.
If you relied on the old implicit OpenAI Decisions backend, define and select the backend shown in the [quick start](../README.md#quick-start), or define it as `judgments.default` and omit `settings.judgment`.

When upgrading from a version with the `citations` and `source_use` checks, remove `source_tools` and any `requires_source_tools` from the plugin settings, or every audit fails validation.
When upgrading from `response-audit-jev-plugin`, install `response-audit-plugin` and update the `path:` in `config.yaml`; the old checkout and the old state directory, `mindroom_data/plugins/response-audit-jev/`, can be deleted, since the plugin now keeps its state in `mindroom_data/plugins/response-audit/`.
Versions before the rename defaulted to System One JEV; use the `typesafe` backend above to keep it.

## Evidence and Limits

The judge receives the inbound request, the final delivered answer, the names of files and images shared in the conversation, and observed tool names, statuses, arguments, and results **from that agent's current turn**.
Shared files reach the model without a tool call, so facts from them count as supplied by the person; voice-message audio is not listed because its transcript is the request.
When voice transcription is off or fails, the agent hears the raw audio while the judge sees only a placeholder request, so facts the person spoke can draw a follow-up.
These contents are sent to the configured external judgment provider.
No system prompt, memory, or complete conversation history is added.
Credentials detected by MindRoom's redaction rules cause the entire audit to be skipped, rather than sending an altered evidence set.
Those rules are not a general personal-data filter; message and tool contents may contain sensitive information.
Only enable this plugin where that data transfer is appropriate.

The after-delivery audit watches `message:enrich`, `tool:after_call`, `message:after_response`, and `message:cancelled`.
It uses public hooks and adds no new core hook or agent tool.
It does not browse citations itself and cannot prove factual correctness.
The judge sees only the audited message, the names of shared files, and this turn's tool calls, so facts from earlier messages or lookups in the thread, the agent's instructions, context files, or memory, provider-native tools, or delegated work can draw a follow-up, and a fact added beside a shared file can be credited to that file.

Audits are skipped for missing turn capture, unsupported non-JSON tool results, detected secrets, oversized input, non-AI/empty responses, and turns no person asked for, such as messages from agents or plugins, and schedules and webhooks that mention the agent; a schedule the router hands to an agent is audited like the creator's request.
Evidence is never silently truncated: at most 32 tool observations and a 16 KB shared judgment request.
Only 128 pending turn captures are kept in memory, expiring after one hour.
Restart, hot reload, expiry, or eviction can lose pending evidence; such a response is skipped.
Cancelled or failed replies are not audited.

Only successful affirmative issue judgments produce feedback.
Timeouts, missing credentials, capacity exhaustion, abstentions and failed checks produce no finding.
Other successful checks can still contribute findings, provided the total hook deadline has not expired.
Feedback is routed through MindRoom's existing authorization and dispatch rules, preserving the original requester.
The message quotes the start of the audited answer, which names that answer even when newer replies follow it, and includes `com.mindroom.response_audit` metadata identifying the audited response event and failed check IDs.

A local SQLite ledger stores only agent, room and response-event identifiers under the plugin's MindRoom state directory.
It claims an audit before inference, ensuring **at most one attempt per response**, including replay and restart.
Delivery is best effort: a crash, timeout, or send failure can lose a correction, and the plugin does not retry it.
The ledger is retained until its state directory is removed; it stores no message bodies or tool results.

## In-turn Evidence and Limits

`premature_stop_agents` defaults to `[]` independently of `agents` and uses the same `judgment` and `threshold` settings, not the configurable `checks` list.
It runs only for a witnessed direct human Matrix turn from an opted-in standalone agent whose active reply span owns exactly that one original source.
Teams, delegated replies, automation, silent or restricted turns, and coalesced turns are skipped.
The in-memory source capture shares the existing 128-turn limit and one-hour TTL; it holds IDs, not dialogue, and is lost on restart.
MindRoom offers `turn:after_answer` for normal answers when another model request is allowed; its budget, approval and waiting-input rules still apply.

The plugin reads a page of at most 50 visible events from the current conversation's local projection, without pagination, hydration, network history reads, or fork-parent traversal.
History is included only when there are at most three earlier requester messages and every one has a complete pair, in chronological order.
The plugin looks up each earlier requester message in this agent's local reply store and requires a completed, acknowledged reply with visible prose and a last span that owns just that original source.
An opaque or edited requester message or a missing, incomplete, regenerated, or overlapping reply rules out historical evidence.
So does an unaccounted message from the same agent since the first earlier request, since it could already have resolved the work.
Thread-summary notices and non-message events do not count, and the proposed answer represents the active reply in place of its pending stream.
A requester stamp on the agent's reply is accepted only after the local link is verified and only when it matches the requester.
Other participants' dialogue, known automation, media, and tool traces are not sent.
Journal messages with a leading quote are ineligible because a legacy Matrix reply fallback cannot reliably be distinguished from an authored hold.
A page cursor or known history gap rules out historical evidence, even if the visible pairs are otherwise complete.
When history does not qualify, only the witnessed current requester message and the proposed answer are used.
A missing or changed current source, a newer requester message or revision, or pending revision repair skips the check.
A cold or short local projection can miss an older assignment, but a tool-heavy model replay does not shrink this local window.
The plugin rechecks the same local window before acting on a positive judgment, but cannot see events the host has not yet learned about.
The plugin never clips evidence to fit the native 16 KB request; detected secrets or oversized evidence skip the check.
Prose can still contain sensitive information, so only opt in where transfer to the configured judgment provider is appropriate.
The in-turn check does not retain dialogue or tool payloads, write a ledger entry, or post a separate message.

The judge should ask the agent to continue only when it can identify unfinished assigned work and a concrete step that is safe and already authorized.
An explicit status-only or analysis-only request, hold, stop, changed scope, completion, a pending job or required wait, or a real input, consent, permission, safety, or budget blocker means no nudge.
When evidence is uncertain, a backend abstains or fails, or the turn is no longer active, the reply proceeds normally.
This is a best-effort text check, not proof of the agent's progress or permissions, and the fixed nudge grants no authority.

Each check may add a judgment call, with a five-second evidence and inference deadline inside a six-second hook timeout.
The plugin can request at most two nudges per turn across model attempts.
The hook does not expose the host's remaining tool-call budget, so a nudge can spend a spare model request even after the host will admit no further tools.
MindRoom still enforces its hard limits; leave this check off for agents that routinely exhaust their tool budget unless an extra model-only pass is useful.
With streaming, prose may already have appeared before a nudge; continuation stays in the same reply and does not retract earlier text.

## Evaluation

The default check was chosen on 38 labeled single-message exchanges: unresearched recommendations and corporate claims, replies backed by searches, page reads, or shared files, and replies with no factual claims.
A reply counts as handled correctly when it gets a follow-up exactly when it states facts no lookup or shared file supports; a timeout or abstention counts as no follow-up.

| Checks | OpenAI Decisions (threshold 0.8) | gpt-6-luna, 3 runs | gpt-6.1-sol, 3 runs |
| --- | --- | --- | --- |
| Previous defaults (`citations`, plus `source_use`), skipping attachments | 13 of 38 wrong | 17 of 114 wrong | 25 of 114 wrong |
| `research` | 2 of 38 wrong | 5 of 114 wrong | 2 of 114 wrong |

On OpenAI Decisions the previous checks missed most unresearched recommendations; on every measured backend they flagged replies whose searches supported them, because `citations` asks for citations in the answer rather than lookups.
Borderline replies, such as an opinion added to a supported answer, can move across the threshold with small wording changes, so treat their outcome as uncertain.
With a newer reply between the audited answer and the follow-up, a tool-free probe asked each model which claims it would check: with the previous wording, gpt-6-luna and gpt-6.1-sol listed claims from both answers 12 of 12 times; with the audited answer quoted, they listed only that answer's claims 12 of 12 times.
System One JEV was not measured because no key was available.

## Development

This is a directory plugin, matching other repositories in the MindRoom organization; no separate package installation is required.
With a sibling MindRoom checkout and its development dependencies installed:

```bash
uv run --project ../mindroom pytest tests
uv run --project ../mindroom mindroom plugins check .
uv run --project ../mindroom pre-commit run --all-files
```

On NixOS, run these inside the MindRoom `shell.nix` environment.
CI uses MindRoom's reusable plugin compatibility workflow pinned to `v2026.12.644`.
Tests exercise real hook contexts and mock the provider/network boundary; they do not establish live judgment accuracy or a calibrated threshold.
