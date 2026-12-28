"""cosmos CLI. Fast paths (status/hook) touch no LLM and finish in tens of milliseconds."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import webbrowser
from datetime import date
from pathlib import Path
from typing import List, Optional

from . import __version__
from .config import Config, find_repo_root, load_config
from .store import Ledger, Memory, Observations, State, make_id, today

C = {"g": "\033[32m", "y": "\033[33m", "r": "\033[31m", "b": "\033[34m", "d": "\033[2m", "x": "\033[0m", "B": "\033[1m"}


def col(s: str, c: str) -> str:
    return f"{C[c]}{s}{C['x']}" if sys.stdout.isatty() else s


def _require(cfg: Config) -> None:
    if not cfg.paths.config.exists():
        raise SystemExit(col("cosmos is not initialized here. Run: cosmos init", "y"))


def _find(mems, key: str) -> Optional[Memory]:
    if key in mems:
        return mems[key]
    for m in mems.values():
        if m.id.startswith(key) or m.id.endswith(key):
            return m
    k = key.lower()
    hits = [m for m in mems.values() if k in m.text.lower()]
    return hits[0] if len(hits) == 1 else (min(hits, key=lambda m: len(m.text)) if hits else None)


def _finish(cfg: Config, mems) -> None:
    from .render import render_all
    Ledger(cfg.paths).save_all(mems.values())
    render_all(cfg, mems)


# ---------------------------------------------------------------- commands
def cmd_init(a) -> int:
    from .hooks import install_hooks
    from .obsidian import prepare_vault
    from .render import render_all
    root = find_repo_root(Path(a.path) if a.path else None)
    from . import sync as _sync
    branch_note = ""
    if getattr(a, "branch", False) and (root / ".git").exists():
        # opt-in: the ledger on its own `cosmos` branch, pushed by itself
        if (root / ".cosmos").exists() and not _sync.is_branch_mode(load_config(root)):
            ok, msg = _sync.migrate(root)
        else:
            ok, msg = _sync.attach(root)
        branch_note = "ledger lives on the `cosmos` branch (.cosmos/ is a worktree of it)" if ok else f"could not attach the ledger branch: {msg}"
        _sync.ensure_ignored(root)
    elif (root / ".cosmos" / ".git").is_file():
        ok, msg = _sync.to_inline(root)
        branch_note = "the ledger now lives in this branch (.cosmos/ is committed here and travels with every branch made from it)" if ok else f"could not move the ledger into this branch: {msg}"
    cfg = load_config(root)
    fresh = not cfg.paths.config.exists()
    cfg.paths.ensure()
    if fresh:
        cfg.save()
    if not _sync.is_branch_mode(cfg):
        _sync.write_inline_files(root)                 # .cosmos/state/ stays local; append-only files merge by union
        _sync.unignore(root)
    from .wrapper import hook_command, vendor, write_wrapper
    write_wrapper(cfg.paths.cosmos)
    if not a.no_vendor:
        vendor(cfg.paths.cosmos)
    command = a.command or hook_command(root)
    hooks_changed = install_hooks(cfg.paths.claude_settings, command)
    prepare_vault(cfg)
    from .charter import ensure as ensure_charter
    from .atlas import build as build_atlas
    ensure_charter(cfg)
    inv = build_atlas(cfg)
    from .adapters import AGENTS
    from .connect import connect as _connect
    from .adapters import default_agents
    _connect(cfg, default_agents())                   # every agent's instruction file + MCP config, not only Claude's
    render_all(cfg, Ledger(cfg.paths).load())
    # user-level hooks: any checkout or worktree of any cosmos repo on this machine is covered, whatever the branch has
    import os
    user_hooks = False if (a.no_user_hooks or os.environ.get("COSMOS_NO_BACKGROUND")) else install_hooks(Path.home() / ".claude" / "settings.json", command)
    # seed from what already exists: the journal of past work, and the recent history marked for the model
    seeded = ""
    if not a.no_seed:
        from .adapters import find_claude_sessions
        from .hooks import auto_dream, backfill_journal, capture, ensure_watcher
        sessions = find_claude_sessions(root)
        j = sum(backfill_journal(cfg, p, sid) for p, sid in sessions)
        n = sum(capture(cfg, {"transcript_path": str(p), "session_id": sid, "hook_event_name": "manual", "cwd": str(root), "since_days": 14}) for p, sid in sessions)
        if sessions:
            seeded = f"{len(sessions)} past session(s) found · {j} journal entries · recent history marked for the model"
            auto_dream(cfg)                            # first dream starts now, in the background
        ensure_watcher(cfg)
    if _sync.is_branch_mode(cfg):
        _sync.commit(root, "cosmos: init")
        _sync.sync_background(cfg, "cosmos: init")
    elif (root / ".git").exists() and not os.environ.get("COSMOS_NO_BACKGROUND"):
        wiring = [".gitignore", ".claude/settings.json", ".claude/commands", ".mcp.json", "CLAUDE.md", "AGENTS.md", "GEMINI.md",
                  ".cursor/rules", ".cursor/mcp.json", ".cursor/commands", ".gemini/settings.json", ".gemini/commands", ".vscode/mcp.json",
                  ".github/copilot-instructions.md", ".github/prompts", ".clinerules", ".windsurfrules", ".windsurf/workflows"]
        if _sync.commit_inline(root, "cosmos: init", [w for w in wiring if (root / w).exists()]):
            branch_note = branch_note or "committed .cosmos/ to this branch: every branch made from it carries the team memory"
    print(col("✓", "g"), "cosmos", "initialized" if fresh else "already initialized", "in", root)
    if branch_note:
        print(col("✓", "g"), branch_note)
    print(col("✓", "g"), ".cosmos/charter.md (team working agreement + Gate rules) · slash commands /cosmos /recall /remember /flare /flares /qa /reconcile /lanes /horizon /handoff /atlas for Claude Code, Gemini CLI, Cursor, Copilot and Windsurf")
    print(col("✓", "g"), f"atlas built: {len(inv['apps'])} apps · {len(inv['services'])} services · {len(inv['stores'])} stores · {len(inv['k8s'])} k8s objects · {sum(len(a['endpoints']) for a in inv['api'])} endpoints")
    print(col("✓", "g"), ".cosmos/  (config.json, ledger/, observations/, state/)" + (" · on branch `cosmos`, pushed by itself" if _sync.is_branch_mode(cfg) else " · committed in this branch; cosmos commits it every 10 minutes while you work, you push it with your branch"))
    print(col("✓", "g"), f".claude/settings.json hooks {'installed' if hooks_changed else 'present'} → `{command}`")
    print(col("✓", "g"), ".cosmos/cosmosw wrapper" + ("" if a.no_vendor else " + vendored copy → teammates need no install: git clone && claude"))
    print(col("✓", "g"), "instruction files for every agent (CLAUDE.md, AGENTS.md, GEMINI.md, Cursor, Copilot, Cline, Windsurf) · MCP configs → `cosmos mcp`")
    print(col("✓", "g"), f"user-level hooks {'installed' if user_hooks else 'present'} in ~/.claude/settings.json → every worktree and checkout is covered")
    if seeded:
        print(col("✓", "g"), seeded + " · first dream running in the background")
    if os.environ.get("COSMOS_NO_BACKGROUND") or a.no_seed:
        print(col("·", "d"), "watcher not started (COSMOS_NO_BACKGROUND or --no-seed): the next session start, `cosmos ui` or `cosmos watch` starts it")
    else:
        print(col("✓", "g"), "watcher running in the background: follows Claude Code, Codex and Gemini sessions here; dreams start themselves")
    print()
    print("That is all. Work with your agent. Look at it with:  cosmos ui")
    return 0


def cmd_status(a) -> int:
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    state = State(cfg.paths)
    pending = sum(1 for o in Observations(cfg.paths).iter_all() if o.get("id") and not state.is_dreamed(o["id"]))
    by_status = {}
    for m in mems.values():
        by_status[m.status] = by_status.get(m.status, 0) + 1
    if a.json:
        print(json.dumps({"root": str(cfg.paths.root), "memories": len(mems), "by_status": by_status, "pending_observations": pending}))
        return 0
    print(col(f"cosmos {__version__}", "B"), col(str(cfg.paths.root), "d"))
    print(f"  memories            {len(mems)}   " + " ".join(f"{k}={v}" for k, v in sorted(by_status.items())))
    print(f"  pending observations {pending}" + (col("   → run `cosmos dream`", "y") if pending else ""))
    hooks = cfg.paths.claude_settings.exists() and "cosmos" in cfg.paths.claude_settings.read_text()
    print(f"  hooks               {'installed' if hooks else col('missing (cosmos init)', 'y')}")
    return 0


def cmd_hook(a) -> int:
    from .hooks import handle
    return handle(sys.stdin.read())


def cmd_capture(a) -> int:
    """Capture from session logs of any agent: Claude Code (default), Codex, Gemini/Antigravity, or a file."""
    from .adapters import find_claude_sessions, find_codex_sessions, find_gemini_sessions
    from .hooks import capture
    cfg = load_config(); _require(cfg)
    jobs: List[tuple] = []
    if getattr(a, "opencode_stream", None):
        from .opencode import transcript_from_stream
        sid, tp, _ = transcript_from_stream(cfg.paths.root, Path(a.opencode_stream), a.prompt or "")
        jobs = [(tp, "claude", sid)]                   # the transcript is written in the format the Claude reader takes
    elif a.transcript:
        jobs = [(Path(a.transcript), a.agent if a.agent != "all" else "claude", Path(a.transcript).stem)]
    else:
        agents = ["claude", "codex", "gemini"] if a.agent == "all" else [a.agent]
        if "claude" in agents:
            jobs += [(p, "claude", sid) for p, sid in find_claude_sessions(cfg.paths.root)]   # main sessions + subagents
        if "codex" in agents:
            jobs += [(p, "codex", p.stem) for p in find_codex_sessions(cfg.paths.root)]
        if "gemini" in agents:
            jobs += [(p, "gemini", p.stem) for p in find_gemini_sessions(cfg.paths.root)]
        if not jobs:
            print(col(f"no {a.agent} sessions found for {cfg.paths.root}", "y")); return 1
    total = 0; per: Dict[str, int] = {}
    if getattr(a, "rebuild_journal", False):
        from .hooks import backfill_journal
        for p, agent, sid in jobs:
            n = backfill_journal(cfg, p, sid, agent); total += n
            if a.verbose and n:
                print(f"  [{agent}] {p.name}: {n} journal entr{'y' if n == 1 else 'ies'}")
        print(col("✓", "g"), f"journal rebuilt: {total} entr{'y' if total == 1 else 'ies'} from {len(jobs)} session(s) — cosmos dream writes them to .cosmos/ledger/journal/")
        return 0
    if getattr(a, "reread", False):
        from .store import State
        st = State(cfg.paths)
        for p, agent, sid in jobs:
            st.set_offset(f"{agent}:{sid}" if agent != "claude" else sid, 0)
        st.save()
    for p, agent, sid in jobs:
        n = capture(cfg, {"transcript_path": str(p), "session_id": sid, "hook_event_name": "manual", "cwd": str(cfg.paths.root), "since_days": a.days}, agent)
        total += n; per[agent] = per.get(agent, 0) + n
        if a.verbose:
            print(f"  [{agent}] {p.name}: {n}")
    print(col("✓", "g"), f"captured {total} observation(s) from {len(jobs)} session(s) — " + ", ".join(f"{k} {v}" for k, v in per.items()))
    from .hooks import capture_mode, pending_count
    from .reader import windows_waiting
    from .store import State
    w = windows_waiting(State(cfg.paths))
    if capture_mode(cfg) == "model":
        print(col("  next", "d"), f"{w} session range(s) marked for the model, {pending_count(cfg) - w} explicit items → cosmos dream reads them")
    else:
        print(col("  next", "d"), f"{pending_count(cfg)} waiting for a dream → cosmos dream")
    return 0


def cmd_eval(a) -> int:
    """Recall eval over the ledger: would the right fact reach an agent? Prints recall@k and the misses."""
    from .eval import run
    cfg = load_config(); _require(cfg)
    r = run(cfg, k=a.k)
    if not r["cases"]:
        print(col("·", "d"), "no facts with evidence yet — nothing to measure"); return 0
    print(col("recall@%d" % r["k"], "B"), f"{r['recall_at_k']:.3f} over {r['cases']} cases · by file {r['by_kind']['file']} · by question {r['by_kind']['question']}")
    from .eval import run_edits
    ed = run_edits(cfg)
    if ed["cases"]:
        print(col("before an edit", "B"), f"{ed['hit_rate']:.3f} over {ed['cases']} edits: the fact about the code being changed is among those shown")
    for mid, q in r["misses"][:a.show]:
        print(col("  miss", "y"), f"{mid} ← {q[:100]}")
    return 0


def cmd_sync(a) -> int:
    """Commit the ledger now (normally done for you by dreams and the watcher)."""
    from . import sync as _sync
    cfg = load_config(); _require(cfg)
    if getattr(a, "inline", False):
        ok, msg = _sync.to_inline(cfg.paths.root)
        print(col("✓" if ok else "✗", "g" if ok else "r"), msg); return 0 if ok else 1
    if not _sync.is_branch_mode(cfg):
        c = _sync.commit_inline(cfg.paths.root, a.message or "cosmos: team memory")
        print(col("✓", "g"), ("committed .cosmos/ to this branch" if c else "nothing to commit") + " · it goes out when you push the branch"); return 0
    c = _sync.commit(cfg.paths.root, a.message or "cosmos: sync")
    if a.push:
        ok, out = _sync.push(cfg.paths.root)
        print(col("✓", "g") if ok else col("✗", "r"), f"cosmos branch {'pushed' if ok else 'not pushed: ' + out}" + (" (new commit)" if c else ""))
    else:
        print(col("✓", "g"), "committed" if c else "nothing to commit")
    return 0


def cmd_watch(a) -> int:
    """Follow every agent's sessions for this repo (all worktrees, subagents; Claude Code, Codex, Gemini) without hooks."""
    from .watch import run
    cfg = load_config(); _require(cfg)
    agents = ["claude", "codex", "gemini"] if a.agent == "all" else [a.agent]
    if not a.once and not a.daemon:
        print(col("cosmos watch", "B"), f"· {cfg.paths.root.name} · every {a.interval}s · Ctrl-C to stop", flush=True)
    return run(cfg, interval=a.interval, once=a.once, agents=agents, verbose=True, daemon=a.daemon, idle_minutes=a.idle)


