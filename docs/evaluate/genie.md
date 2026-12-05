# Genie traces and evals

Every Genie Conversation API call an agent makes shows up in MLflow traces
with a stable, documented set of `apx.genie.*` attributes, and real Genie
turns can be harvested from those traces into an eval dataset and scored with
Genie-specific scorers. This works for agents that call Genie through the apx
tools (`genie_tool`, `genie_query_tool`, `genie_agent_tool`, `genie_one_tool`)
or `agent.toml` `genie_agent` bindings, and — through a small tagging helper —
for bring-your-own-framework agents that call Genie with the Databricks SDK
directly.

## What a Genie call records

The full attribute table lives in the
[tracing schema](../running/tracing.md#genie-calls). In short: space,
conversation and message IDs, the call surface (`chat` | `agent` | `binding`),
the final status, the outcome class (`answered` | `clarification` | `error`),
the generated SQL, the statement ID, the result shape (column names and row
count), latency, and the error class and short message when the call failed.
Two trace tags — `apx.genie.space_ids` and `apx.genie.turns` — make Genie
traces findable with a metadata-only `search_traces`.

Privacy posture:

- **Row values are never recorded** — only column names and a row count.
- **Generated SQL has string literals masked by default.** One setting,
  `APX_GENIE_SQL_TRACE`, controls it: `redacted` (default) replaces every
  string literal with `?`, `full` records the SQL verbatim, `off` records no
  SQL at all. SQL is truncated to 4000 characters.
- **Tagging never raises into a request** and is a no-op without MLflow or an
  active span, like the other tracing helpers.

The outcome class is derived from the message: `COMPLETED` with a query
attachment is `answered`, a `COMPLETED` text-only message is a `clarification`
(Genie asked back or declined), anything else — a failure status, an error
payload, a timeout — is `error`.

## Tagging your own Genie calls (BYO)

If your agent calls Genie with the Databricks SDK (or any client) directly,
`apx_agent.genie_trace` tags your spans without wrapping, patching, or
subclassing anything. It only needs an active MLflow span.

Plain Python:

```python
from apx_agent.genie_trace import genie_span, tag_genie_message

with genie_span(SPACE_ID, mode="chat") as span:
    msg = ws.genie.start_conversation_and_wait(SPACE_ID, "What were sales by region?")
    tag_genie_message(span, msg)
```

A LangGraph tool node:

```python
from langchain_core.tools import tool

@tool
def ask_sales(question: str) -> str:
    """Ask the sales Genie space a data question."""
    with genie_span(SPACE_ID, mode="chat") as span:
        msg = ws.genie.start_conversation_and_wait(SPACE_ID, question)
        tag_genie_message(span, msg)
    return msg.attachments[0].text.content
```

An OpenAI-style function tool:

```python
def ask_sales(question: str) -> str:
    with genie_span(SPACE_ID, mode="chat") as span:
        msg = ws.genie.start_conversation_and_wait(SPACE_ID, question)
        tag_genie_message(span, msg)
    return msg.attachments[0].text.content
```

Pass the `statement_response` of a `get_message_query_result*` call to
`tag_genie_message(span, msg, statement_response=...)` to also record the
result shape. `tag_genie_message` returns the extracted `GenieTurn` either
way, so you can inspect what was recorded.

## Harvest real turns into a dataset

`eval dataset add --from-traces --genie` reads the experiment's traces,
selects Genie traces by the `apx.genie.turns` tag (and, for traces written
before tagging existed, by the Genie tool span names), and writes one record
per turn:

```bash
apx-agent eval dataset add main.evals.genie --from-traces --genie \
  --experiment /Users/you@example.com/agents/sales \
  --space-id abc123 --filter "tags.environment = 'prod'" --max-results 500
```

Each record's `inputs` hold the question and the space ID; its `expectations`
hold the generated SQL (`expected_sql`, masked), the result shape
(`expected_columns`, `expected_row_count` — never row values), the outcome
class (`expected_outcome`), and any human feedback on the trace mapped to
`user_feedback` polarities (`positive` / `negative`).

Records dedupe on the normalized question plus space ID — the newest
generated SQL wins and feedback accumulates — so re-running the command is
idempotent on top of the dataset's own merge-on-inputs. Questions are
scrubbed of obvious personal data before they are stored (emails become
`<email>`, phone-like runs `<phone>`, long digit runs `<number>`);
`--no-scrub` opts out. The command prints what it saw:

```text
Genie harvest: 41 traces, 58 turns seen; 52 records (6 deduped), 12 scrubbed, 3 skipped.
Merged 52 records from experiment /Users/you@example.com/agents/sales into main.evals.genie.
```

The harvest adds no new dataset format and no `agent.toml` keys — records are
ordinary eval-dataset records.

## Score with the Genie scorers

`apx_agent.genie_scorers()` returns four plain `mlflow.genai` scorers:

| Scorer | What it checks |
| --- | --- |
| `genie_sql_executes` | The generated SQL ran without error. By default the turn's own completion is the evidence; `explain=True` also re-runs it as `EXPLAIN` on the space's warehouse (needs `APX_GENIE_SQL_TRACE=full`). |
| `genie_result_matches` | The result matches the dataset's expectations: `expected_sql` (normalized), `expected_columns`, `expected_row_count`. `strict=True` (default) requires every given expectation; `strict=False` requires one. |
| `genie_declared_tables_only` | The generated SQL references only the tables and metric views declared in the space (resolved with the same space reader `apx-agent doctor` uses). Table extraction is best effort, not a parser. |
| `genie_outcome_class` | Classifies the turn `answered` / `clarification` / `error` — and passes or fails against `expected_outcome` when the dataset carries one. |

Each scorer reads the turn from the predict function's outputs or from the
eval trace's `apx.genie.*` span attributes, and skips (no assessment) when
the evidence it needs is absent — a scorer never guesses.

Against an agent, through the usual `eval run` path:

```bash
apx-agent eval run main.evals.genie --genie-scorers
```

The agent answers each question as usual; the scorers read the Genie spans
its calls produced. Works for the in-process and the `--endpoint-url` modes.

Against a space directly — no agent in the loop:

```bash
apx-agent eval genie-space abc123 main.evals.genie
```

Each record's question is asked through the Conversation API as the invoking
user (every question starts a new conversation, so records stay independent),
and the answers are scored with the same bundle. Before the first question
the command proves the caller's access with the same checks
`apx-agent doctor --online` runs: a missing space or missing `CAN RUN` /
`CAN USE` fails the command with the findings instead of scoring zero.
`--max-turns N` caps the records scored. The run is tagged with the dataset
it scored (`apx.eval_dataset.*`), like every `eval run`.

## A worked loop

1. **Run the agent.** Its Genie calls are tagged on the experiment's traces.
2. **Harvest** the turns into `main.evals.genie` (command above). Real
   questions, real SQL, real outcomes — including the clarifications and
   failures a handwritten set forgets.
3. **Score** with `eval run main.evals.genie --genie-scorers` (the agent) or
   `eval genie-space <space-id> main.evals.genie` (the space alone).
4. **Fix instructions.** The failures name the mechanism: SQL referencing a
   table the space does not declare (`genie_declared_tables_only`), answers
   that come back as clarifications (`genie_outcome_class`), SQL that no
   longer matches what worked before (`genie_result_matches`). Fix the space
   description or the agent's instructions, then re-harvest and re-score.
   The dataset's digest (`apx.eval_dataset.version` on the run) tells you
   whether two runs scored the same records.
