# Maintenance watchdog

`scripts/maintenance_watchdog.py` is a small script for watching the daily maintenance.
It uses only the standard library, only reads, and runs no LLM. It never fixes anything.
It needs Python 3.11 or later; on an older `python3` it exits `2` with
`Python 3.11+ required`.
It reports when maintenance has stopped making progress, and can post the report to a
Feishu group. It exists because the checkpoint once stayed frozen for 9 days with nobody
noticing (08-18..08-26), and several autopilot issues were left stuck for days
(WAIO-499/512/545).

## Checks

You turn on each group of checks with a flag. Every threshold can be changed with a flag.

| Flag | Source | Alerts when (default) |
|---|---|---|
| `--multica` | `multica` CLI, autopilot `5c80732b-…` (`--autopilot-id`) | The newest `ai_wiki_incremental_checkpoint_v4.completed_at` found in any run issue's metadata is older than `--checkpoint-max-age-hours` (30). The latest run failed and no checkpoint was written after that run started. The latest run is older than `--run-max-age-hours` (26), which means the schedule did not fire. A run issue has been in `todo`/`in_progress` longer than `--stuck-hours` (3). A run has not reached a terminal state after `--stuck-hours`, and its issue is not done or cancelled. `--no-checkpoint` (the final state: the curating maintainer writes no v4 checkpoint) drops both checkpoint checks, so a failed latest run alerts until a later run succeeds. |
| `--ledger PATH` | `ai-wiki maintain` `state.json`, or its state directory | An entry is `needs_repair`. An entry has been pending longer than `--pending-max-age-hours` (48); the pending time is measured from the earlier of its frozen evidence mtime and its first job. `done` and `superseded` entries are ignored. |
| `--bundle PATH` (repeatable) | The writer's bundle directory | The bundle's last Git commit is older than `--commit-max-age-hours` (48). A job in `<bundle>/.okf/jobs/` failed within the last `--unresolved-failure-hours` (168, 7 days) and no later attempt on the same source SHA or title (ingest), full `work_items` coverage across later ingests (changeset ingest), or parent job (audit) is done, queued or running. A queued or running job is older than `--stuck-hours`. The output lists every failure from the last `--failed-window-hours` (24) with the attempt that resolved it, and reports queue depth and the age of the oldest queued job. |
| `--bundle PATH` (same flag) | The maintainer queue in `<bundle>/.okf/maint/` (`service/maint_state.py`, design §7) | An item is `needs_human` (one alert per item, so each new one posts at once). An item's `item.json` fails the writer's own item check, so the writer no longer sees the item (one alert per item). Some item has waited in `ready` longer than `--ready-max-age-hours` (72); the wait restarts when the item last came back to `ready` (an owner retry, an attempt that handed it back, or a new build re-admitting an attempt-capped item), and one alert per bundle names the count and the oldest item; its key carries a size bucket (`maint_ready_stale:<bundle>:<1|25|50|100|200|400|800>`), and the highest bucket announced is kept until the alert clears, so a growing backlog pages again at each step up and a draining one does not page again. A member's submission (`origin.kind` `member`, `AIWIKI_INTAKE=inbox`) has waited in `ready` longer than `--member-ready-max-age-hours` (24), with the same restart rule and one alert per bundle. The `repos` or `issues` cursor has not advanced for `--cursor-max-age-hours` (30); for `repos` that includes a repository the collector could not scan and carried forward with `stale_since`, even though the collector still rewrites the cursor. A cursor that does not exist yet never alerts. A maintainer or auditor run lease still names a run that acquired it more than `--stuck-hours` ago, live or lapsed, until `maint end` or the next `maint begin` replaces it. A missing `.okf/maint` is quiet, not an error. |
| `--bundle PATH` (same flag) | The filesystem that holds `<bundle>` | Less than `--min-free-gb` (3) is free (`disk_low:<bundle>`): commits and frozen sources fail once it is full. |
| `--writer-url URL` (with `--bundle`) | The writer's `GET /maint/status?bundle=<name>` for each `--bundle`, read with a read-only token in `$AIWIKI_WATCHDOG_TOKEN` | Only while the writer runs `AIWIKI_AUDIT=external`: the oldest entry of the external audit backlog that is neither a `seed` nor a `legacy` correction (one no receipt under the A4 rule recorded: the pre-rule backlog, drained behind new work) has waited longer than `--audit-max-age-hours` (72, design §5.2), measured from when that concept version became due, for a receipted correction its correction (`audit_backlog_stale:<bundle>`), or the writer cannot derive the backlog (`audit_backlog_error:<bundle>`). Under `AIWIKI_AUDIT=codex` it reports the facts and stays quiet. `--writer-url` without `--bundle` or the token is a usage error. |

