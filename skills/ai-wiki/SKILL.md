---
name: ai-wiki
description: >-
  Consult the team's curated OKF v0.2 knowledge bundle through `ai-wiki`. Use for metric
  definitions/SQL, product or feature facts, event and field names, pricing, experiments,
  past decisions, risks, playbooks, and any request to look something up in the wiki.
  Cite concept paths, enforce status/trust/freshness gates, and never invent facts that
  the CLI did not return.
---
<!-- ai-wiki:version 0.3.87 -->

# ai-wiki — consult curated team knowledge

`ai-wiki` is a deterministic read window over an authored OKF v0.2 bundle. It runs no LLM
on reads. Treat returned concepts as evidence, not memory, and cite the paths you use.

## Start from live context

```sh
ai-wiki                    # active bundle, OKF version, trust/freshness counts, directories
ai-wiki health             # status/trust/freshness counts + bundle Git revision
ai-wiki bundle list        # bundles hosted by this server
```

If the binary is missing, install it once with
`uv tool install --force git+https://github.com/Scorpion1221/ai-wiki && hash -r && ai-wiki skill install`.
Before the first lookup of a task, run `ai-wiki update --check` (one read of `main`; the home view
`ai-wiki` then shows an `update:` line while `main` is ahead of this install). A `help` row
(`available: true` or `skills` not `current`) → run `ai-wiki update && hash -r`. Then, updated or
not, compare this file's `<!-- ai-wiki:version X -->` with `ai-wiki --version`: if they differ, read
the installed copy at the path `ai-wiki skill` lists; if you cannot, stop blocked:
"workspace Skill is behind the CLI; publish it". A failed check (offline) → say so in one line, go
on with the installed version. A failed `ai-wiki update` → report it in one line, never retry it or
install by hand; go on only if `ai-wiki skill` shows this file `current`, else stop blocked. Never
update between `maint begin` or `review begin` and its `end` (the run holds a lease).
Never copy skills by hand; an ai-wiki without `update` needs the install command above.
On runtimes that cap command output around ~10 KB (such as Gemini's `run_command`), run
`ai-wiki update --check` or `ai-wiki skill` in its own tool call rather than chaining it with
`search` or `cat` (`ai-wiki update && hash -r` is fine alone).
The token comes from `AIWIKI_TOKEN`, which wins over a saved token: never put a token in a
command, chat or file. No token (`ai-wiki config show` has `token_source: null`) → stop and ask
the user to set `AIWIKI_TOKEN`. No endpoint → ask the owner for the URL, then run:

```sh
ai-wiki config set --endpoint <url>
ai-wiki bundle use <name>                 # -b <name> overrides once per command
```

This client and its bundles target **OKF v0.2 only**. Do not write or infer legacy v0.1
fields such as `timestamp`, string-valued `sources`, `last_verified_at`, or statuses
`reviewed`/`canonical`/`stale`.

## Lookup workflow

### 1. Orient once per bundle

```sh
ai-wiki cat SCHEMA.md       # taxonomy, conventions, statuses, update policy
ai-wiki cat purpose.md      # scope and purpose
ai-wiki ls                  # directory map
```

### 2. Choose the cheapest retrieval primitive

```sh
ai-wiki ls <dir>                         # known directory (paginated with --offset)
ai-wiki grep "<exact term>" --fixed      # exact event, field, table, path, price, symbol (windowed, --offset)
ai-wiki grep "<regex>"                   # regex across concepts (always case-insensitive)
ai-wiki search "<fuzzy keywords>"        # ranked, CJK-aware discovery (compact L0 top-8, --offset)
```

TOON list output separates semantic `concepts` from structural `entries`; only concepts carry
`status`, `trust`, `freshness`, `verification_current`, `stale_on` (and on `ls`, `generated_at`,
`verified_at`, `basis`). Default `search` rows use a compact progressive L0 schema (`path`,
`title`, `status`, `trust`, `freshness`, `verification_current`, `stale_on`, `retrieval`, `terms`,
`context` with any `[hub: …]` / `[superseded_by: …]` cue) bounded to a safe UTF-8 byte budget;
`--fields a,b` or `--fields all` adds `generated_at`, `verified_at`, `current_verified_at`,
`basis`, `score`, `phrase`, `coverage` and `fields`. Paginate with `--offset <N>` instead of
requesting huge `--top-k` / `--limit` dumps. `ls --json` returns the complete raw entry array.
Search covers every concept at any depth and ranks active exact phrases first, then by score (rare
terms, compound identifiers, and lifecycle/evergreen multipliers). Write plain keywords rather than
boolean `OR`/`AND` syntax — search uses hybrid matching; to check 3+ exact event, field, or table
names, use `grep --fixed` rather than cramming them into one `search`. Apply the evidence
gate after retrieval. When the server runs hybrid search, a row with `retrieval: vector` was found
by meaning, not by words: it has no `score` and no `terms`, and that alone is no reason to rewrite
the query.

Run one well-formed search and read the top candidates; when the top hits' `terms` show the
query's distinctive words went unmatched, rewrite it once (the user's other wording,
a paraphrase, the other language). Most concepts are written in Chinese, so an English question
whose distinctive words went unmatched is rewritten once, with Chinese keywords or the event,
table or field name. Zero hits (`0 concepts match …`, `0 lines match …`) is not "nothing": retry
with synonyms or the table, event or field name (`grep --fixed`) before saying the wiki has
nothing. Do not fan out further.
JSON `search`/`grep`/`log` output carries `shown`, `total` and `truncated`: check them before
treating bounded output as complete. Never rerun an identical command to confirm an empty answer.
Reads already retry a restarting server for about 20 s (`$AIWIKI_RETRY_S`): an error after that is
final for this run; report it in one line, never loop on it. Flags are never abbreviated (`--lim`
is not `--limit`); a usage error (exit 2) lists the command's `valid_flags`: fix the flag from it.
On runtimes that cap command output around ~10 KB (such as Gemini's `run_command`, which keeps the
start and end and drops the middle), one default `ai-wiki search` is ~3–4 KB (safe alone), so
chaining 2+ `ai-wiki` commands (`search`, `grep`, `ls`, `cat`, `links`, `update`, `skill`) or
combining `ai-wiki` with other shell commands via `;`, `&&`, `||`, newlines, loops or `echo`
quickly exceeds ~10 KB and drops middle results. There, run each `ai-wiki` command alone in its
own tool call: issue separate parallel tool calls (or sequential single-command calls) when you
need multiple searches or reads, and pass `--top-k 5` when a shorter search slice suffices.

