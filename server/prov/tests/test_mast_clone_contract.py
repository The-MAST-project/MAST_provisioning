"""Dev-drift alarm on tools/mast-clone.ps1 and tools/mast-repos.tsv (#31).

Provisioning delegates the unit's whole source layout to mast-clone, a tool whose
primary consumer is the dev workflow. These assertions pin the part units depend
on, so a change made for development reasons fails here before it reaches a unit.

A failure is not necessarily a defect: update the snapshot in the same commit that
reviews the change. That update is the acknowledgement that the change is
fleet-affecting.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MANIFEST = _REPO_ROOT / "tools" / "mast-repos.tsv"
_CLONE_PS1 = _REPO_ROOT / "tools" / "mast-clone.ps1"
_CLONE_SH = _REPO_ROOT / "tools" / "mast-clone.sh"

#: The rows role `unit` resolves to, as (dir, repo, branch, rev). Adding a repo to
#: the role, retargeting one at a feature branch, or pinning a rev changes what
#: every unit receives.
EXPECTED_UNIT_ROWS = {
    ("common", "MAST_common", "master", "0807319c5a1dfce6f30cf5c959a32dfa0da0e5d8"),
    ("unit", "MAST_unit.2024-12-12", "main", "fa8d3a431017a164b8f1fb49283a21f8e4170355"),
    ("claude", "mast-claude-config", "main", "542e7e6b84cdee69306f7d9de018df51c21b9e42"),
    ("supervision", "MAST_supervision", "main", "3bc3be826940c23174065c9a988e0c1d4ecec937"),
}

#: `#!uv-version` directive: the resolver every unit's venv is built with.
EXPECTED_UV_VERSION = "0.11.33"

#: SHA-256 of tools/mast-clone.ps1 -- the coarse backstop that surfaces any edit,
#: including ones no assertion below covers. Taken over LF-normalized text, not
#: raw bytes: the CI matrix checks out on both platforms and a Windows checkout
#: rewrites the line endings, so a byte digest would differ by platform alone.
EXPECTED_CLONE_PS1_SHA256 = "810a2cc786f145eb227547e0b6d5d98d3cbd9d6b2f5849f1779bb0b667cdb1f5"

#: Parameters provide-mast.ps1 passes, or relies on existing.
REQUIRED_PARAMETERS = ("Top", "Role", "Transport", "Update", "DryRun")

_ROLE = "unit"


@dataclass(frozen=True)
class ManifestRow:
    dir: str
    repo: str
    roles: tuple[str, ...]
    branch: str
    rev: str


def _read_manifest(path: Path) -> tuple[list[ManifestRow], str | None]:
    """Rows and the `#!uv-version` value, parsed as both clone scripts parse them."""
    rows: list[ManifestRow] = []
    uv_version: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#!uv-version"):
            parts = stripped.split()
            if len(parts) >= 2:
                uv_version = parts[1]
            continue
        if not stripped or stripped.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 4:
            continue
        rows.append(
            ManifestRow(
                dir=fields[0].strip(),
                repo=fields[1].strip(),
                roles=tuple(r.strip() for r in fields[2].split(",")),
                branch=fields[3].strip(),
                rev=fields[4].strip() if len(fields) >= 5 else "",
            )
        )
    return rows, uv_version


@pytest.fixture(scope="module")
def manifest() -> tuple[list[ManifestRow], str | None]:
    return _read_manifest(_MANIFEST)


def _unit_rows(rows: list[ManifestRow]) -> set[tuple[str, str, str, str]]:
    return {(r.dir, r.repo, r.branch, r.rev) for r in rows if _ROLE in r.roles or "all" in r.roles}


def test_unit_role_resolves_to_the_expected_rows(manifest) -> None:
    rows, _ = manifest
    assert _unit_rows(rows) == EXPECTED_UNIT_ROWS


def test_uv_version_is_the_pinned_one(manifest) -> None:
    _, uv_version = manifest
    assert uv_version == EXPECTED_UV_VERSION


def test_unit_layout_is_common_unit_claude_supervision(manifest) -> None:
    """<Top>\\{common,unit,claude,supervision} -- what a unit's code is laid out as."""
    rows, _ = manifest
    assert {d for d, _, _, _ in _unit_rows(rows)} == {"common", "unit", "claude", "supervision"}


def test_mast_verify_expects_every_unit_folder(manifest) -> None:
    """verify-mast walks only the -Expect folders, so a unit-role repo missing from
    it is never checked for presence, a dirty tree, or currency against origin."""
    rows, _ = manifest
    unit_dirs = {d for d, _, _, _ in _unit_rows(rows)}
    module = (_REPO_ROOT / "server" / "providers" / "mast" / "module.json").read_text(encoding="utf-8-sig")
    expect = re.search(r'-Expect \\"([^"\\]+)\\"', module)
    assert expect, "the mast verify passes no -Expect"
    assert set(expect.group(1).split(",")) == unit_dirs
    verify = (_REPO_ROOT / "server" / "providers" / "mast" / "verify-mast.ps1").read_text(encoding="utf-8")
    default = re.search(r"\[string\]\$\{Expect\} = '([^']+)'", verify)
    assert default and set(default.group(1).split(",")) == unit_dirs


