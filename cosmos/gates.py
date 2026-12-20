"""Gates a repository opts into from .cosmos/config.json: a blocking mode, a command policy and lane test commands.

Nothing here is on by default and nothing names a product: the rules live in each repository's config, written by
the team (or by a tool that manages the repository). cosmos's own hooks call these functions.

- mode (top level) "memory" | "warn" (default) | "enforce". memory: capture, recall and briefings only; nothing holds
  a turn, refuses a command or runs a test, the Gate's checklist included. warn: 0.1.7's behaviour (the Gate's
  checklist) plus the policy and lane tests the repository configures. enforce: warn, and each prompt is refused while
  the repository's checks fail, with the exact fix; COSMOS_SKIP_CHECK=1 lets a person work offline or while fixing it.
  A repository without the key is in warn, so an upgrade never refuses anyone.
- gates.checks / gates.policy / gates.lanes (default true) turn a single gate off; gate.enabled turns off the checklist.
- policy: Bash commands matched against policy.block [{pattern, reason}] and pushes to policy.protected_branches are
  denied with the reason; policy.allow_when ({"env": [...], "file": [...]}) switches the policy off for a run.
- lanes: [{name, paths, test, timeout}]. The Stop Gate runs the test command of each lane whose files changed in the
  turn; a failure holds the turn with the end of the output. Exit 5 (no tests collected), 127 (command not found) and
  a timeout are reported, never held: a missing tool is not a failing test.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import Config

SKIP_ENV = "COSMOS_SKIP_CHECK"
DEFAULT_LANE_TIMEOUT = 120
SKIP_EXITS = (5, 127)
TAIL_LINES = 25


MODES = ("memory", "warn", "enforce")


def mode(cfg: Config) -> str:
    m = str(cfg.get("mode", "warn") or "warn").lower()
    return m if m in MODES else "warn"


def gate_on(cfg: Config, name: str) -> bool:
    """A single gate (checks, policy, lanes) is on: not memory mode, and not switched off on its own."""
    return mode(cfg) != "memory" and cfg.get(f"gates.{name}", True) is not False


# ---------------------------------------------------------------- 1. blocking mode
def enforcing(cfg: Config) -> bool:
    return mode(cfg) == "enforce" and gate_on(cfg, "checks") and not _truthy(os.environ.get(SKIP_ENV))


def health(cfg: Config) -> List[Tuple[str, str]]:
    """What stops cosmos from gating and recording this repository: (problem, exact fix). Fast enough for every prompt:
    a few file reads, no network, no model."""
    from .hooks import stale_hooks, user_settings_path
    root, out = cfg.paths.root, []
    fix_repair = "python3 .cosmos/cosmosw repair"
    if not (cfg.paths.cosmos / "charter.md").exists():
        out.append(("the Charter is missing (.cosmos/charter.md)", "python3 .cosmos/cosmosw init"))
    if not (cfg.paths.cosmos / "cosmosw").exists():
        out.append(("the repository's cosmos wrapper is missing (.cosmos/cosmosw)", "python3 -m cosmos init"))
    repo_hooks = _has_cosmos_hooks(cfg.paths.claude_settings)
    user = user_settings_path()
    if not (repo_hooks or _has_cosmos_hooks(user) or _plugin_hooks_active()):
        out.append(("no cosmos hooks are installed for this repository, so turns are not gated or recorded", fix_repair))
    for p in (cfg.paths.claude_settings, user):
        if p.exists() and stale_hooks(p):
            out.append((f"cosmos hooks in {p} were written by an older cosmos", fix_repair))
    try:
        from .store import Ledger
        Ledger(cfg.paths).load()
    except Exception as e:                             # a ledger that cannot be read cannot record anything
        out.append((f"the ledger cannot be read ({type(e).__name__})", "python3 .cosmos/cosmosw doctor"))
    for chk in cfg.get("gates.require", []) or []:     # the team's own must-haves: a path that must exist
        path = chk.get("path") if isinstance(chk, dict) else None
        if path and not (root / path).exists():
            out.append((chk.get("problem") or f"{path} is missing", chk.get("fix") or f"create {path}"))
    return out


def block_message(cfg: Config, problems: List[Tuple[str, str]]) -> str:
    lines = ["cosm◎s · this repository enforces its checks (\"mode\": \"enforce\" in .cosmos/config.json), and they failed:"]
    lines += [f"- {p}. Fix: `{f}`" for p, f in problems]
    lines.append(f"Then send the prompt again. To work offline or while fixing it, start Claude with {SKIP_ENV}=1.")
    return "\n".join(lines)


def crash_message(err: str) -> str:
    return ("cosm◎s · this repository enforces its checks (\"mode\": \"enforce\"), and cosmos's hook failed: " + err[:300]
            + f"\nFix: run `python3 .cosmos/cosmosw doctor`. To work offline or while fixing it, start Claude with {SKIP_ENV}=1.")


# ---------------------------------------------------------------- 2. command policy
def check_command(cfg: Config, command: str) -> Optional[str]:
    """The reason a Bash command is refused under this repository's policy, or None."""
    policy = cfg.get("policy", {}) or {}
    if not command or not policy or not gate_on(cfg, "policy") or _allowed_now(cfg, policy.get("allow_when") or {}):
        return None
    for rule in policy.get("block", []) or []:
        pat = rule.get("pattern") if isinstance(rule, dict) else None
        if not pat:
            continue
        try:
            if re.search(pat, command):
                return rule.get("reason") or f"this repository's policy blocks commands matching `{pat}`"
        except re.error:
            continue                                   # a broken pattern is the config's problem, not a reason to block everything
    protected = policy.get("protected_branches", []) or []
    if protected:
        for target in push_targets(cfg.paths.root, command):
            hit = next((b for b in protected if fnmatch.fnmatch(target, b)), None)
            if hit:
                return f"pushing to `{target}` is not allowed here (protected branch `{hit}`): push a branch and open a pull request"
    return None


