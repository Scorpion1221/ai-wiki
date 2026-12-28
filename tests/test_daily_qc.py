"""Daily quality check: one day of a writer's receipts graded against the owner's expectations.
The bundles are shaped after production on 2026-10-29 (a full 240-minute run) and 2026-10-30
(a run that stopped after 14 items)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "daily_qc.py"
MAINTAINER, AUDITOR = "process:ai-wiki-maintainer", "process:ai-wiki-auditor"
NOW = datetime(2026, 10, 30, 2, 30, tzinfo=UTC)  # 10:30 CST
RUN = "01a188d1-fb58-752f-9ce2-a109e50b32de"
AUDIT_RUN = "01a189e4-92d8-7646-a07f-7246dae2b041"


def iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def at(hours: float) -> str:
    """An instant ``hours`` before NOW."""
    return iso(NOW - timedelta(hours=hours))


class Bundle:
    def __init__(self, root: Path) -> None:
        self.root = root
        for sub in ("maint/items", "jobs", "triage"):
            (root / ".okf" / sub).mkdir(parents=True)
        self.n = 0

    def item(self, status: str, *, created: str, kind: str = "issue", resolution: dict | None = None,
             history: list[dict] | None = None, reopened: list[dict] | None = None) -> str:
        self.n += 1
        item_id = f"it_{self.n:012x}"
        folder = self.root / ".okf" / "maint" / "items" / item_id
        folder.mkdir()
        (folder / "item.json").write_text(json.dumps({
            "id": item_id, "status": status, "origin": {"kind": kind}, "topic_key": f"t{self.n}", "item_key": "k",
            "priority": 40, "brief": "", "files": [], "versions": [], "created_at": created, "updated_at": created,
            "attempts": {"started": 1, "counted": len(history or []), "history": history or []},
            "resolution": resolution, **({"reopened": reopened} if reopened else {})}))
        return item_id

    def close(self, status: str, hours: float, *, reason: str | None = None, run: str = RUN) -> str:
        return self.item(status, created=at(hours + 30), resolution={
            "outcome": status, "reason": reason, "by": MAINTAINER, "run": run, "at": at(hours)})

    def job(self, job_id: str, **fields) -> None:
        (self.root / ".okf" / "jobs" / f"{job_id}.json").write_text(json.dumps({"id": job_id, **fields}))

    def changeset(self, job_id: str, hours: float, status: str = "done") -> None:
        self.job(job_id, kind="ingest", mode="changeset", status=status, principal=MAINTAINER, run=RUN,
                 created=at(hours), finished=at(hours - 0.01))

    def audit(self, job_id: str, hours: float, verdicts: list[str], paths: list[str] | None = None) -> None:
        """One audit changeset; each review a concept of its own unless ``paths`` names them."""
        paths = paths or [f"m/{job_id}-{i}.md" for i in range(len(verdicts))]
        self.job(job_id, kind="audit", mode="changeset", status="done", principal=AUDITOR, run=AUDIT_RUN,
                 created=at(hours), finished=at(hours - 0.01),
                 reviews=[{"path": p, "verdict": v, "outcome": v} for p, v in zip(paths, verdicts, strict=True)])

    def triage(self, review_id: str, hours: float, verdict: str, claims: int = 0, item: str | None = None,
               *, judged_status: str | None = None, note: str | None = None, run: str = AUDIT_RUN) -> None:
        rec: dict = {
            "id": f"tr_{review_id}", "verdict": verdict, "missed": [{"claim": "c"}] * claims, "principal": AUDITOR,
            "run": run, "status": "done", "at": at(hours), **({"item": item} if item else {}),
        }
        if judged_status is not None:
            rec["judged"] = {"status": judged_status, "by": MAINTAINER, "at": at(hours + 1), "run": RUN}
        if note is not None:
            rec["note"] = note
        (self.root / ".okf" / "triage" / f"tr_{review_id}.json").write_text(json.dumps(rec))


def full_day(bundle: Bundle) -> None:
    """10-29: 02:11-05:58 CST, 77 curated / 35 skipped / 38 duplicate, all 77 first pass; the
    auditor reviewed 100 concepts (35 verified) and 20 triage items (18 missed, 12% of 150 closes)."""
    for i in range(77):
        bundle.close("curated", 8.0 - i * 0.049)
        bundle.changeset(f"c{i:011d}", 8.0 - i * 0.049)
    skipped_ids = []
    for i in range(35):
        skipped_ids.append(bundle.close("skipped", 7.0 - i * 0.05, reason="no_durable_knowledge"))
    for i in range(38):
        bundle.close("duplicate", 6.0 - i * 0.05, reason="duplicate_of:x.md")
    for i in range(20):
        bundle.audit(f"a{i:011d}", 3.4 - i * 0.05, ["verified"] * (2 if i < 15 else 1) + ["corrected"] * 2
                     + ["unverified"] * (1 if i < 15 else 2))
    for i in range(20):
        bundle.triage(f"{i:012x}", 1.6, "missed" if i < 18 else "upheld", claims=1 if i < 18 else 0,
                      item=skipped_ids[i])


def qc(bundle: Bundle, *args: str, env: dict | None = None) -> tuple[int, dict]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("AIWIKI_WATCHDOG_")}
    proc = subprocess.run([sys.executable, str(SCRIPT), "--bundle", str(bundle.root), *args],
                          capture_output=True, text=True, env={**base, **(env or {})}, timeout=120)
    assert proc.stdout, proc.stderr
    return proc.returncode, json.loads(proc.stdout)


def grades(result: dict) -> dict[str, str]:
    return {row["check"]: row["grade"] for row in result["rows"]}


@pytest.fixture
def bundle(tmp_path: Path) -> Bundle:
    return Bundle(tmp_path / "solvely-wiki")


def test_a_full_run_meets_the_bar_and_the_misses_are_flagged(bundle: Bundle) -> None:
    full_day(bundle)
    code, result = qc(bundle, "--now", iso(NOW))
    assert code == 0 and result["errors"] == []
    m, a = result["facts"]["maintainer"], result["facts"]["auditor"]
    assert m["runs"] == [RUN] and m["closed"] == 150 and m["changesets"] == 77 and m["span_minutes"] >= 180
    assert m["outcomes"] == {"curated": 77, "skipped": 35, "duplicate": 38}
    assert a["concepts"] == 100 and a["verdicts"]["verified"] == 35 and a["triage_verdicts"] == {"missed": 18,
                                                                                                "upheld": 2}
    assert a["triage_by_origin"] == {"issue": {"missed": 18, "upheld": 2}}
    assert a["triage_by_outcome"] == {"skipped": {"missed": 18, "upheld": 2}}
    assert a["first_reviews"] == {"verified": 35, "corrected": 40, "unverified": 25} and a["re_reviews"] == {}
    assert grades(result) == {"运行时长": "ok", "处理条目": "ok", "首次过 gate": "ok", "跳过+合并占比": "ok",
                              "概念审查": "ok", "首审通过率": "ok", "重审通过率": "ok",
                              "triage 全局漏判率": "warn", "triage 复核抽查": "ok", "triage 注记重复": "ok"}
    assert result["grade"] == "warn"  # a replay grades only the day's work, never the queue as it is now
    # Raising the global threshold lets the same day pass even though conditional miss rate is 90%.
    code2, ok_result = qc(bundle, "--now", iso(NOW), "--max-global-miss-pct", "15")
    assert code2 == 0 and grades(ok_result)["triage 全局漏判率"] == "ok" and ok_result["grade"] == "ok"


def test_a_run_that_stops_early_is_bad_unless_the_queue_is_empty(bundle: Bundle, monkeypatch) -> None:
    # A live report (no --now) grades the real last 24 h, so the receipts are dated from the real clock.
    monkeypatch.setitem(globals(), "NOW", datetime.now(UTC).replace(microsecond=0))
    for i in range(14):  # 10-30: 14 items in 39 minutes, 294 still ready
        bundle.close("curated", 7.9 - i * 0.05)
        bundle.changeset(f"c{i:011d}", 7.9 - i * 0.05)
    for i in range(30):
        bundle.item("ready", created=at(80 if i < 8 else 10))
    code, result = qc(bundle)
    by = {row["check"]: row for row in result["rows"]}
    assert by["运行时长"]["grade"] == "bad" and by["处理条目"]["grade"] == "bad" and result["grade"] == "bad"
    assert by["等待超 72h"]["grade"] == "warn" and by["等待超 72h"]["value"].startswith("8")
    assert by["运行"]["grade"] == "bad" and by["运行"]["area"] == "审计"  # no auditor receipt that day

    for path in (bundle.root / ".okf" / "maint" / "items").glob("*/item.json"):  # the queue drained
        item = json.loads(path.read_text())
        if item["status"] == "ready":
            path.parent.joinpath("item.json").unlink()
            path.parent.rmdir()
    _code, result = qc(bundle)
    assert grades(result)["运行时长"] == "ok" and grades(result)["处理条目"] == "ok"


def test_a_close_a_triage_review_reopened_still_counts_for_its_day(bundle: Bundle) -> None:
    first = {"outcome": "duplicate", "reason": "duplicate_of:x.md", "by": MAINTAINER, "run": RUN, "at": at(7)}
    bundle.item("ready", created=at(40), reopened=[{"by": AUDITOR, "at": at(1), "from": "duplicate",
                                                    "resolution": first, "reason": "triage_missed"}])
    _code, result = qc(bundle, "--now", iso(NOW))
    assert result["facts"]["maintainer"]["outcomes"] == {"duplicate": 1}


def test_members_waiting_and_needs_human_are_bad(bundle: Bundle) -> None:
    bundle.item("ready", created=at(30), kind="member")
    bundle.item("needs_human", created=at(50))
    by = {row["check"]: row["grade"] for row in qc(bundle)[1]["rows"]}
    assert by["成员投递"] == "bad" and by["needs_human"] == "bad"


def test_thresholds_are_flags(bundle: Bundle) -> None:
    full_day(bundle)
    _code, result = qc(bundle, "--now", iso(NOW), "--max-miss-pct", "60")
    assert result["grade"] == "ok"
    _code, result = qc(bundle, "--now", iso(NOW), "--max-miss-pct", "60", "--min-first-pass-pct", "80")
    assert result["grade"] == "warn" and grades(result)["首审通过率"] == "warn"


class Server:
    """The writer's /maint/status and the mirror's /health, with the token checked."""

    def __init__(self, token: str, revision: str) -> None:
        self.requests: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                server.requests.append(self.path)
                ok = self.headers.get("Authorization") == f"Bearer {token}"
                body = ({"triage": {"backlog": 71}, "audit": {"pending": 3, "oldest_finished": at(80),
                                                              "held": {"after": 2, "count": 75}}}
                        if self.path.startswith("/maint/status") else
                        {"git_revision": revision, "by_trust": {"machine-confirmed": 70, "unverified": 30},
                         "verified_current": 63})
                data = json.dumps(body if ok else {"detail": "no"}).encode()
                self.send_response(200 if ok else 401)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args) -> None:
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


def git_bundle(bundle: Bundle) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": at(1), "GIT_COMMITTER_DATE": at(1)}
    (bundle.root / "SCHEMA.md").write_text("# schema\n")
    for args in (["init", "-q"], ["add", "SCHEMA.md"],
                 ["-c", "user.name=t", "-c", "user.email=t@l", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(bundle.root), *args], check=True, env=env)
    return subprocess.run(["git", "-C", str(bundle.root), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()


def test_the_writer_and_mirror_rows_and_a_lagging_mirror(bundle: Bundle) -> None:
    head = git_bundle(bundle)
    token = "reader-" + "token"
    server = Server(token, head)
    try:
        code, result = qc(bundle, "--writer-url", server.url, "--mirror-url", server.url,
                          env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert code == 0 and result["errors"] == []
        by = {row["check"]: row for row in result["rows"]}
        assert by["triage 积压"]["grade"] == "warn" and by["审计 backlog"]["grade"] == "warn"
        assert by["镜像同步"]["grade"] == "ok" and by["未验证概念"]["grade"] == "warn"
        # 11-08: 478 of 754 concepts verified in their current version; 75 held for an answer.
        assert by["当前版本已验证"]["grade"] == "warn" and by["当前版本已验证"]["value"] == "63/100（63.0%）"
        assert by["等维护者回应"]["grade"] == "warn" and by["等维护者回应"]["value"].startswith("75 个概念")
        assert token not in json.dumps(result)

        lagging = Server(token, "0" * 40)
        _code, result = qc(bundle, "--mirror-url", lagging.url, env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert grades(result)["镜像同步"] == "bad"
        code, result = qc(bundle, "--writer-url", server.url, env={"AIWIKI_WATCHDOG_TOKEN": "wrong"})
        assert code == 2 and result["errors"][0]["source"] == "writer" and "401" in result["errors"][0]["error"]
    finally:
        server.http.shutdown()


def commit_minutes_ago(bundle: Bundle, minutes: float) -> str:
    stamp = iso(datetime.now(UTC) - timedelta(minutes=minutes))
    env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    page = bundle.root / "log.md"
    page.write_text(page.read_text() + "x\n" if page.exists() else "x\n")
    for args in (["add", "log.md"], ["-c", "user.name=t", "-c", "user.email=t@l", "commit", "-qm", "y"]):
        subprocess.run(["git", "-C", str(bundle.root), *args], check=True, env=env)
    return subprocess.run(["git", "-C", str(bundle.root), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()


def test_a_mirror_one_pull_behind_is_lag_not_drift(bundle: Bundle) -> None:
    # 2026-11-12 10:10Z: the mirror served 18:06's commit, the writer had 18:08's and 18:10's; the card
    # went red, and the next pull (5 minutes) matched. Lag is the age of the oldest commit not served.
    served = git_bundle(bundle)
    token = "reader-" + "token"
    mirror = Server(token, served)
    try:
        commit_minutes_ago(bundle, 4)
        commit_minutes_ago(bundle, 2)
        _code, result = qc(bundle, "--mirror-url", mirror.url, env={"AIWIKI_WATCHDOG_TOKEN": token})
        row = next(r for r in result["rows"] if r["check"] == "镜像同步")
        assert row["grade"] == "ok" and "落后 4" in row["value"]
        assert 3.5 < result["facts"]["wiki"]["mirror_lag_minutes"] < 6

        _code, result = qc(bundle, "--mirror-url", mirror.url, "--max-mirror-lag-minutes", "3",
                           env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert grades(result)["镜像同步"] == "bad"

        caught_up = Server(token, commit_minutes_ago(bundle, 40))
        _code, result = qc(bundle, "--mirror-url", caught_up.url, env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert grades(result)["镜像同步"] == "ok" and result["facts"]["wiki"]["mirror_lag_minutes"] == 0
        caught_up.http.shutdown()

        # The lag is the oldest missing commit, not the one right after the served revision: the
        # first mirror now also lacks a commit dated 40 minutes back, so it reads stuck.
        _code, result = qc(bundle, "--mirror-url", mirror.url, env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert grades(result)["镜像同步"] == "bad" and result["facts"]["wiki"]["mirror_lag_minutes"] > 35

        # A revision outside the writer's history is drift whatever its age; so is an abbreviated one.
        for revision, why in (("0" * 40, "不在 writer 历史上"), (served[:12], "镜像版本不是完整 commit")):
            other = Server(token, revision)
            _code, result = qc(bundle, "--mirror-url", other.url, env={"AIWIKI_WATCHDOG_TOKEN": token})
            row = next(r for r in result["rows"] if r["check"] == "镜像同步")
            assert row["grade"] == "bad" and why in row["value"], row
            other.http.shutdown()
    finally:
        mirror.http.shutdown()


def test_a_merged_branch_counts_from_the_merge_not_its_old_commits(bundle: Bundle) -> None:
    spec = importlib.util.spec_from_file_location("daily_qc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    served = git_bundle(bundle)
    root = str(bundle.root)

    def run(*args: str, minutes: float) -> None:
        stamp = iso(datetime.now(UTC) - timedelta(minutes=minutes))
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        subprocess.run(["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@l", *args], check=True, env=env)

    run("checkout", "-qb", "side", minutes=0)
    (bundle.root / "side.md").write_text("s\n")
    run("add", "side.md", minutes=0)
    run("commit", "-qm", "side", minutes=2 * 24 * 60)
    run("checkout", "-q", "-", minutes=0)
    run("merge", "-q", "--no-ff", "-m", "merge", "side", minutes=2)
    head = module.git_head(bundle.root)
    lag, why = module.mirror_lag(bundle.root, served, head, datetime.now(UTC))
    assert why == "" and 1.5 < lag < 4


def test_a_mirror_that_cannot_be_compared_says_why(bundle: Bundle) -> None:
    spec = importlib.util.spec_from_file_location("daily_qc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    head = git_bundle(bundle)
    now = datetime.now(UTC)
    assert module.mirror_lag(bundle.root, head, head, now) == (0.0, "")
    assert module.mirror_lag(bundle.root, None, head, now) == (None, "镜像没报版本")
    assert module.mirror_lag(bundle.root, head, None, now) == (None, "读不到 writer HEAD")
    token = "reader-" + "token"
    mirror = Server(token, head)
    try:
        _code, result = qc(bundle, "--mirror-url", mirror.url, env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert result["facts"]["wiki"]["mirror_lag_unknown"] is None
    finally:
        mirror.http.shutdown()


def test_the_card_is_one_message_coloured_by_the_worst_row(bundle: Bundle) -> None:
    spec = importlib.util.spec_from_file_location("daily_qc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    full_day(bundle)
    args = module.build_parser().parse_args(["--bundle", str(bundle.root), "--now", iso(NOW)])
    report = module.report(args)
    card = module.render_card(report, "bwg")
    assert card["header"]["template"] == "yellow" and "有偏离" in card["header"]["title"]["content"]
    text = "\n".join(e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown")
    assert "⚠️ **triage 全局漏判率**：18/150（12.0%，18 处遗漏）" in text and "（预期 ≤ 10%" in text
    assert "✅ **triage 复核抽查**：18/20（90.0% · skipped 18/20 90.0% · issue 18/20 90.0%）" in text
    assert "10-29 10:30 → 10-30 10:30" in text


def test_the_report_carries_its_card_and_posts_nothing(bundle: Bundle) -> None:
    full_day(bundle)
    _code, result = qc(bundle, "--now", iso(NOW), "--label", "bwg",
                       env={"AIWIKI_WATCHDOG_FEISHU_WEBHOOK": "http://127.0.0.1:9/never"})
    assert result["card"]["header"]["template"] == "yellow" and "posted" not in result


def test_a_missing_bundle_is_an_error_not_a_clean_day(tmp_path: Path) -> None:
    proc = subprocess.run([sys.executable, str(SCRIPT), "--bundle", str(tmp_path / "nope")],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2 and json.loads(proc.stdout)["grade"] is None


def test_a_run_that_spends_its_item_budget_stopped_on_purpose(bundle: Bundle, monkeypatch) -> None:
    # Default --run-items matches the live 150-item budget (5c80732b, 2026-12-12): 100 items in a short
    # span (< 120m) is still bad, while 150 items in a short span stopped by design on its budget.
    monkeypatch.setitem(globals(), "NOW", datetime.now(UTC).replace(microsecond=0))
    for i in range(100):
        bundle.close("curated", 7.9 - i * 0.01)
        bundle.changeset(f"c{i:011d}", 7.9 - i * 0.01)
    for _i in range(20):
        bundle.item("ready", created=at(1))
    assert {row["check"]: row["grade"] for row in qc(bundle)[1]["rows"]}["运行时长"] == "bad"
    for i in range(100, 150):
        bundle.close("curated", 6.9 - (i - 100) * 0.01)
        bundle.changeset(f"c{i:011d}", 6.9 - (i - 100) * 0.01)
    by = {row["check"]: row for row in qc(bundle)[1]["rows"]}
    assert by["运行时长"]["grade"] == "ok" and "额度用完" in by["运行时长"]["value"], by["运行时长"]
    assert by["运行时长"]["expect"] == "≥ 120 分钟，或队列已清空，或用完 150 条额度"
    assert {row["check"]: row["grade"] for row in qc(bundle, "--run-items", "200")[1]["rows"]}["运行时长"] == "bad"


def test_default_min_run_minutes_matches_150m_deadline(bundle: Bundle, monkeypatch) -> None:
    """2026-12-15 (0.3.70): live maintainer autopilot 5c80732b runs deadline=150m / max_items=150;
    a 125-minute busy span passes default --min-run-minutes (120) while 110 minutes fails."""
    monkeypatch.setitem(globals(), "NOW", datetime.now(UTC).replace(microsecond=0))
    # 70 items spanning 110 minutes (< 120m) with ready items left -> bad
    for i in range(70):
        hrs_ago = 6.0 - (i / 69) * (110 / 60)
        bundle.close("curated", hrs_ago)
        bundle.changeset(f"s{i:011d}", hrs_ago)
    for _i in range(10):
        bundle.item("ready", created=at(1))
    assert {row["check"]: row["grade"] for row in qc(bundle)[1]["rows"]}["运行时长"] == "bad"
    # Extend span to 125 minutes (>= 120m, < legacy 180m) -> ok under default 120m
    bundle.close("curated", 6.0 - (125 / 60))
    bundle.changeset("s00000000070", 6.0 - (125 / 60))
    by = {row["check"]: row for row in qc(bundle)[1]["rows"]}
    assert by["运行时长"]["grade"] == "ok", by["运行时长"]
    assert "额度用完" not in by["运行时长"]["value"]


def test_triage_review_splits_duplicate_and_skipped_and_uses_6x_schedule_copy(bundle: Bundle) -> None:
    """2026-12-09 (0.3.59): split triage 复核抽查 into duplicate vs skipped using receipt judged.status
    (even after missed items are reopened and later curated), with item fallback, and update empty-run copy."""
    # Empty bundle: schedule copy reflects 6x/day rather than legacy once-daily 02:00 / 07:00.
    _code, empty_res = qc(bundle, "--now", iso(NOW))
    by_area = {(r["area"], r["check"]): r for r in empty_res["rows"]}
    assert "02:00" not in by_area[("维护", "运行")]["expect"] and "6 轮" in by_area[("维护", "运行")]["expect"]
    assert "07:00" not in by_area[("审计", "运行")]["expect"] and "6 轮" in by_area[("审计", "运行")]["expect"]

    # Mixed duplicate/skipped triage receipts:
    # 1) A duplicate item missed by triage, later reopened and re-closed as curated (or without matching
    #    reopened metadata): receipt judged.status='duplicate' must win over current item.status.
    dup_reopened = bundle.item(
        "curated", created=at(40), kind="repo",
        resolution={"outcome": "curated", "reason": None, "by": MAINTAINER, "run": RUN, "at": at(2)},
    )
    # 2) A duplicate item upheld whose item was later replaced/re-closed as skipped: judged.status='duplicate' wins.
    dup_upheld = bundle.close("skipped", 6.0, reason="no_durable_knowledge")
    # 3) A skipped item missed with NO judged field on receipt, resolved via item.reopened fallback
    skip_fallback = bundle.item(
        "ready", created=at(40), kind="issue",
        reopened=[{"by": AUDITOR, "at": at(3), "from": "skipped", "review": "tr_100000000003",
                   "resolution": {"outcome": "skipped", "reason": "no_durable_knowledge", "by": MAINTAINER,
                                  "run": RUN, "at": at(5)}, "reason": "triage_missed"}],
    )
    # 4) A skipped item upheld (judged.status='skipped')
    skip_upheld = bundle.close("skipped", 5.0, reason="no_durable_knowledge")

    bundle.triage("100000000001", 4.0, "missed", claims=1, item=dup_reopened, judged_status="duplicate")
    bundle.triage("100000000002", 3.5, "upheld", claims=0, item=dup_upheld, judged_status="duplicate")
    bundle.triage("100000000003", 3.0, "missed", claims=2, item=skip_fallback)  # no judged field -> reopened fallback
    bundle.triage("100000000004", 2.5, "upheld", claims=0, item=skip_upheld, judged_status="skipped")

    code, res = qc(bundle, "--now", iso(NOW))
    assert code == 0 and res["errors"] == []
    a = res["facts"]["auditor"]
    assert a["triage_by_outcome"] == {
        "duplicate": {"missed": 1, "upheld": 1},
        "skipped": {"missed": 1, "upheld": 1},
    }
    row_triage = next(r for r in res["rows"] if r["check"] == "triage 复核抽查")
    assert "duplicate 1/2 50.0%" in row_triage["value"]
    assert "skipped 1/2 50.0%" in row_triage["value"]
    assert "issue 1/3 33.3%" in row_triage["value"]
    assert "repo 1/1 100.0%" in row_triage["value"]


def test_triage_close_outcome_guards_missing_id_and_malformed_fields(bundle: Bundle) -> None:
    """R1-2 regression: missing receipt id must never match admin reopen entries (review=None),
    and malformed judged/item/reopened/origin values must degrade cleanly without TypeError."""
    # Item with an admin reopen entry (no "review" key, from="duplicate") currently closed "skipped".
    admin_reopened = bundle.item(
        "skipped", created=at(40), kind="issue",
        resolution={"outcome": "skipped", "reason": "no_durable_knowledge", "by": MAINTAINER, "run": RUN, "at": at(5)},
        reopened=[{"by": "human:owner", "at": at(6), "from": "duplicate", "reason": "admin_retry"}],
    )
    # 1) Legacy receipt lacking BOTH "judged" and "id" -> must NOT match admin reopen's "duplicate" (None == None),
    #    must fall through to current item status "skipped".
    (bundle.root / ".okf" / "triage" / "tr_noid00000001.json").write_text(json.dumps({
        "verdict": "upheld", "missed": [], "principal": AUDITOR, "run": AUDIT_RUN, "status": "done",
        "at": at(3), "item": admin_reopened,
    }))
    # 2) Receipt with malformed "judged" (string) and empty "id" -> falls through to item status "skipped".
    (bundle.root / ".okf" / "triage" / "tr_badj00000002.json").write_text(json.dumps({
        "id": "", "verdict": "missed", "missed": [{"claim": "c"}], "principal": AUDITOR, "run": AUDIT_RUN,
        "status": "done", "at": at(2.5), "item": admin_reopened, "judged": "not-a-dict",
    }))
    # 3) Receipts with unhashable/non-str "item" (with and without "judged") -> must not crash with TypeError.
    (bundle.root / ".okf" / "triage" / "tr_baditem0003.json").write_text(json.dumps({
        "id": "tr_baditem0003", "verdict": "upheld", "missed": [], "principal": AUDITOR, "run": AUDIT_RUN,
        "status": "done", "at": at(2.0), "item": ["not-a-str"], "judged": {"status": "duplicate"},
    }))
    (bundle.root / ".okf" / "triage" / "tr_baditem0005.json").write_text(json.dumps({
        "id": "tr_baditem0005", "verdict": "upheld", "missed": [], "principal": AUDITOR, "run": AUDIT_RUN,
        "status": "done", "at": at(1.8), "item": ["not-a-str"],
    }))

    code, res = qc(bundle, "--now", iso(NOW))
    assert code == 0 and res["errors"] == []
    a = res["facts"]["auditor"]
    assert a["triage_by_outcome"] == {
        "duplicate": {"upheld": 1},
        "skipped": {"upheld": 1, "missed": 1},
    }
    assert a["triage_by_origin"] == {"issue": {"upheld": 1, "missed": 1}}

    # 4) Direct auditor_facts call with non-list "reopened" and non-dict "origin" degrades cleanly.
    spec = importlib.util.spec_from_file_location("daily_qc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    corrupt_item = {"id": "it_deadbeef0004", "status": "duplicate", "origin": "corrupt-origin", "reopened": 42}
    direct = module.auditor_facts(
        [],
        [{"id": "tr_corrupt0004", "verdict": "upheld", "missed": [], "principal": AUDITOR, "run": AUDIT_RUN,
          "status": "done", "at": at(1.5), "item": "it_deadbeef0004"}],
        NOW - timedelta(hours=24), NOW, items=[corrupt_item],
    )
    assert direct["triage_by_outcome"] == {"duplicate": {"upheld": 1}}
    assert direct["triage_by_origin"] == {}


def test_a_re_review_is_graded_apart_from_first_reviews(bundle: Bundle) -> None:
    """11-07: 59% of reviews re-read a concept refused before, and 7% of those passed. The first
    review grades the maintainer's writing; a re-review only shows how refusals get answered."""
    full_day(bundle)
    earlier = [f"m/old-{i}.md" for i in range(10)]
    bundle.audit("p00000000000", 40, ["unverified"] * 10, earlier)  # the day before: all refused
    bundle.audit("p00000000001", 3, ["unverified"] * 8 + ["verified", "corrected"], earlier)
    _code, result = qc(bundle, "--now", iso(NOW))
    a = result["facts"]["auditor"]
    assert a["first_reviews"] == {"verified": 35, "corrected": 40, "unverified": 25}
    assert a["re_reviews"] == {"unverified": 8, "verified": 1, "corrected": 1}
    by = {r["check"]: r for r in result["rows"]}
    # Passed = verified + corrected (11-12: verified alone read 12.5%, with corrections 50%).
    assert by["首审通过率"]["value"].startswith("75.0%（100 个首次审查：通过 35 · 修正 40 · 未验证 25")
    assert by["首审通过率"]["expect"] == "≥ 50%（通过 + 修正）"
    assert by["重审通过率"]["value"] == "20.0%（10 次重审）"  # verified + corrected, as first reviews
    assert grades(qc(bundle, "--now", iso(NOW), "--min-first-pass-pct", "80")[1])["首审通过率"] == "warn"
    assert grades(qc(bundle, "--now", iso(NOW), "--min-verified-pct", "80")[1])["首审通过率"] == "warn"  # old name