def test_package_roots_come_from_the_manifest() -> None:
    """The folders whose root is a package are named once, in the manifest, and both
    halves read them from there: the shadowing guard exempts exactly those."""
    manifest = _MANIFEST.read_text(encoding="utf-8")
    roots = re.search(r"^#!package-roots\t(\S+)$", manifest, re.MULTILINE)
    assert roots and set(roots.group(1).split(",")) == {"common", "supervision"}
    ps1 = _CLONE_PS1.read_text(encoding="utf-8")
    sh = _CLONE_SH.read_text(encoding="utf-8")
    assert "#!package-roots" in ps1 and "if ($PackageRoots -contains $d) { continue }" in ps1
    assert "#!package-roots" in sh and 'is_package_root "$d" && continue' in sh
    assert "if ($d -eq 'common') { continue }   # common's root" not in ps1
    assert '[ "$d" = "common" ] && continue          # common' not in sh


def test_both_halves_install_a_pyproject_in_the_one_resolve() -> None:
    """A repo with no requirements.txt but a pyproject.toml joins the single
    `uv pip install` with its runtime dependencies -- never a second install, and
    never its dev group, which is its own CI's toolchain (basedpyright brings a
    42 MB Node runtime onto every unit)."""
    ps1 = _CLONE_PS1.read_text(encoding="utf-8")
    sh = _CLONE_SH.read_text(encoding="utf-8")
    assert "$reqArgs  += @('-r', $pyproject)" in ps1
    assert 'REQ_ARGS+=(-r "${TOP_ABS}/${d}/pyproject.toml")' in sh
    assert "--group" not in ps1 and "--group" not in sh


def test_common_is_named_common(manifest) -> None:
    """MAST_common's repo root IS the `common` package; any other folder name
    breaks every `from common.X import ...` in the fleet."""
    rows, _ = manifest
    assert [r.dir for r in rows if r.repo == "MAST_common"] == ["common"]


def test_every_unit_row_pins_a_branch(manifest) -> None:
    rows, _ = manifest
    assert all(branch for _, _, branch, _ in _unit_rows(rows))


def test_invocation_surface_still_exists() -> None:
    script = _CLONE_PS1.read_text(encoding="utf-8")
    missing = [p for p in REQUIRED_PARAMETERS if f"${p}" not in script]
    assert not missing, f"mast-clone.ps1 no longer declares: {missing}"


def test_https_transport_is_accepted() -> None:
    """provide-mast.ps1 invokes with -Transport https; units have no deploy key."""
    script = _CLONE_PS1.read_text(encoding="utf-8")
    assert "ValidateSet('ssh', 'https')" in script


def test_consults_the_staged_uv() -> None:
    """Stage 4 vendors uv.exe into <Top>\\.tools so a provisioning run needs no CDN.
    It is consulted after `uv` on PATH, and either candidate is taken only on an
    exact match against the manifest pin."""
    script = _CLONE_PS1.read_text(encoding="utf-8")
    assert ".tools\\uv.exe" in script


def test_writes_mast_pth() -> None:
    """<Top> reaches sys.path via mast.pth, not via a shell-set PYTHONPATH."""
    script = _CLONE_PS1.read_text(encoding="utf-8")
    assert "mast.pth" in script


def test_mast_clone_ps1_is_unchanged() -> None:
    normalized = _CLONE_PS1.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    assert digest == EXPECTED_CLONE_PS1_SHA256, (
        "tools/mast-clone.ps1 changed. Review the diff for fleet impact, then update "
        "EXPECTED_CLONE_PS1_SHA256 in the same commit."
    )


# --- the fetch result is never discarded (#175) --------------------------------
#
# On mast05's 2026-08-30 bench reprov, three fetches failed against an unresolvable
# proxy, the module reported SUCCESS, and clone-manifest.json recorded the stale SHAs
# as the intended result. The cause was one call whose result was thrown away, and
# the reason it produced no signal at all is that `merge --ff-only @{u}` then compared
# HEAD against a remote-tracking ref the failed fetch had not moved, printed
# `Already up to date.` and returned success.
#
# Asserted rather than reviewed for the same reason as the shapes in
# test_provider_failure_reporting.py: it is a one-token regression, invisible in a
# run's output, and the alternative to catching it here is reading a per-module log
# on a unit.

_DISCARDED_INVOKE_GIT = re.compile(r"\$null\s*=\s*Invoke-Git", re.IGNORECASE)