The script prints one JSON document containing `status`, `alerts[]`, `errors[]`, per-check
`checks` facts, and `notify`. Exit codes:

- `0`: ok.
- `1`: alert.
- `2`: error. A source could not be read, the Feishu post failed, the state file could not
  be written, the flags were wrong, or the watchdog itself crashed. An unexpected exception
  never exits `1`; its traceback goes to stderr with the webhook and secret redacted.

A check that cannot read its source counts as an error, never as healthy. Errors are also
included in the alert fingerprint, so a watchdog that has lost access to its sources still
sends a message.

## Feishu notification and dedup

Add a custom bot to the target group. Signature verification is recommended; if you
use it, also pass the signing secret. You can instead set a keyword check with the keyword
`AI Wiki`. Keep the URL and secret out of unit files and shell history by putting them in a
mode-600 environment file:

```bash
# /etc/ai-wiki-watchdog.env   (root:root, chmod 600)
AIWIKI_WATCHDOG_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/<id>
AIWIKI_WATCHDOG_FEISHU_SECRET=<signing secret, omit if the bot has no signature check>
```

The script reads these as the defaults for `--feishu-webhook` and `--feishu-secret`. A
webhook requires `--state-file`. The alert fingerprint is a hash of the sorted alert keys.
The keys identify things, never ages, for example
`checkpoint_stale:<completed_at>`, `issue_stuck:<issue>:<status>` or
`job_failed:<bundle>:<job>`. A message goes out only when the fingerprint changes, and
one recovery message goes out when every alert clears. If a post fails, the run exits `2`
and leaves the state file unchanged, so the next run tries again. If the state file cannot
be written after a post, the run also exits `2`, and the same message repeats on each run
until the file is writable again. Example:

```text
【AI Wiki 维护告警】multica-runtime
1. checkpoint 已 80.5h 未推进（WAIO-547 completed_at 2026-09-20T10:35:37Z，阈值 30h）
2. WAIO-499 停在 in_progress 已 191.0h（阈值 3h）
3. 最新 autopilot run（WAIO-587，2026-09-22T20:00:31Z）失败且之后无新 checkpoint：issue blocked
检查时间 2026-09-23T19:03:07Z
```

## Writer host (aliyun-jp)

The writer checks read the worker's local files, so they must run on the writer host. Run
them as the worker's user (`admin`). Git then owns the repository it reads, so there is no
`safe.directory` warning, and the job files are readable.

1. Find the bundle path in the worker unit:

   ```bash
   systemctl cat ai-wiki-worker.service | grep -E '^(User|WorkingDirectory|EnvironmentFile)='
   sudo grep -hE '^AIWIKI_BUNDLES?=' <EnvironmentFile listed above>
   ```

   - Multi-bundle mode (`AIWIKI_BUNDLES=<root>`): the bundle is `<root>/<name>`, for
     example `/home/admin/bundles-rw/solvely-wiki`.
   - Single-bundle mode: the bundle is the `AIWIKI_BUNDLE` directory itself.

   Either way, the jobs live in `<bundle>/.okf/jobs/<id>.json`. That directory is ignored
   by Git and exists only on the writer, next to the bundle's `.git`. Check it:

   ```bash
   sudo -u admin ls /home/admin/bundles-rw/solvely-wiki/.okf/jobs | tail -3
   ```

2. Install the script from a checkout at the deployed revision. Check the Python version
   first. If the system `python3` is older than 3.11, start the script with a 3.11+
   interpreter in `ExecStart`, for example `/usr/bin/python3.11 /usr/local/bin/ai-wiki-watchdog …`.

   ```bash
   python3 -c 'import sys; assert sys.version_info >= (3, 11), sys.version'
   sudo install -m 0755 scripts/maintenance_watchdog.py /usr/local/bin/ai-wiki-watchdog
   sudo -u admin /usr/local/bin/ai-wiki-watchdog \
     --bundle /home/admin/bundles-rw/solvely-wiki --label aliyun-jp-writer; echo "exit=$?"
   ```

   This dry run prints JSON only. It sends nothing and persists nothing.