def cmd_hooks(a) -> int:
    """Install the Claude Code hooks at user level so every checkout and worktree of every cosmos repo is covered."""
    from .hooks import install_hooks
    p = Path.home() / ".claude" / "settings.json"
    changed = install_hooks(p)
    print(col("✓", "g"), f"user-level hooks {'installed' if changed else 'already present'} in {p} — they run only where a repo has .cosmos, and exit silently elsewhere")
    return 0


def cmd_mcp(a) -> int:
    from .mcp import serve
    cfg = load_config(Path(a.root).expanduser().resolve() if getattr(a, "root", None) else None); _require(cfg)
    serve(cfg); return 0


def cmd_connect(a) -> int:
    from .adapters import AGENTS
    from .connect import codex_snippet, connect, write_codex_user_config
    from .render import render_all
    cfg = load_config(); _require(cfg)
    unknown = [x for x in a.agents if x != "all" and x not in AGENTS]
    if unknown:
        print(col("✗", "r"), f"unknown agent(s): {', '.join(unknown)} — choose from all, {', '.join(AGENTS)}"); return 2
    from .adapters import default_agents
    agents = default_agents() if not a.agents or "all" in a.agents else a.agents
    # instruction files per agent
    extra = []
    for ag in agents:
        for f in AGENTS[ag]["instructions"]:
            if f not in ("CLAUDE.md", "AGENTS.md") and f not in extra:
                extra.append(f)
    cfg.data.setdefault("render", {})["targets"] = sorted(set((cfg.get("render.targets", ["GEMINI.md"]) or []) + extra)); cfg.save()
    done = connect(cfg, agents)                       # first: the block names the slash commands once they exist
    changed = render_all(cfg, Ledger(cfg.paths).load())
    print(col("✓", "g"), "instruction files:", ", ".join(f for f in changed if f != str(cfg.paths.ledger / "_index.md")) or "(already current)")
    print(col("✓", "g"), "MCP configs:", ", ".join(done) or "(already current)")
    from .commands import status as commands_status, write_codex_prompts
    print(col("✓", "g"), "slash commands:", commands_status(cfg.paths.root))
    if "codex" in agents:
        if a.write_user:
            p = write_codex_user_config(cfg.paths.root); print(col("✓", "g"), f"Codex: added [mcp_servers.cosmos] to {p}")
            n = write_codex_prompts(); print(col("✓", "g"), f"Codex: {len(n)} prompt(s) in ~/.codex/prompts → /prompts:cosmos-recall, /prompts:cosmos-flare …")
        else:
            print(col("  Codex", "B"), "reads MCP servers from ~/.codex/config.toml and prompts from ~/.codex/prompts — add (or run `cosmos connect codex --write-user`, which also writes the /prompts:cosmos-… commands):\n" + "\n".join("    " + l for l in codex_snippet(cfg.paths.root).splitlines()))
    print(col("  Cowork / Claude Desktop", "B"), f"Code sessions get the tools from .mcp.json or the plugin. A Desktop chat needs an entry in its own config: name it cosmos-{cfg.paths.root.name}, never plain cosmos (a pinned `cosmos` shadows every project's own server): command python3, args {cfg.paths.cosmos / 'cosmosw'} mcp.")
    print(col("  capture", "d"), "Claude Code: automatic via hooks · Codex / Gemini: `cosmos capture --agent all` reads their session logs · everyone: cosmos_remember / cosmos_flare tools via MCP")
    return 0


def cmd_dream(a) -> int:
    from .dream import dream
    from .render import render_all
    cfg = load_config(); _require(cfg)
    if getattr(a, "auto", False):   # started by a hook in the background: quiet, one at a time, logged
        from .store import now_iso
        lock = cfg.paths.state / "dream.lock"
        try:
            lock.write_text(str(os.getpid()))           # the lock now names this dream, so a live one is never taken over
            rep = dream(cfg, verbose=False)
            render_all(cfg, Ledger(cfg.paths).load())
            print(f"{now_iso()} auto-dream: {rep.summary()}", flush=True)
        finally:
            try:
                lock.unlink()
            except Exception:
                pass
        return 0
    rep = dream(cfg, use_llm=(True if a.llm else (False if a.no_llm else None)), verbose=True, recurate_all=bool(getattr(a, "recurate", False)))
    render_all(cfg, Ledger(cfg.paths).load())
    print(col("💤 dream complete:", "B"), rep.summary())
    for m in rep.new[:15]:
        print(col("  +", "g"), f"[{m.category}] {m.text}")
    if len(rep.new) > 15:
        print(col(f"  … {len(rep.new)-15} more", "d"))
    for a_, b_ in rep.contradictions:
        print(col("  ⚡ contradiction", "r"), a_, "↔", b_, col("   cosmos review", "d"))
    for a_, b_ in rep.superseded:
        print(col("  ↷ superseded", "y"), a_, "→", b_)
    for s in rep.stale:
        print(col("  ⏳ stale", "y"), s)
    return 0


def cmd_ledger(a) -> int:
    """`cosmos ledger` / `cosmos ui`: the control room. Serves on localhost so verdicts and dreams can act."""
    from .ui import serve, snapshot, write_html
    cfg = load_config(); _require(cfg)
    if a.obsidian:
        return cmd_obsidian(argparse.Namespace(open=True, vault=None))
    if a.static:
        # self-contained snapshot (read-only) - handy to attach to a PR or send around
        html = write_html(cfg).read_text().replace("load();\n</script>", "window.__SNAPSHOT__=" + json.dumps(snapshot(cfg), ensure_ascii=False, default=str) + ";load();\n</script>")
        out = cfg.paths.state / "ledger.html"; out.write_text(html)
        print(col("✓", "g"), out)
        if not a.no_open:
            webbrowser.open(out.as_uri())
        return 0
    serve(cfg, a.port, not a.no_open, strict_port=a.strict_port)
    return 0


def cmd_obsidian(a) -> int:
    from .obsidian import link_into_vault, open_in_obsidian, prepare_vault
    cfg = load_config(); _require(cfg)
    vault = prepare_vault(cfg)
    print(col("✓", "g"), "vault ready:", vault)
    if getattr(a, "vault", None):
        t = link_into_vault(cfg, Path(a.vault))
        print(col("✓", "g"), "linked into your vault:", t)
        vault = t
    if getattr(a, "open", False):
        uri = open_in_obsidian(vault)
        print(col("✓", "g"), "opening", uri or "(could not launch; open the folder as a vault in Obsidian)")
    else:
        print(col("  hint:", "d"), "cosmos obsidian --open   |   cosmos obsidian --vault ~/Obsidian/Team")
    return 0


def cmd_remember(a) -> int:
    cfg = load_config(); _require(cfg)
    from .config import git_author
    from .privacy import redact
    text = " ".join(" ".join(a.text).split())
    text, fired = redact(text)
    if fired:
        print(col(f"redacted {', '.join(fired)} before storing", "y"))
    mems = Ledger(cfg.paths).load()
    mid = make_id(text)
    m = mems.get(mid) or Memory(id=mid, text=text, category=a.category, source="explicit", confidence=0.95, importance=0.95,
                                authors=[git_author(cfg.paths.root)], files=list(a.file or []))
    m.status, m.updated, m.last_verified = "active", today(), today()
    from .mcp import _plain_fields
    from .plain import lint
    _plain_fields(m, getattr(a, "title", None), getattr(a, "why", None))
    mems[mid] = m
    _finish(cfg, mems)
    print(col("✓", "g"), f"remembered {mid} [{m.category}] {text}")
    for tip in lint(text):
        print(col("  plainer next time:", "y"), tip)
    return 0