def test_no_git_result_is_discarded_in_the_ps1() -> None:
    """`Invoke-Git` documents itself as returning $true on success; assigning that to
    $null is how #175 happened. There is no legitimate fire-and-forget git call in
    this script -- every other call site already checks, which is what made the one
    exception invisible."""
    offenders = [
        f"{i}: {line.strip()}"
        for i, line in enumerate(_CLONE_PS1.read_text(encoding="utf-8").splitlines(), start=1)
        if _DISCARDED_INVOKE_GIT.search(line)
    ]
    assert not offenders, "mast-clone.ps1 discards an Invoke-Git result; check it instead (#175):\n" + "\n".join(offenders)


def test_every_fetch_is_guarded_in_the_sh() -> None:
    """The shell half used to get this right only by accident: under `set -e` a bare
    failing fetch aborted the whole script, which meant no clone-manifest.json and no
    summary at all. Both halves now guard the fetch explicitly and carry on."""
    unguarded = [
        f"{i}: {line.strip()}"
        for i, line in enumerate(_CLONE_SH.read_text(encoding="utf-8").splitlines(), start=1)
        if re.search(r"\bgit\b.*\bfetch\b", line) and not line.strip().startswith("if !")
    ]
    assert not unguarded, "mast-clone.sh runs a git fetch whose failure is not handled (#175):\n" + "\n".join(unguarded)


def test_both_halves_record_fetch_ok() -> None:
    """The sidecar must distinguish 'this SHA is what origin says' from 'this SHA is
    what was already on disk and could not be checked'. provide-mast.ps1 asserts on
    the key and fleet-drift-report.py renders it, so a half that stopped writing it
    would fail the fleet closed (.ps1) or go quiet (.sh)."""
    # Anchored on how each half actually emits the key, not a substring search:
    # 'fetch_ok' matches inside 'fetch_okay' and would pass a rename.
    assert re.search(r"\bfetch_ok\s*=", _CLONE_PS1.read_text(encoding="utf-8"))
    assert '"fetch_ok": %s' in _CLONE_SH.read_text(encoding="utf-8")


# --- --latest-commits / -LatestCommits ----------------------------------------
#
# Opt-in: follow each repo's branch head instead of its pin. The default must stay
# the pins, since that is what the fleet gets.


def test_latest_commits_is_declared_but_never_the_default() -> None:
    ps1 = _CLONE_PS1.read_text(encoding="utf-8")
    sh = _CLONE_SH.read_text(encoding="utf-8")
    assert "[switch] $LatestCommits" in ps1  # a [switch] is $false unless given
    assert "LATEST_COMMITS=0" in sh
    assert "--latest-commits)" in sh


def test_latest_commits_implies_update_and_drops_the_pin_in_both_halves() -> None:
    ps1 = _CLONE_PS1.read_text(encoding="utf-8")
    sh = _CLONE_SH.read_text(encoding="utf-8")
    assert re.search(r"if \(\$LatestCommits\)\s*\{\s*\$Update\s*=", ps1)
    assert re.search(r"if \(\$LatestCommits -and \$rev\)\s*\{.*?\$rev = ''", ps1, re.DOTALL)
    assert "--latest-commits) LATEST_COMMITS=1; UPDATE=1" in sh
    assert re.search(r'LATEST_COMMITS" -eq 1 \] && \[ -n "\$rev" \][^f]*rev=""', sh, re.DOTALL)


def test_latest_commits_returns_a_detached_clone_to_its_branch() -> None:
    """A clone left detached at a pin has no upstream, so `merge --ff-only @{u}` alone
    would fail and leave it on the pin. The branch must be checked out first, and an
    existing local branch must never be reset (`checkout -B` would)."""
    for script in (_CLONE_PS1, _CLONE_SH):
        text = script.read_text(encoding="utf-8")
        assert "symbolic-ref" in text, script.name
        assert "--track" in text, script.name
        assert "checkout -B" not in text and "'-B'" not in text, script.name


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_latest_commits_dry_run_follows_branches_and_default_keeps_pins(tmp_path: Path) -> None:
    """Behavioural, network-free: --dry-run prints the plan and clones nothing."""

    def plan(*extra: str) -> str:
        done = subprocess.run(
            ["bash", str(_CLONE_SH), "--top", str(tmp_path), "--role", _ROLE, "--dry-run", *extra],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout + done.stderr

    pinned = [r for r in _unit_rows(_read_manifest(_MANIFEST)[0]) if r[3]]
    assert pinned, "the unit role has no pinned rows; this test needs one"

    default = plan()
    latest = plan("--latest-commits")
    for _dir, _repo, _branch, rev in pinned:
        assert f"pinned at {rev}" in default
        assert f"pinned at {rev}" not in latest
        assert f"ignoring the pinned rev '{rev}'" in latest
    assert "ignoring the pinned rev" not in default
