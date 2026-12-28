"""Claude Code hook handler. Reads the event JSON on stdin and never fails the developer's session by default.

It holds the turn in two cases only: the Gate at Stop (a checklist the agent then works through), and, in a
repository whose config sets "mode": "enforce", a prompt while that repository's checks fail (with the exact fix and
COSMOS_SKIP_CHECK=1 to work offline). A repository's command policy refuses single Bash commands with a reason."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config, git_author, git_head, load_config
from .extract import extract
from .privacy import path_ignored, redact
from .retrieve import format_for_agent, retrieve, top
from .store import Ledger, Observations, State, now_iso, today
from .transcript import relativize
from . import journal as _journal
from . import reader as _reader


def _log(cfg: Config, msg: str) -> None:
    try:
        cfg.paths.state.mkdir(parents=True, exist_ok=True)
        with cfg.paths.log.open("a") as fh:
            fh.write(f"{now_iso()} {msg}\n")
    except Exception:
        pass


def _log_inject(cfg: Config, event: str, text: str) -> None:
    """Context handed to an agent, measured: what cosmos costs a session in tokens is a number, not a feeling."""
    import os
    if os.environ.get("COSMOS_BENCH"):
        return                                         # `cosmos pulse --bench` times the hooks; its calls are not sessions
    try:
        cfg.paths.state.mkdir(parents=True, exist_ok=True)
        with (cfg.paths.state / "inject.log").open("a") as fh:
            fh.write(f"{now_iso()} {event} {max(1, len(text) // 4)} {text.count(chr(10) + '- ')}\n")
    except Exception:
        pass


def _session_tag(session_id: str) -> str:
    return hashlib.sha1(session_id.encode()).hexdigest()[:8] if session_id else ""


def capture(cfg: Config, event: Dict[str, Any], agent: str = "claude") -> int:
    """Incrementally extract observations from a session transcript (Claude Code by default; see adapters.py)."""
    if not cfg.get("capture.enabled", True):
        return 0
    tp = event.get("transcript_path")
    sid = event.get("session_id", "")
    if not tp or not Path(tp).exists():
        return 0
    state = State(cfg.paths)
    from .adapters import read_session
    turns, new_off = read_session(Path(tp), agent, state.offset(f"{agent}:{sid}" if agent != "claude" else sid), root=cfg.paths.root)
    if not turns:
        return 0
    root = cfg.paths.root
    for t in turns:
        t.files = [r for r in (relativize(f, root) for f in t.files) if not r.startswith(("/", "external/"))]
    from .watch import update_live
    update_live(cfg, turns, sid, agent)
    model_reads = capture_mode(cfg) == "model"
    if model_reads:
        # the model reads this range at dream time; here we keep only what must not wait: explicit rules and findings.
        # A live Claude Code turn that edited code is recorded by the agent itself at the Gate (it has the full context);
        # such ranges are not queued for a second reading.
        from .charter import gate_config
        gc = gate_config(cfg)
        reflected = (agent == "claude" and event.get("hook_event_name") in ("Stop", "SessionEnd") and gc.get("reflect", True)
                     and gc.get("enabled", True) and any(_code_file(f, gc) for t in turns for f in t.files))
        if not reflected:
            _reader.register_window(state, Path(tp), sid, agent, state.offset(f"{agent}:{sid}" if agent != "claude" else sid), new_off, event.get("since_days"))
        # only what the person marked (remember: / rule: / flare:) is a rule now; the model reads the rest in context
        obs = [o for o in extract(turns, float(cfg.get("capture.min_score", 0.5)), 10_000, imperatives=False) if o.source == "explicit"]
    else:
        obs = extract(turns, float(cfg.get("capture.min_score", 0.5)), int(cfg.get("capture.max_per_batch", 40)))
    author = git_author(root) if cfg.get("privacy.author", "git") == "git" else "anonymous"
    records: List[Dict[str, Any]] = []
    globs = cfg.ignore_globs
    for o in obs:
        files = [f for f in o.files if not path_ignored(f, globs)]
        if o.files and not files:          # every evidence file is in an ignored area
            continue
        text, fired = redact(o.text) if cfg.get("privacy.redact_secrets", True) else (o.text, [])
        if "[REDACTED" in text and o.source != "explicit":
            continue                       # a fact that needed redaction is not a fact worth keeping
        rec = o.to_dict()
        rec.update({"id": "obs_" + hashlib.sha1((text + sid + o.turn_uuid).encode()).hexdigest()[:10],
                    "text": text, "files": files, "ts": now_iso(), "author": author, "agent": agent,
                    "session": _session_tag(sid), "commit": git_head(root), "event": event.get("hook_event_name", "")})
        records.append(rec)
    if cfg.get("capture.journal", True):
        j = _journal.build(turns, root)
        if j:
            j["files"] = [f for f in j["files"] if not path_ignored(f, globs)]
            text, _ = redact(j["text"])
            j["ask"] = redact(j.get("ask") or "")[0]          # the person's words, kept verbatim otherwise: a pasted token must not be
            j.update({"id": "obs_" + hashlib.sha1((text + sid + j["turn_uuid"] + (turns[0].timestamp or "")).encode()).hexdigest()[:10],
                      "text": text, "ts": now_iso(), "author": author, "agent": agent, "session": _session_tag(sid),
                      "commit": git_head(root), "event": event.get("hook_event_name", "")})
            records.append(j)
    if records:
        Observations(cfg.paths).append(records)
    state.set_offset(f"{agent}:{sid}" if agent != "claude" else sid, new_off)
    state.save()
    return len(records)


def backfill_journal(cfg: Config, path: Path, sid: str, agent: str = "claude") -> int:
    """Re-read a whole transcript and write one journal record per agent turn (a window from one user message to the
    next). Facts are not re-extracted. Idempotent: records carry deterministic ids and existing ones are skipped."""
    from .adapters import read_session
    turns, _ = read_session(path, agent, 0, root=cfg.paths.root)
    if not turns:
        return 0
    root = cfg.paths.root
    for t in turns:
        t.files = [r for r in (relativize(f, root) for f in t.files) if not r.startswith(("/", "external/"))]
    windows: List[List] = []
    for t in turns:
        if t.role == "user" or not windows:
            windows.append([t])
        else:
            windows[-1].append(t)
    store = Observations(cfg.paths)
    have = {o.get("id") for o in store.iter_all()}
    author = git_author(root) if cfg.get("privacy.author", "git") == "git" else "anonymous"
    globs = cfg.ignore_globs
    records: List[Dict[str, Any]] = []
    for w in windows:
        j = _journal.build(w, root)
        if not j or not (j["commits"] or j["files"]):
            continue                      # backfill keeps work, not every question ever asked
        j["files"] = [f for f in j["files"] if not path_ignored(f, globs)]
        text, _ = redact(j["text"])
        j["ask"] = redact(j.get("ask") or "")[0]
        ts = next((t.timestamp for t in reversed(w) if t.timestamp), "") or now_iso()
        oid = "obs_" + hashlib.sha1((text + sid + j["turn_uuid"] + (w[0].timestamp or "")).encode()).hexdigest()[:10]
        if oid in have:
            continue
        have.add(oid)
        j.update({"id": oid, "text": text, "ts": ts[:19] + "Z" if len(ts) >= 19 else ts, "author": author, "agent": agent,
                  "session": _session_tag(sid), "commit": "", "event": "backfill"})
        records.append(j)
    if records:
        store.append(records)
    return len(records)


def _code_file(rel: str, gc: Dict[str, Any]) -> bool:
    from .gate import _matches
    return not _matches(rel, gc.get("skip_globs", [])) and _matches(rel, gc.get("code_globs", ["**/*"]))


def capture_mode(cfg: Config) -> str:
    """model: hooks mark transcript ranges and the model reads them at dream time (default whenever a provider is
    configured). heuristic: the old regex extraction inside the hook."""
    mode = str(cfg.get("capture.mode", "auto"))
    if mode in ("model", "heuristic"):
        return mode
    import os
    if os.environ.get("COSMOS_LLM_PROVIDER") == "none" or (cfg.get("llm.provider") == "none"):
        return "heuristic"
    if os.environ.get("ANTHROPIC_API_KEY") or (cfg.get("llm.provider") or "auto") not in ("auto", "claude-code"):
        return "model"
    import shutil
    return "model" if shutil.which("claude") else "heuristic"


def pending_count(cfg: Config) -> int:
    state = State(cfg.paths)
    return sum(1 for o in Observations(cfg.paths).iter_all() if o.get("id") and not state.is_dreamed(o["id"])) + _reader.windows_waiting(state)


def should_auto_dream(cfg: Config, pending: int, now: Optional[float] = None) -> bool:
    """Dream by itself when enough is waiting, or when something is waiting and the last dream is old."""
    import time
    if not cfg.get("dream.auto", True) or pending <= 0:
        return False
    if pending >= int(cfg.get("dream.auto_after", 25)):
        return True
    d = cfg.paths.state / "dreams"
    last = max((p.stat().st_mtime for p in d.glob("*.json")), default=0.0) if d.exists() else 0.0
    started = cfg.paths.state / "dream.started"         # a dream that changed nothing leaves no record: count the attempt too
    last = max(last, started.stat().st_mtime if started.exists() else 0.0)
    age = (now or time.time()) - last
    if _reader.windows_waiting(State(cfg.paths)) and age >= float(cfg.get("dream.backlog_hours", 1)) * 3600:
        return True      # the model still has session ranges to read: keep draining, one run an hour
    return age >= float(cfg.get("dream.auto_hours", 6)) * 3600


def auto_dream(cfg: Config) -> bool:
    """Start `cosmos dream --auto` detached so the hook returns in milliseconds. One at a time (lock file)."""
    import os, subprocess, time
    if os.environ.get("COSMOS_NO_BACKGROUND"):
        return False
    lock = cfg.paths.state / "dream.lock"
    try:
        cfg.paths.state.mkdir(parents=True, exist_ok=True)
        if not take_dream_lock(lock):
            return False
        (cfg.paths.state / "dream.started").write_text(str(time.time()))
        wrapper = cfg.paths.cosmos / "cosmosw"
        cmd = [sys.executable, str(wrapper), "dream", "--auto"] if wrapper.exists() else [sys.executable, "-m", "cosmos", "dream", "--auto"]
        log = (cfg.paths.state / "dream.log").open("a")
        subprocess.Popen(cmd, cwd=str(cfg.paths.root), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True, env={**os.environ, "COSMOS_AUTO_DREAM": "1"})
        return True
    except Exception:
        try:
            lock.unlink()
        except Exception:
            pass
        return False


def session_start(cfg: Config) -> str:
    from .charter import summary
    from .atlas import check
    mems = Ledger(cfg.paths).load()
    k = int(cfg.get("retrieval.session_start_max", 10))
    parts = []
    ch = summary(cfg, mems)
    if ch:
        parts.append("cosm◎s · CHARTER (the team's working agreement — follow it over personal style):\n" + ch)
    facts = format_for_agent(top(mems, k), "cosm◎s · LEDGER (highest-signal team facts, grouped by lane in .cosmos/ledger/_index.md):")
    if facts:
        parts.append(facts)
    from .handoff import latest as latest_handoff
    h = latest_handoff(cfg)
    if h:
        parts.append(h)
    try:
        from .sync import merged_into_head
        m = merged_into_head(cfg.paths.root)
        if m:
            parts.append(f"cosm◎s · ⚠ this branch has the `cosmos` ledger branch merged into it (merge {m}): charter.md, ledger/ and vendor/ now sit "
                         f"at the repository root. Tell the user before anything else; the fix is `git revert -m 1 {m}` on this branch. "
                         "Never merge the `cosmos` branch again.")
    except Exception:
        pass
    import os
    healed = heal_hooks(cfg)
    if healed:
        parts.append("cosm◎s · " + "; ".join(healed) + ": an older cosmos had replaced them, so sessions opened above a repository got no cosmos. "
                     "Tell the user once; `python3 -m pip install --upgrade cosmos-dev` stops it happening again.")
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "claude-desktop":
        from .connect import desktop_pins
        for msg in desktop_pins(cfg.paths.root):
            parts.insert(0, f"cosm◎s · ⚠ {msg}. Until then, record for THIS repository with the command line, not the cosmos_* tools: "
                            "`python3 .cosmos/cosmosw remember \"…\"` · `python3 .cosmos/cosmosw flares add \"high: … @ path:line\"` · "
                            "`python3 .cosmos/cosmosw search …`. Tell the user once.")
    at = check(cfg)
    if at.get("exists"):
        drift = f" ⚠ {len(at['drift'])+len(at['missing'])} source file(s) changed since — run `cosmos atlas`" if (at["drift"] or at["missing"]) else ""
        parts.append(f"cosm◎s · ATLAS: architecture diagrams in .cosmos/ledger/atlas/ (generated {at['generated']} at {at['commit']}){drift}. Consult containers.md before structural changes.")
    return _fit("\n\n".join(parts), int(cfg.get("retrieval.session_start_chars", 9000)))


HOOK_TEXT_CAP = 10000   # Claude Code replaces longer hook text with a file path and a 2,000-character preview


def _fit(text: str, budget: int) -> str:
    """Keep a briefing under the hook cap, cutting from the end (the Charter and the warnings come first)."""
    budget = min(budget, HOOK_TEXT_CAP - 200)
    if len(text) <= budget:
        return text
    return text[:budget].rsplit("\n", 1)[0] + "\n(cosm◎s · briefing cut to fit the hook limit: the rest is in .cosmos/charter.md and cosmos_recall)"


def _briefed(cfg: Config, sid: str) -> bool:
    return sid in (State(cfg.paths).data.get("briefed") or {})


def _mark_briefed(cfg: Config, sid: str) -> None:
    """Remember which sessions have had the session-start briefing (the newest 200)."""
    if not sid:
        return
    st = State(cfg.paths)
    b = st.data.get("briefed") or {}
    b[sid] = now_iso()
    st.data["briefed"] = dict(sorted(b.items(), key=lambda kv: kv[1])[-200:])
    st.save()


def prompt_context(cfg: Config, event: Dict[str, Any]) -> str:
    prompt = str(event.get("prompt", ""))
    if not prompt.strip():
        return ""
    for pfx in cfg.get("capture.explicit_prefixes", []):
        if prompt.lower().startswith(pfx):
            return ""   # explicit memory instruction; capture handles it on Stop
    mems = Ledger(cfg.paths).load()
    hits = retrieve(mems, prompt, k=int(cfg.get("retrieval.prompt_max", 6)))
    return format_for_agent(hits, "cosm◎s · what the team knows about this request:")


def take_dream_lock(lock: Path) -> bool:
    """One dream at a time, per repository. The lock is created atomically and holds the dream's pid (the dream
    writes its own on start); it is stale only when that process is gone, or after 6 hours. A lock that expired by age
    alone let a dream slowed past 30 minutes start a second, which slowed both: one project ran five at once on
    2026-10-02 and processed the same batch twice."""
    import os, time
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                pid = int((lock.read_text().split() or ["0"])[0])
                age = time.time() - lock.stat().st_mtime
            except (OSError, ValueError):
                pid, age = 0, 0.0
            if (pid and _pid_alive(pid) and age < 6 * 3600) or (not pid and age < 60):
                return False                           # a dream is running (or its lock is being written right now)
            try:
                lock.unlink()
            except OSError:
                return False
    return False


def _pid_alive(pid: int) -> bool:
    import os
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def watcher_running(cfg: Config) -> bool:
    lock = cfg.paths.state / "watch.lock"
    try:
        return lock.exists() and _pid_alive(int(lock.read_text().split()[0]))
    except Exception:
        return False


def ensure_watcher(cfg: Config) -> bool:
    """Start the repo's watcher in the background if none is running. It exits by itself after two idle hours,
    so nothing is left behind; the next session start brings it back."""
    import os, subprocess
    if os.environ.get("COSMOS_NO_BACKGROUND") or not cfg.get("watch.auto", True) or watcher_running(cfg):
        return False
    try:
        cfg.paths.state.mkdir(parents=True, exist_ok=True)
        wrapper = cfg.paths.cosmos / "cosmosw"
        cmd = [sys.executable, str(wrapper), "watch", "--daemon"] if wrapper.exists() else [sys.executable, "-m", "cosmos", "watch", "--daemon"]
        log = (cfg.paths.state / "watch.log").open("a")
        subprocess.Popen(cmd, cwd=str(cfg.paths.root), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                         env={**os.environ, "COSMOS_WATCH_DAEMON": "1"})
        return True
    except Exception:
        return False


def _vendored_fingerprint(pkg_dir: Path) -> str:
    h = hashlib.sha1()
    for name in ("__init__.py", "hooks.py", "dream.py", "ui.py", "reader.py", "watch.py", "gate.py"):
        p = pkg_dir / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


def auto_refresh(cfg: Config) -> bool:
    """When this machine runs a newer cosmos than the copy committed in .cosmos/vendor, refresh the vendored copy and
    the hook entries, so teammates and worktrees get the new behaviour on the next pull. Never touches a repo whose
    installed copy IS the vendored one."""
    if os.environ.get("COSMOS_NO_BACKGROUND"):
        return False                                   # a container or one-off run never rewrites the repository's copy
    try:
        here = Path(__file__).resolve().parent
        vend = cfg.paths.cosmos / "vendor" / "cosmos"
        if not vend.exists() or here == vend.resolve() or ".cosmos" in here.parts:
            return False
        if _vendored_fingerprint(here) == _vendored_fingerprint(vend):
            return False
        from .wrapper import vendor, write_wrapper
        write_wrapper(cfg.paths.cosmos)
        vendor(cfg.paths.cosmos)
        install_hooks(cfg.paths.claude_settings)
        _log(cfg, "vendored copy and hooks refreshed from the installed cosmos")
        return True
    except Exception:
        return False


def _edit_text(inp: Dict[str, Any]) -> str:
    """The code an edit replaces and writes: what the agent is about to change, used to pick the facts that matter."""
    parts = [str(inp.get(k, "")) for k in ("old_string", "new_string", "content", "new_source")]
    parts += [str(e.get(k, "")) for e in (inp.get("edits") or []) if isinstance(e, dict) for k in ("old_string", "new_string")]
    return " ".join(parts)[:4000]


def file_context(cfg: Config, event: Dict[str, Any], mems: Optional[Dict[str, Memory]] = None, record: bool = True) -> str:
    """What the team knows about the code the agent is about to change: open flares on the file, its explicit rules,
    and the facts that match the edit itself (a file can carry a hundred facts; the one about the function being
    changed is the one that matters). Each fact and flare is shown once per session, so a later edit elsewhere in
    the same file still brings what is relevant there."""
    inp = event.get("tool_input") or {}
    fp = inp.get("file_path") or inp.get("notebook_path")
    if not fp:
        return ""
    rel = relativize(str(fp), cfg.paths.root)
    if rel.startswith(("/", "external/", "../")):
        return ""
    state = State(cfg.paths)
    sid = event.get("session_id", "") or "-"
    shown = set(state.data.setdefault("shown_facts", {}).setdefault(sid, [])) if record else set()
    mems = mems if mems is not None else Ledger(cfg.paths).load()
    from .audit import OPEN_LIKE
    def anchored(m: Memory) -> bool:                   # the file itself, or a folder that contains it (`frontend/src/`)
        return any(rel.endswith(f) or f.endswith(rel) or (f.endswith("/") and ("/" + rel).find("/" + f) >= 0) for f in m.files)
    flares = [m for m in mems.values() if m.category == "finding" and m.meta.get("finding_status", "open") in OPEN_LIKE
              and anchored(m) and m.id not in shown][:3]
    pool = {m.id: m for m in mems.values() if m.category != "finding" and m.status == "active" and anchored(m) and m.id not in shown}
    k = int(cfg.get("retrieval.file_max", 4))
    rules = sorted((m for m in pool.values() if m.source == "explicit"), key=lambda m: -m.importance)[:2]
    rest = {i: m for i, m in pool.items() if m not in rules}
    matched = retrieve(rest, rel.rsplit("/", 1)[-1] + " " + _edit_text(inp), paths=[rel], k=k)
    if len(matched) < k - len(rules):                  # nothing in the edit to match on (a new file): the weightiest
        matched += [m for m in sorted(rest.values(), key=lambda m: -m.importance * m.confidence) if m not in matched]
    facts = (rules + matched)[:max(k, len(rules))]
    if not flares and not facts:
        return ""
    if not record:
        return _file_lines(rel, flares, facts)
    ids = state.data["shown_facts"][sid]
    ids += [m.id for m in flares + facts]
    if len(ids) > 600:
        del ids[:300]
    sessions = state.data["shown_facts"]
    if len(sessions) > 50:                            # keep the newest sessions only
        for old in list(sessions)[:-50]:
            del sessions[old]
    state.save()
    return _file_lines(rel, flares, facts)


_FACT_LINE = re.compile(r"^- \[[^\]]+\] (.+?)(?: — `[^`]*`)? · (mem_\w+)", re.M)


def _short(text: str, n: int = 48) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def notice(name: str, out: str) -> str:
    """The one line the person sees when cosmos puts something in front of the agent (the agent gets all of `out`).
    Without it the recall is invisible: hook context reaches the model, never the screen."""
    if name == "SessionStart":
        facts = len({i for _, i in _FACT_LINE.findall(out)})
        bits = (["the Charter"] if "CHARTER" in out else []) + ([f"{facts} facts and rules" if facts != 1 else "1 fact"] if facts else [])
        bits += ["the last handoff"] if "WAS LEFT" in out else []
        warn = " · ⚠ see the first line of the briefing" if out.startswith("cosm◎s · ⚠") else ""
        return ("cosm◎s · loaded " + ", ".join(bits) + warn) if bits else ""
    if name == "PreToolUse":
        flares = out.count("\n- open flare ")
        notes = out.count("\n- ") - flares
        m = re.match(r"cosm◎s · before you change `([^`]+)`", out)
        what = " and ".join(x for x in (f"{flares} open flare{'s' * (flares != 1)}" if flares else "",
                                         f"{notes} note{'s' * (notes != 1)}" if notes else "") if x)
        return f"cosm◎s · {what} on {m.group(1)}" if m and what else ""
    hits = list(dict.fromkeys(t for t, _ in _FACT_LINE.findall(out)))
    if not hits:
        return "cosm◎s · pointed this session at the team's memory" if out.strip() else ""
    more = f" · +{len(hits) - 3} more" if len(hits) > 3 else ""
    return f"cosm◎s · recalled {len(hits)}: " + " · ".join(_short(t) for t in hits[:3]) + more


def _say(cfg: Config, name: str, out: str) -> None:
    """Hook output: the context for the model, and a one-line notice for the person (Claude Code shows a hook's
    systemMessage). Codex reads plain text, and `ui.notices: false` turns the line off."""
    import os
    line = notice(name, out) if cfg.get("ui.notices", True) and os.environ.get("COSMOS_AGENT") not in ("codex", "opencode") else ""
    if not line:
        print(out)
        return
    print(json.dumps({"systemMessage": line, "hookSpecificOutput": {"hookEventName": name, "additionalContext": out}}, ensure_ascii=False))


def _file_lines(rel: str, flares: List[Memory], facts: List[Memory]) -> str:
    lines = [f"cosm◎s · before you change `{rel}`:"]
    lines += [f"- open flare {m.meta.get('audit_id')} [{m.meta.get('severity')}]: {m.text}" for m in flares]
    lines += [f"- {'rule' if m.source == 'explicit' else m.category}: {m.text}" for m in facts]
    if flares:
        lines.append("Address or explicitly defer each open flare; a bug you fix here is filed fixed via cosmos_flare, without asking.")
    return "\n".join(lines)


def _linked_worktree(root: Path) -> bool:
    """A second checkout (git worktree add) of a repository whose main checkout is elsewhere."""
    import subprocess
    try:
        out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    common = out.stdout.strip()
    return out.returncode == 0 and bool(common) and Path(common).resolve().parent != root.resolve()


def _parent_session(cfg: Config, event: Dict[str, Any], name: str) -> int:
    """A session opened in a folder that holds this repository among others: one line saying where the team's memory
    is (not every repository's whole briefing), the facts for a prompt that names this repository, and the watcher,
    which captures the turns that touched it."""
    repo = cfg.paths.root.name
    sid = event.get("session_id", "")
    out = ""
    if name == "SessionStart" or (sid and not _briefed(cfg, sid)):
        out = (f"cosm◎s · {repo}/ keeps its team memory in {repo}/.cosmos: before changing code there, read {repo}/.cosmos/charter.md "
               f"and call cosmos_recall (or `python3 {repo}/.cosmos/cosmosw search …`).")
        _mark_briefed(cfg, sid)
    if name == "UserPromptSubmit" and re.search(r"\b%s\b" % re.escape(repo), str(event.get("prompt", "")), re.I):
        facts = prompt_context(cfg, event)
        out = (out + "\n\n" + facts).strip() if facts else out
    if out:
        _say(cfg, name, out)
        _log_inject(cfg, name, out)
    if ensure_watcher(cfg):
        _log(cfg, "watcher started (session opened in a parent folder)")
    return 0


def handle(stdin_text: str) -> int:
    import os
    if os.environ.get("COSMOS_HOOKS_OFF"):
        return 0                                       # cosmos's own headless runs (the Atlas deep pass) do not capture or gate themselves
    try:
        event = json.loads(stdin_text) if stdin_text.strip() else {}
    except Exception:
        return 0
    enforce = False
    try:
        import os
        parent = bool(os.environ.get("COSMOS_PARENT_SESSION"))   # opened in a folder above this repository (cosmosw chdir'd here)
        cwd = Path.cwd() if parent else Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or Path.cwd())
        cfg = load_config(cwd)
        if not cfg.paths.config.exists():
            return 0
        name = event.get("hook_event_name", "")
        if parent and _linked_worktree(cfg.paths.root):
            return 0                                   # the main checkout answers for the repository and all its worktrees
        from .gates import block_message, check_command, enforcing, health
        enforce = enforcing(cfg)
        if name == "PreToolUse" and event.get("tool_name") == "Bash":
            why = check_command(cfg, str((event.get("tool_input") or {}).get("command", "")))
            if why:
                _log(cfg, f"policy refused a command: {why}")
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                         "permissionDecisionReason": f"cosm◎s · {why}"}}, ensure_ascii=False))
            return 0
        if enforce and name in ("SessionStart", "UserPromptSubmit"):
            problems = health(cfg)
            if problems:
                msg = block_message(cfg, problems)
                _log(cfg, f"{name}: enforce, {len(problems)} check(s) failed")
                if name == "UserPromptSubmit":
                    print(msg, file=sys.stderr)
                    return 2                           # enforce: the prompt waits until the repository is healthy
                _say(cfg, name, msg)                   # a session start cannot be refused; its first prompt will be
                return 0
        if parent and name in ("SessionStart", "UserPromptSubmit"):
            return _parent_session(cfg, event, name)
        if name == "SessionStart":
            out = session_start(cfg)
            if out:
                _say(cfg, name, out)
                _log_inject(cfg, name, out)
            _mark_briefed(cfg, event.get("session_id", ""))
            auto_refresh(cfg)
            from .upgrade import maybe_background
            if maybe_background(cfg):
                _log(cfg, "release check / repairs started in the background")
            if ensure_watcher(cfg):
                _log(cfg, "watcher started")
        elif name == "UserPromptSubmit":
            out = prompt_context(cfg, event)
            sid = event.get("session_id", "")
            if sid and not _briefed(cfg, sid):
                # cosmos arrived after this session started (init mid-session, or hooks added later): brief it now
                late = session_start(cfg)
                out = (late + "\n\n" + out) if (late and out) else (late or out)
                _mark_briefed(cfg, sid)
                if ensure_watcher(cfg):
                    _log(cfg, "watcher started")
            if out:
                _say(cfg, name, out)
                _log_inject(cfg, name, out)
        elif name == "PreToolUse":
            out = file_context(cfg, event)
            if out:
                line = notice(name, out) if cfg.get("ui.notices", True) and os.environ.get("COSMOS_AGENT") not in ("codex", "opencode") else ""
                print(json.dumps({**({"systemMessage": line} if line else {}),
                                  "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": out}}, ensure_ascii=False))
                _log_inject(cfg, name, out)
        elif name in ("Stop", "SessionEnd", "PreCompact", "PostToolUse", "SubagentStop"):
            n = capture(cfg, event)
            if n:
                _log(cfg, f"{name}: captured {n} observation(s)")
            if name == "Stop" and event.get("last_assistant_message") and (n or not parent):
                from .handoff import record_auto
                record_auto(cfg, str(event.get("last_assistant_message")), event)
            if name in ("Stop", "SessionEnd") and event.get("hook_event_name") != "manual":
                pend = pending_count(cfg)
                if should_auto_dream(cfg, pend) and auto_dream(cfg):
                    _log(cfg, f"auto-dream started ({pend} observations waiting)")
            if name == "Stop":
                from .gate import evaluate, message
                res = evaluate(cfg, event)
                for note in res.get("lane_notes") or []:
                    _log(cfg, note)
                if res["block"]:
                    _log(cfg, f"Gate held the turn: {len(res['reasons'])-1} issue(s) on {len(res['edited'])} file(s)")
                    print(message(res), file=sys.stderr)
                    return 2   # the Gate's hold: Claude continues with the checklist
        return 0
    except Exception as e:
        try:
            cfg = load_config()
            _log(cfg, "hook error: " + traceback.format_exc().replace("\n", " | "))
        except Exception:
            pass
        if enforce and event.get("hook_event_name") == "UserPromptSubmit":
            from .gates import crash_message
            print(crash_message(f"{type(e).__name__}: {e}"), file=sys.stderr)
            return 2                                   # enforce fails closed: a broken cosmos is fixed, not worked around
        return 0   # never break the developer's session


from .wrapper import HOOK_CMD as HOOK_COMMAND


STOP_TIMEOUT = 600   # seconds: the Stop hook may run a lane's tests (lanes[].timeout, 120 s by default)


def hook_entries(command: str = HOOK_COMMAND) -> Dict[str, Any]:
    h = lambda timeout: [{"type": "command", "command": command, "timeout": timeout}]
    return {
        "SessionStart": [{"hooks": h(10)}],
        "UserPromptSubmit": [{"hooks": h(10)}],
        "PreToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash", "hooks": h(10)}],
        "Stop": [{"hooks": h(STOP_TIMEOUT)}],
        "PreCompact": [{"hooks": h(20)}],
        "SessionEnd": [{"hooks": h(20)}],
    }


def install_hooks(settings_path: Path, command: str = HOOK_COMMAND) -> bool:
    """Merge cosmos hooks into .claude/settings.json without touching other hooks. Returns True if changed."""
    settings: Dict[str, Any] = {}
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text() or "{}")
        except Exception:
            raise SystemExit(f"{settings_path} is not valid JSON; fix it or remove it and re-run.")
    hooks = settings.setdefault("hooks", {})
    theirs = [h.get("command", "") for es in hooks.values() for e in es for h in e.get("hooks", []) if "cosmos" in h.get("command", "")]
    if any(hook_generation(c) > hook_generation(command) for c in theirs):
        return False                                   # a newer cosmos wrote these: an older one never touches them
    changed = False
    for ev, entries in hook_entries(command).items():
        existing = hooks.setdefault(ev, [])
        ours = [e for e in existing if any("cosmos" in h.get("command", "") and "hook" in h.get("command", "") for h in e.get("hooks", []))]
        if not ours:
            existing.extend(entries)
            changed = True
        else:   # migrate an older cosmos entry in place: command, matcher and timeout; never downgrade a newer one
            want = entries[0]
            for e in ours:
                for h in e.get("hooks", []):
                    if "cosmos" not in h.get("command", "") or hook_generation(h["command"]) > hook_generation(command):
                        continue
                    for k, v in want["hooks"][0].items():
                        if h.get(k) != v:
                            h[k] = v
                            changed = True
                if "matcher" in want and e.get("matcher") != want["matcher"]:
                    e["matcher"] = want["matcher"]
                    changed = True
    if changed:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(settings, indent=2) + "\n")
    return changed


def hook_generation(command: str) -> int:
    """The generation a cosmos hook command was written with; 0 for commands from before generations existed."""
    m = re.search(r"cosmos-hooks (\d+)", command or "")
    return int(m.group(1)) if m else 0


def user_settings_path() -> Path:
    return Path(os.environ.get("COSMOS_USER_SETTINGS") or (Path.home() / ".claude" / "settings.json"))


def stale_hooks(settings_path: Path) -> bool:
    """Cosmos hooks in this settings file that an older cosmos wrote (older generation than this one)."""
    try:
        hooks = json.loads(settings_path.read_text() or "{}").get("hooks", {})
    except (OSError, ValueError):
        return False
    cmds = [h.get("command", "") for entries in hooks.values() for e in entries for h in e.get("hooks", [])
            if "cosmos" in h.get("command", "") and "hook" in h.get("command", "")]
    return bool(cmds) and min(hook_generation(c) for c in cmds) < hook_generation(HOOK_COMMAND)


def heal_hooks(cfg: Config) -> List[str]:
    """Put back hook commands an older cosmos wrote over newer ones (user level and this repository). Cheap: two small
    JSON reads; writes only when something is stale."""
    out = []
    for label, p in (("user", user_settings_path()), ("repository", cfg.paths.claude_settings)):
        try:
            if p.exists() and stale_hooks(p) and install_hooks(p):
                out.append(f"{label} hooks restored to generation {hook_generation(HOOK_COMMAND)} ({p})")
        except (OSError, SystemExit):
            continue
    if out:
        try:
            with (cfg.paths.state / "hook.log").open("a") as f:
                f.write("".join(f"{today()} heal: {o}\n" for o in out))
        except OSError:
            pass
    return out


def uninstall_hooks(settings_path: Path, command: str = HOOK_COMMAND) -> bool:
    if not settings_path.exists():
        return False
    settings = json.loads(settings_path.read_text() or "{}")
    hooks = settings.get("hooks", {})
    changed = False
    for ev in list(hooks):
        kept = [e for e in hooks[ev] if not any("cosmos" in h.get("command", "") and "hook" in h.get("command", "") for h in e.get("hooks", []))]
        if len(kept) != len(hooks[ev]):
            changed = True
        if kept:
            hooks[ev] = kept
        else:
            del hooks[ev]
    if changed:
        settings_path.write_text(json.dumps(settings, indent=2) + "\n")
    return changed