def cmd_forget(a) -> int:
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    m = _find(mems, a.id)
    if not m:
        print(col("no such memory", "r")); return 1
    if a.hard:
        Ledger(cfg.paths).delete(m.id); del mems[m.id]
    else:
        m.status, m.updated, m.reason = "forgotten", today(), f"Forgotten by developer on {today()}"
    _finish(cfg, mems)
    print(col("✓", "g"), f"{'deleted' if a.hard else 'forgot'} {m.id}: {m.text}")
    return 0


def cmd_verify(a) -> int:
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    m = _find(mems, a.id)
    if not m:
        print(col("no such memory", "r")); return 1
    m.status, m.last_verified, m.updated = "active", today(), today()
    m.confidence = min(0.99, m.confidence + 0.1)
    m.reason = f"Verified by developer on {today()}"
    for c in m.contradicts:
        if c in mems and a.resolve:
            o = mems[c]; o.status, o.superseded_by, o.updated = "superseded", m.id, today()
            o.reason = f"Superseded on {today()}: developer verified [[{m.id}]]"; m.supersedes = c
    if a.resolve:
        m.contradicts = []
    _finish(cfg, mems)
    print(col("✓", "g"), f"verified {m.id}: {m.text}")
    return 0


def cmd_why(a) -> int:
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    m = _find(mems, " ".join(a.query))
    if not m:
        print(col("no memory matches", "y")); return 1
    print(col(m.text, "B"))
    print(f"  id          {m.id}")
    print(f"  category    {m.category}      status {m.status}      source {m.source}")
    print(f"  confidence  {int(m.confidence*100)}%   ({m.evidence_count} observation{'s' if m.evidence_count!=1 else ''})")
    print(f"  timeline    created {m.created} · updated {m.updated} · verified {m.last_verified}")
    print(f"  valid       {m.valid_from or m.created} → {m.valid_to or 'now'}" + (f"   (superseded by {m.superseded_by})" if m.superseded_by else ""))
    for f in m.files:
        print(f"  evidence    {f}")
    if m.authors:
        print(f"  seen by     {', '.join(m.authors)}")
    if m.reason:
        print(f"  note        {m.reason}")
    if m.supersedes:
        print(f"  supersedes  {m.supersedes}: {mems[m.supersedes].text if m.supersedes in mems else ''}")
    if m.superseded_by:
        print(col(f"  superseded  by {m.superseded_by}: {mems[m.superseded_by].text if m.superseded_by in mems else ''}", "y"))
    for c in m.contradicts:
        print(col(f"  contradicts {c}: {mems[c].text if c in mems else ''}", "r"))
    return 0


def cmd_search(a) -> int:
    from .retrieve import retrieve
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    hits = retrieve(mems, " ".join(a.query), paths=a.file, k=a.k)
    if a.json:
        print(json.dumps([m.__dict__ for m in hits], default=str)); return 0
    for m in hits:
        print(f"{col(m.id,'d')} [{m.category}] {m.text}" + (col(f"  ({m.status})", "y") if m.status != "active" else ""))
    if not hits:
        print(col("no matches", "d"))
    return 0


def cmd_review(a) -> int:
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    if getattr(a, "repoint", False):
        return _review_repoint(cfg, mems, a.yes)
    issues = [m for m in mems.values() if m.status in ("contradicted", "stale-candidate")]
    if not issues:
        print(col("✓ nothing to review", "g")); return 0
    print(col(f"{len(issues)} item(s) need a human:", "B"))
    for m in issues:
        print(f"\n{col(m.status.upper(), 'r' if m.status=='contradicted' else 'y')}  {m.id}  [{m.category}]")
        print(f"  {m.text}")
        for c in m.contradicts:
            if c in mems:
                print(f"  ↔ {c}: {mems[c].text}")
        if m.reason:
            print(col(f"  {m.reason}", "d"))
        print(col(f"  cosmos verify {m.id} --resolve   |   cosmos forget {m.id}", "d"))
    return 0


def _new_locations(root, f: str, moved, tracked) -> List[str]:
    """Where a missing evidence path went: git's renames first, then a unique tree path ending with the same name."""
    from .lanes import resolve_evidence
    if f in moved:
        if len(moved[f]) > 1:
            return sorted(moved[f])                    # history split (renamed differently on two branches): ambiguous
        return sorted(r for r in (resolve_evidence(root, x) for x in moved[f]) if r)
    base = f.rsplit("/", 1)[-1]
    same = sorted(t for t in tracked if t.rsplit("/", 1)[-1] == base and (root / t).exists())
    if len(same) > 1 and "/" in f:
        tail = [t for t in same if t.endswith("/" + f.split("/", 1)[1])]      # the path's own tail narrows it
        same = tail or same
    return same


def _review_repoint(cfg, mems, apply: bool) -> int:
    """Stale facts whose evidence files are gone: find where each file went (git's renames, then the tree), rewrite the
    fact's files, and mark it verified only when the identifiers it names appear in the files at the new path.
    Several possible new places for a file is ambiguous and left for a human; age-based doubts are never cleared."""
    from dataclasses import replace
    from .dream import _files_exist, _repo_paths, named_identifiers, rename_targets
    root, t = cfg.paths.root, today()
    moved, tracked = rename_targets(root), _repo_paths(root)
    stale = [m for m in mems.values() if m.status == "stale-candidate" and m.files and _files_exist(root, m.files) is False]
    verified, repointed, still, ambiguous = [], [], [], []
    for m in stale:
        new, amb = [], False
        for f in m.files:
            cands = _new_locations(root, f, moved, tracked)
            if len(cands) > 1:
                amb = True
            elif cands:
                new.append(cands[0])
        new = list(dict.fromkeys(new))[:8]
        if amb:
            ambiguous.append((m, new)); continue
        if not new:
            still.append((m, new)); continue
        names = named_identifiers(m)
        blobs = [(root / f).read_text(errors="ignore") for f in new if (root / f).is_file() and (root / f).stat().st_size < 2_000_000]
        holds = bool(names) and all(any(n in b for b in blobs) for n in names)
        (verified if holds else repointed).append((m, new))
    print(col(f"{len(stale)} stale fact(s) whose evidence files are gone:", "B"),
          f"{len(verified) + len(repointed)} repointed ({len(verified)} verified: every identifier found at the new path) · "
          f"{len(still) + len(repointed)} still stale · {len(ambiguous)} ambiguous")
    for label, rows in (("✓ verified", verified), ("→ repointed, still stale", repointed), ("? ambiguous", ambiguous)):
        for m, new in rows[:6]:
            print(f"  {label}  {m.id} {m.text[:70]}")
            print(col(f"      {', '.join(m.files[:2])}  →  {', '.join(new[:2]) or 'several places: ' + ', '.join(_new_locations(root, m.files[0], moved, tracked)[:3])}", "d"))
    if not apply:
        print(col("dry run — `cosmos review --repoint --yes` applies it", "d")); return 0
    for m, new in verified + repointed:
        m.files = new
    for m, new in verified:
        m.status, m.updated, m.last_verified = "active", t, t
        m.reason = f"Evidence re-pointed on {t} (moved files followed through git); every identifier found at the new path"
    for m, new in repointed:
        m.updated = t
        m.reason = f"Evidence re-pointed on {t}; still for a human: " + (m.reason or "no identifier to check at the new path")
    _finish(cfg, mems)
    print(col("✓", "g"), f"{len(verified)} verified · {len(repointed)} repointed but still stale · {len(ambiguous)} ambiguous, unchanged")
    return 0


def cmd_health(a) -> int:
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    n = len(mems) or 1
    active = [m for m in mems.values() if m.status == "active"]
    with_ev = sum(1 for m in active if m.files)
    fresh = sum(1 for m in active if (date.today() - date.fromisoformat(m.last_verified)).days <= 90)
    print(col("MEMORY HEALTH", "B"), col(str(cfg.paths.root.name), "d"))
    print(f"  memories              {len(mems)}")
    print(f"  active                {len(active)}")
    print(f"  with file evidence    {int(100*with_ev/max(1,len(active)))}%")
    print(f"  verified ≤90d         {int(100*fresh/max(1,len(active)))}%")
    print(f"  contradictions        {sum(1 for m in mems.values() if m.status=='contradicted')}")
    print(f"  stale candidates      {sum(1 for m in mems.values() if m.status=='stale-candidate')}")
    print(f"  superseded (history)  {sum(1 for m in mems.values() if m.status=='superseded')}")
    print(f"  explicit rules        {sum(1 for m in mems.values() if m.source=='explicit')}")
    cats = {}
    for m in active:
        cats[m.category] = cats.get(m.category, 0) + 1
    print("  by category           " + ", ".join(f"{k} {v}" for k, v in sorted(cats.items(), key=lambda x: -x[1])))
    return 0


def cmd_render(a) -> int:
    from .render import render_all
    cfg = load_config(); _require(cfg)
    changed = render_all(cfg, Ledger(cfg.paths).load())
    print(col("✓", "g"), "rendered:", ", ".join(changed))
    return 0


