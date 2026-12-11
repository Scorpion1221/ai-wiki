"""scripts/deploy_bwg.sh, the production deploy (writer + read mirror on the AI Wiki host): it parses, bad usage
is refused before the script reads a repository or reaches the host, and its read-clone git config logic enforces
pack/gc settings idempotently against real local git repositories. It never contacts a real remote host here."""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy_bwg.sh"
BASH = shutil.which("bash")
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not installed")

EXPECTED_READ_CLONE_GIT_CONFIG = {
    "gc.autoDetach": "false",
    "maintenance.autoDetach": "false",
    "transfer.unpackLimit": "1",
    "fetch.unpackLimit": "1",
    "gc.auto": "256",
    "gc.autoPackLimit": "20",
    "gc.bigPackThreshold": "128m",
    "pack.threads": "1",
    "pack.windowMemory": "256m",
}


def _run(*args: str, tmp_path: Path) -> subprocess.CompletedProcess:
    # ssh and scp on PATH fail loudly, so a refusal that reached the host would show.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("ssh", "scp"):
        fake = bin_dir / tool
        fake.write_text(f"#!/bin/sh\necho 'called {tool}' >&2\nexit 99\n")
        fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    return subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert done.returncode == 0, f"git {args} failed: {done.stderr}"
    return done.stdout.strip()


def _make_source_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "src-repo"
    repo.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    ver = repo / "src" / "aiwiki" / "version.py"
    ver.parent.mkdir(parents=True)
    ver.write_text('VERSION = "0.3.62"\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "seed")
    sha = _git(repo, "rev-parse", "HEAD")
    return repo, sha


def _capture_remote_script(tmp_path: Path, *, dry_run: bool = True) -> tuple[str, str]:
    """Execute deploy_bwg.sh with stubbed date/scp/ssh and capture the exact remote script piped to ssh."""
    repo, sha = _make_source_repo(tmp_path)
    bin_dir = tmp_path / "capture-bin"
    bin_dir.mkdir(exist_ok=True)
    out_script = tmp_path / "captured_remote.sh"
    out_args = tmp_path / "captured_ssh_args.txt"

    # Deterministic clock outside every maintainer start window (12:00 CST).
    fake_date = bin_dir / "date"
    fake_date.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"+%H%M"*) echo 1200 ;;\n'
        '  *"+%Y%m%dT%H%M%SZ"*) echo 20261211T040000Z ;;\n'
        '  *"+%s"*) echo 1700000000 ;;\n'
        '  *) /bin/date "$@" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake_date.chmod(0o755)

    fake_scp = bin_dir / "scp"
    fake_scp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_scp.chmod(0o755)

    fake_ssh = bin_dir / "ssh"
    fake_ssh.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{out_args}"\n'
        f'cat > "{out_script}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    argv = [BASH, str(SCRIPT)]
    if dry_run:
        argv.append("--dry-run")
    argv.extend([str(repo), sha])
    done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=30)
    assert done.returncode == 0, f"deploy_bwg.sh capture failed: {done.stderr}"
    return out_script.read_text(encoding="utf-8"), out_args.read_text(encoding="utf-8")


def _extract_sync_helper(remote_script: str) -> str:
    match = re.search(r"(?m)^sync_read_clone_git_config\(\)\s*\{.*?^\}", remote_script, re.DOTALL)
    assert match is not None, "deploy_bwg.sh remote script must define sync_read_clone_git_config()"
    return match.group(0)


def _run_sync_helper(
    tmp_path: Path,
    remote_script: str,
    clone: Path,
    *,
    dry: int,
    owner: str = "cloneowner",
    lock_mtime: int = 1700000000,
    now_epoch: int = 1700000000,
    home_dir: Path | None = None,
) -> tuple[subprocess.CompletedProcess, list[str]]:
    helper = _extract_sync_helper(remote_script)
    bin_dir = tmp_path / f"shim-{dry}-{clone.name}"
    bin_dir.mkdir(exist_ok=True)
    sudo_log = tmp_path / f"sudo-{dry}-{clone.name}.log"
    if sudo_log.exists():
        sudo_log.unlink()

    fake_sudo = bin_dir / "sudo"
    fake_sudo.write_text(
        "#!/bin/sh\n"
        'if [ "$1" != "-u" ]; then echo "unexpected sudo args: $*" >&2; exit 97; fi\n'
        'u="$2"; shift 2\n'
        f'printf "%s\\t%s\\n" "$u" "$*" >> "{sudo_log}"\n'
        'exec "$@"\n',
        encoding="utf-8",
    )
    fake_sudo.chmod(0o755)

    fake_stat = bin_dir / "stat"
    fake_stat.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ] && [ "$2" = "%U" ]; then\n'
        f'  echo "{owner}"\n'
        'elif [ "$1" = "-c" ] && [ "$2" = "%Y" ]; then\n'
        f'  echo "{lock_mtime}"\n'
        "else\n"
        '  echo "unexpected stat args: $*" >&2; exit 96\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_stat.chmod(0o755)

    fake_date = bin_dir / "date"
    fake_date.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "+%s" ]; then\n'
        f'  echo "{now_epoch}"\n'
        "else\n"
        '  /bin/date "$@"\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_date.chmod(0o755)

    runner = (
        "set -euo pipefail\n"
        f"DRY={dry}\n"
        f"{helper}\n"
        f'sync_read_clone_git_config "{clone}"\n'
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    if home_dir is not None:
        env["HOME"] = str(home_dir)
    done = subprocess.run([BASH, "-c", runner], capture_output=True, text=True, env=env, timeout=30)
    calls = sudo_log.read_text(encoding="utf-8").splitlines() if sudo_log.exists() else []
    return done, calls


def test_parses_and_is_executable():
    assert subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True, text=True).returncode == 0
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