3. Create the units:

   ```ini
   # /etc/systemd/system/ai-wiki-watchdog.service
   [Unit]
   Description=AI Wiki maintenance watchdog (writer checks)
   Wants=network-online.target
   After=network-online.target

   [Service]
   Type=oneshot
   User=admin
   Environment=HOME=/home/admin
   EnvironmentFile=/etc/ai-wiki-watchdog.env
   StateDirectory=ai-wiki-watchdog
   ExecStart=/usr/local/bin/ai-wiki-watchdog \
     --bundle /home/admin/bundles-rw/solvely-wiki \
     --state-file /var/lib/ai-wiki-watchdog/writer.json \
     --label aliyun-jp-writer
   # exit 1 = alert (already delivered); 2 = watchdog error or crash marks the unit failed
   SuccessExitStatus=1
   TimeoutStartSec=300
   NoNewPrivileges=yes
   ProtectSystem=strict
   ProtectHome=read-only
   ```

   ```ini
   # /etc/systemd/system/ai-wiki-watchdog.timer
   [Unit]
   Description=Hourly AI Wiki maintenance watchdog

   [Timer]
   OnCalendar=*-*-* *:07:00
   RandomizedDelaySec=60
   Persistent=true

   [Install]
   WantedBy=timers.target
   ```

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now ai-wiki-watchdog.timer
   systemctl list-timers 'ai-wiki-watchdog*'
   journalctl -u ai-wiki-watchdog.service -n 50 --no-pager
   ```

   The timer runs every hour, but dedup means each change produces at most one message.
   Hourly runs catch the 3-hour stuck thresholds on the same morning. For example, the
   WAIO-545 run crossed 3 hours at 23:00:23Z on 09-18, and the 00:07Z run would have
   reported it. `systemctl --failed` shows only real watchdog errors.

   The watchdog only reads, so writer deploys and restarts do not need to wait for it.

### Final state

The watchdog runs once a day, at 07:00 CST, after the 02:00 maintainer run, on two hosts
(docs/final-cutover-runbook.md step 10 installs both):

- The writer host, `--bundle <production bundle> --writer-url http://127.0.0.1:8788` with a
  `process:ai-wiki-watchdog` read token in `AIWIKI_WATCHDOG_TOKEN`: the curating maintainer's
  progress lives on the writer, so its maint checks page on cursors that stopped advancing
  (the maintainer did not run), items waiting too long (a member's submission after 24 h, any
  item after 72 h, attention items included) or needing a human, and stuck run leases; the
  audit check pages when the Auditor's backlog has new work older than 72 h (never seed or
  legacy corrections).
- The maintainer's runtime host, `--multica --no-checkpoint`, once for the maintainer's
  autopilot and once with `--autopilot-id <the Auditor's autopilot>`: failed, overdue and stuck
  runs and issues. The Auditor's check runs at 10:30 CST, after its 07:00 run has ended.
  `--no-checkpoint` is required: the curating maintainer writes no v4
  checkpoint, so the checkpoint checks would alert `checkpoint_missing` forever.

`--ledger` reads the legacy `maintain` ledger, and the checkpoint checks the legacy v4
checkpoint; both return with a rollback. The runbook removes the shadow's `--bundle` when the
shadow agent retires. The Auditor's failed or missing runs also page through its autopilot.

### Maintainer queue across the migration

- The production bundle gets its cursors only at Phase 3a Day 0 (`maint import-v4`, design
  §9). Until then its maint checks stay quiet unless items or leases show up.
- Phase 2 runs against the shadow bundle, and the unit above never reads that bundle's
  `.okf/maint`. To watch the Phase 2 exit criterion (the shadow cursor advances on 6 of 7
  days), add `--bundle <shadow bundle path>` to `ExecStart`. That also runs the writer checks
  (commit age and jobs) against the shadow bundle, so the shadow bundle needs its own
  `.okf/jobs/`. Remove the flag when the shadow is deleted.
- After a Phase 3a rollback (`maint export-v4 --pending-manifest`, the final-cutover runbook §13,
  `solvely-wiki` removed from `AIWIKI_CHANGESETS_COMMIT`), nothing rewrites the server cursors
  and the exported items stay `ready`; attention-only items are not exported and stay `ready`
  too. `maint_cursor_stale` then fires after 30 hours and `maint_ready_stale` after 72, and
  neither clears. Once `ai-wiki maint status` shows no
  active lease, archive the queue as the worker's user:

  ```bash
  sudo -u admin mv /home/admin/solvely-wiki/.okf/maint \
    /home/admin/solvely-wiki/.okf/maint.rolled-back-$(date +%F)
  ```

  `.okf/` is excluded from Git, and a missing `.okf/maint` is quiet. A retried cutover starts
  again from `maint import-v4`.