def cmd_doctor(a) -> int:
    cfg = load_config()
    ok = True
    def line(good, msg):
        nonlocal ok
        ok = ok and good
        print(col("✓", "g") if good else col("✗", "r"), msg)
    line(cfg.paths.config.exists(), f"config {cfg.paths.config}")
    s = cfg.paths.claude_settings
    line(s.exists() and "cosmos" in s.read_text(), f"hooks in {s}")
    from .hooks import hook_generation, stale_hooks, user_settings_path, HOOK_COMMAND
    us = user_settings_path()
    if us.exists() and "cosmos" in us.read_text():
        line(not stale_hooks(us), f"user hooks in {us}" + (f": written by an older cosmos (generation < {hook_generation(HOOK_COMMAND)}), so sessions opened above a "
                                                         "repository get no cosmos; the next session start here restores them, or run `cosmos repair`" if stale_hooks(us) else ""))
    line(shutil.which("claude") is not None, "claude CLI on PATH")
    for path, good, msg in entrypoints():
        line(good, msg)
    for msg in desktop_pins(cfg.paths.root):
        line(False, msg)
    vend = cfg.paths.cosmos / "vendor" / "cosmos" / "__init__.py"
    if vend.exists():
        import re as _re
        vv = (_re.search(r'__version__\s*=\s*"([^"]+)"', vend.read_text()) or [None, "?"])[1]
        print(col("  ·", "d"), f"this repository's copy (.cosmos/vendor) is {vv}; this cosmos is {__version__}"
              + (" — the wrapper runs the newer one; `cosmos update` refreshes the vendored copy" if vv != __version__ else ""))
    from .providers import get_provider, provider_reason
    prov = get_provider(cfg.get("llm", {}) or {})
    why = provider_reason(cfg.get("llm", {}) or {})
    if prov is None:
        line(False, f"LLM: none available ({why}) — dreams run on heuristics only. Log in to Claude Code (`claude`, then /login) or set ANTHROPIC_API_KEY.")
    else:
        try:
            r = prov.complete("Reply with JSON.", '{"ping": true}', {"type": "object", "properties": {"pong": {"type": "boolean"}}, "required": ["pong"], "additionalProperties": False})
            line(bool(r), f"LLM: {prov.name} ({why})" + ("" if r else " (no reply)"))
        except Exception as e:
            line(False, f"LLM: {prov.name} ({why}) configured but failing — {str(e)[:120]}")
    from . import sync as _sync
    if os.environ.get("COSMOS_NO_PUSH"):
        print(col("  ·", "d"), "push: never (COSMOS_NO_PUSH is set)")
    elif _sync.is_branch_mode(cfg):
        print(col("  ·", "d"), "push: the cosmos branch after each dream" if cfg.get("sync.auto_push", True) and not os.environ.get("COSMOS_NO_BACKGROUND")
              else "push: off (sync.auto_push false or COSMOS_NO_BACKGROUND); `cosmos sync --push` publishes the cosmos branch")
    else:
        print(col("  ·", "d"), "push: never — .cosmos/ is committed in your branch and goes out when you push it (sync.auto_push applies only to the opt-in cosmos branch)")
    if cfg.paths.config.exists():
        from .audit import prefix_note
        print(col("  ·", "d"), "flares: " + prefix_note(cfg))
        from .commands import status as commands_status
        print(col("  ·", "d"), "slash commands: " + commands_status(cfg.paths.root))
        from .playbooks import detect as detect_playbooks, qa_playbook
        pbs = detect_playbooks(cfg)
        qa = qa_playbook(cfg)
        print(col("  ·", "d"), "playbooks: " + (", ".join(f"/{p['name']}" for p in pbs) + (f" · /qa follows {qa['path']}" if qa else "") if pbs else "none (`cosmos playbooks add qa` starts one)"))
    try:
        import re as _re
        bad_okf = []
        for p in cfg.paths.ledger.rglob("*.md"):
            if p.name in ("index.md", "log.md") or ".obsidian" in p.parts:
                continue
            head = p.read_text(errors="ignore")[:600]
            if not (head.startswith("---") and _re.search(r"^type:\s*\S", head, _re.M)):
                bad_okf.append(str(p.relative_to(cfg.paths.ledger)))
        line(not bad_okf, "ledger is an OKF v0.2 bundle: every note has frontmatter with a type" if not bad_okf else f"{len(bad_okf)} ledger note(s) without an OKF type (older notes; the next dream rewrites them): " + ", ".join(bad_okf[:3]))
    except Exception:
        pass
    try:
        from .charter import check as charter_check
        bad = charter_check(cfg)
        line(not bad, "charter is grounded: every path it names exists" if not bad else f"charter names {len(bad)} path(s) that do not exist: " + ", ".join(bad[:4]))
        import json as _j
        runs = sorted((cfg.paths.state / "dreams").glob("*.json"), reverse=True) if (cfg.paths.state / "dreams").exists() else []
        last = next((r for r in (_j.loads(p.read_text()) for p in runs[:30]) if r.get("recall_at_5") is not None or r.get("edit_hit") is not None), None)
        if last:
            fmt = lambda v: "–" if v is None else f"{v:.0%}"
            line(not last.get("eval_drop"), f"retrieval, measured by the last dream: before an edit {fmt(last.get('edit_hit'))} · recall@5 {fmt(last.get('recall_at_5'))}"
                 + (f" · ⚠ {last['eval_drop']}" if last.get("eval_drop") else ""))
        from .hooks import session_start
        start = session_start(cfg)
        print(col("  ·", "d"), f"a session start injects ≈{max(1, len(start) // 4)} tokens (charter summary, top facts, handoff, atlas status)")
        il = cfg.paths.state / "inject.log"
        if il.exists():
            import datetime as _dt
            today_ = _dt.date.today().isoformat()
            rows = [l.split() for l in il.read_text().splitlines() if l.startswith(today_)]
            if rows:
                print(col("  ·", "d"), f"today: {len(rows)} injections, ≈{sum(int(r[2]) for r in rows if len(r) > 2)} tokens")
    except Exception:
        pass
    if cfg.paths.log.exists():
        tail = cfg.paths.log.read_text().splitlines()[-3:]
        print(col("  last hook log lines:", "d"))
        for t in tail:
            print(col("   " + t, "d"))
    return 0 if ok else 1


from .connect import DESKTOP_CONFIG, desktop_pins  # noqa: E402,F401  (doctor and tests use them from here)


def _script_python(path: str) -> str:
    """The interpreter a console script starts (its #! line), or "" when it is not a Python script."""
    try:
        with open(path, "rb") as fh:
            first = fh.readline(300).decode(errors="ignore").strip()
    except OSError:
        return ""
    if not first.startswith("#!") or "python" not in first:
        return ""
    parts = first[2:].split()
    return parts[-1] if parts and parts[0].endswith("/env") else (parts[0] if parts else "")


def entrypoints() -> List[tuple]:
    """(path, works, message) for every `cosmos` on PATH, first one first. A launcher left behind by an install into
    another Python (its interpreter cannot import cosmos) fails with ModuleNotFoundError wherever it comes first."""
    seen, out = set(), []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, "cosmos")
        real = os.path.realpath(p)
        if not (os.path.isfile(p) and os.access(p, os.X_OK)) or real in seen:
            continue
        seen.add(real)
        py = _script_python(p)
        if not py:
            out.append((p, True, f"cosmos on PATH: {p}")); continue
        exe = shutil.which(py) if not os.path.isabs(py) else py
        try:
            works = bool(exe) and subprocess.run([exe, "-c", "import cosmos.cli"], capture_output=True, timeout=10, cwd=os.path.expanduser("~")).returncode == 0
        except (OSError, subprocess.SubprocessError):
            works = False
        first = not out
        if works:
            out.append((p, True, f"cosmos on PATH: {p} ({py})" + ("" if first else " — not the first one; the first one wins")))
        else:
            out.append((p, not first, f"cosmos on PATH: {p} cannot start — {py} has no cosmos (left by an install into another Python). "
                        f"Fix: {py} -m pip install cosmos-dev (or delete {p}); until then `python3 .cosmos/cosmosw <command>` works in any cosmos repo"))
    if not out:
        out.append(("", True, f"cosmos entrypoint: {sys.executable} -m cosmos (no `cosmos` on PATH; `python3 .cosmos/cosmosw <command>` works in any cosmos repo)"))
    return out


def cmd_uninstall(a) -> int:
    from .hooks import uninstall_hooks
    cfg = load_config()
    ch = uninstall_hooks(cfg.paths.claude_settings)
    print(col("✓", "g"), "hooks removed" if ch else "no cosmos hooks found", "— .cosmos/ and the managed blocks were left in place")
    return 0


def cmd_update(a) -> int:
    from .wrapper import vendor, write_wrapper
    cfg = load_config(); _require(cfg)
    write_wrapper(cfg.paths.cosmos); d = vendor(cfg.paths.cosmos)
    from .hooks import install_hooks
    if install_hooks(cfg.paths.claude_settings):
        print(col("✓", "g"), "hooks refreshed in .claude/settings.json (restart open sessions to pick them up)")
    print(col("✓", "g"), f"vendored cosmos {__version__} → {d}")
    return 0


def cmd_upgrade(a) -> int:
    """The latest release into this repository (and this machine's pip install), then its repairs. Runs by itself
    once a day from a session start; by hand it checks now."""
    from .upgrade import latest, run, vendored_version, vtuple
    cfg = load_config(); _require(cfg)
    if a.check:
        rel = latest(0)
        if not rel:
            print(col("✗", "r"), "could not reach PyPI"); return 1
        here = vendored_version(cfg) or __version__
        newer = vtuple(rel["version"]) > vtuple(here)
        print(col("↑" if newer else "✓", "y" if newer else "g"), f"latest release {rel['version']} · this repository runs {here}" + (" · `cosmos upgrade` brings it in" if newer else ""))
        return 0
    done = run(cfg, force=not a.auto)
    if not a.auto:
        print(col("✓", "g"), "; ".join(done) if done else f"up to date ({vendored_version(cfg) or __version__})")
    return 0


def cmd_repair(a) -> int:
    from .upgrade import repair
    cfg = load_config(); _require(cfg)
    done = repair(cfg)
    print(col("✓", "g"), "; ".join(done) if done else "nothing to repair")
    return 0


def cmd_pulse(a) -> int:
    """How cosmos is doing here: health checks, then what it did and what it cost, measured from .cosmos/."""
    from .pulse import run, save, text
    cfg = load_config(); _require(cfg)
    rep = run(cfg, with_bench=a.bench)
    if a.save:
        rep["saved_to"] = str(save(cfg, rep).relative_to(cfg.paths.root))
    print(json.dumps(rep, indent=1, ensure_ascii=False) if a.json else text(rep))
    return 0 if all(h["ok"] == "yes" for h in rep["health"]) else 1


def _allowed_note(mems, rel: str) -> bool:
    import re
    m = re.match(r".*/(mem_[0-9a-f]+)-", rel)
    return bool(m and mems.get(m.group(1)) and mems[m.group(1)].meta.get("security_allowed"))


def cmd_scan(a) -> int:
    """Credentials, hidden Unicode and agent-steering text in the repository; ledger notes withheld; installed scanners."""
    from .config import git_author
    from .security import describe, scan_repository, withheld
    cfg = load_config(); _require(cfg)
    ledger = Ledger(cfg.paths)
    mems = ledger.load()
    for mid in a.allow or []:
        m = mems.get(mid)
        if not m:
            print(col("✗", "r"), f"no note {mid}"); return 1
        m.meta["security_allowed"] = f"{git_author(cfg.paths.root) or 'someone'} on {today()}"
        ledger.save(m)
        print(col("✓", "g"), f"{mid} allowed: agents are shown it again")
    rep = scan_repository(cfg.paths.root, with_tools=a.tools)
    rep["findings"] = [f for f in rep["findings"] if not _allowed_note(mems, f["file"])]
    held = [m for m in mems.values() if m.status == "active" and withheld(m.text, m.meta)]
    if a.json:
        print(json.dumps({**rep, "withheld_notes": [{"id": m.id, "why": withheld(m.text)} for m in held]}, indent=1)); return 0
    print(col(f"cosm◎s scan · {rep['files']} tracked files", "B"))
    for f in rep["findings"][:60]:
        print(col("  ✗", "r"), describe(f))
    for m in held:
        print(col("  ⚠", "y"), f"note {m.id} withheld from agents ({withheld(m.text)}): {m.text[:90]}")
    for t_ in rep.get("tools", []):
        print(col("  ·", "d"), f"{t_['tool']}: {t_['result']}")
    if not rep["findings"] and not held:
        print(col("✓", "g"), "no credentials, hidden characters or agent-steering text found" + ("" if a.tools else " · `--tools` also runs bandit, pip-audit, npm audit, semgrep, gitleaks when installed"))
    return 1 if rep["findings"] else 0