### 3. Read the concept, then trace one hop

```sh
ai-wiki cat <dir>/<concept>.md                    # progressive read: full if <=7.5 KB, else Chunk 1 + remaining TOC
ai-wiki cat <dir>/<concept>.md --chunk <K>        # lossless sequential chunk K/N (exact continuation of default cat)
ai-wiki cat <dir>/<concept>.md --toc              # metadata + 1-based heading outline with byte/char sizes
ai-wiki cat <dir>/<concept>.md --section <index>  # section(s) by --toc index (N, N-M, N,M) + OKF gate header
ai-wiki cat <dir>/<concept>.md --section '<hdr>'  # or by single-quoted heading substring (giant sections auto-chunk)
ai-wiki cat <dir>/<concept>.md --save             # save complete raw file to ~/.ai-wiki/cache/ for file-read tools
ai-wiki cat <dir>/<concept>.md --json             # content + derived OKF metadata for the gates
ai-wiki cat <dir>/<concept>.md --full             # complete raw stdout (avoid on ~10 KB-capped shell runtimes)
ai-wiki links <dir>/<concept>.md                  # outbound + inbound relationships (paginated with --offset)
```

Never pipe `cat` through `head`, `grep` or `tail`: that hides the closing navigation footer and
remaining-sections TOC (follow `--chunk 2`, `--section <N>`, or `--save`, or on uncapped runtimes
rerun with `--full`). All non-`--full` text reads fold frontmatter `sources:` to one counted line
and stay within a ~7.5 KB UTF-8 budget (`$AIWIKI_MAX_BYTES` / `--max-bytes`) so every runtime
(Claude, Codex, and Antigravity/Gemini) receives complete, uncorrupted output. For pages longer than
one chunk, follow the footer's `--chunk 2` (lossless sequential reading) or `--section <N>` /
`--section N-M` (direct section jump); for giant single sections, continue with
`--section <N> --chunk 2`. To read a very large concept end-to-end with your file-read tool, run
`ai-wiki cat <path> --save` and open the saved path in line ranges.
With `--section`, prefer the 1-based `--toc` index (`--section 2`) or single quotes
(`--section '...'`) — never double quotes when a heading contains backticks or `$`, which the
shell executes or expands before `ai-wiki` sees it.
Some runtimes keep only part of a long command output (Gemini's `run_command` keeps about 10 KB, its
start and end, and drops the middle; one page often exceeds it). There, run each `ai-wiki` command
alone in its own tool call: one page per `cat` (including `--save`), no `&&`, `;`, `||`, newline,
loop or `echo` chains (use separate parallel tool calls for multiple pages). When the tool says the
output was truncated and saved to a file, read that file with your file-read tool in line ranges
(printing it through the same shell tool cuts it again) before you use or cite the page; the
runtime's preview alone is not the page.
For identity, payment, experiment and attribution questions, and whenever experiment ↔ metric ↔
decision/risk could change the answer, run `links` and read one relevant hop. Stop when the next hop adds nothing.

