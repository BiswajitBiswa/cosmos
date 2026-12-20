"""Gate: the Stop hook that holds the AI's turn until the team's checklist is met.

The calls that repeat on every project - "did you run the tests?", "point at the exact file", "review your own
change" - become a rule the machine applies. When a turn edited code but ran no tests, or made claims without
file:line references, the Gate returns exit 2 with a precise list of what is missing; Claude continues and fixes
it. `stop_hook_active` guarantees we never loop: a turn that already continued once is let through.
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any, Dict, List

from .charter import gate_config
from .config import Config
from .store import Ledger, State
from .transcript import Turn, iter_turns, relativize

REF = re.compile(r"[\w\-./]+\.(?:py|ts|tsx|js|jsx|kt|java|go|rs|rb|sql|sh|yml|yaml|toml|json|md):\d+")


def _matches(path: str, globs: List[str]) -> bool:
    return any(fnmatch.fnmatch(path, g) or fnmatch.fnmatch(path.split("/")[-1], g) for g in globs)


def current_turn(turns: List[Turn]) -> List[Turn]:
    """Everything after the last human message = the assistant's current turn."""
    for i in range(len(turns) - 1, -1, -1):
        if turns[i].role == "user":
            return turns[i + 1:]
    return turns


def evaluate(cfg: Config, event: Dict[str, Any]) -> Dict[str, Any]:
    """Returns {"block": bool, "reasons": [...], "edited": [...], "findings": [...]}."""
    gc = gate_config(cfg)
    result = {"block": False, "reasons": [], "edited": [], "findings": []}
    from .gates import mode
    if not gc.get("enabled", True) or event.get("stop_hook_active") or mode(cfg) == "memory":
        return result                                  # memory mode: cosmos remembers and briefs, it never holds a turn
    tp = event.get("transcript_path")
    if not tp or not Path(tp).exists():
        return result
    state = State(cfg.paths)
    sid = event.get("session_id", "")
    # gate keeps its own offset so it never disturbs capture; it re-reads the whole turn each time
    turns, _ = iter_turns(Path(tp), 0)
    turn = current_turn(turns)
    if not turn:
        return result
    root = cfg.paths.root
    edited, touched = [], []
    for t in turn:
        for f in t.files:
            rel = relativize(f, root)
            if rel.startswith(("/", "../", "external/")):
                continue                               # another repository edited in the same session: not this Gate's
            if rel not in touched:
                touched.append(rel)                    # every file, docs and config too: the security checks read them all
            if _matches(rel, gc.get("skip_globs", [])) or not _matches(rel, gc.get("code_globs", ["**/*"])):
                continue
            if rel not in edited:
                edited.append(rel)
    result["edited"] = edited
    commands = [c for t in turn for c in t.commands]
    if gc.get("security", True):
        result["reasons"] += _security_reasons(root, touched, commands)
    from .gates import run_lane_tests
    lane_reasons, result["lane_notes"] = run_lane_tests(cfg, [f for f in touched if not f.startswith(".cosmos/")])
    result["reasons"] += lane_reasons
    if not edited:
        if result["reasons"]:
            result["block"] = True
            result["reasons"].append("Then re-read your diff against .cosmos/charter.md (self-review) and stop.")
        return result
    size = sum(t.edit_chars for t in turn)
    small = len(edited) <= int(gc.get("small_change_files", 1)) and size < int(gc.get("small_change_chars", 400))
    result["small"] = small
    result["reflect"] = bool(gc.get("reflect", True)) and not small
    tests_ran = any(any(p in c for p in gc.get("test_patterns", [])) for c in commands)
    last_text = next((t.text for t in reversed(turn) if t.role == "assistant" and t.text.strip()), "")
    has_refs = bool(REF.search(last_text))
    if gc.get("require_tests", True) and not tests_ran and not small:
        result["reasons"].append(f"You edited {len(edited)} code file(s) but ran no tests this turn. Run the tests that cover: " + ", ".join(edited[:6]) + ". If none exist, say so explicitly and state what was NOT tested.")
    large = len(edited) >= int(gc.get("large_change_files", 5)) or size >= int(gc.get("large_change_chars", 4000))
    result["large"] = large
    if large:
        for chk in gc.get("large_change_checks", []) or []:
            when = chk.get("when") or ["**/*"]
            if not any(_matches(f, when) for f in edited):
                continue
            if any(any(p in c for p in chk.get("patterns", [])) for c in commands):
                continue
            result["reasons"].append(
                f"This was a large change ({len(edited)} files, {size:,} characters edited). Run the {chk.get('name', 'scan')}"
                + (f": `{chk['command']}`" if chk.get("command") else "") + ". " + chk.get("ask", "Remove the unused and redundant code it finds in what you touched, "
                "and compact duplicated logic you introduced. Name any result that is a false positive (framework entry points, "
                "routes, fixtures) instead of deleting it."))
    if gc.get("require_refs", True) and not has_refs:
        result["reasons"].append("Point precisely: your summary has no `path/to/file.ext:line` references. Cite the exact location of each change you made.")
    # open findings on the edited files must not be silently ignored
    mems = Ledger(cfg.paths).load()
    from .audit import OPEN_LIKE
    hits = [m for m in mems.values() if m.category == "finding" and m.meta.get("finding_status", "open") in OPEN_LIKE
            and any(any(ef.endswith(mf) or mf.endswith(ef) for ef in edited) for mf in m.files)]
    result["findings"] = [f"{m.meta.get('audit_id')} — {m.text}" for m in hits[:5]]
    if hits and not any((m.meta.get("audit_id") or "") in last_text for m in hits):
        result["reasons"].append("Open flares (QA findings) exist on files you touched — address or explicitly defer each: " + "; ".join(result["findings"]))
    if result.get("reflect"):
        result["reasons"].append(
            "Record what the team learned this turn, then stop: for each durable fact, decision with its reason, constraint, or "
            "correction the user made, call cosmos_remember (kind=fact; kind=rule only for something the user stated as a rule). "
            "A bug you found is filed with cosmos_flare now - status fixed if this change fixed it, open otherwise - without asking. "
            "Task progress is not knowledge; if nothing durable was learned, say 'nothing to record'. "
            "Stopping with work unfinished? cosmos_handoff(learned, open, next) — your final message is kept automatically otherwise.")
    if result["reasons"]:
        result["block"] = True
        result["reasons"].append("Then re-read your diff against .cosmos/charter.md (self-review) and stop.")
    return result


def _security_reasons(root: Path, touched: List[str], commands: List[str]) -> List[str]:
    """What the files this turn touched carry (a credential, hidden characters, text that steers an agent in an
    instruction file), and the dependency audits a changed manifest needs."""
    from .security import audits_needed, describe, scan_file
    found = [f for rel in touched for f in scan_file(root, rel)]
    out = []
    if found:
        out.append("Security: the files you touched carry " + "; ".join(describe(f) for f in found[:6])
                   + (f" (+{len(found) - 6} more: `cosmos scan`)" if len(found) > 6 else "") + ".")
    audits = audits_needed(touched, commands)
    if audits:
        out.append("A dependency manifest changed: run the vulnerability audit and fix or name what it reports. " + " · ".join(audits))
    return out


def message(res: Dict[str, Any]) -> str:
    lines = ["cosm◎s · GATE (.cosmos/charter.md) — before you stop:"]
    lines += [f"{i}. {r}" for i, r in enumerate(res["reasons"], 1)]
    return "\n".join(lines)