def cmd_routines(a) -> int:
    """cosmos's work as Claude Routines: what to set up, once, in Claude's Routines screen."""
    from .routines import ROUTINES, setup_line
    print(col("cosm◎s routines", "B") + col(" · Claude → Routines → New routine: pick this repository, the schedule or trigger, and paste the instruction", "d"))
    for r in ROUTINES:
        print(f"\n  {col(r['name'], 'B')}  {r['title']}\n    {col(r['when'], 'd')}\n    {setup_line(r['name'])}")
    print(col("\n  The steps live in cosmos (`cosmos routine <name>` prints them): a better routine arrives with the next upgrade.", "d"))
    return 0


def cmd_routine(a) -> int:
    """What one routine run does, printed for the agent running it."""
    from .routines import ROUTINES, instructions
    try:
        print(instructions(a.name))
    except KeyError:
        print(col("✗", "r"), f"no routine {a.name}: " + ", ".join(r["name"] for r in ROUTINES)); return 1
    return 0


# ---------------------------------------------------------------- lanes · atlas · charter · horizon · gate
def cmd_lanes(a) -> int:
    from .lanes import assign_lanes, lane_report, propose
    cfg = load_config(); _require(cfg)
    mems = Ledger(cfg.paths).load()
    if a.propose:
        res = propose(cfg, mems, Observations(cfg.paths).iter_all(), use_llm=not a.no_llm)
        print(col(f"proposed lanes ({res['source']}):", "B"))
        for k, v in res["lanes"].items():
            print(f"  {k:<28} {', '.join(v)}")
        if res.get("note"):
            print(col("  " + res["note"], "d"))
        if res.get("aliases"):
            print(col("near-duplicate lanes → lane_aliases:", "B"))
            for k, v in res["aliases"].items():
                print(f"  {k:<28} → {v}")
        if a.write:
            cfg.data["lanes"] = res["lanes"]
            if res.get("aliases"):
                cfg.data["lane_aliases"] = {**res["aliases"], **(cfg.get("lane_aliases") or {})}   # the team's own entries win
            cfg.save()
            n = assign_lanes(mems, cfg, only_missing=False); Ledger(cfg.paths).save_all(mems.values())
            from .render import render_all; render_all(cfg, mems)
            print(col("✓", "g"), f"written to .cosmos/config.json → lanes{' and lane_aliases' if res.get('aliases') else ''}; {n} memories re-filed")
        else:
            print(col("  add --write to save into .cosmos/config.json and re-file every memory", "d"))
        return 0
    if assign_lanes(mems, cfg):
        Ledger(cfg.paths).save_all(mems.values())
    rows = lane_report(cfg, mems, Observations(cfg.paths).iter_all(), a.days)
    if a.json:
        print(json.dumps(rows, indent=1)); return 0
    if not rows:
        print(col("no lanes yet — facts and findings get a lane after `cosmos dream`", "d")); return 0
    print(col(f"{'lane':<28} {'facts':>5} {'open findings':>13}  contributors (last {a.days}d)", "d"))
    for r in rows:
        who = ", ".join(f"{c['name']} ({c['observations']})" for c in r["contributors"]) or "—"
        flag = col("  ⚠ overlap", "y") if r["overlap"] else ""
        print(f"{r['lane']:<28} {r['facts']:>5} {r['findings_open']:>13}  {who}{flag}")
    return 0


def cmd_atlas(a) -> int:
    from .atlas import build, check
    cfg = load_config(); _require(cfg)
    if a.check:
        r = check(cfg)
        if not r["exists"]:
            print(col("no atlas yet — run `cosmos atlas`", "y")); return 1
        if r["drift"] or r["missing"]:
            print(col(f"⚠ atlas drift: {len(r['drift'])} changed, {len(r['missing'])} missing since {r['generated']} @ {r['commit']}", "y"))
            for f in r["drift"][:15]: print("  changed ", f)
            for f in r["missing"][:15]: print("  missing ", f)
            print(col("  the next dream refreshes it (or `cosmos atlas --deep` now)", "d")); return 1
        print(col("✓", "g"), f"atlas in sync (generated {r['generated']} @ {r['commit']})"); return 0
    if a.deep:
        from .atlas import DEEP_FILES, _by_model, run_deep
        print(col("…", "d"), "the model is reading the code and writing the Atlas (a few minutes)", flush=True)
        rc = run_deep(cfg, wait=True)
        if rc is None:
            print(col("✗", "r"), "claude CLI not found: the deep pass uses your Claude Code login"); return 1
        done = [f for f in DEEP_FILES if _by_model(cfg.paths.ledger / "atlas" / f)]
        if a.format:
            cfg.data.setdefault("atlas", {})["format"] = a.format
        print(col("✓" if rc == 0 and done else "✗", "g" if rc == 0 and done else "r"), f"deep atlas: {', '.join(done) or 'nothing written'}  (log: .cosmos/state/atlas-deep.log)")
        return 0 if rc == 0 and done else 1
    if a.format:
        cfg.data.setdefault("atlas", {})["format"] = a.format      # this run only; atlas.format in config.json keeps it
    inv = build(cfg)
    if a.format != "md" and (cfg.get("atlas.format", "html") != "md"):
        print(col("✓", "g"), "atlas page → .cosmos/ledger/atlas/atlas.html  (every diagram, pan and zoom; `--format md` for Markdown only)")
    print(col("✓", "g"), f"atlas → .cosmos/ledger/atlas/  ({len(inv['apps'])} apps · {len(inv['services'])} services · {len(inv['stores'])} stores · {len(inv['k8s'])} k8s objects · {len(inv['terraform'])} tf types · {sum(len(x['endpoints']) for x in inv['api'])} endpoints · {len(inv['env_keys'])} config keys)")
    print(col("  the model's deeper pass runs with the next dream (or `cosmos atlas --deep` now)", "d"))
    return 0


def cmd_charter(a) -> int:
    from .charter import add_section_rule, body, ensure, gate_config, path
    cfg = load_config(); _require(cfg)
    ensure(cfg)
    if a.action == "add":
        text = " ".join(a.text)
        add_section_rule(cfg, text, a.section)
        from .privacy import redact
        mems = Ledger(cfg.paths).load(); mid = make_id(text)
        from .config import git_author
        mems[mid] = mems.get(mid) or Memory(id=mid, text=redact(text)[0], category="convention", source="explicit", confidence=0.95, importance=0.95, authors=[git_author(cfg.paths.root)])
        _finish(cfg, mems)
        print(col("✓", "g"), f"added to charter ({a.section}) and ledger: {text}"); return 0
    if a.action == "edit":
        import os as _os
        editor = _os.environ.get("VISUAL") or _os.environ.get("EDITOR") or "nano"
        subprocess.call([editor, str(path(cfg))])
        from .charter import normalize
        p = path(cfg); txt = p.read_text() if p.exists() else ""
        if normalize(txt) != txt:
            p.write_text(normalize(txt))
            print(col("✓", "g"), "moved the text you added above the settings header into the Charter body (the header has to come first)")
        return 0
    if a.action == "gate":
        print(json.dumps(gate_config(cfg), indent=1)); return 0
    print(body(cfg)); return 0


def cmd_intake(a) -> int:
    from .intake import analyse, read_attachment, render_md, save
    from .config import git_author
    cfg = load_config(); _require(cfg)
    brief = Path(a.brief).read_text(errors="ignore") if a.brief else ""
    atts = [read_attachment(Path(x)) for x in (a.attach or []) if Path(x).exists()]
    res = analyse(cfg, " ".join(a.text), a.file, brief=brief, attachments=atts)
    if a.json:
        print(json.dumps({k: (v if not isinstance(v, list) or not v or not hasattr(v[0], "id") else [m.id for m in v]) for k, v in res.items()}, indent=1, default=str)); return 0
    print(render_md(res, git_author(cfg.paths.root)))
    if not a.no_save:
        p = save(cfg, res)
        print(col("✓", "g"), f"saved {p.relative_to(cfg.paths.root)}")
    return 0


def cmd_playbooks(a) -> int:
    """The team's long-form prompts, found in the repository or brought in from another project, as commands."""
    from .commands import refresh
    from .playbooks import BUILTIN, add, detect, qa_playbook
    cfg = load_config(); _require(cfg)
    if a.action == "add":
        if not a.source:
            print(col("✗", "r"), f"cosmos playbooks add <file from another project | {' | '.join(BUILTIN)}>"); return 2
        dst = add(cfg, a.source, a.name)
        print(col("✓", "g"), f"{dst.relative_to(cfg.paths.root)} — adapt it to this project and commit it")
    pbs = detect(cfg)
    changed = refresh(cfg)
    if not pbs:
        print(col("no playbooks found", "d"), "— a markdown file named *protocol* / *playbook* / *runbook* / master prompt, written for an agent, "
              f"or `cosmos playbooks add {'|'.join(BUILTIN)}` for a generic one to adapt")
        return 0
    qa = qa_playbook(cfg)
    for pb in pbs:
        print(f"/{pb['name']:<28} {pb['path']}" + col(f"  {pb['title']}" + ("  · /qa follows it" if qa and pb["path"] == qa["path"] else ""), "d"))
    if changed:
        print(col("✓", "g"), f"commands updated: {len(changed)} file(s)")
    elif not (cfg.paths.root / ".claude" / "commands" / "recall.md").exists():
        print(col("  run `cosmos connect` to write the commands for every agent", "d"))
    return 0


def cmd_gate(a) -> int:
    from .charter import gate_config
    from .gate import evaluate, message
    cfg = load_config(); _require(cfg)
    if getattr(a, "opencode_stream", None):
        from .opencode import transcript_from_stream, write_gate_result
        sid, tp, _ = transcript_from_stream(cfg.paths.root, Path(a.opencode_stream), a.prompt or "")
        res = evaluate(cfg, {"transcript_path": str(tp), "session_id": sid})
        text = message(res) if res["block"] else ""
        write_gate_result(tp, sid, res, text)
        print(text if res["block"] else col("✓ gate lets this run through", "g"))
        return 2 if res["block"] else 0
    if a.transcript:
        res = evaluate(cfg, {"transcript_path": a.transcript, "session_id": "manual"})
        print(message(res) if res["block"] else col("✓ gate would let this turn through", "g"))
        return 2 if res["block"] else 0
    gc = gate_config(cfg)
    print(col("GATE", "B"), "enabled" if gc.get("enabled", True) else col("disabled", "y"))
    print(f"  require tests   {gc.get('require_tests')}   patterns: {', '.join(gc.get('test_patterns', [])[:6])}…")
    print(f"  require refs    {gc.get('require_refs')}   (path/to/file.ext:line in the final summary)")
    print(f"  open findings on touched files must be addressed or deferred")
    print(col("  edit in .cosmos/charter.md (gate: {...}) or .cosmos/config.json → gate", "d"))
    return 0