## Evidence gate: status + trust + freshness

Derive meaning only from OKF v0.2 signals:

- `status`: `draft | stable | deprecated` (a missing status is not acceptable in the team profile).
- `trust`: `unverified`, `machine-confirmed` or `human-reviewed`, derived from all `verified`
  events (OKF v0.2 §5.3), so it can reflect a review of an older revision.
- `verification_current`: a `verified` event confirms the current revision: one at or after
  `generated.at`, or, for an event by the concept's own `process:` generator, at least 12 h after
  it (no process confirms its own fresh output). `false` → treat the revision as unverified for
  current facts, whatever its trust tier. `current_verified_at` names the confirming event.
- `freshness`: `fresh` only before a declared `stale_after`; `stale` on and after its stale date
  (`stale_on`): the declared one, or, when none is declared (`basis: default`), 180 days after
  `generated.at` for `Decision`/`Contract`/`Data Source`/`Hub` and 90 days otherwise; else
  `unspecified`. The default never makes a concept fresh.

Use this order for **current facts**:

1. `stable + fresh + human-reviewed`
2. `stable + fresh + machine-confirmed`
3. `stable + fresh + unverified` — usable only with an explicit verification caveat
4. `draft` — transient curation state before audit; process/context only
5. `stale` (basis `default` too) or `deprecated` — historical context only, not a current answer

`freshness: unspecified` is not proof of freshness: state `generated_at` and the latest
verification, and narrow the claim. A dated reading (a metric for a stated window, a status on a
date) stays a reading of that window: give it with its window, never as today's value.

### Fail closed for high-risk claims

For **commercial metrics** (payment, revenue, renewal, LTV), **experiment winners**, and
**“the feature is released/live”** claims, require all of:

- `status: stable`;
- `freshness: fresh` (`today < stale_after`, a declared date; a default basis is never fresh);
- `verification_current: true` (above);
- sources that directly prove the claimed boundary (requirement ≠ merged code ≠ release ≠ production effect).
  A high-risk claim known only from an attributed report (below) is never current truth.

If any condition fails, do not output the claim as current truth. Say what is missing or
expired and, if useful, report only the narrower source-backed statement.

## Answer discipline

- In the visible reply, cite every concept path you used with its status, trust and verification
  date, e.g. `metrics/x.md` (stable, machine-confirmed, verified 2026-10-12; say "not current" when
  `verification_current` is false). Cite only concepts you read with `cat`, never one seen only in
  search or grep results.
- Trust only returned content. Never invent definitions, prices, events, dates, or outcomes.
- A claim the concept attributes to an issue ("WAIO-722 reported…", "据 WAIO-722 报告…",
  "Reportedly,", "据报，") is that report, whatever the concept's trust: relay it as a report
  with its issue and the date it states (never `generated_at`/`verified_at`), and never call
  its content verified or machine-confirmed. The audit confirmed the report, not its truth.
- Surface `contested` and `contradictions`: name both concepts and their claims, never choose
  silently. Separate explicit facts from your inference across concepts.

## Submit sources only when asked

```sh
ai-wiki ingest notes.md
ai-wiki ingest report.pdf chart.png
cat notes.md | ai-wiki ingest - --title "<title>"
ai-wiki jobs <job-id>
```

Ingest submits sources; it never edits concepts. The server runs no LLM: a submission is
committed to the wiki's Git at once (text redacted of secrets; an image as sent, so never
submit one that shows a secret) and becomes a work item that the maintainer agent
curates on its next run (once a day at 02:00 CST, so within about a day). The answer and
`ai-wiki jobs <id>` show that intake commit, or say the writer is still retrying it; the job
then follows the item until a changeset curates it (with the commit) or the maintainer skips
it (with the reason); do not poll it in a loop. Re-submitting identical content is a
successful no-op. A terminal `needs-conversion` result means the format was stored but cannot
be curated, and nothing of it is committed: convert it to a directly readable file (UTF-8
text, or an image) and submit that as a new source.
Read-only deployments may return `403`.

Curation is not verification. A separate auditor agent verifies curated concepts on its own
schedule; until it has, a new concept is `draft` and a changed one has
`verification_current: false`, and the evidence gate above treats both accordingly. Never
claim a submission is verified because it was curated.

Maintaining the bundle is a role with its own credential and skill
(`ai-wiki-curating-maintainer`; `ai-wiki-auditor` for audits), not something this skill
does. `ai-wiki maintain` and `ai-wiki audit` are legacy CLI commands of the retired Codex flow.

Use `ai-wiki <command> --help` for complete flags and examples. `-v`, `-V`, and `--version`
return the bare CLI version.
