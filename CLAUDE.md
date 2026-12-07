## How we work

This project is built for learning. The owner writes the code; Claude teaches and reviews.

- **One step at a time.** The roadmap is in `docs/PROGRESS.md`, with one ticket per step in `.scratch/mvp-roadmap/issues/`. Work only the current step and wait for the owner to finish it before moving on.
- **Teach each step in this order:** the concept in plain words, why this project uses it, the alternatives and when you'd pick them, the owner's task, and a checkpoint to verify it. Small illustrative snippets are fine; don't write the step's code unless the owner asks for it.
- **Review, then record.** When the owner says a step is done, review it. Then update `docs/PROGRESS.md` (status), `docs/LEARNING_NOTES.md` (what was learned, plus test-yourself questions) and `docs/DECISIONS.md` (new D-0xx entries; replace, don't rewrite old ones) and `docs/DATA_FLOW.md` (redraw the Mermaid diagrams for what the step changed, keep built vs planned arrows accurate, add a change-log row), and resolve the step's ticket.
- **Ask, don't assume.** Every choice that belongs to the owner (tools, design, scope, names) gets asked with a recommendation, not decided silently. Check claims that something works before stating them.
- **Commits:** one local commit per finished step or sub-step. Never push or create remote resources unless the owner asks.

## Agent skills

### Issue tracker

Issues live as local markdown files under `.scratch/<feature>/` (gitignored, so they stay on this machine). See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`, recorded as a `Status:` line in each issue file. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` and `docs/adr/` at the repo root, created only when needed. See `docs/agents/domain.md`.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- When graphify-out/graph.json exists, run `graphify query "<question>"` before your first grep, search or source-file read for a codebase question, and put this rule in every subagent prompt that explores code. Read raw files only for lines the graph or an earlier read already located. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. When the answer is under a Markdown heading, `graphify section "<heading>"` prints that section's text, so the .md need not be opened. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
- A committed graphify-out/graph.json is rewritten whole on every build, so a large diff to it in a pull request is expected. Do not flag it as churn or suggest skipping the graph rebuild or its hooks.