# ---------------------------------------------------------------- audit
def _findings(cfg, a):
    from .audit import findings
    return findings(Ledger(cfg.paths).load(), getattr(a, "status", None), getattr(a, "severity", None))


def _find_finding(cfg, key: str) -> Optional[Memory]:
    mems = Ledger(cfg.paths).load()
    for m in mems.values():
        if m.category == "finding" and (m.id == key or m.meta.get("audit_id") == key or m.meta.get("audit_id", "").endswith("-" + key)):
            return m
    return _find({k: v for k, v in mems.items() if v.category == "finding"}, key)


FINDINGS_TEMPLATE = {
    "format": {
        "id": "stable id, e.g. 001 (same id on a later import = update, never a duplicate)",
        "severity": "critical | high | medium | low | note",
        "title": "what is wrong, in one line",
        "area": "feature or module, e.g. payments",
        "locations": "`path/to/file.py:42` · `path/to/other.ts:10`",
        "status": "open | claimed | pr_open | needs_human | fixed | wontfix | withdrawn (optional, default open)",
        "sections": "[[\"Repro\", \"steps\"], [\"Expected\", \"what should happen\"]] (optional)",
    },
    "findings": [],
}


def cmd_audit_import(a) -> int:
    from .audit import flare_prefix, import_findings
    cfg = load_config(); _require(cfg)
    a.prefix = a.prefix or flare_prefix(cfg)                  # --prefix names this import only; the lifecycle names the rest
    f = Path(a.file)
    if not f.exists():
        cands = sorted({str(p.relative_to(cfg.paths.root)) for pat in ("**/*finding*.json", "**/qa-*.json", "**/*audit*.json")
                        for p in cfg.paths.root.glob(pat) if ".cosmos" not in p.parts and "node_modules" not in p.parts})[:8]
        yes = getattr(a, "yes", False)
        if not yes:
            print(col("✗", "r"), f"no such file: {a.file}")
            if cands:
                print(col("  found instead:", "d")); [print(f"    cosmos flares import {c} --prefix {a.prefix}") for c in cands]
        if not yes and sys.stdin.isatty():
            try:
                yes = input(f"  create {a.file} as an empty findings file to fill in? [y/N] ").strip().lower() in ("y", "yes")
            except EOFError:
                yes = False
        if yes:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(FINDINGS_TEMPLATE, indent=2, ensure_ascii=False) + "\n")
            print(col("✓", "g"), f"created {a.file}: add findings to the \"findings\" list, then run the import again")
            print(col(f"    cosmos flares import {a.file} --prefix {a.prefix}", "d"))
            return 0
        if not cands:
            print(col("  ", "d") + "cosmos flares import expects the JSON your QA / audit session produced: a list of findings with")
            print(col("  ", "d") + "id, severity (critical|high|medium|low|note), title, area, locations (`path:line · path:line`) and sections [[label, text], …].")
            print(col("  ", "d") + f"Run with --yes to create an empty {a.file}, or type `flare: <what is wrong>` in any agent session and skip the import.")
        return 1
    try:
        new, upd, reg = import_findings(cfg, f, a.prefix, a.source or "")
    except json.JSONDecodeError as e:
        print(col("✗", "r"), f"{a.file} is not valid JSON: {e}"); return 1
    _finish(cfg, Ledger(cfg.paths).load())
    print(col("✓", "g"), f"imported {len(new)} new, {len(upd)} updated, {len(reg)} regressed finding(s) from {a.file}")
    for m in new[:10]:
        print(col("  +", "g"), f"{m.meta['audit_id']} [{m.meta['severity']}] {m.text}")
    for m in reg:
        print(col("  ⚠ REGRESSION", "r"), f"{m.meta['audit_id']} {m.text}")
    return 0


def cmd_audit_add(a) -> int:
    """Bugs a person found: one typed here, or a list (one per line, CSV, a spreadsheet, JSON; `-` reads stdin)."""
    from .audit import bug_from_line, bugs_from_file, bugs_from_text, record_bugs
    cfg = load_config(); _require(cfg)
    sev = a.severity or "medium"
    if a.source:
        if a.source == "-":
            items, src = bugs_from_text(sys.stdin.read(), sev, a.area or ""), "manual"
        else:
            f = Path(a.source)
            if not f.is_file():
                print(col("✗", "r"), f"no such file: {a.source}"); return 1
            try:
                items, src = bugs_from_file(f, sev, a.area or ""), f.name
            except (ValueError, KeyError, IndexError, OSError) as e:
                print(col("✗", "r"), f"could not read {a.source}: {e}"); return 1
    else:
        line = " ".join(a.title).strip()
        if not line:
            print(col("✗", "r"), 'give the bug in one line, or a list: cosmos flares add "high: Login fails on Safari @ web/login.js:42" · --from bugs.txt|.csv|.xlsx|-'); return 1
        bug = bug_from_line(line, sev, a.area or "")
        if bug is None:
            print(col("✗", "r"), "too short to be a bug: say what is wrong in a few words"); return 1
        if a.severity:
            bug["severity"], bug["_sev_default"] = a.severity, False   # the flag outranks a severity word typed in the line
        bug["locations"] = a.at or bug["locations"]
        bug["sections"] = [[k.title(), getattr(a, k)] for k in ("what", "impact", "fix") if getattr(a, k)]
        items, src = [bug], "manual"
    if not items:
        print(col("✗", "r"), "no bugs found in that input (each needs a title of 8+ characters; a sheet needs a title/bug/summary column)"); return 1
    new, upd, reg = record_bugs(cfg, items, src)
    _finish(cfg, Ledger(cfg.paths).load())
    print(col("✓", "g"), f"recorded {len(new)} new, {len(upd)} updated, {len(reg)} regressed flare(s)")
    for m in new[:20]:
        print(col("  +", "g"), f"{m.meta['audit_id']} [{m.meta['severity']}] {m.text}")
    for m in upd[:20]:
        print(col("  ~", "d"), f"{m.meta['audit_id']} [{m.meta.get('finding_status', 'open')}] {m.text}")
    for m in reg:
        print(col("  ⚠ REGRESSION", "r"), f"{m.meta['audit_id']} {m.text}")
    return 0


def cmd_audit_list(a) -> int:
    from .audit import SEV_ICON
    cfg = load_config(); _require(cfg)
    fs = _findings(cfg, a)
    if a.json:
        from .audit import export_json
        print(json.dumps(export_json(fs), indent=1, ensure_ascii=False)); return 0
    if not fs:
        print(col("no findings", "d")); return 0
    from .audit import CLOSED, NOTE, OPEN_LIKE, prefix_note
    st_ = [m.meta.get("finding_status", "open") for m in fs]
    print(col(f"open {sum(s in OPEN_LIKE for s in st_)} · closed {sum(s in CLOSED for s in st_)} · notes {sum(s == NOTE for s in st_)} · {prefix_note(cfg)}", "d"))
    for m in fs:
        st = m.meta.get("finding_status", "open")
        print(f"{SEV_ICON.get(m.meta.get('severity'),'⚪')} {m.meta.get('audit_id','').ljust(12)} {m.meta.get('severity','').ljust(8)} "
              + (col(st.ljust(10), "y" if st in ("open", "regressed") else "d")) + f" {m.text}")
    return 0


def cmd_audit_show(a) -> int:
    cfg = load_config(); _require(cfg)
    m = _find_finding(cfg, a.id)
    if not m:
        print(col("no such finding", "r")); return 1
    print(col(f"{m.meta.get('audit_id')} · {m.meta.get('severity','').upper()} · {m.meta.get('finding_status','open')}", "B"))
    print(m.text)
    if m.meta.get("locations"):
        print(col("  where  ", "d") + m.meta["locations"])
    for label, text in m.details:
        print(f"\n  {col(label, 'B')}\n  {text}")
    print(col(f"\n  memory {m.id} · found at {m.meta.get('found_commit','?')} · verified {m.last_verified}" + (f" · fixed at {m.meta['fixed_commit']}" if m.meta.get("fixed_commit") else ""), "d"))
    if m.reason:
        print(col("  " + m.reason, "d"))
    return 0


def cmd_audit_set(new_status: str):
    def fn(a) -> int:
        from .audit import set_status
        cfg = load_config(); _require(cfg)
        m = _find_finding(cfg, a.id)
        if not m:
            print(col("no such finding", "r")); return 1
        set_status(cfg, m, new_status, " ".join(a.note or []), commit=getattr(a, "commit", None) or "", branch=getattr(a, "branch", None) or "")
        _finish(cfg, Ledger(cfg.paths).load())
        where = " · ".join(x for x in (m.meta.get(f"{new_status}_commit", ""), m.meta.get(f"{new_status}_branch", "")) if x)
        print(col("✓", "g"), f"{m.meta.get('audit_id')} → {new_status}" + (f" ({where})" if where else ""))
        return 0
    return fn


def cmd_audit_edit(a) -> int:
    from .audit import edit_finding
    cfg = load_config(); _require(cfg)
    m = _find_finding(cfg, a.id)
    if not m:
        print(col("no such finding", "r")); return 1
    changed = edit_finding(cfg, m, title=a.title, severity=a.severity, locations=a.locations, area=a.area)
    if not changed:
        print(col("nothing to change: pass --title, --severity, --locations or --area", "y")); return 1
    _finish(cfg, Ledger(cfg.paths).load())
    print(col("✓", "g"), f"{m.meta.get('audit_id')}: {', '.join(changed)} updated")
    return 0


def cmd_audit_stage(a) -> int:
    from .audit import STAGE_BRANCHES, prefix_note
    cfg = load_config(); _require(cfg)
    print(prefix_note(cfg))
    extra = cfg.get("flares.stages") or {}
    print(col("  branch → stage (first match wins; add your own under flares.stages in .cosmos/config.json):", "d"))
    for glob, stage in list(extra.items() if isinstance(extra, dict) else []) + STAGE_BRANCHES:
        print(col(f"    {glob:<12} {str(stage).upper()}", "d"))
    print(col("    main / master / trunk: PROD once a version tag (v1.2.0) is reachable, else DEV · any other branch: DEV", "d"))
    print(col("  a flare keeps the prefix it was filed with; flares.stage pins the stage, flares.project adds a project tag (RET-QA-…)", "d"))
    return 0