## Multica runtime host (optional)

The Multica and ledger checks need the `multica` CLI to be logged in to the workspace with
read access, and the ledger check needs the legacy `ai-wiki maintain` ledger. Both are on the
agent runtime host (currently `ip-10-2-192-225`, user `ubuntu`). The legacy flow used
`${XDG_STATE_HOME:-$HOME/.local/state}/ai-wiki-maintainer/solvely-wiki` as its ledger
directory; in the final state the unit runs `--multica --no-checkpoint` without `--ledger`
(docs/final-cutover-runbook.md step 10.2), and the example below is the legacy one.

```bash
multica autopilot runs 5c80732b-67a6-4e33-ba22-c620a94e27c1 --limit 1 --output json   # auth smoke test
/usr/local/bin/ai-wiki-watchdog --multica \
  --ledger ~/.local/state/ai-wiki-maintainer/solvely-wiki --label multica-runtime; echo "exit=$?"
```

Use the same unit and timer as on the writer host, with these changes:

```ini
User=ubuntu
Environment=HOME=/home/ubuntu
ExecStart=/usr/local/bin/ai-wiki-watchdog --multica \
  --multica-bin /home/ubuntu/.local/bin/multica \
  --ledger /home/ubuntu/.local/state/ai-wiki-maintainer/solvely-wiki \
  --state-file /var/lib/ai-wiki-watchdog/runtime.json \
  --label multica-runtime
```

- `HOME` must be set explicitly. The `multica` CLI reads its login from the home directory.
  This is the same failure the bundle pull unit had when it ran without `HOME`.
- Point `--multica-bin` at `command -v multica`. It accepts a command prefix such as
  `'multica --profile prod'`.
- Run `--multica` on exactly one host so that each Multica alert is posted only once. The
  writer host can run it instead, if `multica` is installed and logged in there.

The script only calls `autopilot runs`, `autopilot get`, `issue list`, `issue get` and
`issue timeline`. Each run makes three listing calls, plus one timeline call for each issue
that is currently in `todo`/`in_progress`. `issue get` is used only for run issues that have
been reassigned away from the agent. On 2026-09-23 a run made 6 calls and finished in about
7 seconds.

## Clearing alerts

- **Orphaned issues** (`issue_stuck`): the alert stays until someone moves the issue out
  of `todo`/`in_progress`. Closing or cancelling the issue also clears `run_stuck` for its
  run. This matters because the `multica` CLI has no command to change a run's status, and
  the WAIO-545 run has been in `issue_created` since 09-18.
- **`latest_run_failed`**: clears when a checkpoint is written after that run started, for
  example after a manual recovery on the same issue (WAIO-547, WAIO-427), or when the next
  scheduled run succeeds.
- **`ledger_needs_repair`**: clears once the entry is resolved through `ai-wiki maintain`.
- **`maint_needs_human`**: clears when the owner reopens the item (`POST /admin/items/<id>/retry`) or
  closes it (`POST /admin/items/<id>/resolve`), or when a new build re-admits an attempt-capped item at
  the next `maint begin`. To see why, run `ai-wiki maint status --json` (`needs_human[].resolution`
  has the reason and class; the plain table does not) or read `GET /maint/items/<id>`, whose
  `attempts.history` has each attempt's detail.
- **`maint_item_corrupt`**: the `item.json` fails the writer's own item check, so `maint next`
  and `maint status` skip the item and the admin routes answer `500 item_corrupt`. Restore the
  file from a backup or repair it by hand. Removing the item directory also clears the alert,
  but it loses the item, because the cursor has already moved past its evidence.
- **`maint_ready_stale`**: maintainer runs are not draining the queue (not scheduled, failing,
  or too few items per run: raise `max_items` in the autopilot prompt). A new card means the
  stale count crossed a higher bucket. It clears once no item has waited in `ready` longer than
  the threshold.
- **`disk_low`**: the writer's disk is nearly full. On aliyun-jp the usual culprits are the
  docker build cache and old images (`docker builder prune -a -f`, `docker image prune`), then
  journald (capped at 500M) and backups under `/root/ai-wiki-final`. It clears once free space
  is back above the threshold.