def test_triage_note_repetition_diagnostic_normal_templated_cross_run_and_secret_redaction(
    bundle: Bundle,
) -> None:
    """2026-12-28: 7/7 normal days had max single-run normalized triage note repeat == 1 (n=745),
    while bulk/scripted runs hit 5x-12x. daily_qc flags single-run repetition >= threshold (default 3)
    without changing exit codes, existing thresholds, or leaking raw note text or secrets."""
    for i in range(60):
        bundle.close("curated", 8.0 - i * 0.05)
        bundle.changeset(f"c{i:011d}", 8.0 - i * 0.05)
    bundle.audit("a00000000001", 3.0, ["verified"] * 60)

    # 1. Normal unique triage notes -> max_repeat=1, grade ok.
    unique_notes = [
        "WAIO-1001 冻结评论仅含状态流转，无新产品边界。",
        "solvely-web-client 仅调整按钮 padding，不影响契约。",
        "测试账号本地自检日志，无线上行为变更。",
        "目标概念已覆盖该支付错误码与重试窗口。",
    ]
    for idx, note in enumerate(unique_notes):
        it = bundle.close("skipped", 5.0 - idx * 0.1, reason="no_durable_knowledge")
        bundle.triage(f"u{idx:011x}", 2.0 - idx * 0.05, "upheld", item=it, judged_status="skipped", note=note)

    code, res = qc(bundle, "--now", iso(NOW))
    assert code == 0 and res["errors"] == []
    a = res["facts"]["auditor"]
    assert a["triage_note_total"] == 4
    assert a["triage_note_unique"] == 4
    assert a["triage_note_max_repeat"] == 1
    assert a["triage_note_repeat_items"] == 0
    by = {r["check"]: r for r in res["rows"]}
    assert by["triage 注记重复"]["grade"] == "ok"
    assert "最高 1×" in by["triage 注记重复"]["value"]
    assert by["首审通过率"]["expect"] == "≥ 50%（通过 + 修正）"

    # 2. Cross-run coincidences (2 in run A + 2 in run B) do NOT trip default single-run bar 3.
    run_a, run_b = "01a2aaaa-0000-0000-0000-000000000001", "01a2bbbb-0000-0000-0000-000000000002"
    for idx, (rid, wnum) in enumerate(((run_a, 2001), (run_a, 2002), (run_b, 2003), (run_b, 2004))):
        it = bundle.close("skipped", 4.0 - idx * 0.05, reason="no_durable_knowledge")
        bundle.triage(
            f"x{idx:011x}", 1.8 - idx * 0.02, "upheld", item=it, judged_status="skipped", run=rid,
            note=f"仅含 WAIO-{wnum} 状态流转记录，2026-12-2{idx + 1} 无新增结论。",
        )
    code2, res2 = qc(bundle, "--now", iso(NOW))
    assert code2 == 0
    assert res2["facts"]["auditor"]["triage_note_max_repeat"] == 2
    assert grades(res2)["triage 注记重复"] == "ok"

    # 3. Single-run templated notes varying only by issue/date/number/SHA/path/secret collapse -> warn (exit still 0).
    secret_tok = "aiw_a_superSecretTokenValue987654321"
    raw_marker = "SECRET_MARKER_DO_NOT_LEAK_XYZ"
    templated = [
        f"冻结快照 WAIO-3001 于 2026-12-26 提交 a1b2c3d 改 features/a.md 共 12 行，{raw_marker} token {secret_tok}",
        f"冻结快照 SOLV-4002 于 2026-12-27 提交 d4e5f6a 改 features/b.md 共 34 行，{raw_marker} token {secret_tok}",
        f"冻结快照 OPS-5003 于 2026-12-28 提交 9876543 改 features/c.md 共 56 行，{raw_marker} token {secret_tok}",
    ]
    for idx, note in enumerate(templated):
        it = bundle.close("skipped", 3.0 - idx * 0.05, reason="no_durable_knowledge")
        bundle.triage(
            f"t{idx:011x}", 1.2 - idx * 0.02, "upheld", item=it, judged_status="skipped", run=run_a, note=note,
        )
    # Also inject a malformed non-string note receipt to verify graceful degradation.
    (bundle.root / ".okf" / "triage" / "tr_badnote00001.json").write_text(json.dumps({
        "id": "tr_badnote00001", "verdict": "upheld", "missed": [], "principal": AUDITOR,
        "run": run_a, "status": "done", "at": at(1.0), "note": ["not-a-str"],
    }))

    code3, res3 = qc(bundle, "--now", iso(NOW))
    assert code3 == 0 and res3["errors"] == []
    a3 = res3["facts"]["auditor"]
    assert a3["triage_note_max_repeat"] == 3
    assert a3["triage_note_total"] == 11
    assert a3["triage_note_repeat_items"] == 7  # 2 (run_a) + 2 (run_b) + 3 (run_a templated)
    by3 = {r["check"]: r for r in res3["rows"]}
    assert by3["triage 注记重复"]["grade"] == "warn"
    assert res3["grade"] == "warn"
    dumped = json.dumps(res3, ensure_ascii=False)
    assert secret_tok not in dumped and raw_marker not in dumped

    # Raising --max-triage-note-repeat tunes the bar without code changes.
    code4, res4 = qc(bundle, "--now", iso(NOW), "--max-triage-note-repeat", "5")
    assert code4 == 0 and grades(res4)["triage 注记重复"] == "ok"