def cmd_audit_export(a) -> int:
    from .audit import export_json
    cfg = load_config(); _require(cfg)
    if a.format == "xlsx" or (a.out or "").endswith(".xlsx"):
        from .xlsx import flares_sheet, workbook
        out = Path(a.out or f"{cfg.paths.root.name}-flares.xlsx")
        out.write_bytes(workbook([flares_sheet({m.id: m for m in _findings(cfg, a)})]))
        print(col("✓", "g"), f"wrote {out}"); return 0
    data = export_json(_findings(cfg, a))
    if a.out:
        Path(a.out).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n"); print(col("✓", "g"), f"wrote {len(data)} findings to {a.out}")
    else:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def cmd_export(a) -> int:
    """One Excel workbook: flares, facts, rules, lanes, endpoints, playbooks (or the sheets named with --only)."""
    from .xlsx import SHEETS, write
    cfg = load_config(); _require(cfg)
    which = [w.strip() for w in (a.only or ",".join(SHEETS)).split(",") if w.strip()]
    unknown = [w for w in which if w not in SHEETS]
    if unknown:
        print(col("✗", "r"), f"unknown sheet(s): {', '.join(unknown)} — choose from {', '.join(SHEETS)}"); return 2
    out = write(cfg, Path(a.out or f"{cfg.paths.root.name}-cosmos.xlsx"), which)
    print(col("✓", "g"), f"{out} ({', '.join(which)})")
    return 0