@pytest.mark.parametrize("args", [(), ("--dry-run",), ("only-one-arg",), ("a", "b", "c")])
def test_bad_usage_is_refused_before_the_host(tmp_path, args):
    done = _run(*args, tmp_path=tmp_path)
    assert done.returncode == 2
    assert "usage:" in done.stderr
    assert "called ssh" not in done.stderr and "called scp" not in done.stderr


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_remote_script_targets_both_read_clones(tmp_path):
    remote_script, ssh_args = _capture_remote_script(tmp_path, dry_run=True)
    assert "DRY=1" in ssh_args.splitlines()
    _, live_ssh_args = _capture_remote_script(tmp_path / "live", dry_run=False)
    assert "DRY=0" in live_ssh_args.splitlines()
    loop_match = re.search(
        r"(?m)^for clone in .*?^\s*sync_read_clone_git_config.*?^done$",
        remote_script,
        re.DOTALL,
    )
    assert loop_match is not None, "remote script must iterate over read clones calling sync_read_clone_git_config"
    harness = (
        "set -euo pipefail\n"
        'sync_read_clone_git_config() { printf "%s\\n" "$1"; }\n'
        f"{loop_match.group(0)}\n"
    )
    done = subprocess.run([BASH, "-c", harness], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        "/root/ai-wiki-bundles",
        "/var/lib/ai-wiki/mirror/solvely-wiki-shadow",
    ]


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_sync_read_clone_git_config_dry_run_apply_idempotent_and_drift_repair(tmp_path):
    remote_script, _ = _capture_remote_script(tmp_path, dry_run=True)
    clone = tmp_path / "mirror-clone"
    clone.mkdir()
    _git(clone, "init")
    # Seed drifted and multi-valued local entries, plus a global ~/.gitconfig with target values
    # to prove global config never masks unset local config.
    _git(clone, "config", "--local", "gc.auto", "1500")
    _git(clone, "config", "--local", "--add", "transfer.unpackLimit", "100")
    _git(clone, "config", "--local", "--add", "transfer.unpackLimit", "1")
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    (fake_home / ".gitconfig").write_text(
        "[gc]\n\tautoDetach = false\n\tautoPackLimit = 20\n[pack]\n\tthreads = 1\n",
        encoding="utf-8",
    )

    # 1. Dry run reports every missing/drifted/multi-valued key and leaves .git/config untouched.
    before_cfg = (clone / ".git" / "config").read_text(encoding="utf-8")
    dry_res, dry_calls = _run_sync_helper(
        tmp_path, remote_script, clone, dry=1, owner="root", home_dir=fake_home
    )
    assert dry_res.returncode == 0, dry_res.stderr
    assert (clone / ".git" / "config").read_text(encoding="utf-8") == before_cfg
    for key, val in EXPECTED_READ_CLONE_GIT_CONFIG.items():
        assert f"would set {key}={val} in {clone}" in dry_res.stdout.splitlines()
    assert all(call.startswith("root\tgit ") and "--replace-all" not in call for call in dry_calls)

    # 2. Non-dry-run enforces all 9 local keys cleanly (collapsing multi-valued transfer.unpackLimit).
    apply_res, apply_calls = _run_sync_helper(
        tmp_path, remote_script, clone, dry=0, owner="admin", home_dir=fake_home
    )
    assert apply_res.returncode == 0, apply_res.stderr
    for key, val in EXPECTED_READ_CLONE_GIT_CONFIG.items():
        assert f"set {key}={val} in {clone}" in apply_res.stdout.splitlines()
        got = _git(clone, "config", "--local", "--get-all", key)
        assert got == val, f"{key}: expected {val!r}, got {got!r}"
    assert all(call.startswith("admin\tgit ") for call in apply_calls)

    # 3. Second apply and dry-run are silent no-ops.
    repeat_res, _ = _run_sync_helper(
        tmp_path, remote_script, clone, dry=0, owner="admin", home_dir=fake_home
    )
    assert repeat_res.returncode == 0, repeat_res.stderr
    assert repeat_res.stdout == ""
    repeat_dry, _ = _run_sync_helper(
        tmp_path, remote_script, clone, dry=1, owner="admin", home_dir=fake_home
    )
    assert repeat_dry.returncode == 0, repeat_dry.stderr
    assert repeat_dry.stdout == ""


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_sync_read_clone_git_config_missing_clone_and_stale_gc_lock(tmp_path):
    remote_script, _ = _capture_remote_script(tmp_path, dry_run=True)

    missing = tmp_path / "missing-clone"
    res_missing, calls = _run_sync_helper(tmp_path, remote_script, missing, dry=0)
    assert res_missing.returncode == 0
    assert f"WARNING: read clone {missing} is missing" in res_missing.stderr
    assert calls == []

    clone = tmp_path / "locked-clone"
    clone.mkdir()
    _git(clone, "init")
    lock = clone / ".git" / "gc.pid.lock"
    lock.write_text("12345 host\n", encoding="utf-8")

    # Fresh lock (3600 s old, not > 3600) produces no warning.
    res_fresh, _ = _run_sync_helper(
        tmp_path, remote_script, clone, dry=1, lock_mtime=1700000000 - 3600, now_epoch=1700000000
    )
    assert res_fresh.returncode == 0
    assert "gc.pid.lock is older than 1 h" not in res_fresh.stderr

    # Stale lock (3601 s old) warns on stderr.
    res_stale, _ = _run_sync_helper(
        tmp_path, remote_script, clone, dry=1, lock_mtime=1700000000 - 3601, now_epoch=1700000000
    )
    assert res_stale.returncode == 0
    assert f"WARNING: {lock} is older than 1 h" in res_stale.stderr


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_configured_read_clone_keeps_zero_loose_objects_and_consolidates_packs(tmp_path):
    """End-to-end git behavior proof: a clone configured by sync_read_clone_git_config stores
    every fetched batch in a pack (0 loose objects) and auto-consolidates once packs exceed 20."""
    remote_script, _ = _capture_remote_script(tmp_path, dry_run=True)
    origin = tmp_path / "origin.git"
    writer = tmp_path / "writer"
    mirror = tmp_path / "mirror"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(writer)], check=True, capture_output=True)
    _git(writer, "config", "user.email", "test@example.com")
    _git(writer, "config", "user.name", "Test")
    (writer / "log.md").write_text("# Log\n" + ("entry line 0\n" * 400), encoding="utf-8")
    _git(writer, "add", "log.md")
    _git(writer, "commit", "-m", "init")
    _git(writer, "push", "-u", "origin", "HEAD")

    subprocess.run(["git", "clone", str(origin), str(mirror)], check=True, capture_output=True)
    _git(mirror, "gc", "--quiet")
    res, _ = _run_sync_helper(tmp_path, remote_script, mirror, dry=0)
    assert res.returncode == 0, res.stderr

    # Perform 22 separate single-commit pulls (crossing gc.autoPackLimit=20).
    max_loose_count = 0
    max_packs = 0
    post_consolidation_packs: list[int] = []
    prev_packs = 1
    for i in range(1, 23):
        prev = (writer / "log.md").read_text(encoding="utf-8")
        (writer / "log.md").write_text(f"* step {i}\n" + prev, encoding="utf-8")
        _git(writer, "add", "log.md")
        _git(writer, "commit", "-m", f"step-{i}")
        _git(writer, "push", "--quiet")
        _git(mirror, "pull", "-q")
        counts = dict(
            line.split(": ", 1) for line in _git(mirror, "count-objects", "-v").splitlines() if ": " in line
        )
        max_loose_count = max(max_loose_count, int(counts["count"]))
        packs = int(counts["packs"])
        max_packs = max(max_packs, packs)
        if packs < prev_packs:
            post_consolidation_packs.append(packs)
        prev_packs = packs

    assert max_loose_count == 0, f"expected 0 loose objects across all pulls, saw {max_loose_count}"
    assert post_consolidation_packs == [1], (
        f"expected gc.autoPackLimit=20 to consolidate down to 1 pack, got {post_consolidation_packs} (max={max_packs})"
    )
    assert max_packs <= 20

    # Also verify gc.bigPackThreshold keeps a pack above threshold untouched during auto-consolidation.
    _git(mirror, "gc", "--quiet")
    base_pack = next((mirror / ".git" / "objects" / "pack").glob("*.pack"))
    base_size = base_pack.stat().st_size
    assert base_size > 100
    _git(mirror, "config", "--local", "gc.bigPackThreshold", str(base_size - 1))
    prev_packs = 1
    bigpack_consolidations: list[int] = []
    for i in range(23, 45):
        prev = (writer / "log.md").read_text(encoding="utf-8")
        (writer / "log.md").write_text(f"* step {i}\n" + prev, encoding="utf-8")
        _git(writer, "add", "log.md")
        _git(writer, "commit", "-m", f"step-{i}")
        _git(writer, "push", "--quiet")
        _git(mirror, "pull", "-q")
        counts = dict(
            line.split(": ", 1) for line in _git(mirror, "count-objects", "-v").splitlines() if ": " in line
        )
        assert int(counts["count"]) == 0
        packs = int(counts["packs"])
        if packs < prev_packs:
            bigpack_consolidations.append(packs)
        prev_packs = packs
    assert base_pack.exists(), "base pack exceeding gc.bigPackThreshold must stay untouched on consolidation"
    assert bigpack_consolidations == [2], f"expected kept base + 1 consolidated pack, got {bigpack_consolidations}"