def push_targets(root: Path, command: str) -> List[str]:
    """The branches each `git push` in a command line would update."""
    out: List[str] = []
    for part in re.split(r"&&|\|\||;|\n|\|", command):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        if "git" not in words or "push" not in words:
            continue
        i = words.index("push")
        if words.index("git") > i:
            continue
        args = [w for w in words[i + 1:] if not w.startswith("-")]
        refspecs = args[1:] if len(args) >= 2 else []
        if not refspecs:                               # `git push` / `git push origin`: the current branch
            cur = _current_branch(root)
            if cur:
                out.append(cur)
            continue
        for spec in refspecs:
            dst = spec.split(":", 1)[-1].lstrip("+")
            if dst in ("HEAD", "") and ":" not in spec:
                dst = _current_branch(root) or dst
            out.append(re.sub(r"^refs/heads/", "", dst))
    return [t for t in out if t]


def _allowed_now(cfg: Config, allow: Dict) -> bool:
    envs = allow.get("env") or []
    files = allow.get("file") or []
    envs = [envs] if isinstance(envs, str) else envs
    files = [files] if isinstance(files, str) else files
    return any(_truthy(os.environ.get(e)) for e in envs) or any((cfg.paths.root / f).exists() for f in files)


# ---------------------------------------------------------------- 3. lane test commands
def lanes_touched(cfg: Config, files: List[str]) -> List[Dict]:
    out = []
    if not gate_on(cfg, "lanes"):
        return out
    for lane in cfg.get("lanes", []) or []:
        if not isinstance(lane, dict) or not lane.get("test"):
            continue
        globs = lane.get("paths") or []
        globs = [globs] if isinstance(globs, str) else globs
        if any(_glob(f, g) for f in files for g in globs):
            out.append(lane)
    return out


def run_lane_tests(cfg: Config, files: List[str]) -> Tuple[List[str], List[str]]:
    """(reasons that hold the turn, notes). Each touched lane's test command runs once, in the repository root."""
    reasons, notes = [], []
    for lane in lanes_touched(cfg, files):
        name, cmd = lane.get("name") or "lane", lane["test"]
        timeout = int(lane.get("timeout") or cfg.get("gates.lane_timeout", DEFAULT_LANE_TIMEOUT))
        try:
            r = subprocess.run(cmd, shell=True, cwd=str(cfg.paths.root), capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL, env={**os.environ, "COSMOS_HOOKS_OFF": "1"})
        except subprocess.TimeoutExpired:
            notes.append(f"lane {name}: `{cmd}` did not finish in {timeout} s; not held")
            continue
        except OSError as e:
            notes.append(f"lane {name}: `{cmd}` could not start ({e}); not held")
            continue
        if r.returncode == 0:
            notes.append(f"lane {name}: `{cmd}` passed")
        elif r.returncode in SKIP_EXITS:
            notes.append(f"lane {name}: `{cmd}` exited {r.returncode} ({'no tests collected' if r.returncode == 5 else 'command not found'}); not held")
        else:
            tail = "\n".join(((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-TAIL_LINES:])
            reasons.append(f"The {name} lane's tests failed (`{cmd}`, exit {r.returncode}). Fix them before you stop. Last lines:\n{tail}")
    return reasons, notes


# ---------------------------------------------------------------- helpers
def _truthy(v: Optional[str]) -> bool:
    return bool(v) and str(v).strip().lower() not in ("0", "false", "no", "off")


def _glob(path: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        return path == pattern[:-3] or path.startswith(pattern[:-2])
    return fnmatch.fnmatch(path, pattern) or ("**/" in pattern and fnmatch.fnmatch(path, pattern.replace("**/", "")))


def _has_cosmos_hooks(p: Path) -> bool:
    try:
        return p.exists() and "cosmos" in p.read_text() and "hook" in p.read_text()
    except OSError:
        return False


def _plugin_hooks_active() -> bool:
    return bool(os.environ.get("COSMOS_VIA_PLUGIN"))


def _current_branch(root: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() != "HEAD" else ""
    except (OSError, subprocess.SubprocessError):
        return ""