- **`maint_member_ready_stale`**: a member's submission missed a daily maintainer run. Member
  items go first, so check that run's issue (failed, blocked, stopped early). It clears once
  the maintainer claims it.
- **`maint_cursor_stale`**: no `maint collect` has succeeded for that collector, or, for
  `repos`, some repository has not been scanned since its `stale_since`
  (`cursors.repos.stale_repos` in the JSON output names them). It clears on the next collect
  that scans every repository; a successful collect rewrites the cursor even when nothing
  changed. A repository taken out of the scan keeps its row, so drop that row with
  `ai-wiki admin cursor import <file> --replace`, where the file holds
  `{"repos": {"value": <the edited repos cursor value>}}`.
- **`maint_lease_stuck`**: the run named in the key acquired the lease more than `--stuck-hours`
  ago and has not run `maint end`. While the lease is live, the message shows when it expires
  and when it was last renewed. A lease stays live for up to 45 minutes (the default idle TTL,
  configurable via `AIWIKI_LEASE_TTL_S`) after the run's last
  renewal, even if the run is dead, so check that run's issue. Once the lease has lapsed, the
  next `maint begin` takes it over and returns the run's item to `ready`, which clears the
  alert. It is one key for the whole time, so the lapse alone never sends a recovery card.
- **`job_failed`**: clears once a later attempt on the same source (SHA or title), full
  `work_items` coverage across later changeset ingests, or the same parent job (audit) is queued,
  running or done. A failure that nobody retries keeps alerting for
  `--unresolved-failure-hours` (7 days), well past the 24-hour listing window and the
  ledger's 48-hour `ledger_pending_stale` alert for the same source. After that the writer
  stops reporting it. If nothing else is alerting, that sends a recovery message, so retry the
  source within the week or record why it is abandoned. A `maintain` ledger entry cannot be
  dropped: a `needs_repair` one keeps its `ledger_needs_repair` alert until it recovers.

## Historical replay

`--now <RFC3339>` evaluates the Multica checks at a past instant, and never notifies:

- Runs created after that instant are ignored.
- Runs that completed after it count as still open.
- Checkpoints written after it are ignored.
- Issue status is rebuilt from the `status_changed` timeline.

Pass the v3 key as well for dates before v4 existed. Ledger, writer and maint checks read the
files as they are today and only measure ages from `--now`.

```bash
ai-wiki-watchdog --multica --runs-limit 100 \
  --checkpoint-key ai_wiki_incremental_checkpoint_v4 \
  --checkpoint-key ai_wiki_incremental_checkpoint_v3 \
  --now 2026-09-18T23:00:00Z
```

The table below comes from a read-only replay against production on 2026-09-23. Times are
07:00 and 08:00 Asia/Shanghai.

| Morning | `--now` (UTC) | Result | Alerts |
|---|---|---|---|
| 08-19 | 08-18T23:00Z, 08-19T00:00Z | alert | Latest run WAIO-146 failed. The checkpoint was 25.8h old, so this was not yet a stale-checkpoint alert. |
| 09-16 | 09-15T23:00Z | alert | Latest run WAIO-499 failed with "Selected model is at capacity". |
| 09-16 | 09-16T00:00Z | alert | The same, plus WAIO-499 in `in_progress` for 4.0h. |
| 09-19 | 09-18T23:00Z | alert | WAIO-499 in `in_progress` for 75h. WAIO-512 in `todo` for 51h. |
| 09-19 | 09-19T00:00Z | alert | The same, plus WAIO-545 in `todo` and its run in `issue_created`, both for 4h. |
| 09-21 | 09-20T23:00Z, 09-21T00:00Z | alert | Latest run WAIO-559 failed, plus the three orphaned issues and the WAIO-545 run. |
| 08-18, 08-29, 09-13, 09-14, 09-15 | 23:00Z the day before | ok | None. |
| 08-22 | 08-22T00:00Z | alert | Checkpoint (WAIO-143) 98.8h old. Latest run WAIO-162 failed. |
| 09-20 12:00Z, 09-10 13:00Z | | no run alert | The failed runs WAIO-547 and WAIO-427 were followed by a checkpoint on the same issue. |

`tests/test_maintenance_watchdog.py` replays the same production snapshot, with the data
reduced to lifecycle fields, through a fake `multica` CLI. It also replays the real writer
job receipts.
