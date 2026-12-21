# AI copilot (P7.3)

The copilot is optional and **off by default**. Every other part of Axiom works without it, without a key and without a network connection. When it is on, it can look at metadata, suggest a method, draft a workflow, ask for a run and explain stored results. Axiom does all calculations.

## Turning it on

1. Set `AXIOM_AI_PROVIDER=anthropic`.
2. Sign in with `ant auth login`, or set `ANTHROPIC_API_KEY` in your shell. Axiom never stores, shows or logs the key; the Anthropic SDK reads it.
3. Restart Axiom and open **Copilot** in a project. The page names the provider, model and destination, and asks for your agreement before a conversation starts.

Requests are billed to your Anthropic account.

| Variable | Default | Meaning |
|---|---|---|
| `AXIOM_AI_PROVIDER` | `off` | `off`, `anthropic`, or `stub` (tests only; fixed rules, not an AI model, no network) |
| `AXIOM_AI_MODEL` | `claude-opus-5-5` | Model id |
| `AXIOM_AI_EFFORT` | `medium` | `low` to `max` |
| `AXIOM_AI_FALLBACKS` | `on` | If the model declines a request, Anthropic may answer with another Claude model. `off` disables this. |
| `AXIOM_AI_MAX_TOKENS` | `200000` | Input plus output tokens per conversation |
| `AXIOM_AI_MAX_COST_USD` | `1.0` | Estimated cost per conversation |
| `AXIOM_AI_PRICE_IN`, `AXIOM_AI_PRICE_OUT` | list price of the default model | USD per million tokens. For another model, set both; without them the cost limit does not apply and only the token limit does. |

## What is sent

| Data | When |
|---|---|
| Your messages; names, types, units and row counts of datasets; names of workflows; titles and methods of results | After you agree at the start of the conversation |
| Values of a stored result (including group labels) | After you approve that request, or without asking if you ticked that option at the start |
| Raw rows (at most 20 rows and 20 columns per request) | Only after you approve that request; there is no way to pre-approve |
| File paths, the service token, provider keys, whole datasets | Never; no tool can read them |

An approval shows the exact data first. Approving does not contact the provider; the data goes with your next message. **Show what was sent** displays the raw conversation, instructions and tool definitions. Agreement is tied to the provider, model and destination: if any of them changes, the conversation cannot continue.

Conversations are stored in the local workspace database and included in backups.

## Permissions

The model can call only the tools in `apps/api/src/axiom_api/copilot/tools.py`. There is no tool for SQL, code, files, exports, settings or approvals. Every call is validated against a schema and limited to the conversation's project.

Creating a workflow and starting a run are recorded as requests. Only the user can approve one, and only once. An approved request runs from its stored arguments through the same services as the rest of the app, which validate it again; the model takes no part in that step. Text in dataset names, cells or titles cannot change any of this, because permissions do not depend on what the model says.

## Numbers in answers

- The assistant cites a stored value by reference (`[[C3]]`). Axiom inserts the value from the checksummed artifact and shows its method, pointer and sha256.
- A number the assistant types itself is shown only if it matches a number Axiom gave it (allowing for rounding of at most 5 %).
- A number you typed is marked as yours, not as a result.
- Any other number is replaced with "number withheld".

**Limits of this check.** It proves that a number came from Axiom, not that the sentence around it is right. A small whole number may match an unrelated one, such as a row count. It does not catch numbers written as words, or false statements without numbers. Read the cited result before relying on an answer.

## Limits and failures

One message leads to at most 8 provider calls and 4 minutes of work. Before each call Axiom reserves an estimate of its size and stops if a budget would be exceeded. The estimate is approximate, so the last call can pass the limit slightly. Answers that are cut off or declined never run tools. Provider errors are shown as short messages without provider details.

## Tests

- `tests/integration/test_copilot.py` uses scripted providers that behave badly: they invent numbers, call unknown tools, use another project's ids, obey injected instructions and claim approval. It also checks the Anthropic adapter against an offline transport, including thinking-block replay, fallback turns, error messages and missing credentials.
- `tests/unit/test_copilot_ledger.py` covers which numbers may be shown.
- `apps/web/e2e/p7-copilot.spec.ts` covers agreement, approval, a cited value and a withheld number in the browser.

No test calls a real model. The quality of real answers has not been evaluated.