def cmd_audit_report(a) -> int:
    from .audit import report_markdown, report_slack
    cfg = load_config(); _require(cfg)
    fs = _findings(cfg, a)
    text = report_markdown(cfg, fs) if a.format == "md" else json.dumps(report_slack(cfg, fs), indent=1, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(text); print(col("✓", "g"), f"wrote {a.out}")
    else:
        print(text)
    return 0


def cmd_audit_slack(a) -> int:
    from .audit_slack import PostState, SlackClient, publish, validate_cards
    cfg = load_config(); _require(cfg)
    from .audit import findings
    from .audit import PUBLISHABLE
    fs = [m for m in findings(Ledger(cfg.paths).load(), None, a.severity) if m.meta.get("finding_status", "open") in PUBLISHABLE]
    state = PostState(cfg.paths.state / "slack-posted.json")
    if a.seed_state:
        from .audit import flare_prefix
        n = state.seed_from(Path(a.seed_state), a.prefix or flare_prefix(cfg)); state.save()
        print(col("✓", "g"), f"seeded {n} already-posted id(s) from {a.seed_state}")
    if a.validate:
        errs = validate_cards(SlackClient(None), fs)
        for e in errs:
            print(col("✗", "r"), e)
        print(col("✓", "g") if not errs else col("!", "y"), f"{len(fs) - len(errs)}/{len(fs)} cards valid")
        return 1 if errs else 0
    if a.status:
        from .audit import NOTE
        pend = [m.meta.get("audit_id") for m in fs if not state.posted(m.meta.get("audit_id", m.id))]
        notes = sum(1 for m in fs if m.meta.get("finding_status") == NOTE)
        print(f"open {len(fs) - notes} · notes {notes} · posted {len(fs) - len(pend)} · pending {len(pend)}" + (": " + ", ".join(pend) if pend else ""))
        return 0
    channel = a.channel or os.environ.get("SLACK_CHANNEL") or ""
    if a.convert:
        from .audit_slack import convert
        if not channel:
            print(col("--channel (or SLACK_CHANNEL) is required", "r")); return 2
        return convert(cfg, fs, channel, a.dry, a.only, a.ts, state)
    if a.send and not channel:
        print(col("--channel (or SLACK_CHANNEL) is required to send", "r")); return 2
    res = publish(cfg, fs, channel, a.send, a.all, state)
    print(col("✓", "g"), f"{'posted' if a.send else 'previewed'} {res['posted'] if a.send else len(fs) - res['skipped']} · skipped {res['skipped']} already posted" + ("" if a.send else "   (add --send to publish)"))
    return 0


def cmd_audit_lint(a) -> int:
    from .audit_lint import config_from, lint
    cfg = load_config(); _require(cfg)
    lc = config_from(cfg.get("audit", {}) or {}, {"repo_base": a.repo_base, "crud_glob": a.crud_glob, "module_prefix": a.module_prefix, "roots": a.roots, "sys_path": a.sys_path})
    os.chdir(cfg.paths.root)
    issues = lint(lc)
    if a.json:
        print(json.dumps([i.__dict__ for i in issues], indent=1)); return 1 if issues else 0
    for i in issues:
        print(col("✗", "r"), i)
    print(col("✓ no suspect filter keys", "g") if not issues else col(f"{len(issues)} suspect filter key(s)", "y"))
    return 1 if issues else 0


# ---------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cosmos", description="Git-native shared engineering memory for AI coding agents.")
    p.add_argument("--version", action="version", version=f"cosmos {__version__}")
    sp = p.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("init", help="set up .cosmos/, hooks, CLAUDE.md/AGENTS.md block, Obsidian vault"); s.add_argument("path", nargs="?"); s.add_argument("--command", help="hook command override"); s.add_argument("--no-vendor", action="store_true", help="don't vendor cosmos into .cosmos/vendor (teammates must pip install)"); s.add_argument("--no-user-hooks", action="store_true", help="do not touch ~/.claude/settings.json"); s.add_argument("--no-seed", action="store_true", help="do not read past sessions or start the first dream"); s.add_argument("--branch", action="store_true", help="keep the ledger on its own `cosmos` branch instead of in this branch"); s.add_argument("--no-branch", action="store_true", help=argparse.SUPPRESS); s.set_defaults(fn=cmd_init)
    s = sp.add_parser("status", help="quick status"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_status)
    s = sp.add_parser("hook", help="(internal) Claude Code hook entrypoint, reads event JSON on stdin"); s.set_defaults(fn=cmd_hook)
    s = sp.add_parser("capture", help="capture from session logs: Claude Code, Codex, Gemini/Antigravity, an OpenCode run"); s.add_argument("--transcript"); s.add_argument("--opencode-stream", help="an `opencode run --format json` output"); s.add_argument("--prompt", help="the run's prompt (the stream does not carry it)"); s.add_argument("--agent", default="all", choices=["all", "claude", "codex", "gemini"]); s.add_argument("-v", "--verbose", action="store_true"); s.add_argument("--rebuild-journal", action="store_true", help="re-read whole transcripts and write the journal for work done before cosmos was installed"); s.add_argument("--days", type=int, default=14, help="when reading whole transcripts, only turns from the last N days are read by the model (default 14)"); s.add_argument("--reread", action="store_true", help="start again from the beginning of every transcript (with --days, the model reads only recent turns)"); s.set_defaults(fn=cmd_capture)
    s = sp.add_parser("mcp", help="run the MCP server (stdio) — one point of contact for every agent"); s.add_argument("--root", help="the repository to serve, when the server is not started inside it (Claude Desktop / Cowork)"); s.set_defaults(fn=cmd_mcp)
    s = sp.add_parser("connect", help="wire agents to cosmos: instruction files, MCP configs, slash commands"); s.add_argument("agents", nargs="*", metavar="agent", help="all (default) or any of: claude codex gemini cursor copilot cline windsurf opencode (opencode only by name)"); s.add_argument("--write-user", action="store_true", help="also write ~/.codex/config.toml and the ~/.codex/prompts commands"); s.set_defaults(fn=cmd_connect)
    s = sp.add_parser("eval", help="recall eval: does the right fact reach the agent? recall@k over the ledger"); s.add_argument("-k", type=int, default=5); s.add_argument("--show", type=int, default=10); s.set_defaults(fn=cmd_eval)
    s = sp.add_parser("sync", help="commit the team memory now (dreams and the watcher do this for you)"); s.add_argument("--push", action="store_true", help="ledger-branch mode only: push the cosmos branch"); s.add_argument("--inline", action="store_true", help="move the ledger from the cosmos branch into this branch"); s.add_argument("-m", "--message"); s.set_defaults(fn=cmd_sync)
    s = sp.add_parser("watch", help="follow every agent's sessions on this machine (all worktrees, subagents; hooks not required)"); s.add_argument("--interval", type=int, default=30); s.add_argument("--once", action="store_true"); s.add_argument("--agent", choices=["all", "claude", "codex", "gemini"], default="all"); s.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS); s.add_argument("--idle", type=int, default=120, help=argparse.SUPPRESS); s.set_defaults(fn=cmd_watch)
    s = sp.add_parser("hooks", help="install the Claude Code hooks at user level (~/.claude/settings.json) so any checkout or worktree is covered"); s.add_argument("--user", action="store_true", help="(default) user level"); s.set_defaults(fn=cmd_hooks)
    s = sp.add_parser("dream", help="consolidate observations into the ledger"); s.add_argument("--llm", action="store_true", help="force LLM refinement"); s.add_argument("--no-llm", action="store_true"); s.add_argument("--auto", action="store_true", help=argparse.SUPPRESS); s.add_argument("--recurate", action="store_true", help="ask the model to re-judge every existing fact against the current bar (keep · rewrite · retire)"); s.set_defaults(fn=cmd_dream)
    for name in ("ui", "ledger"):
        s = sp.add_parser(name, help="open the control room (overview · ledger · flares · dreams · verdicts · activity)"); s.add_argument("--port", type=int, default=7331, help="first port to try (default 7331; the next free one is used if busy)"); s.add_argument("--strict-port", action="store_true", help="fail instead of moving to the next free port"); s.add_argument("--static", action="store_true", help="write a read-only snapshot HTML instead of serving"); s.add_argument("--obsidian", action="store_true"); s.add_argument("--no-open", action="store_true"); s.set_defaults(fn=cmd_ledger)
    s = sp.add_parser("obsidian", help="prepare/open the ledger as an Obsidian vault"); s.add_argument("--open", action="store_true"); s.add_argument("--vault", help="link ledger into an existing vault"); s.set_defaults(fn=cmd_obsidian)
    s = sp.add_parser("remember", help="add an explicit memory"); s.add_argument("text", nargs="+"); s.add_argument("-c", "--category", default="convention", choices=["architecture", "decision", "convention", "constraint", "bug", "dependency", "workflow", "domain", "rejected", "finding"]); s.add_argument("-f", "--file", action="append"); s.add_argument("--title", help="a plain headline of at most 8 words"); s.add_argument("--why", help="the reason, one sentence"); s.set_defaults(fn=cmd_remember)
    s = sp.add_parser("forget", help="retire a memory"); s.add_argument("id"); s.add_argument("--hard", action="store_true", help="delete the note instead of marking forgotten"); s.set_defaults(fn=cmd_forget)
    s = sp.add_parser("verify", help="mark a memory verified today"); s.add_argument("id"); s.add_argument("--resolve", action="store_true", help="also supersede whatever it contradicts"); s.set_defaults(fn=cmd_verify)
    s = sp.add_parser("why", help="explain a memory: evidence, timeline, contradictions"); s.add_argument("query", nargs="+"); s.set_defaults(fn=cmd_why)
    s = sp.add_parser("search", help="rank memories for a query / file"); s.add_argument("query", nargs="*"); s.add_argument("-f", "--file", action="append"); s.add_argument("-k", type=int, default=8); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_search)
    s = sp.add_parser("review", help="list contradictions and stale candidates; --repoint follows moved evidence"); s.add_argument("--repoint", action="store_true", help="stale facts whose files moved: follow git's renames, revive what still holds (dry run)"); s.add_argument("--yes", action="store_true", help="with --repoint: apply"); s.set_defaults(fn=cmd_review)
    s = sp.add_parser("health", help="memory quality metrics"); s.set_defaults(fn=cmd_health)
    s = sp.add_parser("render", help="rewrite CLAUDE.md/AGENTS.md block and ledger index"); s.set_defaults(fn=cmd_render)
    s = sp.add_parser("doctor", help="check the installation"); s.set_defaults(fn=cmd_doctor)
    s = sp.add_parser("uninstall", help="remove hooks from .claude/settings.json"); s.set_defaults(fn=cmd_uninstall)
    s = sp.add_parser("update", help="refresh the vendored copy in .cosmos/vendor from the installed cosmos"); s.set_defaults(fn=cmd_update)
    s = sp.add_parser("upgrade", help="bring the latest release into this repository (checksum-verified) and run its repairs; runs by itself daily"); s.add_argument("--check", action="store_true", help="only say whether a newer release exists"); s.add_argument("--auto", action="store_true", help=argparse.SUPPRESS); s.set_defaults(fn=cmd_upgrade)
    s = sp.add_parser("routines", help="cosmos's work as Claude Routines (cloud runs on a schedule or trigger): what to set up, once"); s.set_defaults(fn=cmd_routines)
    s = sp.add_parser("routine", help="print the steps of one routine run (what the Claude Routine follows)"); s.add_argument("name"); s.set_defaults(fn=cmd_routine)
    s = sp.add_parser("scan", help="security: credentials, hidden Unicode and agent-steering text in the repository; withheld notes; --tools runs the installed scanners"); s.add_argument("--tools", action="store_true"); s.add_argument("--json", action="store_true"); s.add_argument("--allow", action="append", metavar="ID", help="show a withheld note to agents again (a quoted injection test, on purpose)"); s.set_defaults(fn=cmd_scan)
    s = sp.add_parser("pulse", help="how cosmos is doing here: health checks and measured metrics (usage, memory, flares, recall, context, dreams)"); s.add_argument("--bench", action="store_true", help="also time each hook (fresh process, median of 5)"); s.add_argument("--save", action="store_true", help="write .cosmos/ledger/metrics/<date>.json"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_pulse)
    s = sp.add_parser("repair", help="rewrite what older versions wrote wrongly: hooks, slash commands, the Codex plugin listing, a pinned Desktop MCP entry"); s.set_defaults(fn=cmd_repair)

    s = sp.add_parser("lanes", help="facts, findings and people per feature lane; flags overlap"); s.add_argument("--days", type=int, default=30); s.add_argument("--json", action="store_true"); s.add_argument("--propose", action="store_true", help="suggest a lanes mapping (LLM if configured, else from paths)"); s.add_argument("--write", action="store_true", help="with --propose: save to config and re-file"); s.add_argument("--no-llm", action="store_true"); s.set_defaults(fn=cmd_lanes)
    s = sp.add_parser("atlas", help="build architecture inventory + diagrams from the repo (or --check for drift)"); s.add_argument("--check", action="store_true"); s.add_argument("--deep", action="store_true", help="let the model follow the Atlas prompt now (system context, containers, data flow, deployment, dependencies, lanes)"); s.add_argument("--format", choices=["html", "md"], help="html (default): also write atlas.html, every diagram on one navigable page; md: Markdown only"); s.set_defaults(fn=cmd_atlas)
    s = sp.add_parser("charter", help="the team's working agreement: show | add \"rule\" | edit | gate"); s.add_argument("action", nargs="?", default="show", choices=["show", "add", "edit", "gate"]); s.add_argument("text", nargs="*"); s.add_argument("--section", default="Architecture rules"); s.set_defaults(fn=cmd_charter)
    s = sp.add_parser("horizon", aliases=["intake"], help="map a feature before coding: lanes, collisions, flares, people"); s.add_argument("text", nargs="+"); s.add_argument("-f", "--file", action="append", help="folder or file it will touch (repeatable)"); s.add_argument("--attach", action="append", help="ad-hoc document to read as context (PRD, spec, notes)"); s.add_argument("--brief", help="text file with the brief"); s.add_argument("--json", action="store_true"); s.add_argument("--no-save", action="store_true"); s.set_defaults(fn=cmd_intake)
    s = sp.add_parser("export", help="an Excel workbook: flares, facts, rules, lanes, endpoints, playbooks"); s.add_argument("-o", "--out", help="file (default <repo>-cosmos.xlsx)"); s.add_argument("--only", help="comma-separated sheets, e.g. flares,rules"); s.set_defaults(fn=cmd_export)
    s = sp.add_parser("playbooks", help="the team's long-form prompts (QA protocol, runbooks) found in the repo, as commands for every agent: list | add <file|qa>"); s.add_argument("action", nargs="?", default="list", choices=["list", "add"]); s.add_argument("source", nargs="?"); s.add_argument("--name", help="command name for an added playbook"); s.set_defaults(fn=cmd_playbooks)
    s = sp.add_parser("gate", help="show Gate rules, or dry-run it on a transcript"); s.add_argument("--transcript"); s.add_argument("--opencode-stream", help="an `opencode run --format json` output: exits 2 with the checklist when the Gate holds"); s.add_argument("--prompt", help="the run's prompt (the stream does not carry it)"); s.set_defaults(fn=cmd_gate)

    au = sp.add_parser("flares", aliases=["audit"], help="QA / security findings (flares) as memory: import, track lifecycle, report, publish").add_subparsers(dest="audit_cmd", required=True)
    from .audit import FINDING_STATUSES as FST, SEVERITIES as SEVS
    x = au.add_parser("import", help="import findings JSON (id, severity, title, area, locations, sections)"); x.add_argument("file"); x.add_argument("--prefix", help="id prefix for this import only, e.g. PENTEST (default: the project's lifecycle stage, see `cosmos flares stage`)"); x.add_argument("--source", help="source document name"); x.add_argument("-y", "--yes", action="store_true", help="create the file (empty) if it does not exist"); x.set_defaults(fn=cmd_audit_import)
    x = au.add_parser("add", aliases=["record"], help="record bugs found by hand: one typed here, or a list (--from bugs.txt|.csv|.xlsx|.json|-)"); x.add_argument("title", nargs="*", help='"high: Login fails on Safari @ web/login.js:42" (severity and @ location optional)')
    x.add_argument("--severity", choices=SEVS); x.add_argument("--at", help="where: path:line (· separated for several)"); x.add_argument("--what"); x.add_argument("--impact"); x.add_argument("--fix"); x.add_argument("--area")
    x.add_argument("--from", dest="source", help="a list: .txt/.md one bug per line, .csv/.tsv/.xlsx with a header row (title, severity, location, what, impact, fix, area, status, id), .json, or - for stdin"); x.set_defaults(fn=cmd_audit_add)
    x = au.add_parser("list", help="list findings"); x.add_argument("--status", choices=FST); x.add_argument("--severity", choices=SEVS); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_audit_list)
    x = au.add_parser("show", help="show one finding"); x.add_argument("id"); x.set_defaults(fn=cmd_audit_show)
    def status_args(x):
        x.add_argument("id"); x.add_argument("note", nargs="*")
        x.add_argument("--commit", help="the commit that holds the work, when it is not this checkout's HEAD (a fix made in another worktree)")
        x.add_argument("--branch", help="the branch that holds the work")
    for name, status, help_ in (("fix", "fixed", "mark fixed (records HEAD, or --commit)"), ("withdraw", "withdrawn", "not a bug / by design — kept so nobody re-files it"),
                                ("wontfix", "wontfix", "accepted risk"), ("reopen", "open", "reopen a closed finding"), ("claim", "claimed", "someone / the fix loop is on it"),
                                ("pr-open", "pr_open", "a PR is open for it"), ("needs-human", "needs_human", "could not reproduce or intent is ambiguous — a human decides")):
        # the status's own name works too: `flares claimed <id>` is `flares claim <id>`
        aliases = [n for n in dict.fromkeys([status, status.replace("_", "-")]) if n not in (name, "open")]   # `flares open` would read as a list
        x = au.add_parser(name, aliases=aliases, help=help_); status_args(x); x.set_defaults(fn=cmd_audit_set(status))
    x = au.add_parser("set", help="set any lifecycle status"); x.add_argument("id"); x.add_argument("status", choices=FST); x.add_argument("note", nargs="*")
    x.add_argument("--commit"); x.add_argument("--branch"); x.set_defaults(fn=lambda a: cmd_audit_set(a.status)(a))
    x = au.add_parser("edit", help="correct a flare after filing: title, severity, locations, area (its id stays)"); x.add_argument("id")
    x.add_argument("--title"); x.add_argument("--severity", choices=SEVS); x.add_argument("--locations"); x.add_argument("--area"); x.set_defaults(fn=cmd_audit_edit)
    x = au.add_parser("stage", help="the prefix a new flare gets here, and the lifecycle stage it comes from"); x.set_defaults(fn=cmd_audit_stage)
    x = au.add_parser("lint", help="flag repository filter keys that are not real model columns (AST; see docs/flares.md)"); x.add_argument("--repo-base"); x.add_argument("--crud-glob"); x.add_argument("--module-prefix"); x.add_argument("--roots", nargs="*"); x.add_argument("--sys-path", nargs="*"); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_audit_lint)
    x = au.add_parser("export", help="export findings: JSON (same schema as import) or an Excel sheet"); x.add_argument("-o", "--out"); x.add_argument("--format", choices=["json", "xlsx"], default="json", help="xlsx: an Excel sheet (also chosen by an .xlsx --out)"); x.add_argument("--status", choices=FST); x.add_argument("--severity", choices=SEVS); x.set_defaults(fn=cmd_audit_export)
    x = au.add_parser("report", help="regenerate the audit report from the ledger"); x.add_argument("--format", choices=["md", "slack"], default="md"); x.add_argument("-o", "--out"); x.add_argument("--status", choices=FST); x.add_argument("--severity", choices=SEVS); x.set_defaults(fn=cmd_audit_report)
    x = au.add_parser("slack", help="publish open findings as Block Kit cards (dry run unless --send)"); x.add_argument("--send", action="store_true"); x.add_argument("--status", action="store_true", help="what is posted vs pending"); x.add_argument("--validate", action="store_true", help="blocks.validate every card (no token needed)"); x.add_argument("--all", action="store_true", help="repost everything"); x.add_argument("--channel"); x.add_argument("--seed-state", help="import a legacy .slack-posted.json"); x.add_argument("--prefix", help="with --seed-state: the prefix the legacy ids used (default: the prefix new flares get here)"); x.add_argument("--severity", choices=SEVS)
    x.add_argument("--convert", action="store_true", help="rewrite already-posted messages in place as cards (chat.update)"); x.add_argument("--dry", action="store_true"); x.add_argument("--only", help="one audit id"); x.add_argument("--ts", help="message ts or permalink (skips channels:history)")
    x.set_defaults(fn=cmd_audit_slack)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except KeyboardInterrupt:
        return 130
