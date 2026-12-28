"""`cosmos ui`: the local control room. One HTML app + a tiny stdlib JSON server on localhost.

Pages: Overview (live pipeline), Ledger (memory explorer), Flares (kanban by lifecycle), Dreams (execution history,
run a dream), Verdicts (contradictions / stale candidates / findings that need a human), Activity (observations, hook log).
Every action goes through POST /api/action and calls the same functions the CLI uses.
"""
from __future__ import annotations

import json
import os
import threading
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

from . import __version__
from .config import Config, git_author, git_head
from .store import Ledger, Memory, Observations, State, make_id, today


# ---------------------------------------------------------------- data
def _mem(m: Memory) -> Dict[str, Any]:
    return {"id": m.id, "text": m.text, "category": m.category, "status": m.status, "confidence": m.confidence, "importance": m.importance,
            "source": m.source, "created": m.created, "updated": m.updated, "last_verified": m.last_verified, "evidence_count": m.evidence_count,
            "files": m.files, "tags": m.tags, "authors": m.authors, "supersedes": m.supersedes, "superseded_by": m.superseded_by,
            "contradicts": m.contradicts, "related": m.related, "reason": m.reason, "meta": m.meta, "details": m.details,
            "view": _plain(m)}


def _plain(m: Memory) -> Dict[str, Any]:
    from .plain import view
    if m.category == "finding":
        return {"title": m.text, "sentence": "", "chips": []}     # a flare's title is already its headline
    return view(m.text, m.meta, m.category)


def _live(cfg: Config) -> List[Dict[str, Any]]:
    from .watch import load_live
    return sorted(load_live(cfg).values(), key=lambda s: s.get("last", ""), reverse=True)


BACKGROUND_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
                    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}


def snapshot(cfg: Config) -> Dict[str, Any]:
    mems = Ledger(cfg.paths).load()
    state = State(cfg.paths)
    obs = list(Observations(cfg.paths).iter_all())
    pending = [o for o in obs if o.get("id") and not state.is_dreamed(o["id"])]
    runs: List[Dict] = []
    d = cfg.paths.state / "dreams"
    if d.exists():
        for p in sorted(d.glob("*.json"), reverse=True)[:50]:
            try:
                runs.append(json.loads(p.read_text()))
            except Exception:
                pass
    log = cfg.paths.log.read_text().splitlines()[-80:] if cfg.paths.log.exists() else []
    active = [m for m in mems.values() if m.status == "active"]
    fresh = sum(1 for m in active if (date.today() - date.fromisoformat(m.last_verified)).days <= 90) if active else 0
    settings = cfg.paths.claude_settings
    hooks = sorted(json.loads(settings.read_text()).get("hooks", {}).keys()) if settings.exists() else []
    hooks = [h for h in hooks if "cosmos" in settings.read_text()]
    from .atlas import check as atlas_check
    from .charter import body as charter_body, gate_config, rules as charter_rules
    from .intake import list_intakes
    from .lanes import lane_report
    atlas_dir = cfg.paths.ledger / "atlas"
    atlas_docs = {}
    if atlas_dir.exists():
        for name in ("inventory", "containers", "deployment", "api", "dependencies", "system-context", "data-flow", "lanes"):
            f = atlas_dir / f"{name}.md"
            if f.exists():
                atlas_docs[name] = f.read_text()
    inject = {"today_tokens": 0, "today_count": 0, "by_event": {}}
    il = cfg.paths.state / "inject.log"
    if il.exists():
        for l in il.read_text().splitlines()[-2000:]:
            parts = l.split()
            if len(parts) >= 3 and parts[0].startswith(date.today().isoformat()):
                try:
                    inject["today_tokens"] += int(parts[2]); inject["today_count"] += 1
                    inject["by_event"][parts[1]] = inject["by_event"].get(parts[1], 0) + int(parts[2])
                except ValueError:
                    pass
    team: Dict[str, Dict[str, Any]] = {}
    jdir = cfg.paths.ledger / "journal"
    if jdir.exists():
        import re as _re
        for p in sorted(jdir.glob("*.md"), reverse=True)[:14]:
            day = p.stem
            for line in p.read_text().splitlines():
                m_ = _re.match(r"- \*\*(\d\d:\d\d)\*\* (.+?) · \*([^*]+)\*(?: · `([^`]*)`)? — (.*)", line)
                if not m_:
                    continue
                who, lane, branch, rest = m_.group(2), m_.group(3), m_.group(4) or "", m_.group(5)
                t = team.setdefault(who, {"name": who, "entries": 0, "commits": 0, "lanes": {}, "branches": {}, "last": day})
                t["entries"] += 1; t["commits"] += rest.count('commit')
                t["lanes"][lane] = t["lanes"].get(lane, 0) + 1
                if branch:
                    t["branches"][branch] = t["branches"].get(branch, 0) + 1
                t["last"] = max(t["last"], day)
    team_rows = sorted(team.values(), key=lambda t: (-t["entries"], t["name"]))
    for t in team_rows:
        t["lanes"] = [k for k, _ in sorted(t["lanes"].items(), key=lambda kv: -kv[1])[:4]]
        t["branches"] = [k for k, _ in sorted(t["branches"].items(), key=lambda kv: -kv[1])[:3]]
    return {
        "team": team_rows,
        "inject": inject,
        "lanes": lane_report(cfg, mems, obs), "atlas": {"check": atlas_check(cfg), "docs": atlas_docs},
        "charter": {"body": charter_body(cfg), "rules": [_mem(m) for m in charter_rules(mems)], "gate": gate_config(cfg)},
        "intakes": list_intakes(cfg),
        "version": __version__, "repo": cfg.paths.root.name, "root": str(cfg.paths.root), "head": git_head(cfg.paths.root), "author": git_author(cfg.paths.root),
        "memories": [_mem(m) for m in mems.values()],
        "observations": sorted(obs, key=lambda o: o.get("ts", ""), reverse=True)[:300],
        "pending_observations": len(pending), "windows_waiting": len(state.data.get("windows", [])), "live": _live(cfg), "dreams": runs, "hooklog": log, "hooks": hooks,
        "sessions": len(state.data.get("sessions", {})), "agents": sorted({o.get("agent", "claude") for o in obs}),
        "health": {"total": len(mems), "active": len(active), "with_evidence": int(100 * sum(1 for m in active if m.files) / max(1, len(active))),
                   "fresh90": int(100 * fresh / max(1, len(active))), "contradicted": sum(1 for m in mems.values() if m.status == "contradicted"),
                   "stale": sum(1 for m in mems.values() if m.status == "stale-candidate"), "superseded": sum(1 for m in mems.values() if m.status == "superseded"),
                   "explicit": sum(1 for m in mems.values() if m.source == "explicit"), "findings": sum(1 for m in mems.values() if m.category == "finding")},
        "config": cfg.data,
    }


def act(cfg: Config, req: Dict[str, Any]) -> Dict[str, Any]:
    from .render import render_all
    t = req.get("type")
    ledger = Ledger(cfg.paths)
    mems = ledger.load()
    if t == "dream":
        from .dream import dream
        rep = dream(cfg, use_llm=req.get("llm"))
        render_all(cfg, ledger.load())
        return {"ok": True, "report": rep.to_dict()}
    if t == "atlas":
        from .atlas import build
        inv = build(cfg)
        return {"ok": True, "apps": len(inv["apps"]), "services": len(inv["services"]), "stores": len(inv["stores"])}
    if t in ("horizon", "intake"):
        from .intake import analyse, save
        text = " ".join(str(req.get("text", "")).split())
        if len(text) < 6:
            return {"ok": False, "error": "describe the feature in a sentence"}
        files = req.get("files") if isinstance(req.get("files"), list) else [f for f in str(req.get("files", "")).split() if f]
        atts = [{"name": str(a.get("name", "file"))[:120], "text": str(a.get("text", ""))[:200_000]} for a in (req.get("attachments") or []) if isinstance(a, dict)]
        res = analyse(cfg, text, files, brief=str(req.get("brief", ""))[:20_000], attachments=atts)
        p = save(cfg, res)
        return {"ok": True, "file": p.name}
    if t == "charter_add":
        from .charter import add_section_rule
        from .privacy import redact
        text = redact(" ".join(str(req.get("text", "")).split()))[0]
        if len(text) < 8:
            return {"ok": False, "error": "too short"}
        add_section_rule(cfg, text, str(req.get("section", "Architecture rules")))
        mid = make_id(text)
        mems[mid] = mems.get(mid) or Memory(id=mid, text=text, category="convention", source="explicit", confidence=0.95, importance=0.95, authors=[git_author(cfg.paths.root)])
        brain.save_all(mems.values()); render_all(cfg, mems)
        return {"ok": True}
    if t == "capture":
        from .adapters import find_claude_sessions
        from .hooks import capture
        n = sum(capture(cfg, {"transcript_path": str(p), "session_id": sid, "hook_event_name": "manual", "cwd": str(cfg.paths.root)}) for p, sid in find_claude_sessions(cfg.paths.root))
        return {"ok": True, "captured": n}
    if t == "remember":
        from .privacy import redact
        text, _ = redact(" ".join(str(req.get("text", "")).split()))
        if len(text) < 8:
            return {"ok": False, "error": "too short"}
        mid = make_id(text)
        m = mems.get(mid) or Memory(id=mid, text=text, category=req.get("category", "convention"), source="explicit", confidence=0.95, importance=0.95, authors=[git_author(cfg.paths.root)])
        m.status, m.updated, m.last_verified = "active", today(), today()
        mems[mid] = m
    elif t in ("verify", "forget", "keep", "both_valid", "reopen"):
        m = mems.get(req.get("id", ""))
        if not m:
            return {"ok": False, "error": "no such memory"}
        if t == "verify":
            m.status, m.last_verified, m.updated = "active", today(), today()
            m.confidence = min(0.99, m.confidence + 0.1)
            m.reason = f"Verified in UI by {git_author(cfg.paths.root)} on {today()}"
        elif t == "forget":
            m.status, m.updated, m.reason = "forgotten", today(), f"Forgotten in UI by {git_author(cfg.paths.root)} on {today()}"
        elif t == "reopen":
            m.status, m.updated, m.reason = "active", today(), f"Reopened in UI on {today()}"
        elif t == "keep":       # keep this one, supersede the other side of the contradiction
            other = mems.get(req.get("drop", ""))
            m.status, m.last_verified, m.updated = "active", today(), today()
            m.contradicts = [c for c in m.contradicts if c != (other.id if other else None)]
            if other:
                other.status, other.superseded_by, other.updated = "superseded", m.id, today()
                other.reason = f"Superseded on {today()}: team kept [[{m.id}]]" + (f" — {req['note']}" if req.get("note") else "")
                other.contradicts = [c for c in other.contradicts if c != m.id]
                m.supersedes = other.id
            m.reason = f"Kept over {other.id if other else '?'} on {today()}"
        elif t == "both_valid":
            other = mems.get(req.get("other", ""))
            for a, b in ((m, other), (other, m)):
                if a is None:
                    continue
                a.status, a.updated = "active", today()
                a.contradicts = [c for c in a.contradicts if b is None or c != b.id]
                a.reason = f"Reviewed {today()}: both valid" + (f" — {req['note']}" if req.get("note") else "")
    elif t == "flares_add":
        return _flares_add(cfg, req)
    elif t == "finding_status":
        from .audit import set_status
        m = mems.get(req.get("id", ""))
        if not m:
            return {"ok": False, "error": "no such finding"}
        try:
            set_status(cfg, m, str(req.get("status")), str(req.get("note", "")))
        except SystemExit as e:
            return {"ok": False, "error": str(e)}
        render_all(cfg, ledger.load())
        return {"ok": True}
    else:
        return {"ok": False, "error": f"unknown action {t}"}
    ledger.save_all(mems.values())
    render_all(cfg, mems)
    return {"ok": True}


BUG_FILES = (".txt", ".md", ".csv", ".tsv", ".xlsx", ".json")


def _flares_add(cfg: Config, req: Dict[str, Any]) -> Dict[str, Any]:
    """The Flares page's Record bugs: typed or pasted lines, or a file a person kept (sheet, CSV, list)."""
    import base64
    import tempfile
    import zipfile
    from .audit import SEVERITIES, bugs_from_file, bugs_from_text, record_bugs
    from .render import render_all
    sev = req.get("severity") if req.get("severity") in SEVERITIES else "medium"
    area = str(req.get("area") or "").strip()[:80]
    if req.get("file_b64"):
        name = Path(str(req.get("file_name") or "bugs.txt")).name
        if not name.lower().endswith(BUG_FILES):
            return {"ok": False, "error": f"{name}: use {' '.join(BUG_FILES)}"}
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / name
            f.write_bytes(base64.b64decode(str(req["file_b64"]).split(",")[-1]))
            try:
                items = bugs_from_file(f, sev, area)
            except (ValueError, KeyError, IndexError, zipfile.BadZipFile) as e:
                return {"ok": False, "error": f"could not read {name}: {e}"}
        src = name
    else:
        items, src = bugs_from_text(str(req.get("text") or ""), sev, area), "manual"
    if not items:
        return {"ok": False, "error": "no bugs found: one per line, each a few words (a sheet needs a title, bug or summary column)"}
    new, upd, reg = record_bugs(cfg, items, src)
    render_all(cfg, Ledger(cfg.paths).load())
    return {"ok": True, "new": len(new), "updated": len(upd), "regressed": len(reg), "ids": [m.meta["audit_id"] for m in new + upd + reg][:50]}


# ---------------------------------------------------------------- server
class _Handler(BaseHTTPRequestHandler):
    cfg: Config = None  # type: ignore
    html: str = ""

    def log_message(self, *a):  # quiet
        pass

    def _send_background(self) -> None:
        """ui.background from config.json: an image or video on this machine, served to this console only (never
        committed, vendored or published). A path is relative to the repository unless it is absolute or starts with ~."""
        bg = str((self.cfg.get("ui") or {}).get("background") or "")
        f = Path(bg).expanduser() if bg.startswith(("/", "~")) else self.cfg.paths.root / bg
        kind = BACKGROUND_TYPES.get(f.suffix.lower()) if bg else None
        if not kind or not f.is_file():
            self._send(404, b"no ui.background", "text/plain"); return
        self._send(200, f.read_bytes(), kind)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/state"):
            self._send(200, json.dumps(snapshot(self.cfg), ensure_ascii=False, default=str).encode(), "application/json")
        elif self.path.startswith("/api/tree"):
            import urllib.parse
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rel = (q.get("path", [""])[0] or "").strip("/")
            root = self.cfg.paths.root.resolve()
            target = (root / rel).resolve() if rel else root
            if not str(target).startswith(str(root)) or not target.is_dir():
                self._send(404, b"[]", "application/json"); return
            skip = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".cosmos", ".next", "target", ".idea"}
            items = []
            for e in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                if e.name in skip or (e.name.startswith(".") and e.is_dir()):
                    continue
                items.append({"name": e.name, "dir": e.is_dir(), "path": str(e.relative_to(root))})
                if len(items) >= 300:
                    break
            self._send(200, json.dumps(items).encode(), "application/json")
        elif self.path.startswith("/api/export.xlsx"):
            import urllib.parse
            from .xlsx import SHEETS, build
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            which = [w for w in (q.get("sheets", [""])[0] or ",".join(SHEETS)).split(",") if w in SHEETS] or SHEETS
            body = build(self.cfg, which)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f'attachment; filename="{self.cfg.paths.root.name}-{"-".join(which) if len(which) < len(SHEETS) else "cosmos"}.xlsx"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/atlas.html"):
            f = self.cfg.paths.ledger / "atlas" / "atlas.html"
            if not f.exists():
                from .atlas_html import write
                write(self.cfg)
            self._send(200, f.read_bytes(), "text/html; charset=utf-8")
        elif self.path.startswith("/api/background"):
            self._send_background()
        elif self.path.startswith("/api/note/"):
            mid = self.path.rsplit("/", 1)[-1]
            for p in self.cfg.paths.ledger.rglob(f"{mid}-*.md"):
                self._send(200, p.read_bytes(), "text/markdown; charset=utf-8"); return
            self._send(404, b"not found", "text/plain")
        else:
            self._send(200, self.html.encode(), "text/html; charset=utf-8")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
            # loopback only, same-origin app; still refuse anything not from our page
            if self.headers.get("Origin") and not self.headers["Origin"].startswith("http://127.0.0.1") and not self.headers["Origin"].startswith("http://localhost"):
                self._send(403, b"{}", "application/json"); return
            res = act(self.cfg, req)
        except Exception as e:  # report, never crash the server
            res = {"ok": False, "error": str(e)}
        self._send(200, json.dumps(res, ensure_ascii=False, default=str).encode(), "application/json")


def write_html(cfg: Config) -> Path:
    out = cfg.paths.state / "ui.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(HTML.replace("__REPO__", cfg.paths.root.name).replace("__VERSION__", __version__))
    return out


def serve(cfg: Config, port: int = 7331, open_browser: bool = True, strict_port: bool = False) -> None:
    """Serve this repo's console. If the port is taken (another repo's console, usually) the next free one is used."""
    import errno
    _Handler.cfg = cfg
    _Handler.html = write_html(cfg).read_text()
    import threading
    from .hooks import watcher_running
    from .watch import tick
    if not watcher_running(cfg):
        def _bg():
            import time as _t
            while True:
                try:
                    tick(cfg)
                except Exception:
                    pass
                _t.sleep(int(cfg.get("watch.interval", 30)))
        threading.Thread(target=_bg, daemon=True, name="cosmos-watch").start()
    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), _Handler)
            break
        except OSError as e:
            if e.errno not in (errno.EADDRINUSE, 48, 98) or strict_port:
                raise SystemExit(f"port {p} is in use (another `cosmos ui`?). Pick one with --port.")
    if srv is None:
        raise SystemExit(f"no free port between {port} and {port + 19}; pass --port")
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print(f"cosmos ui · {cfg.paths.root.name} → {url}   (ctrl-c to stop)", flush=True)
    if open_browser and not os.environ.get("COSMOS_REEXEC"):
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    from cosmos import code_stamp, restart_process
    stamp, updated = code_stamp(), threading.Event()

    def _follow_updates():
        import time as _t
        while not updated.is_set():
            _t.sleep(3)
            if code_stamp() != stamp:
                updated.set()
                srv.shutdown()
    threading.Thread(target=_follow_updates, daemon=True, name="cosmos-reload").start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    if updated.is_set():
        print("cosmos was updated, restarting the console", flush=True)
        restart_process()


# ---------------------------------------------------------------- app
HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>cosmos · __REPO__</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 64 64%27%3E%3Crect width=%2764%27 height=%2764%27 rx=%2712%27 fill=%27%23050506%27/%3E%3Cline x1=%2732%27 y1=%276%27 x2=%2732%27 y2=%2758%27 stroke=%27%23ECEAE4%27 stroke-width=%271.5%27/%3E%3Ccircle cx=%2732%27 cy=%2732%27 r=%2715%27 fill=%27%23050506%27 stroke=%27%23ECEAE4%27 stroke-width=%271.6%27/%3E%3Ccircle cx=%2732%27 cy=%2732%27 r=%279%27 fill=%27none%27 stroke=%27%23E8CFA0%27 stroke-width=%271.6%27/%3E%3C/svg%3E">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:ital,wght@0,400;1,400&family=DM+Sans:wght@300;400;500&family=IBM+Plex+Mono:wght@400;500&display=swap">
<style>
/* Theme: cosmos's own — near-black, thin light type, one warm gold — over a see-through night storm (navy, slate,
   steel-teal clouds, a blue-white flash now and then). The panels are glass; over the brightest cloud body text reads at
   14.6:1, gold at 11.6:1 and the faintest grey at 5:1 (WCAG AA). */
:root{--bg:#050506;--bg2:#0a0a0c;--panel:rgba(13,13,16,.80);--card:rgba(13,13,16,.62);--cardfg:#DDD9CE;--panel2:rgba(20,20,24,.84);--line:rgba(236,234,228,.10);--fg:#ECEAE4;--mut:#9A998F;--dim:#8A8984;--acc:#E8CFA0;--acc2:#F4E4C4;--ok:#9CC9B0;--warn:#E8CFA0;--bad:#D89A9A;--info:#9FB8D0;--navy:#050506;--navy2:rgba(24,24,30,.85);--ivory:#ECEAE4;--brass:#E8CFA0;--brass2:#F4E4C4;--emerald:#E8CFA0;--sage:#9CC9B0;--dusty:#9FB8D0;--navfg:rgba(248,244,232,.78);--navdim:rgba(248,244,232,.6);--tint:rgba(232,207,160,.08);--glow:rgba(232,207,160,.5);--architecture:#9FB8D0;--decision:#C7B3E6;--convention:#9CC9B0;--constraint:#D89A9A;--bug:#E2B48C;--dependency:#E8CFA0;--workflow:#8FD0D6;--domain:#B9D48C;--rejected:#8A8984;--finding:#D89A9A;--critical:#D89A9A;--high:#E2B48C;--medium:#E8CFA0;--low:#9FB8D0;--note:#C7B3E6;--info-sev:#8A8984;--sky0:#010306;--sky1:#07121B;--sky2:#1B3646;--sky3:#8FB7CC;--bolt:rgba(214,238,252,.42);--veil:rgba(1,3,6,.30);--navbg:rgba(5,5,6,.80);--r:4px;--shadow:none;color-scheme:dark}
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.55 "DM Sans","Inter",-apple-system,"Segoe UI",sans-serif;font-weight:400;-webkit-font-smoothing:antialiased}
h1,h2,h3,.logo,.kpi,.node .k,.node .t,.run .when,.fs b,.stat b{font-family:"Cormorant Garamond",Georgia,serif;font-weight:400}
a{color:var(--acc)}code,.mono,pre{font-family:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
code{background:var(--panel2);padding:1px 6px;border-radius:3px;color:var(--acc2)}
#sky{position:fixed;inset:0;z-index:0;pointer-events:none;overflow:hidden;background:var(--sky0)}#sky canvas{filter:blur(2.5px)}#sky canvas,#sky video,#sky .img{position:absolute;inset:-8%;width:116%;height:116%;object-fit:cover;background-size:cover;background-position:center;animation:drift 120s ease-in-out infinite alternate}#sky .bolt{position:absolute;inset:0;background:radial-gradient(38% 30% at 78% 22%,var(--bolt),transparent 70%);opacity:0;animation:flash 7s infinite}#sky .bolt:before{content:'';position:absolute;inset:0;background:radial-gradient(30% 24% at 16% 62%,var(--bolt),transparent 70%);opacity:0;animation:flash 7s infinite;animation-delay:3.6s}#sky:after{content:'';position:absolute;inset:0;background:var(--veil)}@keyframes drift{from{transform:translate3d(0,0,0) scale(1)}to{transform:translate3d(-3%,-2%,0) scale(1.05)}}@keyframes flash{0%,84%,100%{opacity:0}85%{opacity:.9}86.5%{opacity:.2}88%{opacity:.7}91%{opacity:0}}@media (prefers-reduced-motion: reduce){#sky canvas,#sky video,#sky .img,#sky .bolt,#sky .bolt:before{animation:none}}body{background:var(--sky0)}h1,h2,h3,.logo{color:var(--fg)}nav .logo .dot:before{background:var(--fg)}nav .logo .dot:after{border-color:var(--fg)}nav .logo small{color:var(--dim)}nav{border-right:1px solid rgba(236,234,228,.08)}nav button.on{background:var(--navy2);color:var(--acc2);box-shadow:inset 3px 0 0 var(--acc)}nav button:hover{background:var(--navy2)}nav .n{background:rgba(13,13,16,.7);color:var(--mut)}.small,.dim,.muted{text-shadow:0 1px 1px rgba(0,0,0,.35)}:is(.card,.stat2,.mem,.fcard,.modal .box){-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);border:1px solid var(--line)}#app{position:relative;z-index:1}nav{background:var(--navbg)!important;-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px)}#app{display:grid;grid-template-columns:232px 1fr;height:100vh;transition:grid-template-columns .18s ease}nav{position:relative}#navtog{all:unset;position:absolute;top:18px;right:10px;width:26px;height:26px;display:grid;place-items:center;border-radius:6px;cursor:pointer;color:var(--mut)}#navtog:hover{background:var(--navy2);color:var(--fg)}#navtog svg{width:16px;height:16px;stroke:currentColor;fill:none;stroke-width:1.5;transition:transform .18s}#app.navmin{grid-template-columns:64px 1fr}#app.navmin nav{padding:22px 8px;align-items:center}#app.navmin #navtog{position:static;margin:0 0 14px}#app.navmin #navtog svg{transform:rotate(180deg)}#app.navmin .logo{padding:6px 0 10px}#app.navmin .logo span:not(.dot),#app.navmin .logo small{display:none}#app.navmin nav button[data-p]{justify-content:center;padding:9px;position:relative}#app.navmin nav .lb{font-size:0;gap:0}#app.navmin nav .n{position:absolute;top:4px;right:4px;width:7px;height:7px;padding:0;font-size:0;border:0;background:var(--acc)}#app.navmin nav .n.empty0{display:none}#app.navmin nav .n.bad{background:var(--bad)}#app.navmin nav .foot{display:none}
nav{background:var(--bg);padding:22px 14px;display:flex;flex-direction:column;gap:2px;color:var(--fg)}
.logo{display:flex;align-items:center;gap:0;padding:6px 8px 24px;font-size:24px;letter-spacing:.38em;color:var(--fg);font-weight:400;font-family:"Cormorant Garamond",serif}
.logo .dot{display:inline-block;width:12px;height:22px;border-radius:0;background:none;position:relative;margin:0 .05em 0 .08em;order:1}
.logo .dot:before{content:"";position:absolute;left:5.5px;top:-7px;bottom:-7px;width:1px;background:var(--fg)}
.logo .dot:after{content:"";position:absolute;left:0.5px;top:5px;width:10px;height:10px;border:1px solid var(--fg);border-radius:50%;background:var(--bg)}
.logo small{display:block;font-family:"DM Sans",sans-serif;font-weight:400;color:var(--mut);font-size:9.5px;letter-spacing:.3em;text-transform:uppercase;margin-top:2px}
nav button{all:unset;display:flex;justify-content:space-between;align-items:center;padding:8px 12px;border-radius:4px;color:var(--navfg);cursor:pointer;font-weight:600;font-size:14px}
nav button:hover{background:var(--navy2);color:var(--ivory)}nav button.on{background:var(--navy2);color:var(--ivory);box-shadow:inset 3px 0 0 var(--brass2)}
nav .lb{display:inline-flex;align-items:center;gap:10px}
nav i[data-ic]{display:inline-grid;place-items:center;width:18px;height:18px}
nav i[data-ic] svg{width:17px;height:17px;stroke:currentColor;fill:none;stroke-width:1.2;stroke-linecap:round;stroke-linejoin:round;opacity:.9}
nav button.on i[data-ic] svg{stroke:var(--acc);opacity:1}
nav .n{font-size:10.5px;background:var(--panel);border:1px solid transparent;padding:1px 8px;border-radius:999px;color:var(--mut);letter-spacing:0}
nav .n.bad{color:var(--bad)}nav .n.warn{color:var(--warn)}
nav .foot{margin-top:auto;color:var(--navdim);font-size:11px;padding:8px}
main{overflow:auto;padding:22px 28px 40px}
header.top{display:flex;align-items:center;flex-wrap:wrap;gap:12px 14px;margin-bottom:18px}header.top .sub{max-width:36ch;line-height:1.35}#q{width:260px;max-width:100%}
header.top h1{font-size:34px;margin:0;font-weight:400;color:var(--fg);letter-spacing:.02em}header.top .sub{color:var(--mut);font-size:13px}
.spacer{flex:1}
.btn{all:unset;box-sizing:border-box;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:7px;height:34px;padding:0 15px;border-radius:9px;background:linear-gradient(180deg,rgba(255,255,255,.075),rgba(255,255,255,.025));border:1px solid rgba(236,234,228,.15);color:var(--fg);font:500 13px/1 "DM Sans",-apple-system,sans-serif;letter-spacing:.01em;white-space:nowrap;box-shadow:inset 0 1px 0 rgba(255,255,255,.06),0 1px 2px rgba(0,0,0,.4);-webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px);transition:background .15s,border-color .15s,box-shadow .15s,transform .08s}.btn:hover{background:linear-gradient(180deg,rgba(255,255,255,.12),rgba(255,255,255,.045));border-color:rgba(236,234,228,.26)}.btn:active{transform:translateY(1px);box-shadow:inset 0 1px 2px rgba(0,0,0,.4)}.btn:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.btn.primary{background:linear-gradient(180deg,#F2DFB6,#DCBE85);border-color:#E8CFA0;color:#1B1609;font-weight:600;box-shadow:inset 0 1px 0 rgba(255,255,255,.45),0 2px 12px -5px rgba(232,207,160,.7)}.btn.primary:hover{background:linear-gradient(180deg,#F7E8C8,#E4C993);border-color:#F4E4C4}
.btn.ok{color:var(--ok);border-color:rgba(156,201,176,.38)}.btn.ok:hover{background:rgba(156,201,176,.10);border-color:rgba(156,201,176,.6)}.btn.bad{color:var(--bad);border-color:rgba(216,154,154,.38)}.btn.bad:hover{background:rgba(216,154,154,.10);border-color:rgba(216,154,154,.6)}.btn.warn{color:var(--warn);border-color:rgba(232,207,160,.38)}.btn.warn:hover{background:rgba(232,207,160,.10);border-color:rgba(232,207,160,.6)}.btn.sm{height:28px;padding:0 11px;font-size:12px;border-radius:7px}.btn svg{width:15px;height:15px}
.btn[disabled]{opacity:.4;cursor:default;transform:none}
.grid{display:grid;gap:14px}.g3{grid-template-columns:repeat(3,1fr)}.g4{grid-template-columns:repeat(4,1fr)}.g2{grid-template-columns:1fr 1fr}
@media(max-width:1100px){.g4{grid-template-columns:repeat(2,1fr)}.g3{grid-template-columns:1fr 1fr}}
.card{background:var(--panel);border-radius:6px;padding:22px 24px}
.card h3{margin:0 0 12px;font-size:10.5px;color:var(--mut);font-weight:400;text-transform:uppercase;letter-spacing:.26em;font-family:"DM Sans",sans-serif}
.kpi{font-size:44px;font-weight:400;letter-spacing:0;color:var(--fg)}.kpi small{font-size:12px;color:var(--mut);font-weight:500;margin-left:6px}
.badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:10.5px;font-weight:400;letter-spacing:.08em;border:1px solid transparent;color:var(--mut);white-space:nowrap;background:var(--panel2)}
.badge.cat{background:color-mix(in srgb,var(--c) 14%,transparent);color:var(--c)}
.badge.active{color:var(--ok)}.badge.contradicted{color:var(--bad)}.badge.stale-candidate{color:var(--warn)}.badge.superseded,.badge.forgotten{color:var(--dim);text-decoration:line-through}
.badge.sev{background:color-mix(in srgb,var(--c) 14%,transparent);color:var(--c)}
.muted{color:var(--mut)}.dim{color:var(--dim)}.small{font-size:12px}
input,select,textarea{box-sizing:border-box;height:34px;background:rgba(255,255,255,.035);border:1px solid rgba(236,234,228,.15);color:var(--fg);border-radius:9px;padding:0 12px;font:400 13.5px/1.4 "DM Sans",-apple-system,sans-serif;transition:border-color .15s,box-shadow .15s}textarea{height:auto;padding:9px 12px}select option{background:#0d0d10;color:var(--fg)}
input::placeholder{color:var(--dim)}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px rgba(232,207,160,.16)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
/* flow */
.flow{display:grid;grid-template-columns:1fr 34px 1fr 34px 1fr 34px 1fr 34px 1fr;gap:0;align-items:center}
.node{padding:16px 10px;text-align:center;align-self:stretch}
.node .t{font-size:11px;letter-spacing:.26em;text-transform:uppercase;color:var(--mut);font-family:"DM Sans",sans-serif}.node .k{font-size:34px;margin:6px 0;color:var(--fg)}.node .d{color:var(--mut);font-size:12px}
.node.hot .k{color:var(--acc)}
.arrow{height:1px;margin:0 4px;background:repeating-linear-gradient(90deg,var(--acc) 0 6px,transparent 6px 12px);animation:flow 1.4s linear infinite;position:relative;opacity:.8}
.arrow:after{content:"";position:absolute;right:-1px;top:-3px;width:5px;height:5px;border-radius:50%;background:var(--acc)}
@keyframes flow{to{background-position:14px 0}}
/* memory list */
.mem{background:var(--card);border-left:2px solid var(--c);border-radius:6px;padding:12px 14px;margin-bottom:8px;cursor:pointer}
.mem:hover{background:rgba(20,20,24,.72)}.mem .t{font-weight:400;color:var(--cardfg);font-size:14.5px;line-height:1.62;letter-spacing:.005em;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}.mem.open .t{display:block}.fcard .t{font-weight:400;color:var(--cardfg);line-height:1.55;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}.pager{display:flex;gap:6px;align-items:center;justify-content:flex-end;margin:10px 0;color:var(--mut);font-size:12px}.pager .btn[disabled]{opacity:.35;cursor:default}.rulesbox{max-height:70vh;overflow:auto;padding-right:4px}.mem .m{display:flex;gap:8px;flex-wrap:wrap;margin-top:6px;color:var(--mut);font-size:12px;align-items:center}
.split{display:grid;grid-template-columns:1fr 420px;gap:16px;align-items:start}
@media(max-width:1000px){.split{grid-template-columns:1fr}}
@media(max-width:1180px){.stats2{grid-template-columns:repeat(min(var(--n,5),3),minmax(0,1fr))}}
@media(max-width:900px){main{padding:18px 16px 32px}header.top h1{font-size:28px}.trow{grid-template-columns:1fr}.trow .tl{display:none}.card{padding:18px}}
main :is(.split,.g2,.g3,.g4,.stats2,.row,.dsteps,.board,.who,.actions,.card,.stat2)>*{min-width:0}main .stat2,main .card{min-width:0}
main code{overflow-wrap:anywhere}.pager{flex-wrap:wrap}.stat2 .v.txt{white-space:normal;font-size:clamp(22px,2.4vw,30px)}.stat2 .l,.stat2 .s{overflow-wrap:anywhere}
@media(max-width:900px){main .g2,main .g3{grid-template-columns:minmax(0,1fr)}main .lanemini{grid-template-columns:minmax(0,1fr) 72px auto}}
@media(max-width:640px){main .g2,main .g3,main .g4{grid-template-columns:minmax(0,1fr)}main .lanemini{grid-template-columns:minmax(0,1fr) 72px auto}main .ev{grid-template-columns:72px minmax(0,1fr)}main .run{grid-template-columns:minmax(0,1fr) auto auto}main h3.sec{overflow-wrap:anywhere;white-space:normal}.who,.person{flex-wrap:wrap;overflow-wrap:anywhere}main .muted,main .small{overflow-wrap:anywhere}}
@media(max-width:760px){#app{grid-template-columns:64px minmax(0,1fr)!important}
 #app:not(.navmin) nav{position:fixed;left:0;top:0;bottom:0;width:232px;z-index:40;box-shadow:12px 0 40px rgba(0,0,0,.6)}
 #app:not(.navmin) main{margin-left:0}main{min-width:0}}
@media(max-width:640px){.dsteps{grid-template-columns:repeat(2,minmax(0,1fr));row-gap:22px}.dsteps .dline{display:none}.stats2{grid-template-columns:repeat(2,minmax(0,1fr))}#q{flex:1 1 100%;width:auto}header.top .spacer{display:none}
 .composer{grid-template-columns:auto minmax(0,1fr);border-radius:14px;padding:6px 8px 8px 12px;row-gap:6px}.composer select{border-left:0;grid-column:1/2;padding-left:0}.composer .btn{justify-self:end}
 .modal .box.wide{padding:18px}.stat2{padding:16px}}
.sticky{position:sticky;top:0}
dl{display:grid;grid-template-columns:120px 1fr;gap:6px 10px;margin:10px 0}dt{color:var(--mut)}dd{margin:0}
.chips{display:flex;gap:6px;flex-wrap:wrap}.chip{display:inline-flex;align-items:center;box-sizing:border-box;height:27px;padding:0 11px;border-radius:999px;border:1px solid rgba(236,234,228,.11);color:var(--mut);cursor:pointer;font-size:12.5px;background:rgba(255,255,255,.035);transition:border-color .15s,color .15s,background .15s}.chip:hover{border-color:rgba(236,234,228,.24);color:var(--fg)}
.chip.on{color:var(--acc2);border-color:var(--acc);background:rgba(232,207,160,.10)}
/* kanban */
.board{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(250px,1fr);gap:12px;overflow-x:auto;padding-bottom:10px}
.col{padding:0 4px;min-height:300px}
.col h4{margin:2px 6px 10px;font-size:12px;text-transform:uppercase;letter-spacing:.6px;color:var(--mut);display:flex;justify-content:space-between}
.fcard{background:var(--card);border-radius:6px;padding:10px 12px;margin-bottom:8px;cursor:pointer;border-left:2px solid var(--c)}
.fcard:hover{background:var(--panel2)}.fcard code,.mem code{display:inline-block;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom}.fcard .id{font-size:11px;color:var(--mut)}.fcard .t{font-weight:400;font-size:13.5px;margin:2px 0}
/* dreams */
.run{display:grid;grid-template-columns:170px 1fr auto;gap:14px;align-items:center;padding:14px 16px;border-radius:6px;background:var(--panel);margin-bottom:8px;cursor:pointer}
.run:hover{background:var(--panel2)}.run .when{font-weight:600}.run .stats{display:flex;gap:14px;color:var(--mut);font-size:12px;flex-wrap:wrap}.run .stats b{color:var(--fg)}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;background:var(--panel2);font-size:12px;color:var(--fg)}
/* verdicts */
.pair{display:grid;grid-template-columns:1fr 60px 1fr;gap:12px;align-items:center;margin-bottom:12px}
.side{background:var(--panel);border-radius:6px;padding:16px}.vs{text-align:center;color:var(--dim)}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
/* activity */
.ev{display:grid;grid-template-columns:110px 1fr;gap:12px;padding:10px 0;font-size:13px}
.ev .ts{color:var(--dim);font-family:ui-monospace,Menlo,monospace;font-size:11px}
pre.log{background:var(--panel);color:var(--mut);border-radius:6px;padding:12px;max-height:320px;overflow:auto;font-size:11.5px}
.empty{padding:40px;text-align:center;color:var(--dim);border:1px dashed var(--line);border-radius:var(--r)}
.toast{position:fixed;bottom:20px;right:20px;background:var(--panel2);color:var(--fg);border:1px solid var(--acc);padding:10px 14px;border-radius:10px;box-shadow:var(--shadow);opacity:0;transition:.3s}
.toast.show{opacity:1}.modal{position:fixed;inset:0;z-index:60;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;padding:16px}.modal .box{background:var(--panel);border:1px solid var(--line);border-radius:10px;box-shadow:var(--shadow);width:min(460px,100%);padding:20px 22px;display:grid;gap:10px}.modal h3{margin:0}.modal textarea{width:100%;box-sizing:border-box;resize:vertical;min-height:70px;background:var(--panel2);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:8px 10px;font:inherit}.modal textarea.bad{border-color:var(--bad)}.modal .box.wide{width:min(760px,100%);max-height:86vh;overflow:auto;position:relative;padding:22px 26px}.modal .box.wide>.card{background:none;border:0;padding:0;margin:0}.modal .mclose{all:unset;position:absolute;top:12px;right:14px;width:28px;height:28px;display:grid;place-items:center;border-radius:6px;cursor:pointer;color:var(--mut);font-size:18px}.modal .mclose:hover{background:var(--panel2);color:var(--fg)}
.sect{margin-top:10px}.sect b{display:block;color:var(--fg)}
canvas#graph{width:100%;height:280px;display:block;border-radius:10px;background:var(--bg2);border:1px solid var(--line)}
.docs{display:grid;grid-template-columns:210px minmax(0,1fr);gap:20px;align-items:start}
@media(max-width:900px){.docs{grid-template-columns:1fr}.toc{position:static;flex-direction:row;flex-wrap:wrap}}
.doc{min-width:0}.doc pre{max-width:100%;white-space:pre-wrap;word-break:break-word}
.toc{position:sticky;top:0;display:flex;flex-direction:column;gap:2px}.toc a{color:var(--mut);text-decoration:none;padding:6px 10px;border-radius:8px;font-size:13px}.toc a:hover{background:var(--panel);color:var(--fg)}
.doc{max-width:860px}.doc h2{font-size:26px;margin:40px 0 10px;color:var(--fg)}.doc h2:first-child{border:0;margin-top:0}
.doc p,.doc li{color:var(--fg);line-height:1.6}.doc pre{background:var(--panel);color:var(--fg);border:1px solid var(--line);border-radius:var(--r);padding:12px 14px;overflow:auto;font-size:12.5px;line-height:1.5}
.doc table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}.doc th,.doc td{text-align:left;padding:8px 10px;vertical-align:top}.doc tr+tr td{border-top:1px solid var(--line)}.doc th{color:var(--mut);font-weight:600}
.step{display:grid;grid-template-columns:34px 1fr;gap:12px;margin:10px 0}.step .no{width:28px;height:28px;border-radius:50%;border:1px solid var(--acc);color:var(--acc);background:transparent;font-weight:700;display:grid;place-items:center;font-size:13px}
.callout{border-left:1px solid var(--acc);background:var(--panel);padding:10px 14px;border-radius:8px;margin:10px 0;color:#c9d0dd}
.lanerow{display:grid;grid-template-columns:1.2fr .5fr .7fr 1.6fr;gap:12px;padding:14px 16px;border-radius:6px;background:var(--panel);margin-bottom:8px;align-items:center}
.lanerow.ov{box-shadow:inset 2px 0 0 var(--acc)}.lanerow .ln{font-weight:700}.lanerow .who{display:flex;gap:6px;flex-wrap:wrap}
.person{padding:2px 9px;border-radius:999px;background:var(--panel2);font-size:12px}
.mmd{background:var(--panel);border-radius:6px;padding:14px;overflow:auto;margin-top:8px}.mmd svg{max-width:100%;height:auto}.mmd{position:relative}.mmdbig{position:absolute;top:8px;right:8px;z-index:2}.mmd.big{position:fixed;inset:0;z-index:50;margin:0;border-radius:0;padding:28px}.mmd.big svg{max-width:none;min-width:100%}
.mdtxt{white-space:pre-wrap;font-size:13px;line-height:1.55;color:var(--fg)}.mdtxt h1,.mdtxt h2,.mdtxt h3{font-size:20px;color:var(--fg);margin:14px 0 4px;font-family:"Cormorant Garamond",serif;font-weight:400}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.charter{white-space:pre-wrap;font-size:14px;line-height:1.7;background:var(--panel);border-radius:6px;padding:24px 28px;color:var(--fg)}
.charter h2,.charter h1{font-size:22px;color:var(--fg);margin:20px 0 4px;font-weight:400;font-family:"Cormorant Garamond",serif}
.intk{background:var(--panel);border-radius:6px;padding:12px 14px;margin-bottom:8px;cursor:pointer}.intk:hover{background:var(--panel2)}
.lead{font-family:"Cormorant Garamond",serif;font-size:30px;line-height:1.25;font-weight:400;color:var(--fg);max-width:34ch;margin:4px 0 26px}.lead b{font-weight:400;color:var(--acc2)}
.acts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
@media(max-width:760px){.acts{grid-template-columns:1fr}}
.act{display:grid;grid-template-rows:auto auto 1fr auto;gap:6px;background:var(--panel);border-radius:6px;padding:22px 24px;min-height:190px}
.act .k{font-family:"Cormorant Garamond",serif;font-size:56px;line-height:1;color:var(--fg)}
.act .btn{justify-self:start;margin-top:10px}
.act.warn .k{color:var(--acc)}.act.bad .k{color:var(--bad)}.act.ok .k{color:var(--dim)}
.act .t{font-size:11px;letter-spacing:.24em;text-transform:uppercase;color:var(--fg)}.act .d{font-size:13px;color:var(--mut);line-height:1.5}
.flowline{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-top:22px;color:var(--mut);font-size:12.5px;letter-spacing:.04em}
.flowline b{color:var(--fg);font-family:"Cormorant Garamond",serif;font-size:20px;margin-right:4px}.flowline i{flex:0 0 26px;height:1px;background:var(--acc);opacity:.6}
h3.sec{font-family:"Cormorant Garamond",serif;font-size:22px;font-weight:400;color:var(--fg);margin:0 0 10px}
.mem.quiet .t{font-size:13.5px}.mem .tt{color:var(--cardfg);font-size:15px;font-weight:500;line-height:1.4;letter-spacing:.005em}.mem .tt+.t{margin-top:3px;color:var(--mut);font-size:13.5px;-webkit-line-clamp:2}.mem.quiet .tt{font-size:14px}.chip.k{font-size:10.5px;padding:1px 8px;border-radius:999px;background:var(--panel2);color:var(--mut);letter-spacing:.04em;white-space:nowrap}.asrec{margin:10px 0;color:var(--mut);font-size:12.5px}
.lanemini{display:grid;grid-template-columns:1fr 120px auto;gap:12px;align-items:center;padding:9px 0;font-size:13px}
.lanemini .ln{color:var(--fg)}.lanemini .bar{height:2px;background:var(--panel2);border-radius:1px;overflow:hidden}.lanemini .bar i{display:block;height:100%;background:var(--acc)}.lanemini .n{color:var(--mut);font-size:12px;white-space:nowrap}
.dreamflow{background:var(--panel);border-radius:6px;padding:26px 28px 22px;margin-bottom:18px}
.dfhead{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:26px}
.dsteps{display:grid;grid-template-columns:repeat(var(--n,7),minmax(0,1fr));gap:0;position:relative}
@media(max-width:1100px){.dsteps{grid-template-columns:repeat(4,1fr);row-gap:28px}.dstep:nth-child(4n) .dline{display:none}}
@media(max-width:640px){.dsteps{grid-template-columns:repeat(2,1fr)}.dstep:nth-child(2n) .dline{display:none}.dstep:nth-child(4n) .dline{display:none}}
.dstep{position:relative;text-align:center;padding:0 8px}
.dline{position:absolute;top:22px;left:50%;right:-50%;height:1px;background:linear-gradient(90deg,var(--line2),var(--line2))}
.dstep:last-child .dline{display:none}
.dstep.lit .dline{background:linear-gradient(90deg,var(--acc),var(--line2))}
.dnode{position:relative;z-index:1;width:44px;height:44px;margin:0 auto;border-radius:50%;border:1px solid var(--line2);background:var(--panel);display:grid;place-items:center}
.dnode svg{width:20px;height:20px;stroke:var(--fg);fill:none;stroke-width:1.1;stroke-linecap:round;stroke-linejoin:round;opacity:.85}
.dstep.lit .dnode{border-color:var(--acc)}.dstep.lit .dnode svg{stroke:var(--acc2);opacity:1}
.dstep.llm .dnode{box-shadow:0 0 0 6px var(--tint),0 0 30px -8px var(--glow)}
.dnum{font-family:"Cormorant Garamond",serif;font-size:13px;color:var(--dim);margin-top:12px;letter-spacing:.2em}
.dt{font-family:"Cormorant Garamond",serif;font-size:19px;color:var(--fg);margin-top:2px;line-height:1.15}
.dstep.llm .dt{color:var(--acc2)}
.dd{font-size:11.5px;color:var(--mut);margin-top:6px;line-height:1.45;min-height:34px}
.dv{font-family:"Cormorant Garamond",serif;font-size:26px;color:var(--fg);margin-top:8px;line-height:1}.dv span{display:block;font-family:"DM Sans",sans-serif;font-size:10.5px;letter-spacing:.2em;text-transform:uppercase;color:var(--dim);margin-top:4px}
.stats2{display:grid;grid-template-columns:repeat(var(--n,5),minmax(0,1fr));gap:14px}
@media(max-width:1000px){.stats2{grid-template-columns:repeat(3,1fr)}}@media(max-width:600px){.stats2{grid-template-columns:1fr 1fr}}
.stat2{background:var(--panel);border-radius:6px;padding:20px 22px 18px}
.stat2 .v{font-family:"Cormorant Garamond",serif;font-size:clamp(28px,3.2vw,44px);line-height:1;color:var(--fg);overflow-wrap:normal;white-space:nowrap}.stat2 .v.txt{font-size:26px;line-height:1.1;padding-top:8px;text-transform:lowercase;letter-spacing:.02em}.stat2.warn .v{color:var(--acc)}
.stat2 .l{font-size:10.5px;letter-spacing:.24em;text-transform:uppercase;color:var(--mut);margin-top:10px}.stat2 .s{font-size:12px;color:var(--dim);margin-top:4px}
.day{margin-bottom:18px}.dayhead{display:flex;justify-content:space-between;font-family:"Cormorant Garamond",serif;font-size:17px;color:var(--fg2);padding:0 0 6px;margin-bottom:4px;border-bottom:1px solid var(--line)}
.hooklist{display:grid;gap:6px}.hook{display:grid;grid-template-columns:auto 1fr auto;gap:12px;align-items:center;background:var(--panel);border-radius:6px;padding:10px 14px}
.hook .dot{width:8px;height:8px;border-radius:50%;background:var(--dim)}.hook.on .dot{background:var(--acc);box-shadow:0 0 12px -2px var(--acc)}
.hook .hn{font-family:ui-monospace,"IBM Plex Mono",monospace;font-size:12.5px;color:var(--fg)}.hook .hd{font-size:11.5px;color:var(--mut)}.hook .hs{font-size:10px;letter-spacing:.2em;text-transform:uppercase;color:var(--dim)}.hook.on .hs{color:var(--acc)}
.kinds{display:grid;gap:8px}.kind{display:grid;grid-template-columns:120px 1fr auto;gap:12px;align-items:center;font-size:12px}
.kind .bar{height:2px;background:var(--panel2);border-radius:1px;overflow:hidden}.kind .bar i{display:block;height:100%}.kind .n{color:var(--mut);font-family:"Cormorant Garamond",serif;font-size:18px}
.dreamflow.compact{padding:20px 22px 18px;margin:18px 0}
.dreamflow.compact .dnode{width:36px;height:36px}.dreamflow.compact .dnode svg{width:16px;height:16px}.dreamflow.compact .dline{top:18px}
.dreamflow.compact .dt{font-size:16px}.dreamflow.compact .dd{font-size:11px;min-height:30px}.dreamflow.compact .dv{font-size:20px}.dreamflow.compact .dnum{margin-top:8px}
.toolbar{background:var(--panel);border-radius:6px;padding:16px 18px;display:grid;gap:12px;margin-bottom:16px}
.trow{display:grid;grid-template-columns:64px 1fr auto;gap:12px;align-items:center}.tl{font-size:10.5px;letter-spacing:.24em;text-transform:uppercase;color:var(--dim)}
.composer{display:grid;grid-template-columns:auto minmax(0,1fr) auto auto;gap:0;align-items:center;background:rgba(255,255,255,.035);border:1px solid rgba(236,234,228,.15);border-radius:999px;padding:3px 4px 3px 14px;transition:border-color .15s,box-shadow .15s}
.composer svg{width:18px;height:18px;stroke:var(--dim);fill:none;stroke-width:1.2;margin-right:10px}
.composer input{border:0;background:transparent;padding:0 6px;min-width:0;height:36px;box-shadow:none}.composer input:focus{outline:none;box-shadow:none}.composer:focus-within{border-color:var(--acc);box-shadow:0 0 0 3px rgba(232,207,160,.14)}
.composer select{border:0;border-left:1px solid rgba(236,234,228,.15);border-radius:0;background:transparent;height:34px;padding:0 30px 0 14px;box-shadow:none;color:var(--mut);appearance:none;-webkit-appearance:none;background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'><path d='M1 1l4 4 4-4' fill='none' stroke='%238A8984' stroke-width='1.2'/></svg>");background-repeat:no-repeat;background-position:right 12px center}
.composer .btn{margin-left:6px;border-radius:999px}
select{appearance:none;-webkit-appearance:none;padding-right:30px;background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'><path d='M1 1l4 4 4-4' fill='none' stroke='%238A8984' stroke-width='1.2'/></svg>");background-repeat:no-repeat;background-position:right 12px center}
.intakeform{display:grid;grid-template-columns:1fr 1fr;gap:18px;background:var(--panel);border-radius:6px;padding:20px 22px}
@media(max-width:900px){.intakeform{grid-template-columns:1fr}}
.ifcol .tl{display:block}
.drop{display:grid;grid-template-columns:auto 1fr;gap:14px;align-items:center;border:1px dashed var(--line2);border-radius:6px;padding:14px 16px;color:var(--fg2);font-size:13px}
.drop.over{border-color:var(--acc);background:var(--tint)}.drop svg{width:22px;height:22px;stroke:var(--mut);fill:none;stroke-width:1.2}
.browser{background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:10px 12px;max-height:290px;overflow:auto}
.crumbs{font-size:12px;color:var(--mut);margin-bottom:8px;position:sticky;top:0;background:var(--bg);padding-bottom:6px}.crumbs a{color:var(--acc);text-decoration:none}
.treelist{display:grid;gap:2px}.titem{display:grid;grid-template-columns:18px 1fr;gap:8px;align-items:center;font-size:13px;padding:3px 4px;border-radius:4px}.titem:hover{background:var(--panel)}.titem.on{color:var(--acc2)}
.titem a{color:var(--fg);text-decoration:none}.titem.on a{color:var(--acc2)}.tpick{cursor:pointer;color:var(--dim);text-align:center}.titem.on .tpick{color:var(--acc)}
.readonly{display:none;background:var(--panel);border:1px solid var(--acc);padding:8px 12px;border-radius:10px;color:var(--warn);margin-bottom:12px;font-size:13px}
</style></head><body>
<div id="sky" aria-hidden="true"><canvas id="skyc"></canvas><div class="bolt"></div></div>
<div id="app">
<nav>
 <button id="navtog" aria-label="Collapse the sidebar" title="Collapse the sidebar"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 6l-6 6 6 6"/></svg></button>
 <div class="logo"><div><span>cosm</span><span class="dot"></span><span>s</span><small id="repo">__REPO__</small></div></div>
<script>
const ICONS={
 overview:'<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
 ledger:'<path d="M4 4h11a3 3 0 0 1 3 3v13H7a3 3 0 0 0-3 3z"/><path d="M4 4v16"/><path d="M8 9h6M8 13h6"/>',
 lanes:'<path d="M4 4v16M12 4v16M20 4v16"/><path d="M4 9h8M12 15h8"/>',
 atlas:'<circle cx="12" cy="12" r="9"/><path d="M15.5 8.5l-2 5-5 2 2-5z"/>',
 charter:'<path d="M7 3h10a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/><path d="M9 8h6M9 12h6M9 16h3"/>',
 horizon:'<path d="M3 13l2.5-8h13L21 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M3 13h5l1.5 2h5L16 13h5"/>',
 flares:'<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M12 8v5M12 16v.5"/>',
 dreams:'<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
 verdicts:'<path d="M9 12l2 2 4-5"/><rect x="3" y="4" width="18" height="16" rx="2"/>',
 activity:'<path d="M3 12h4l3-8 4 16 3-8h4"/>',
 docs:'<path d="M2 5h8a2 2 0 0 1 2 2v13a2 2 0 0 0-2-2H2z"/><path d="M22 5h-8a2 2 0 0 0-2 2v13a2 2 0 0 1 2-2h8z"/>'};
</script>
 <button data-p="overview"><span class="lb"><i data-ic="overview"></i>Overview</span></button>
 <button data-p="ledger"><span class="lb"><i data-ic="ledger"></i>Ledger</span><span class="n" id="n-ledger">–</span></button>
 <button data-p="lanes"><span class="lb"><i data-ic="lanes"></i>Lanes</span><span class="n" id="n-lanes">–</span></button>
 <button data-p="atlas"><span class="lb"><i data-ic="atlas"></i>Atlas</span><span class="n" id="n-atlas">–</span></button>
 <button data-p="charter"><span class="lb"><i data-ic="charter"></i>Charter</span><span class="n" id="n-charter">–</span></button>
 <button data-p="horizon"><span class="lb"><i data-ic="horizon"></i>Horizon</span><span class="n" id="n-horizon">–</span></button>
 <button data-p="flares"><span class="lb"><i data-ic="flares"></i>Flares</span><span class="n" id="n-find">–</span></button>
 <button data-p="dreams"><span class="lb"><i data-ic="dreams"></i>Dreams</span><span class="n" id="n-dreams">–</span></button>
 <button data-p="verdicts"><span class="lb"><i data-ic="verdicts"></i>Verdicts</span><span class="n" id="n-appr">–</span></button>
 <button data-p="activity"><span class="lb"><i data-ic="activity"></i>Activity</span><span class="n" id="n-act">–</span></button>
 <button data-p="docs"><span class="lb"><i data-ic="docs"></i>Docs</span></button>
 <div class="foot">v__VERSION__ · <span id="head" class="mono"></span><br><span id="mode"></span></div>
</nav>
<main>
 <div class="readonly" id="ro">Static snapshot — actions are disabled. Run <code>cosmos ui</code> for the live control room.</div>
 <header class="top"><h1 id="title">Overview</h1><span class="sub" id="subtitle"></span><span class="spacer"></span>
  <input id="q" placeholder="Search everything…">
  <a class="btn" id="xlsx" href="/api/export.xlsx" download title="Excel workbook: flares, facts, rules, lanes, endpoints, playbooks (also: cosmos export)">⬇ Excel</a>
  <button class="btn" id="capture" title="Backfill from every Claude transcript of this repo">⤓ Capture</button>
  <button class="btn primary" id="dream">💤 Run dream</button></header>
 <section id="page"></section>
</main></div>
<div class="toast" id="toast"></div>
<script src="https://cdn.jsdelivr.net/npm/mermaid@10.9.1/dist/mermaid.min.js" onerror="window.__nomermaid=1"></script>
<script>
const LIVE = location.protocol.startsWith('http');
document.addEventListener('DOMContentLoaded',()=>{const x=document.getElementById('xlsx');if(x&&!LIVE)x.style.display='none'});
function mmdTheme(){if(!window.mermaid)return;const v=n=>getComputedStyle(document.documentElement).getPropertyValue('--'+n).trim();
 mermaid.initialize({startOnLoad:false,suppressErrorRendering:true,theme:'base',flowchart:{curve:'basis',padding:14,nodeSpacing:40,rankSpacing:56,htmlLabels:true},
  themeVariables:{primaryColor:v('panel2'),primaryTextColor:v('fg'),primaryBorderColor:v('acc'),lineColor:v('mut'),secondaryColor:v('panel'),tertiaryColor:v('bg2'),
   clusterBkg:v('bg2'),clusterBorder:v('line'),edgeLabelBackground:v('panel'),titleColor:v('acc'),fontFamily:'inherit',fontSize:'14px'}})}
mmdTheme();
/* the model's Mermaid often carries ( ) { } in unquoted labels, which mermaid 10 cannot parse: quote them */
function mmdFix(src){if(/^\s*sequenceDiagram\b/.test(src))return src.replace(/^([^:\n]*:)(.*)$/gm,(m,a,t)=>a+t.replace(/;/g,'#59;'));  /* ; ends a statement there */
 if(!/^\s*(flowchart|graph)\b/.test(src))return src;const q=t=>'"'+t.trim().replace(/"/g,'#quot;')+'"';return src.replace(/\|(?!")([^|\n]+?)\|/g,(m,l)=>'|'+q(l)+'|').replace(/(\w)\[(?!["(\[\/\\>])([^\]\n]*[(){}|:;#][^\]\n]*)\]/g,(m,id,l)=>id+'['+q(l)+']')}
async function mmdDraw(el,src){for(const cand of [mmdFix(src),src]){try{await mermaid.parse(cand);const o=await mermaid.render('m'+Math.random().toString(36).slice(2),cand);el.innerHTML='<button class="btn sm mmdbig" title="full screen">⤢</button>'+o.svg;el.querySelector('.mmdbig').onclick=()=>el.classList.toggle('big');return}catch(e){var err=e}}
 el.innerHTML='<div class="small" style="color:var(--warn)">This diagram has a Mermaid syntax error, so it is shown as text. The next deep pass (<code>cosmos atlas --deep</code>) rewrites it. '+esc(String((err&&err.message)||err).split('\n').slice(0,2).join(' '))+'</div><pre class="log">'+esc(src)+'</pre>'}
let ruleQ='';
let S=null, page='overview', q='', sel=null, filt={cat:null,status:null}, selRun=null;
const CATS=["finding","architecture","decision","convention","constraint","bug","dependency","workflow","domain","rejected"];
const FSTAT=["open","claimed","pr_open","needs_human","regressed","fixed","wontfix","withdrawn","note"];
const SEVI={critical:"🔴",high:"🟠",medium:"🟡",low:"🔵",note:"🔬",info:"⚪"};
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const cc=c=>getComputedStyle(document.documentElement).getPropertyValue("--"+c).trim()||"#888";
const face=m=>{const v=m.view||{title:m.text,sentence:'',chips:[]};return `<div class="tt">${md(v.title)}</div>${v.sentence?`<div class="t">${md(v.sentence)}</div>`:''}`};
const kchips=m=>{const v=m.view||{};const c=[...(v.phase?[v.phase+(v.status?' · '+v.status:'')]:[]),...(v.chips||[]),...(v.step?['step '+v.step]:[]),...(v.when?[v.when]:[]),...(v.author?[v.author]:[])];return c.map(x=>`<span class="chip k">${esc(x)}</span>`).join('')};
const md=s=>esc(s).replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*(.+?)\*\*/g,'<b>$1</b>').replace(/\*(.+?)\*/g,'<b>$1</b>').replace(/(?<!\w)_(\S[^_]*?\S)_(?!\w)/g,'<i>$1</i>');
/* the console's own dialog (never the browser's prompt): resolves the note, or null when cancelled - Cancel, Escape
   or a click outside does nothing at all. opts: sub, placeholder, ok, required */
function ask(title,opts={}){return new Promise(res=>{const d=document.createElement('div');d.className='modal';
 d.innerHTML=`<div class="box" role="dialog" aria-modal="true" aria-label="${esc(title)}"><h3>${esc(title)}</h3>${opts.sub?`<div class="small dim">${esc(opts.sub)}</div>`:''}<textarea placeholder="${esc(opts.placeholder||(opts.required?'Required':'Optional'))}"></textarea><div class="row"><span class="spacer"></span><button class="btn sm" data-x>Cancel</button><button class="btn sm primary" data-ok>${esc(opts.ok||'Save')}</button></div></div>`;
 document.body.appendChild(d);const t=d.querySelector('textarea');t.focus();
 const done=v=>{d.remove();document.removeEventListener('keydown',key);res(v)};
 const ok=()=>{const v=t.value.trim();if(opts.required&&!v){t.classList.add('bad');t.focus();return}done(v)};
 const key=e=>{if(e.key==='Escape')done(null);else if(e.key==='Enter'&&(e.metaKey||e.ctrlKey))ok()};
 document.addEventListener('keydown',key);d.onclick=e=>{if(e.target===d)done(null)};d.querySelector('[data-x]').onclick=()=>done(null);d.querySelector('[data-ok]').onclick=ok})}
const FS_ASK={claimed:['Claim this flare','You (or the fix loop) take it on. A note is optional.','Claim',false],fixed:['Mark it fixed','Which PR or commit fixed it? (optional)','Mark fixed',false],
 pr_open:['A PR is open for it','Which PR? (optional)','Save',false],open:['Reopen this flare','Why is it open again? (optional)','Reopen',false],
 needs_human:['Needs a human','What is unclear, or why could it not be reproduced?','Save',true],wontfix:["Won't fix",'Why is the risk accepted?',"Won't fix",true],
 withdrawn:['Withdraw this flare','Why is it not a bug? It stays recorded so nobody files it again.','Withdraw',true]};
async function askStatus(st){const [t,sub,okl,req]=FS_ASK[st]||['Change status','A note (optional)','Save',false];return ask(t,{sub,ok:okl,required:req})}
function toast(m){const t=$('#toast');t.textContent=m;t.classList.add('show');setTimeout(()=>t.classList.remove('show'),2600)}
async function load(){ if(LIVE){S=await (await fetch('/api/state')).json()} else {S=window.__SNAPSHOT__} ; skyCustom(); render()}
async function act(body){ if(!LIVE){toast('read-only snapshot');return {ok:false}}; const r=await (await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json(); if(!r.ok)toast('✗ '+(r.error||'failed')); await load(); return r}
const byId=()=>Object.fromEntries(S.memories.map(m=>[m.id,m]));
const findings=()=>S.memories.filter(m=>m.category==='finding');
const fstatus=m=>(m.meta&&m.meta.finding_status)||'open';
const openIssues=()=>S.memories.filter(m=>m.status==='contradicted'||m.status==='stale-candidate');
const needsHuman=()=>findings().filter(m=>fstatus(m)==='needs_human');
const OPENLIKE=['open','claimed','pr_open','regressed'];
const flareAgeDays=m=>{const d=(m.meta&&(m.meta.status_at||m.meta.imported_on))||m.created;return d?Math.floor((Date.now()-new Date(d).getTime())/86400000):0};
const agingFlares=(days)=>findings().filter(m=>OPENLIKE.includes(fstatus(m))&&(m.meta||{}).severity!=='note'&&flareAgeDays(m)>=(days||14));

function render(){
 $('#repo').textContent=S.repo; $('#head').textContent=S.head||'—'; $('#mode').textContent=LIVE?'● live':'○ snapshot';
 $('#ro').style.display=LIVE?'none':'block'; $('#dream').disabled=$('#capture').disabled=!LIVE;
 const living=S.memories.filter(m=>!['forgotten','superseded'].includes(m.status)&&m.category!=='finding').length;
 $('#n-ledger').textContent=living; $('#n-find').textContent=findings().filter(m=>['open','claimed','pr_open','needs_human','regressed'].includes(fstatus(m))).length;
 $('#n-dreams').textContent=S.dreams.length; const na=openIssues().length+needsHuman().length; const e=$('#n-appr'); e.textContent=na; e.className='n'+(na?' bad':'');
 const np=$('#n-act'); np.textContent=S.pending_observations; np.className='n'+(S.pending_observations?' warn':'');
 document.querySelectorAll('nav button[data-p]').forEach(b=>b.classList.toggle('on',b.dataset.p===page));
 document.querySelectorAll('nav .n').forEach(n=>n.classList.toggle('empty0',!/[1-9]/.test(n.textContent)));
 $('#title').textContent={overview:'Overview',ledger:'Ledger',lanes:'Lanes',atlas:'Atlas',charter:'Charter',horizon:'Horizon',flares:'Flares',dreams:'Dreams',verdicts:'Verdicts',activity:'Activity',docs:'Docs'}[page];
 $('#n-lanes').textContent=S.lanes.length; const ov=S.lanes.filter(l=>l.overlap).length; $('#n-lanes').className='n'+(ov?' warn':'');
 const ac=S.atlas.check; $('#n-atlas').textContent=ac.exists?((ac.drift.length+ac.missing.length)?'drift':'ok'):'–'; $('#n-atlas').className='n'+(ac.exists&&(ac.drift.length+ac.missing.length)?' warn':'');
 $('#n-charter').textContent=S.charter.rules.length; $('#n-horizon').textContent=S.intakes.length;
 ({overview,ledger,lanes,atlas,charterPage,horizon,flaresPage,dreams,verdicts,activity,docs})[page==='flares'?'flaresPage':page==='charter'?'charterPage':page]();
}
/* ---------- overview */
function ago(ts){if(!ts)return '';const d=(Date.now()-Date.parse(ts.replace(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/,'$1-$2-$3T$4:$5:$6Z')))/6e4;return d<2?'just now':d<60?Math.round(d)+' min ago':d<1440?Math.round(d/60)+' h ago':Math.round(d/1440)+' d ago'}
function overview(){
 const h=S.health, last=S.dreams[0], c=S.atlas.check, drift=c.exists&&(c.drift.length+c.missing.length);
 const openF=findings().filter(m=>['open','claimed','pr_open','needs_human','regressed'].includes(fstatus(m)));
 const crit=openF.filter(m=>m.meta.severity==='critical').length, high=openF.filter(m=>m.meta.severity==='high').length;
 const decide=openIssues().length+needsHuman().length;
 const facts=S.memories.filter(m=>m.status==='active'&&m.category!=='finding');
 $('#subtitle').textContent='';
 const act=(n,label,sub,page_,tone,btn)=>`<div class="act ${tone}"><div class="k">${n}</div><div class="t">${label}</div><div class="d">${sub}</div><button class="btn sm" data-go-page="${page_}">${btn}</button></div>`;
 $('#page').innerHTML=`
 <p class="lead">Your AI knows <b>${facts.length} facts</b> about this codebase${S.charter.rules.length?`, follows <b>${S.charter.rules.length} team rules</b>`:''}${S.atlas.check.exists?`, and ${drift?'has an <b>out-of-date map</b>':'has a <b>current map</b>'} of it`:''}.</p>
 <div class="acts">
  ${act(decide,'to decide', decide?[h.contradicted?`${h.contradicted} contradiction${h.contradicted===1?'':'s'}`:'',h.stale?`${h.stale} possibly out of date`:'',needsHuman().length?`${needsHuman().length} finding${needsHuman().length===1?'':'s'} need a human`:''].filter(Boolean).join(' · '):'nothing is waiting on you','verdicts',decide?'warn':'ok','Decide')}
  ${act(openF.length,'open findings', openF.length?`${crit} critical · ${high} high · ${openF.length-crit-high} other`:'no open findings','findings',crit?'bad':openF.length?'warn':'ok','Work the board')}
  ${act(S.pending_observations,'to consolidate', S.pending_observations?'new observations waiting to become facts':last?`last dream ${ago(last.at)} · ${last.new.length} new facts`:'no dream has run yet','dreams',S.pending_observations?'warn':'ok',S.pending_observations?'Run dream':'Dreams')}
 </div>
 <div class="flowline">
  <span><b>${S.sessions}</b> sessions</span><i></i><span><b>${S.observations.length}</b> observations</span><i></i><span><b>${facts.length}</b> facts</span><i></i><span><b>${S.lanes.length}</b> lanes</span><i></i><span><b>${S.hooks.length}</b> hooks armed · ${S.agents.length?S.agents.join(', '):'claude'}</span>
 </div>
 <div class="grid g2" style="margin-top:28px">
  <div><h3 class="sec">What your AI reads first</h3><div class="small dim" style="margin:-6px 0 12px">The rules and facts injected at the start of every session. Click one to see its evidence, or forget it.</div>
   ${S.memories.filter(m=>m.status==='active').sort((a,b)=>(b.source==='explicit')-(a.source==='explicit')||b.importance*b.confidence-a.importance*a.confidence).slice(0,6).map(m=>`<div class="mem quiet" data-id="${m.id}" style="--c:${cc(m.category)}">${face(m)}<div class="m"><span class="badge cat" style="--c:${cc(m.category)}">${m.category}</span>${m.source==='explicit'?'<span class="badge" style="color:var(--acc)">team rule</span>':''}${kchips(m)}</div></div>`).join('')||'<div class="empty">Nothing yet — work in your agent, then run a dream.</div>'}</div>
  <div><h3 class="sec">Where the work is</h3><div class="small dim" style="margin:-6px 0 12px">Lanes with the most knowledge and open findings.</div>
   ${S.lanes.slice(0,7).map(l=>`<div class="lanemini"><span class="ln">${esc(l.lane)}</span><span class="bar"><i style="width:${Math.min(100,Math.round(100*(l.facts+l.findings)/Math.max(1,S.lanes[0].facts+S.lanes[0].findings)))}%"></i></span><span class="n">${l.facts} facts${l.findings_open?` · <span style="color:var(--bad)">${l.findings_open} open</span>`:''}${l.overlap?' · <span style="color:var(--warn)">overlap</span>':''}</span></div>`).join('')||'<div class="empty">Lanes appear after the first dream.</div>'}
   <div style="margin-top:14px"><button class="btn sm" data-go-page="lanes">All lanes</button> <button class="btn sm" data-go-page="atlas">${S.atlas.check.exists?(drift?'Atlas · drift':'Atlas · in sync'):'Build the atlas'}</button> <button class="btn sm" data-go-page="charter">Charter · ${S.charter.rules.length} rules</button></div></div>
 </div>`;
 document.querySelectorAll('[data-go-page]').forEach(b=>b.onclick=()=>{if(b.textContent==='Run dream'){$('#dream').click();return}page=b.dataset.goPage;sel=null;render()});
 bindMem();
}
const XI={gather:'<circle cx="12" cy="12" r="3"/><circle cx="4" cy="6" r="1.2"/><circle cx="20" cy="7" r="1.2"/><circle cx="6" cy="19" r="1.2"/><circle cx="19" cy="18" r="1.2"/><path d="M6.5 7.5l3.5 3M18 8.5l-3.5 2M8 17l2.5-3M17 16.5l-3-2.5"/>',
 curate:'<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 17l.7 1.8 1.8.7-1.8.7L19 22l-.7-1.8-1.8-.7 1.8-.7z"/>',
 dedupe:'<circle cx="9" cy="12" r="6"/><circle cx="15" cy="12" r="6"/>', contra:'<path d="M4 12h6M14 12h6"/><path d="M8 8l4 4-4 4M16 8l-4 4 4 4"/>',
 super:'<path d="M5 17l4-10 4 10"/><path d="M7 14h4"/><path d="M15 7h4v10"/><path d="M13 12l3 3 3-3"/>', stale:'<circle cx="12" cy="12" r="8"/><path d="M12 7v5l3 2"/>',
 write:'<path d="M5 20h14"/><path d="M7 16l9.5-9.5a2 2 0 0 0-3-3L4 13v3z"/>', session:'<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 20h8M12 17v3"/><path d="M7 9l3 2.5L7 14"/>',
 hook:'<path d="M12 3v9a4 4 0 0 0 8 0"/><circle cx="12" cy="3" r="1.5"/><path d="M4 12a4 4 0 0 0 8 0"/>', lane:'<path d="M4 4v16M12 4v16M20 4v16"/><path d="M4 9h8M12 15h8"/>',
 inject:'<path d="M4 12h12"/><path d="M12 8l4 4-4 4"/><rect x="17" y="5" width="4" height="14" rx="1"/>', people:'<circle cx="9" cy="8" r="3"/><circle cx="17" cy="9" r="2.5"/><path d="M3 20a6 6 0 0 1 12 0"/><path d="M14 20a4.5 4.5 0 0 1 7 0"/>',
 overlap:'<circle cx="10" cy="12" r="6"/><circle cx="14" cy="12" r="6"/><path d="M12 7.5v9" stroke-dasharray="1 2"/>', blind:'<circle cx="12" cy="12" r="8"/><path d="M8 12h8"/>',
 manifest:'<path d="M6 3h9l4 4v14H6z"/><path d="M15 3v4h4"/><path d="M9 12h6M9 16h6"/>', inventory:'<path d="M4 6h16M4 12h16M4 18h16"/><circle cx="7" cy="6" r="1"/><circle cx="7" cy="12" r="1"/><circle cx="7" cy="18" r="1"/>',
 diagram:'<rect x="3" y="4" width="6" height="5" rx="1"/><rect x="15" y="4" width="6" height="5" rx="1"/><rect x="9" y="15" width="6" height="5" rx="1"/><path d="M6 9v3h12V9M12 12v3"/>', fingerprint:'<path d="M12 4a8 8 0 0 1 8 8v3"/><path d="M12 8a4 4 0 0 1 4 4v6"/><path d="M12 12v8"/><path d="M8 12a4 4 0 0 1 .5-2"/><path d="M4 12a8 8 0 0 1 2.3-5.7"/>',
 drift:'<path d="M4 17c3-6 5-6 8 0s5 6 8 0"/><path d="M4 9c3-6 5-6 8 0s5 6 8 0" opacity=".5"/>', rule:'<path d="M7 3h10a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/><path d="M9 8h6M9 12h6M9 16h3"/>',
 commit:'<circle cx="12" cy="12" r="3"/><path d="M12 3v6M12 15v6"/>', gate:'<path d="M4 20V8l8-4 8 4v12"/><path d="M9 20v-6h6v6"/>', describe:'<path d="M4 6h16M4 12h10M4 18h7"/>',
 collide:'<path d="M5 12h5M14 12h5"/><path d="M8 8l3 4-3 4M16 8l-3 4 3 4"/>', assess:'<path d="M4 19h16"/><path d="M6 16l4-6 4 3 4-7"/>', note:'<path d="M6 3h9l4 4v14H6z"/><path d="M9 13h6M9 17h4"/>',
 imp:'<path d="M12 3v12"/><path d="M8 11l4 4 4-4"/><path d="M4 19h16"/>', board:'<rect x="3" y="4" width="5" height="16" rx="1"/><rect x="9.5" y="4" width="5" height="10" rx="1"/><rect x="16" y="4" width="5" height="13" rx="1"/>',
 fix:'<path d="M14 6l4 4-9 9H5v-4z"/><path d="M12 8l4 4"/>', regress:'<path d="M4 14a8 8 0 1 1 2.3 5.7"/><path d="M4 20v-6h6"/>', slack:'<rect x="4" y="5" width="16" height="12" rx="2"/><path d="M8 21l4-4 4 4"/>',
 human:'<circle cx="12" cy="8" r="3.5"/><path d="M5 21a7 7 0 0 1 14 0"/>', evidence:'<circle cx="11" cy="11" r="6"/><path d="M20 20l-4.5-4.5"/>', decide:'<path d="M5 12l4 4 10-10"/>', record:'<path d="M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z"/><circle cx="12" cy="12" r="3"/>'};
function stepper(steps, o={}){ // steps: [{k,icon,title,desc,value,unit,lit,llm}]
 return `<div class="dreamflow ${o.compact?'compact':''}"><div class="dfhead"><h3 class="sec" style="margin:0">${o.title||'How it works'}</h3>${o.sub?`<span class="small dim">${o.sub}</span>`:''}</div>
  <div class="dsteps" style="--n:${steps.length}">${steps.map((st,i)=>`<div class="dstep ${st.llm?'llm':''} ${st.lit?'lit':''}"><div class="dline"></div><div class="dnode"><svg viewBox="0 0 24 24">${XI[st.icon]||''}</svg></div><div class="dnum">${i+1}</div><div class="dt">${st.title}</div><div class="dd">${st.desc}</div>${st.value!==undefined&&st.value!==''?`<div class="dv">${st.value}<span>${st.unit||''}</span></div>`:''}</div>`).join('')}</div>
  ${o.foot?`<div class="small dim" style="margin-top:14px">${o.foot}</div>`:''}</div>`}
const statsRow=(items)=>`<div class="stats2" style="--n:${items.length}">${items.map(([v,l,sub,tone])=>`<div class="stat2 ${tone||''}"><div class="v ${/^[\d.,%]+$/.test(String(v))?'':'txt'}">${v}</div><div class="l">${l}</div>${sub?`<div class="s">${sub}</div>`:''}</div>`).join('')}</div>`;
const kpi=(l,v,s,color)=>`<div class="card"><h3>${l}</h3><div class="kpi" style="color:${color||'var(--fg)'}">${v}</div><div class="small muted">${s}</div></div>`;
const fmt=ts=>ts?ts.replace(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/,'$1-$2-$3 $4:$5Z').replace('T',' ').slice(0,17):'';
/* ---------- ledger */
function memRow(m){return `<div class="mem" data-id="${m.id}" style="--c:${cc(m.category)}">${face(m)}<div class="m"><span class="badge cat" style="--c:${cc(m.category)}">${m.category}</span>${kchips(m)}${m.status!=='active'?`<span class="badge ${m.status}">${m.status}</span>`:''}<span>${Math.round(m.confidence*100)}%</span>${m.files[0]?`<code>${esc(m.files[0])}</code>`:''}${m.source==='explicit'?'<span class="badge" style="color:var(--acc2)">explicit</span>':''}</div></div>`}
/* paging in the page itself: a snapshot or a 10,000-fact ledger needs no server. PG[key] = page, reset when the list changes */
const PG={};
function paged(key,items,size){const sig=items.length+':'+(items[0]&&items[0].id||'');const st=PG[key]&&PG[key].sig===sig?PG[key]:(PG[key]={p:0,sig});
 const pages=Math.max(1,Math.ceil(items.length/size));st.p=Math.min(st.p,pages-1);const from=st.p*size;
 const bar=pages>1?`<div class="pager"><span>${from+1}–${Math.min(items.length,from+size)} of ${items.length}</span><button class="btn sm" data-pg="${key}" data-d="-1" ${st.p?'':'disabled'}>‹ prev</button><span>page ${st.p+1} / ${pages}</span><button class="btn sm" data-pg="${key}" data-d="1" ${st.p<pages-1?'':'disabled'}>next ›</button></div>`:'';
 return {rows:items.slice(from,from+size),bar}}
function bindPager(){document.querySelectorAll('[data-pg]').forEach(b=>b.onclick=()=>{const st=PG[b.dataset.pg];st.p+=+b.dataset.d;render();window.scrollTo({top:0})})}
/* a fact or flare opens in a dialog above the page (no scrolling to a side column); ×, Escape or a click outside closes it */
const detailModal=m=>m?`<div class="modal" id="detailm"><div class="box wide" role="dialog" aria-modal="true" aria-label="${esc(m.text.slice(0,60))}"><button class="mclose" id="mclose" aria-label="Close">×</button>${detail(m)}</div></div>`:'';
function bindDetailModal(){const d=$('#detailm');if(!d)return;const close=()=>{sel=null;render()};$('#mclose').onclick=close;d.onclick=e=>{if(e.target===d)close()};$('#mclose').focus()}
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('#detailm')&&!document.querySelector('.modal:not(#detailm)')){sel=null;render()}});
function bindMem(){document.querySelectorAll('.mem,.fcard').forEach(el=>el.onclick=()=>{sel=el.dataset.id;render()})}
function ledger(){
 const HIDDEN=['forgotten','superseded'];
 const all=S.memories.filter(m=>m.category!=='finding');
 // base = what a reader wants by default: living facts. Hidden statuses only appear when explicitly selected.
 const base=all.filter(m=>filt.status?m.status===filt.status:!HIDDEN.includes(m.status));
 const byCat=all.filter(m=>(!filt.cat||m.category===filt.cat));
 const vis=base.filter(m=>(!filt.cat||m.category===filt.cat)&&(!q||(m.text+' '+m.tags.join(' ')+' '+m.files.join(' ')).toLowerCase().includes(q)));
 const living=all.filter(m=>!HIDDEN.includes(m.status)).length;
 $('#subtitle').textContent=(filt.cat||filt.status||q)?`showing ${vis.length} of ${living} facts`:`${living} facts your AI knows${all.length-living?` · ${all.length-living} retired`:''}`;
 const catChips=CATS.filter(c=>c!=='finding').map(c=>{const n=base.filter(m=>m.category===c).length;return n?`<span class="chip ${filt.cat===c?'on':''}" data-cat="${c}" style="${filt.cat===c?'border-color:'+cc(c)+';color:'+cc(c):''}">${c} ${n}</span>`:''}).join('');
 const stChips=["contradicted","stale-candidate","superseded","forgotten"].map(st=>{const n=byCat.filter(m=>m.status===st).length;return n?`<span class="chip ${filt.status===st?'on':''}" data-status="${st}">${st==='stale-candidate'?'possibly out of date':st} ${n}</span>`:''}).join('');
 const m=sel&&byId()[sel];
 const explicit=all.filter(m=>m.source==='explicit'&&!HIDDEN.includes(m.status)).length, curated=all.filter(m=>m.meta&&m.meta.curated&&!HIDDEN.includes(m.status)).length, stale=all.filter(m=>m.status==='stale-candidate').length, retired=all.length-living;
 const topN=S.config.retrieval.session_start_max;
 const PL=paged('ledger',vis,50);
 $('#page').innerHTML=`${statsRow([[living,'facts','your AI knows'],[curated,'model-curated',living?Math.round(100*curated/Math.max(1,living))+'% of facts':''],[explicit,'stated by people','explicit facts'],[stale,'possibly out of date','review in Verdicts',stale?'warn':''],[retired,'retired','forgotten or superseded']])}
  ${stepper([{icon:'session',title:'Sessions',desc:'people work with their agent',value:S.sessions,unit:'sessions',lit:S.sessions},{icon:'hook',title:'Capture',desc:'hooks keep durable sentences, redact secrets',value:S.observations.length,unit:'observations',lit:S.observations.length},{icon:'curate',title:'Model curates',desc:'keep · rewrite · category · lane',value:curated,unit:'facts',lit:curated,llm:true},{icon:'lane',title:'Filed by lane',desc:'the feature it belongs to',value:S.lanes.length,unit:'lanes',lit:S.lanes.length},{icon:'inject',title:'Recalled',desc:'top facts at session start, the rest per prompt',value:topN,unit:'per session'}],{compact:true,title:'How a fact gets here'})}
  <div class="toolbar">
   <div class="trow"><span class="tl">kind</span><div class="chips">${catChips}</div></div>
   <div class="trow"><span class="tl">state</span><div class="chips">${stChips||'<span class="small dim">all facts are current</span>'}</div>${(filt.cat||filt.status||q)?'<button class="btn sm" id="clearf">clear filters</button>':''}</div>
   <form id="rem" class="composer"><svg viewBox="0 0 24 24">${XI.record}</svg><input id="remtext" placeholder="Record a fact you know about this codebase…"><select id="remcat">${CATS.filter(c=>!['finding','convention'].includes(c)).map(c=>`<option ${c==='decision'?'selected':''}>${c}</option>`).join('')}</select><button class="btn sm primary">Record</button></form>
   <div class="small dim" style="padding:0 4px">A fact is something true about the code. A rule about how the team works goes in the <a href="#" data-go-page="charter" style="color:var(--acc)">Charter</a>.</div>
  </div>
  <div class="split"><div>${(PL.bar+PL.rows.map(memRow).join('')+PL.bar)||`<div class="empty">${(filt.cat||filt.status||q)?'Nothing matches these filters.':'No facts yet — work in your agent, then run a dream.'}</div>`}</div>
  <div class="sticky">${'<div class="card"><h3>Graph</h3><canvas id="graph"></canvas><div class="small dim" style="margin-top:8px">the facts on this page · edges = related facts · red = contradiction · dashed = superseded. Click a node.</div></div>'}</div></div>${detailModal(m)}`;
 document.querySelectorAll('.chip').forEach(c=>c.onclick=()=>{if(c.dataset.cat)filt.cat=filt.cat===c.dataset.cat?null:c.dataset.cat;if(c.dataset.status)filt.status=filt.status===c.dataset.status?null:c.dataset.status;render()});
 const cf=$('#clearf');if(cf)cf.onclick=()=>{filt={cat:null,status:null};q='';$('#q').value='';render()};
 document.querySelectorAll('[data-go-page]').forEach(a=>a.onclick=e=>{e.preventDefault();page=a.dataset.goPage;render()});
 $('#rem').onsubmit=async e=>{e.preventDefault();const t=$('#remtext').value.trim();if(!t)return;await act({type:'remember',text:t,category:$('#remcat').value});toast('recorded')};
 bindMem(); bindDetail(); bindDetailModal(); bindPager(); graph(PL.rows);
}
function detail(m){const B=byId();const link=id=>B[id]?`<a href="#" data-go="${id}">${esc(B[id].text.slice(0,80))}</a>`:esc(id);
 const isF=m.category==='finding';
 return `<div class="card"><div class="row" style="justify-content:space-between"><span class="badge cat" style="--c:${cc(m.category)}">${m.category}</span><button class="btn sm" data-close>✕</button></div>
 <h2 style="font-size:16px;margin:10px 0">${md(isF?m.text:(m.view||{}).title||m.text)}</h2>${!isF&&(m.view||{}).sentence?`<div style="margin:-4px 0 8px">${md(m.view.sentence)}</div>`:''}${isF?'':`<div class="row" style="gap:6px;flex-wrap:wrap">${kchips(m)}</div><div class="asrec"><b>As recorded</b> · ${md(m.text)}</div>`}
 ${isF?`<div class="row"><span class="badge sev" style="--c:${cc(m.meta.severity)}">${SEVI[m.meta.severity]||''} ${m.meta.severity}</span><span class="badge">${m.meta.audit_id}</span><span class="badge ${fstatus(m)==='regressed'?'contradicted':'active'}">${fstatus(m)}</span>${m.meta.area?`<span class="badge">${esc(m.meta.area)}</span>`:''}</div>
   ${m.meta.locations?`<div class="small" style="margin:8px 0">📍 ${md(m.meta.locations)}</div>`:''}
   ${(m.details||[]).map(([l,t])=>`<div class="sect"><b>${esc(l)}</b><div class="small">${md(t)}</div></div>`).join('')}
   <div class="actions">${['claimed','pr_open','needs_human','fixed','wontfix','withdrawn','open'].filter(s=>s!==fstatus(m)&&fstatus(m)!=='note').map(s=>`<button class="btn sm ${s==='fixed'?'ok':s==='needs_human'?'warn':s==='withdrawn'?'bad':''}" data-fs="${s}">${s.replace('_',' ')}</button>`).join('')}</div>
   ${m.meta.status_note?`<div class="small muted" style="margin-top:8px">note: ${esc(m.meta.status_note)}</div>`:''}`
 :`<dl><dt>status</dt><dd><span class="badge ${m.status}">${m.status}</span></dd><dt>confidence</dt><dd>${Math.round(m.confidence*100)}% · ${m.evidence_count} observation${m.evidence_count!==1?'s':''} · ${m.source}</dd>
   <dt>timeline</dt><dd>created ${m.created} · updated ${m.updated} · verified ${m.last_verified}</dd>
   ${m.files.length?`<dt>evidence</dt><dd>${m.files.map(f=>`<code>${esc(f)}</code>`).join('<br>')}</dd>`:''}${m.authors.length?`<dt>seen by</dt><dd>${m.authors.map(esc).join(', ')}</dd>`:''}
   ${m.reason?`<dt>note</dt><dd class="small">${md(m.reason)}</dd>`:''}${m.supersedes?`<dt>supersedes</dt><dd class="small">${link(m.supersedes)}</dd>`:''}${m.superseded_by?`<dt>superseded by</dt><dd class="small">${link(m.superseded_by)}</dd>`:''}
   ${m.contradicts.length?`<dt style="color:var(--bad)">contradicts</dt><dd class="small">${m.contradicts.map(link).join('<br>')}</dd>`:''}${m.related.length?`<dt>related</dt><dd class="small">${m.related.map(link).join('<br>')}</dd>`:''}
   ${m.tags.length?`<dt>tags</dt><dd class="small muted">${m.tags.map(t=>'#'+esc(t)).join(' ')}</dd>`:''}</dl>
   <div class="actions"><button class="btn sm ok" data-act="verify">✓ Verify</button>${m.status==='forgotten'||m.status==='superseded'?`<button class="btn sm" data-act="reopen">Reopen</button>`:`<button class="btn sm bad" data-act="forget">Forget</button>`}<a class="btn sm" href="/api/note/${m.id}" target="_blank">.md</a></div>`}
 <div class="small dim" style="margin-top:10px"><code>cosmos why ${m.id}</code></div></div>`}
function bindDetail(){document.querySelectorAll('[data-go]').forEach(a=>a.onclick=e=>{e.preventDefault();sel=a.dataset.go;render()});
 const c=document.querySelector('[data-close]');if(c)c.onclick=()=>{sel=null;render()};
 document.querySelectorAll('[data-act]').forEach(b=>b.onclick=()=>act({type:b.dataset.act,id:sel}));
 document.querySelectorAll('[data-fs]').forEach(b=>b.onclick=async()=>{const note=await askStatus(b.dataset.fs);if(note===null)return;await act({type:'finding_status',id:sel,status:b.dataset.fs,note})});}
function graph(v){const cv=$('#graph');if(!cv)return;const r=cv.getBoundingClientRect();cv.width=r.width;cv.height=r.height;const ctx=cv.getContext('2d');
 const ids=new Set(v.map(m=>m.id));const N=v.map((m,i)=>({m,x:cv.width/2+Math.cos(i)*90,y:cv.height/2+Math.sin(i)*70,vx:0,vy:0}));const P=Object.fromEntries(N.map(n=>[n.m.id,n]));const E=[];
 for(const m of v){for(const r of m.related)if(ids.has(r)&&m.id<r)E.push([P[m.id],P[r],'rel']);for(const c of m.contradicts)if(ids.has(c)&&m.id<c)E.push([P[m.id],P[c],'con']);if(m.supersedes&&ids.has(m.supersedes))E.push([P[m.id],P[m.supersedes],'sup'])}
 let f=0;(function loop(){for(const a of N){for(const b of N){if(a===b)continue;let dx=a.x-b.x,dy=a.y-b.y,d2=dx*dx+dy*dy+.01,k=700/d2;a.vx+=dx*k/Math.sqrt(d2);a.vy+=dy*k/Math.sqrt(d2)}a.vx+=(cv.width/2-a.x)*.003;a.vy+=(cv.height/2-a.y)*.003}
  for(const[a,b]of E){let dx=b.x-a.x,dy=b.y-a.y,d=Math.hypot(dx,dy)+.01,k=(d-60)*.012;a.vx+=dx/d*k;a.vy+=dy/d*k;b.vx-=dx/d*k;b.vy-=dy/d*k}
  for(const n of N){n.vx*=.85;n.vy*=.85;n.x=Math.max(8,Math.min(cv.width-8,n.x+n.vx));n.y=Math.max(8,Math.min(cv.height-8,n.y+n.vy))}
  ctx.clearRect(0,0,cv.width,cv.height);for(const[a,b,t]of E){ctx.strokeStyle=t==='con'?cc('bad'):t==='sup'?cc('dim'):cc('line');ctx.lineWidth=t==='con'?1.6:1;ctx.setLineDash(t==='sup'?[4,4]:[]);ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.stroke()}
  ctx.setLineDash([]);for(const n of N){ctx.globalAlpha=n.m.status==='superseded'?.35:1;ctx.fillStyle=cc(n.m.category);ctx.beginPath();ctx.arc(n.x,n.y,4+n.m.evidence_count*1.5,0,7);ctx.fill()}ctx.globalAlpha=1;
  if(f++<160)requestAnimationFrame(loop)})();
 cv.onclick=e=>{const r=cv.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top;let best=null,bd=400;for(const n of N){const d=(n.x-x)**2+(n.y-y)**2;if(d<bd){bd=d;best=n}}if(best){sel=best.m.id;render()}}}
/* ---------- lanes */
function lanes(){
 const L=S.lanes.filter(l=>!q||l.lane.includes(q));const ov=S.lanes.filter(l=>l.overlap).length;
 $('#subtitle').textContent=`${S.lanes.length} lanes · ${ov} with two or more people active in the last 30 days`;
 const withF=S.lanes.filter(l=>l.findings_open).length, blind=S.lanes.filter(l=>l.findings_open&&!l.facts).length, people=new Set(S.lanes.flatMap(l=>l.contributors.map(c=>c.name))).size;
 $('#page').innerHTML=`${statsRow([[S.lanes.length,'lanes','features the team works in'],[withF,'with open findings','',withF?'warn':''],[blind,'blind spots','open findings, no captured knowledge',blind?'warn':''],[ov,'with overlap','two or more people this month',ov?'warn':''],[people,'people active','last 30 days']])}
  ${stepper([{icon:'manifest',title:'Files',desc:'every fact and finding points at files',value:S.memories.filter(m=>m.files.length).length,unit:'anchored',lit:true},{icon:'curate',title:'Model names the lane',desc:'the feature a PM would recognise',value:Object.keys(S.config.lanes||{}).length,unit:'configured lanes',lit:Object.keys(S.config.lanes||{}).length,llm:true},{icon:'lane',title:'Filed',desc:'ledger, index and CLAUDE.md grouped by lane',value:S.lanes.length,unit:'lanes',lit:true},{icon:'overlap',title:'Overlap',desc:'two people in one lane this month',value:ov,unit:'lanes',lit:ov},{icon:'blind',title:'Blind spots',desc:'open findings, no captured knowledge',value:blind,unit:'lanes',lit:blind}],{compact:true,title:'How lanes work',foot:'Change the mapping with <code>cosmos lanes --propose --write</code> or in <code>config.json → lanes</code>.'})}
  <div class="lanerow" style="background:transparent;border:0;color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.22em"><span>lane</span><span>facts</span><span>open findings</span><span>people · last 30 days</span></div>
  ${L.map(l=>`<div class="lanerow ${l.overlap?'ov':''}"><div><div class="ln">${esc(l.lane)}</div><div class="small dim">${l.files.slice(0,2).map(esc).join(' · ')}</div></div><div>${l.facts}</div><div style="color:${l.findings_open?'var(--bad)':'var(--mut)'}">${l.findings_open}</div><div class="who">${l.contributors.map(c=>`<span class="person">${esc(c.name)} · ${c.observations}</span>`).join('')||'<span class="dim">nobody recorded</span>'}${l.overlap?'<span class="badge contradicted">overlap</span>':''}</div></div>`).join('')||'<div class="empty">No lanes yet — facts get a lane on the next dream.</div>'}`;
}
/* ---------- atlas */
let atlasTab='containers';
function atlas(){
 const A=S.atlas, docs=A.docs, names=Object.keys(docs);
 const c=A.check; const drift=c.exists&&(c.drift.length+c.missing.length);
 $('#subtitle').textContent=c.exists?`${c.counts.apps} apps · ${c.counts.services} services · ${c.counts.stores} stores · ${c.counts.endpoints} endpoints`:'no atlas yet';
 if(!names.includes(atlasTab))atlasTab=names[0];
 const md=(docs[atlasTab]||'').replace(/^---[\s\S]*?---\n/,'');const mers=[];
 const body=md.split(/```mermaid\n([\s\S]*?)```/).map((part,i)=>i%2?(mers.push(part),`<div class="mmd" data-mmd="${mers.length-1}">${window.mermaid?'':'<pre class="log">'+esc(part)+'</pre>'}</div>`):(part.trim()?`<div class="card mdtxt" style="margin-top:12px">${mdlite(part)}</div>`:'')).join('');
 const K=c.counts||{};
 $('#page').innerHTML=`${c.exists?statsRow([[drift?'drift':'in sync','status',drift?`${c.drift.length+c.missing.length} source file(s) changed`:`generated ${c.generated}`,drift?'warn':''],[K.apps||0,'apps & packages',''],[K.services||0,'services','docker-compose'],[K.stores||0,'stores & queues',''],[K.k8s||0,'k8s objects',''],[K.endpoints||0,'api endpoints','from OpenAPI']]):''}
  ${stepper([{icon:'manifest',title:'Read the repo',desc:'manifests · compose · k8s · Terraform · OpenAPI',value:c.exists?(S.atlas.docs.inventory||'').split('\n- `').length-1:'',unit:'sources',lit:c.exists},{icon:'inventory',title:'Inventory',desc:'apps, services, stores, endpoints, config keys',value:c.exists?(K.apps||0)+(K.services||0)+(K.stores||0):'',unit:'components',lit:c.exists},{icon:'diagram',title:'Diagrams',desc:'containers · deployment · api, in Mermaid',value:c.exists?Object.keys(S.atlas.docs).length:'',unit:'documents',lit:c.exists},{icon:'curate',title:'Deep pass',desc:'/atlas: data flows, dependency index, lanes',value:S.atlas.docs['data-flow']||S.atlas.docs.dependencies?'done':'not yet',unit:'',lit:!!(S.atlas.docs['data-flow']||S.atlas.docs.dependencies),llm:true},{icon:'fingerprint',title:'Fingerprint',desc:'every source file hashed',value:'',unit:'',lit:c.exists},{icon:'drift',title:'Drift',desc:'reported when the code moves and the picture does not',value:c.exists?(c.drift.length+c.missing.length):'',unit:'changed files',lit:drift}],{compact:true,title:'How the atlas stays true'})}
  <div class="row" style="margin:0 0 12px"><span class="spacer"></span><a class="btn sm" href="/atlas.html" target="_blank" rel="noopener" ${LIVE?'':'hidden'}>⤢ Open the Atlas page</a><button class="btn sm" id="atlasrun">↻ Rebuild</button><span class="small dim">deep pass: the model, with each dream when the map is missing or has moved · <code>cosmos atlas --deep</code> now</span></div>
  ${names.length?`<div class="tabs">${names.map(n=>`<span class="chip ${n===atlasTab?'on':''}" data-tab="${n}">${n}</span>`).join('')}</div>
  ${body}`:'<div class="empty">Run <code>cosmos atlas</code> (or the button above) to generate inventory and diagrams from the repository.</div>'}`;
 document.querySelectorAll('[data-tab]').forEach(t=>t.onclick=()=>{atlasTab=t.dataset.tab;render()});
 $('#atlasrun').onclick=async()=>{const r=await act({type:'atlas'});if(r.ok)toast(`atlas rebuilt: ${r.apps} apps · ${r.services} services · ${r.stores} stores`)};
 if(window.mermaid)document.querySelectorAll('[data-mmd]').forEach(el=>mmdDraw(el,mers[+el.dataset.mmd]));
}
function mdlite(t){return esc(t).replace(/^### (.+)$/gm,'<h3>$1</h3>').replace(/^## (.+)$/gm,'<h2>$1</h2>').replace(/^# (.+)$/gm,'<h1>$1</h1>').replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*(.+?)\*\*/g,'<b>$1</b>').replace(/(?<!\w)_(\S[^_\n]*?\S)_(?!\w)/g,'<i>$1</i>').replace(/^\|(.+)\|$/gm,(m)=>'<div style="font-family:ui-monospace,Menlo,monospace;font-size:12px;color:var(--mut)">'+m+'</div>')}
/* ---------- charter */
function charterPage(){
 const C=S.charter;
 $('#subtitle').textContent='';
 const sections=(C.body.match(/^## /gm)||[]).length;
 $('#page').innerHTML=`${statsRow([[C.rules.length,'explicit rules','stated by the team'],[sections,'charter sections','.cosmos/charter.md'],[C.gate.enabled?'on':'off','gate',C.gate.enabled?'holds a turn until the checklist is met':'disabled',C.gate.enabled?'':'warn'],[C.gate.require_tests?'required':'optional','tests','when code changed'],[C.gate.require_refs?'required':'optional','file:line refs','in the summary']])}
  ${stepper([{icon:'rule',title:'Write the rules',desc:'style · testing · pointing · self-review · architecture',value:sections,unit:'sections',lit:sections},{icon:'commit',title:'Agree in a PR',desc:'the team, not one person, owns it',value:C.rules.length,unit:'explicit rules',lit:C.rules.length},{icon:'inject',title:'Injected first',desc:'every session, every machine, every agent',value:S.hooks.includes('SessionStart')?'on':'off',unit:'',lit:S.hooks.includes('SessionStart')},{icon:'gate',title:'Gate enforces',desc:'tests ran · file:line cited · findings addressed',value:C.gate.enabled?'on':'off',unit:'',lit:C.gate.enabled}],{compact:true,title:'How the charter works',foot:'Facts about the code live in the Ledger; the Charter is how the team works.'})}
  ${(()=>{const R=C.rules.filter(m=>!ruleQ||m.text.toLowerCase().includes(ruleQ));const P=paged('rules',R,10);
   return `<div class="card" style="margin-bottom:18px"><div class="row"><h3 style="margin:0">Explicit rules in the ledger · ${C.rules.length}</h3><span class="spacer"></span><input id="ruleq" placeholder="filter rules…" value="${esc(ruleQ)}" style="max-width:280px"></div>
    <div class="small dim" style="margin:6px 0 10px">Click a rule to read all of it.</div><div class="rulesbox">${P.rows.map(memRow).join('')||'<div class="small dim">'+(C.rules.length?'no rule matches':'none yet')+'</div>'}</div>${P.bar}</div>`})()}
  <div class="split"><div>
   <div class="charter">${mdlite(C.body)}</div></div>
  <div class="sticky"><div class="card" style="margin-bottom:14px"><h3>Add a rule</h3><div class="small dim" style="margin:-4px 0 10px">A rule is how the team works (style, testing, review, architecture). It goes into <code>.cosmos/charter.md</code> and is injected first into every session. Facts about the code live in the Ledger.</div><form id="chf" class="stack" style="display:grid;gap:8px"><input id="cht" placeholder="e.g. Never call the DB from a controller"><select id="chs">${['Architecture rules','How we write code','How we test','How we point at things','How we review our own work'].map(x=>`<option>${x}</option>`).join('')}</select><button class="btn sm primary">Add to charter + ledger</button></form>
   <div class="small dim" style="margin-top:8px">Also works from any session: type <code>remember: …</code></div></div>
   <div class="card"><h3>Gate</h3><dl><dt>enabled</dt><dd>${C.gate.enabled}</dd><dt>tests</dt><dd>${C.gate.require_tests?'required when code changed':'not required'}</dd><dt>file:line refs</dt><dd>${C.gate.require_refs?'required in the summary':'not required'}</dd><dt>findings</dt><dd>open findings on touched files must be addressed or deferred</dd></dl><div class="small dim">Edit the <code>gate:</code> line in .cosmos/charter.md</div></div></div></div>`;
 document.querySelectorAll('.rulesbox .mem').forEach(el=>el.onclick=()=>el.classList.toggle('open'));
 const rq=$('#ruleq');if(rq)rq.oninput=e=>{ruleQ=e.target.value.toLowerCase();const at=e.target.selectionStart;render();const n=$('#ruleq');n.focus();n.setSelectionRange(at,at)};
 bindPager();
 $('#chf').onsubmit=async e=>{e.preventDefault();const t=$('#cht').value.trim();if(!t)return;const r=await act({type:'charter_add',text:t,section:$('#chs').value});if(r.ok)toast('added to charter')};
}
/* ---------- intake */
let selHorizon=null, pickPath='', picked=new Set(), attached=[];
async function tree(rel){try{return await (await fetch('/api/tree?path='+encodeURIComponent(rel))).json()}catch(e){return []}}
function horizon(){
 const I=S.intakes; const cur=selHorizon&&I.find(x=>x.file===selHorizon);
 $('#subtitle').textContent='';
 const laneHits={}; I.forEach(x=>{try{JSON.parse(x.lanes.replace(/'/g,'"')).forEach(l=>laneHits[l]=(laneHits[l]||0)+1)}catch(e){}});
 const topLane=Object.entries(laneHits).sort((a,b)=>b[1]-a[1])[0];
 $('#page').innerHTML=`${statsRow([[I.length,'features mapped','before a line was written'],[topLane?topLane[0]:'—','most-touched lane',topLane?`${topLane[1]} intake${topLane[1]===1?'':'s'}`:''],[findings().filter(m=>['open','claimed','pr_open','needs_human','regressed'].includes(fstatus(m))).length,'open findings','that intakes check against'],[S.atlas.check.exists?'yes':'no','atlas available','for structural context']])}
  ${stepper([{icon:'describe',title:'Describe',desc:'one sentence, a brief, documents'},{icon:'manifest',title:'Point at code',desc:'folders and files it will touch',lit:true},{icon:'evidence',title:'Retrieve',desc:'facts, decisions and constraints that collide',lit:true},{icon:'board',title:'Flares',desc:'open findings in the way',value:findings().filter(m=>['open','claimed','pr_open','needs_human','regressed'].includes(fstatus(m))).length,unit:'open',lit:true},{icon:'assess',title:'Model assesses',desc:'impact, risks, decide-first questions',llm:true,lit:true},{icon:'note',title:'Saved',desc:'a note beside the code, travels with the PR',value:I.length,unit:'intakes',lit:I.length}],{compact:true,title:'How intake works'})}
  <div class="intakeform">
   <div class="ifcol">
    <div class="tl" style="margin-bottom:8px">the feature</div>
    <input id="int" placeholder="Describe the feature in one sentence" style="width:100%">
    <div class="tl" style="margin:16px 0 8px">brief · optional</div>
    <textarea id="inb" rows="6" placeholder="Paste the PRD, ticket, Slack thread or acceptance criteria here…" style="width:100%;resize:vertical"></textarea>
    <div class="tl" style="margin:16px 0 8px">documents · optional</div>
    <div class="drop" id="drop"><input type="file" id="infile" multiple style="display:none"><svg viewBox="0 0 24 24">${XI.imp}</svg><div>Drop files here or <a href="#" id="pickfiles" style="color:var(--acc)">browse</a><div class="small dim">specs, notes, exports — text is read in your browser and saved with the horizon note; nothing is uploaded anywhere else</div></div></div>
    <div id="attlist" class="chips" style="margin-top:8px">${attached.map((a,i)=>`<span class="chip on" data-rm="${i}">${esc(a.name)} · ${Math.round(a.text.length/1000)}k ✕</span>`).join('')}</div>
   </div>
   <div class="ifcol">
    <div class="tl" style="margin-bottom:8px">code it will touch · optional</div>
    <div class="browser"><div class="crumbs" id="crumbs"></div><div id="treelist" class="treelist"><span class="small dim">loading…</span></div></div>
    <div id="picked" class="chips" style="margin-top:8px">${[...picked].map(p=>`<span class="chip on" data-unpick="${esc(p)}">${esc(p)} ✕</span>`).join('')}</div>
    <div class="small dim" style="margin-top:8px">Folders contribute every code and doc file inside them.</div>
   </div>
  </div>
  <div class="row" style="margin:14px 0 24px"><button class="btn primary" id="mapit">Map it</button><span class="small dim" id="mapnote">${S.charter?'the model will write an impact assessment from what it finds':''}</span></div>
  <div class="${cur?'split':''}"><div>${I.map(x=>`<div class="intk" data-intake="${esc(x.file)}"><b>${esc(x.title)}</b><div class="small dim">${x.created} · lanes ${esc(x.lanes)}</div></div>`).join('')||'<div class="empty">No horizon notes yet.</div>'}</div>
  ${cur?`<div class="card sticky mdtxt"><div class="row" style="justify-content:space-between"><b>${esc(cur.title)}</b><button class="btn sm" data-close>✕</button></div>${mdlite(cur.body.replace(/^---[\s\S]*?---\n/,''))}</div>`:''}</div>`;
 // repo browser
 async function showTree(rel){pickPath=rel;const items=await tree(rel);const parts=rel?rel.split('/'):[];
  $('#crumbs').innerHTML=`<a href="#" data-cd="">${esc(S.repo)}</a>`+parts.map((p,i)=>` / <a href="#" data-cd="${esc(parts.slice(0,i+1).join('/'))}">${esc(p)}</a>`).join('');
  $('#treelist').innerHTML=items.map(it=>`<div class="titem ${picked.has(it.path)?'on':''}"><span class="tpick" data-pick="${esc(it.path)}" title="use as context">${picked.has(it.path)?'●':'○'}</span>${it.dir?`<a href="#" data-cd="${esc(it.path)}">${esc(it.name)}/</a>`:`<span>${esc(it.name)}</span>`}</div>`).join('')||'<span class="small dim">empty</span>';
  document.querySelectorAll('[data-cd]').forEach(a=>a.onclick=e=>{e.preventDefault();showTree(a.dataset.cd)});
  document.querySelectorAll('[data-pick]').forEach(a=>a.onclick=()=>{const p=a.dataset.pick;picked.has(p)?picked.delete(p):picked.add(p);$('#picked').innerHTML=[...picked].map(p=>`<span class="chip on" data-unpick="${esc(p)}">${esc(p)} ✕</span>`).join('');bindUnpick();showTree(pickPath)});
 }
 function bindUnpick(){document.querySelectorAll('[data-unpick]').forEach(c=>c.onclick=()=>{picked.delete(c.dataset.unpick);intake()})}
 bindUnpick(); showTree(pickPath);
 // attachments
 const readFiles=files=>{[...files].forEach(f=>{const r=new FileReader();r.onload=()=>{attached.push({name:f.name,text:String(r.result||'').slice(0,200000)});$('#attlist').innerHTML=attached.map((a,i)=>`<span class="chip on" data-rm="${i}">${esc(a.name)} · ${Math.round(a.text.length/1000)}k ✕</span>`).join('');bindRm()};r.readAsText(f)})};
 function bindRm(){document.querySelectorAll('[data-rm]').forEach(c=>c.onclick=()=>{attached.splice(+c.dataset.rm,1);intake()})}
 bindRm();
 $('#pickfiles').onclick=e=>{e.preventDefault();$('#infile').click()};$('#infile').onchange=e=>readFiles(e.target.files);
 const dz=$('#drop');dz.ondragover=e=>{e.preventDefault();dz.classList.add('over')};dz.ondragleave=()=>dz.classList.remove('over');dz.ondrop=e=>{e.preventDefault();dz.classList.remove('over');readFiles(e.dataTransfer.files)};
 $('#mapit').onclick=async()=>{const t=$('#int').value.trim();if(!t){toast('describe the feature first');return}$('#mapit').disabled=true;$('#mapnote').textContent='mapping… the model is reading the brief, the code you pointed at, the ledger and the findings';
  const r=await act({type:'horizon',text:t,files:[...picked],brief:$('#inb').value,attachments:attached});$('#mapit').disabled=false;
  if(r.ok){selHorizon=r.file;picked=new Set();attached=[];toast('mapped');render()}};
 document.querySelectorAll('[data-intake]').forEach(el=>el.onclick=()=>{selHorizon=el.dataset.intake;render()});const c=document.querySelector('[data-close]');if(c)c.onclick=()=>{selHorizon=null;render()};
}
/* ---------- findings board */
function flaresPage(){
 const fs=findings().filter(m=>!q||(m.text+' '+JSON.stringify(m.meta)).toLowerCase().includes(q));
 $('#subtitle').textContent='';
 const openL=fs.filter(m=>['open','claimed','pr_open','needs_human','regressed'].includes(fstatus(m)));
 const sev=k=>openL.filter(m=>m.meta.severity===k).length;
 const m=sel&&byId()[sel];
 const sevOrder={critical:0,high:1,medium:2,low:3,note:4,info:5};
 const cols=FSTAT.filter(s=>fs.some(f=>fstatus(f)===s)||['open','claimed','pr_open','needs_human','fixed'].includes(s));
 $('#page').innerHTML=`${fs.length?statsRow([[openL.length,'open findings',`${fs.length} total`],[sev('critical'),'critical','',sev('critical')?'bad':''],[sev('high'),'high','',sev('high')?'warn':''],[sev('medium')+sev('low'),'medium & low',''],[fs.filter(m=>fstatus(m)==='needs_human').length,'need a human','could not reproduce / unclear',fs.filter(m=>fstatus(m)==='needs_human').length?'warn':''],[fs.filter(m=>fstatus(m)==='fixed').length,'fixed','']])+'<div style="height:18px"></div>':(q&&findings().length?`<div class="empty">No flare matches “${esc(q)}” among ${findings().length}. Search covers titles, ids and locations. <a href="#" id="clearq">Clear search</a></div>`:'<div class="empty">No flares yet. Record bugs above, type <code>flare: …</code> in a session, or <code>cosmos flares add --from bugs.csv</code> · <code>cosmos flares import &lt;findings.json&gt;</code></div>')}
  ${fs.length?stepper([{icon:'imp',title:'Import or file',desc:'audit JSON, or flare: in a session',value:fs.length,unit:'flares',lit:true},{icon:'board',title:'Triage',desc:'kanban by lifecycle',value:openL.length,unit:'open',lit:openL.length},{icon:'human',title:'Claim / needs human',desc:'a person or the fix loop takes it',value:fs.filter(m=>['claimed','pr_open','needs_human'].includes(fstatus(m))).length,unit:'in progress',lit:fs.some(m=>['claimed','pr_open','needs_human'].includes(fstatus(m)))},{icon:'fix',title:'Fix',desc:'commit recorded',value:fs.filter(m=>fstatus(m)==='fixed').length,unit:'fixed',lit:fs.some(m=>fstatus(m)==='fixed')},{icon:'regress',title:'Regression watch',desc:'a fixed bug reported again is flagged',value:fs.filter(m=>fstatus(m)==='regressed').length,unit:'regressed',lit:fs.some(m=>fstatus(m)==='regressed')},{icon:'slack',title:'Slack',desc:'one card per finding, never twice'}],{compact:true,title:'The finding lifecycle'})+'<div style="height:14px"></div>':''}
  ${LIVE?`<div class="row" style="margin:0 0 10px"><span class="spacer"></span><button class="btn sm primary" id="recbugs">＋ Record bugs</button>${fs.length?'<a class="btn sm" href="/api/export.xlsx?sheets=flares" download>⬇ Flares as Excel</a>':''}</div>`:''}
  <div><div class="board">${cols.map(s=>{const L=fs.filter(f=>fstatus(f)===s).sort((a,b)=>sevOrder[a.meta.severity]-sevOrder[b.meta.severity]);
   const P=paged('flares-'+s,L,30);
   return `<div class="col"><h4><span>${s.replace('_',' ')}</span><span>${L.length}</span></h4>${P.rows.map(f=>`<div class="fcard" data-id="${f.id}" style="--c:${cc(f.meta.severity)}"><div class="id">${esc(f.meta.audit_id)}${f.meta.area?' · '+esc(f.meta.area):''}</div><div class="t">${md(f.text)}</div>${f.files[0]?`<code>${esc(f.files[0])}</code>`:''}</div>`).join('')}${P.bar}</div>`}).join('')}</div>
  </div>${detailModal(m)}`;
 bindMem();bindDetail();bindDetailModal();bindPager();
 const rb=$('#recbugs');if(rb)rb.onclick=recordBugs;
 const cq=$('#clearq');if(cq)cq.onclick=e=>{e.preventDefault();q='';$('#q').value='';render()};
}
/* bugs a person found (by hand, with a teammate, in a sheet) → flares */
function recordBugs(){const d=document.createElement('div');d.className='modal';
 d.innerHTML=`<div class="box wide" role="dialog" aria-modal="true" aria-label="Record bugs"><h3>Record bugs</h3>
  <div class="small dim">One bug per line. A leading severity and a trailing <code>@ file:line</code> are optional: <code>high: Login fails on Safari @ web/login.js:42</code>. Rows pasted from a spreadsheet work too (a header row with title, severity, location, what, impact, fix is read; without one the columns are taken in that order).</div>
  <textarea id="rb-text" style="min-height:170px;font-family:var(--mono,monospace);font-size:12.5px" placeholder="critical: Payment charged twice on retry @ api/pay.py:88&#10;Export button does nothing on Firefox&#10;low: typo on the settings page"></textarea>
  <div class="row" style="gap:10px;flex-wrap:wrap"><label class="small">Severity when a line names none <select id="rb-sev">${['medium','high','critical','low','note'].map(s=>`<option>${s}</option>`).join('')}</select></label>
   <label class="small">Area <input id="rb-area" placeholder="optional, e.g. payments" style="width:150px"></label>
   <label class="small">or a file <input id="rb-file" type="file" accept=".txt,.md,.csv,.tsv,.xlsx,.json"></label></div>
  <div class="small dim">A row whose id matches a flare (an exported sheet, edited) updates it: write a status to move it, <code>reopen</code> to reopen a closed one.</div>
  <div class="row"><span class="spacer"></span><button class="btn sm" data-x>Cancel</button><button class="btn sm primary" data-ok>Record</button></div></div>`;
 document.body.appendChild(d);const ta=d.querySelector('#rb-text');ta.focus();
 const done=()=>{d.remove();document.removeEventListener('keydown',key)};
 const send=async()=>{const f=d.querySelector('#rb-file').files[0],body={type:'flares_add',severity:d.querySelector('#rb-sev').value,area:d.querySelector('#rb-area').value};
  if(f){body.file_name=f.name;body.file_b64=await new Promise((ok,no)=>{const r=new FileReader();r.onload=()=>ok(r.result);r.onerror=no;r.readAsDataURL(f)})}
  else if(ta.value.trim())body.text=ta.value;else{ta.classList.add('bad');ta.focus();return}
  const r=await act(body);if(r&&r.ok){done();toast(`✓ ${r.new} new · ${r.updated} updated${r.regressed?` · ${r.regressed} regressed`:''}`)}};
 const key=e=>{if(e.key==='Escape')done();else if(e.key==='Enter'&&(e.metaKey||e.ctrlKey))send()};
 document.addEventListener('keydown',key);d.onclick=e=>{if(e.target===d)done()};d.querySelector('[data-x]').onclick=done;d.querySelector('[data-ok]').onclick=send}
/* ---------- dreams */
function runRow(r,compact){return `<div class="run" data-run="${r.at}"><div><div class="when">${fmt(r.at)}</div><div class="small dim">${r.memories_total} memories after${r.llm_used?' · LLM':''}</div></div>
 <div class="stats"><span><b>${r.observations_processed}</b> observations</span><span><b style="color:var(--ok)">+${r.new.length}</b> new</span><span><b>${r.merged.length}</b> merged</span><span><b style="color:${r.contradictions.length?'var(--bad)':'var(--fg)'}">${r.contradictions.length}</b> contradictions</span><span><b style="color:var(--warn)">${r.superseded.length}</b> superseded</span><span><b>${r.stale.length}</b> stale</span>${r.recurated?`<span><b style="color:var(--acc)">${r.recurated}</b> re-curated · ${r.recurated_dropped||0} retired</span>`:''}</div>${compact?'':'<span class="muted">›</span>'}</div>`}
function dreams(){
 $('#subtitle').textContent='';
 const recallCard=()=>{const ms=S.dreams.filter(x=>x.recall_at_5!=null||x.edit_hit!=null);if(!ms.length)return '';const L=ms[0],P=(ms[1]&&(ms[1].eval_v||1)===(L.eval_v||1))?ms[1]:null;const pct=v=>v==null?'–':Math.round(v*100)+'%';const dv=(a,b)=>a==null||b==null?'':`<span class="small ${a<b-0.049?'bad':'muted'}">${a>=b?'+':''}${Math.round((a-b)*100)} vs previous</span>`;return `<div class="card" style="margin:14px 0"><h3 style="margin:0 0 6px">Does the right fact reach the agent?</h3><div class="small muted" style="margin-bottom:10px">Measured by every dream that changed the memory, on this repository's own facts and code.</div><div class="row" style="gap:28px"><div><div style="font-size:26px">${pct(L.edit_hit)}</div><div class="small">before an edit: the fact about the code being changed is shown</div>${dv(L.edit_hit,P&&P.edit_hit)}</div><div><div style="font-size:26px">${pct(L.recall_at_5)}</div><div class="small">recall@5: questions and file lookups</div>${dv(L.recall_at_5,P&&P.recall_at_5)}</div></div>${L.eval_drop?`<div class="callout" style="margin-top:10px">⚠ ${esc(L.eval_drop)} — look at what the last dream changed.</div>`:''}</div>`};
 const r=selRun&&S.dreams.find(x=>x.at===selRun);const B=byId();const t=id=>B[id]?esc(B[id].text.slice(0,90)):id;
 const L=(selRun&&S.dreams.find(x=>x.at===selRun))||S.dreams[0]||null;
 const lit=v=>v!==''&&v!=='0'&&v!==0;
 const ST=[
  {icon:'gather',title:'New observations',desc:'captured by hooks since the last dream',value:L?L.observations_processed:'',unit:'observations',lit:L&&L.observations_processed},
  {icon:'curate',title:'Model curates',desc:'keep · rewrite · category · lane',value:L?(L.recurated?L.recurated:(L.observations_processed||0)-(L.dropped||0)):'',unit:L?(L.recurated?`re-curated · ${L.recurated_dropped||0} retired`:(L.llm_used?`kept · ${L.dropped||0} dropped`:'no model')):'',lit:L&&L.llm_used,llm:true},
  {icon:'dedupe',title:'Dedupe',desc:'same fact twice → one memory, evidence +1',value:L?L.merged.length:'',unit:'merged',lit:L&&L.merged.length},
  {icon:'contra',title:'Contradictions',desc:'same subject, different claim → a human decides',value:L?L.contradictions.length:'',unit:'found',lit:L&&L.contradictions.length},
  {icon:'super',title:'Supersession',desc:'only with evidence: old files gone, or an explicit rule',value:L?L.superseded.length:'',unit:'superseded',lit:L&&L.superseded.length},
  {icon:'stale',title:'Staleness',desc:'evidence missing or not seen in months → review',value:L?L.stale.length:'',unit:'flagged',lit:L&&L.stale.length},
  {icon:'write',title:'Write',desc:'ledger · lanes · index · CLAUDE.md · AGENTS.md',value:L?L.memories_total:'',unit:'facts now'}];
 $('#page').innerHTML=`${stepper(ST,{title:'What a dream does',sub:L?`${selRun?'selected run':'last run'} ${fmt(L.at)} · ${L.llm_used?'model curated':'heuristics only'}`:'no run yet — press Run dream',foot:S.pending_observations?`<b style="color:var(--acc)">${S.pending_observations} observations</b> are waiting — press <b>Run dream</b>.`:'Nothing pending. Dreams that change nothing are not recorded.'})}
   ${recallCard()}
   <div class="${r?'split':''}"><div>${S.dreams.map(x=>runRow(x)).join('')||'<div class="empty">No dream has run yet.</div>'}</div>
  ${r?`<div class="card sticky"><div class="row" style="justify-content:space-between"><h3 style="margin:0">Run ${fmt(r.at)}</h3><button class="btn sm" data-close>✕</button></div>
   <div class="small muted" style="margin:6px 0 12px">${esc(r.summary)}</div>
   ${sec('New memories',r.new.map(n=>`<span class="badge cat" style="--c:${cc(n.category)}">${n.category}</span> <a href="#" data-go="${n.id}">${esc(n.text.slice(0,100))}</a>`))}
   ${sec('Merged into existing',r.merged.map(x=>`${esc(x.text.slice(0,70))} → <a href="#" data-go="${x.into}">${t(x.into)}</a>`))}
   ${sec('Contradictions (need a decision)',r.contradictions.map(x=>`<a href="#" data-go="${x.older}">${t(x.older)}</a> <span style="color:var(--bad)">↔</span> <a href="#" data-go="${x.newer}">${t(x.newer)}</a>`))}
   ${sec('Superseded by evidence',r.superseded.map(x=>`<s class="dim">${t(x.old)}</s> → <a href="#" data-go="${x.by}">${t(x.by)}</a>`))}
   ${sec('Stale candidates',r.stale.map(id=>`<a href="#" data-go="${id}">${t(id)}</a>`))}</div>`:''}</div>`;
 document.querySelectorAll('.run').forEach(el=>el.onclick=()=>{selRun=el.dataset.run;render()});const c=document.querySelector('[data-close]');if(c)c.onclick=()=>{selRun=null;render()};
 document.querySelectorAll('[data-go]').forEach(a=>a.onclick=e=>{e.preventDefault();sel=a.dataset.go;page=byId()[sel]&&byId()[sel].category==='finding'?'findings':'ledger';render()});
}
const sec=(t,items)=>items.length?`<div class="sect"><b class="small muted" style="text-transform:uppercase;letter-spacing:.5px">${t} · ${items.length}</b><div class="small">${items.map(i=>`<div style="padding:4px 0;border-bottom:1px solid var(--line)">${i}</div>`).join('')}</div></div>`:'';
/* ---------- verdicts */
function verdicts(){
 const B=byId();const seen=new Set();const pairs=[];
 for(const m of S.memories.filter(m=>m.status==='contradicted'))for(const c of m.contradicts){const k=[m.id,c].sort().join('|');if(seen.has(k)||!B[c])continue;seen.add(k);const [a,b]=[m,B[c]].sort((x,y)=>x.updated<y.updated?-1:1);pairs.push([a,b])}
 const stale=S.memories.filter(m=>m.status==='stale-candidate');const nh=needsHuman();const aging=agingFlares(14);
 $('#subtitle').textContent='';
 const side=(m,other,label)=>`<div class="side"><div class="small muted">${label} · ${m.source}</div><div style="font-weight:600;margin:6px 0">${md(m.text)}</div>${m.files.map(f=>`<code>${esc(f)}</code>`).join(' ')}
   <div class="actions"><button class="btn sm ok" data-keep="${m.id}" data-drop="${other.id}">Keep this</button></div></div>`;
 $('#page').innerHTML=`${statsRow([[pairs.length+stale.length+nh.length,'decisions waiting','on a human',pairs.length+stale.length+nh.length?'warn':''],[pairs.length,'contradictions','two facts disagree',pairs.length?'bad':''],[stale.length,'possibly out of date','evidence gone or not seen',stale.length?'warn':''],[nh.length,'findings need a human','could not reproduce / unclear',nh.length?'warn':'']])}
  ${stepper([{icon:'contra',title:'Conflict or doubt',desc:'two facts disagree · evidence vanished · finding unclear',value:pairs.length+stale.length+nh.length,unit:'items',lit:pairs.length+stale.length+nh.length},{icon:'evidence',title:'Evidence',desc:'files, dates, who saw it — shown side by side',lit:true},{icon:'human',title:'A person decides',desc:'keep · both valid · still true · forget'},{icon:'record',title:'Recorded',desc:'who, when, why — the decision becomes memory',value:S.memories.filter(m=>/Kept over|Reviewed|Verified|Forgotten/.test(m.reason||'')).length,unit:'decisions',lit:true}],{compact:true,title:'How verdicts work',foot:'Nothing here is decided by the machine.'})}
  ${pairs.length?`<h3 class="sec">Contradictions</h3>`+pairs.map(([a,b])=>`<div class="pair">${side(a,b,'older')}<div class="vs">VS<br><button class="btn sm" data-both="${a.id}" data-other="${b.id}" title="both statements are true">both</button></div>${side(b,a,'newer')}</div>`).join(''):''}
  ${stale.length?`<h3 class="sec" style="margin-top:28px">Possibly out of date</h3>`+stale.map(m=>`<div class="mem quiet" style="--c:${cc(m.category)};cursor:default"><div class="row" style="justify-content:space-between;align-items:start"><div>${face(m)}<div class="m"><span class="badge cat" style="--c:${cc(m.category)}">${m.category}</span><span class="small dim">${esc(m.reason)}</span></div></div><div class="actions" style="margin:0;flex:none"><button class="btn sm ok" data-act2="verify" data-id="${m.id}">Still true</button><button class="btn sm bad" data-act2="forget" data-id="${m.id}">Forget</button></div></div></div>`).join(''):''}
  ${aging.length?`<h3 class="sec" style="margin-top:28px">Flares open for ${14}+ days</h3><div class="small dim" style="margin:-6px 0 12px">Filing is free; closing needs a decision. Each one here is either still worth fixing, not worth fixing, or already gone.</div>`+aging.map(m=>`<div class="card" style="margin-bottom:8px"><div class="row" style="justify-content:space-between;align-items:start"><div><span class="badge sev" style="--c:${cc(m.meta.severity)}">${esc(m.meta.severity)}</span> <b>${esc(m.meta.audit_id||'')}</b> · ${flareAgeDays(m)}d · <span class="dim">${esc(fstatus(m))}</span><div style="margin-top:4px">${md(m.text)}</div>${(m.files||[]).slice(0,2).map(f=>`<code>${esc(f)}</code>`).join(' ')}</div><div class="actions"><button class="btn sm ok" data-fs="${m.id}" data-st="claimed">Still valid · I take it</button><button class="btn sm" data-fs="${m.id}" data-st="wontfix">Won't fix</button><button class="btn sm" data-fs="${m.id}" data-st="withdrawn">Gone</button></div></div></div>`).join(''):''}
  ${nh.length?`<h3 class="sec" style="margin-top:28px">Flares that need a human</h3>`+nh.map(m=>`<div class="card" style="margin-bottom:8px"><div class="row" style="justify-content:space-between"><div><span class="badge sev" style="--c:${cc(m.meta.severity)}">${SEVI[m.meta.severity]||''} ${esc(m.meta.audit_id)}</span> <b>${md(m.text)}</b><div class="small muted" style="margin-top:4px">${esc(m.meta.status_note||m.reason||'')}</div></div><div class="actions" style="margin:0"><button class="btn sm" data-fs2="claimed" data-id="${m.id}">Claim</button><button class="btn sm ok" data-fs2="fixed" data-id="${m.id}">Fixed</button><button class="btn sm warn" data-fs2="wontfix" data-id="${m.id}">Won't fix</button><button class="btn sm bad" data-fs2="withdrawn" data-id="${m.id}">Withdraw</button></div></div></div>`).join(''):''}
  ${pairs.length+stale.length+nh.length+aging.length?'':'<div class="empty">✓ Nothing needs a decision. The ledger is consistent.</div>'}`;
 document.querySelectorAll('[data-fs]').forEach(b=>b.onclick=async()=>{const note=await askStatus(b.dataset.st);if(note!==null)act({type:'finding_status',id:b.dataset.fs,status:b.dataset.st,note})});
 document.querySelectorAll('[data-keep]').forEach(b=>b.onclick=async()=>{const note=await ask('Keep this one',{sub:'The other becomes superseded. Why is this one right? (optional)',ok:'Keep'});if(note!==null)act({type:'keep',id:b.dataset.keep,drop:b.dataset.drop,note})});
 document.querySelectorAll('[data-both]').forEach(b=>b.onclick=async()=>{const note=await ask('Both are true',{sub:'Why do they not contradict each other? (optional)',ok:'Both valid'});if(note!==null)act({type:'both_valid',id:b.dataset.both,other:b.dataset.other,note})});
 document.querySelectorAll('[data-act2]').forEach(b=>b.onclick=()=>act({type:b.dataset.act2,id:b.dataset.id}));
 document.querySelectorAll('[data-fs2]').forEach(b=>b.onclick=async()=>{const note=await askStatus(b.dataset.fs2);if(note!==null)act({type:'finding_status',id:b.dataset.id,status:b.dataset.fs2,note})});
}
/* ---------- activity */
function obsRow(o){return `<div class="ev"><span><span class="badge cat" style="--c:${cc(o.category)}">${esc(o.category)}</span>${o.source==='explicit'?' <span class="badge" style="color:var(--acc2)">explicit</span>':''}</span><span>${md(o.text)}<div class="small dim">${esc(o.author||'')}${o.files&&o.files[0]?' · <code>'+esc(o.files[0])+'</code>':''}</div></span></div>`}
function jRow(o){const files=o.files||[];return `<div class="ev"><span class="small dim">${esc((o.ts||'').slice(11,16))}<br>${esc(o.author||'')}</span><span>${o.ask?`<div>${esc(o.ask)}</div>`:''}<div class="small" style="margin-top:3px">${(o.commits||[]).map(c=>'<code>'+esc(c)+'</code>').join(' ')}${files.length?` <span class="dim">· ${files.length} file${files.length===1?'':'s'}${files[0]?' · <code>'+esc(files[0])+'</code>':''}</span>`:''}${o.tests?' <span class="badge" style="color:var(--ok)">tests ran</span>':''}${o.branch?` <span class="dim">· ${esc(o.branch)}</span>`:''}</div></span></div>`}
function activity(){
 const J=S.observations.filter(o=>o.kind==='journal'), F=S.observations.filter(o=>o.kind!=='journal');
 const obs=F.filter(o=>!q||(o.text||'').toLowerCase().includes(q));
 const jq=J.filter(o=>!q||((o.ask||'')+' '+(o.commits||[]).join(' ')).toLowerCase().includes(q));
 const commits=J.reduce((n,o)=>n+((o.commits||[]).length),0);
 const jDay={}; for(const o of J){const d=(o.ts||'').slice(0,10)||'unknown';(jDay[d]=jDay[d]||[]).push(o)}
 const jDays=Object.keys(jDay).sort().reverse();
 $('#subtitle').textContent='';
 const byAgent={}, byCat={}, byDay={};
 for(const o of F){byAgent[o.agent||'claude']=(byAgent[o.agent||'claude']||0)+1;byCat[o.category]=(byCat[o.category]||0)+1;const d=(o.ts||'').slice(0,10)||'unknown';(byDay[d]=byDay[d]||[]).push(o)}
 const days=Object.keys(byDay).sort().reverse();
 const stat=(v,l,sub,tone)=>`<div class="stat2 ${tone||''}"><div class="v">${v}</div><div class="l">${l}</div>${sub?`<div class="s">${sub}</div>`:''}</div>`;
 const HOOKS=[['SessionStart','charter · facts · atlas status injected'],['UserPromptSubmit','facts + findings for the files you name'],['Stop','capture observations · run the Gate'],['PreCompact','capture before context is compressed'],['SessionEnd','final capture']];
 $('#page').innerHTML=`
 <div class="stats2">
  ${stat(J.length,'journal entries','what was done, per turn',J.length?'':'')}
  ${stat(commits,'commits recorded','from the journal')}
  ${stat(F.length,'observations','candidate facts from sessions')}
  ${stat((S.live||[]).length,'live now','sessions active in the last hour',(S.live||[]).length?'':'')}
  ${stat((S.inject&&S.inject.today_tokens)||0,'tokens injected today',S.inject&&S.inject.today_count?`${S.inject.today_count} injections · `+Object.entries(S.inject.by_event).map(([k,v])=>k.replace('UserPromptSubmit','prompt').replace('SessionStart','start').replace('PreToolUse','edit')+' '+v).join(' · '):'what cosmos costs a session')}
  ${stat(S.windows_waiting||0,'session ranges for the model','read at the next dream',S.windows_waiting?'warn':'')}
  ${stat(S.pending_observations,'waiting for a dream',S.pending_observations?'press Run dream':'all consolidated',S.pending_observations?'warn':'')}
  ${stat(S.sessions,'sessions','read so far')}
  ${stat(Object.keys(byAgent).length,'agents',Object.entries(byAgent).map(([a,n])=>`${a} ${n}`).join(' · ')||'—')}
  ${stat(S.hooks.length,'hooks armed',S.hooks.length===5?'all five':'run cosmos init')}
 </div>
 ${stepper([{icon:'session',title:'Session',desc:'someone works with their agent',value:S.sessions,unit:'sessions',lit:S.sessions},{icon:'hook',title:'Hooks fire',desc:'Stop · PreCompact · SessionEnd',value:S.hooks.length,unit:'armed',lit:S.hooks.length},{icon:'gather',title:'Marked for reading',desc:'hooks mark the session range and write the journal; explicit rules are kept at once',value:F.length,unit:'captured',lit:F.length},{icon:'curate',title:'Next dream',desc:'the model reads the marked ranges and your Claude Code notes, keeps what the team should know',value:S.pending_observations,unit:'waiting',lit:S.pending_observations,llm:true}],{compact:true,title:'How activity becomes memory'})}
 <div class="grid g2" style="margin-top:26px;align-items:start">
  <div>
   ${(S.team||[]).length?`<h3 class="sec">Team · last 14 days</h3><div class="small dim" style="margin:-6px 0 14px">From the journal: agent sessions and git history, whoever wrote the commits. Overlap shows where two people share a lane.</div>
   <div class="lanelist">${S.team.slice(0,12).map(t=>`<div class="lanerow"><span class="ln"><b>${esc(t.name)}</b></span><span class="small">${t.entries} turns · ${t.commits} commits · last ${esc(t.last)}</span><span class="small dim">${t.lanes.map(l=>'<code>'+esc(l)+'</code>').join(' ')}${t.branches.length?' · '+t.branches.map(b=>esc(b)).join(', '):''}</span></div>`).join('')}</div>`:''}
   ${(S.live||[]).length?`<h3 class="sec" style="margin-top:${(S.team||[]).length?'28px':'0'}">Live now</h3><div class="small dim" style="margin:-6px 0 14px">Who is doing what on this machine, from the agents' own session files (<code>cosmos watch</code>). Sessions go quiet after an hour.</div>
   ${S.live.map(s=>`<div class="ev"><span class="small dim">${esc(s.agent)}<br>${esc((s.last||'').slice(11,16))}Z</span><span>${s.ask?`<div>${esc(s.ask)}</div>`:''}<div class="small" style="margin-top:3px">${s.branch?`<code>${esc(s.branch)}</code> `:''}${(s.commits||[]).slice(-2).map(c=>'<code>'+esc(c)+'</code>').join(' ')}${(s.files||[]).length?` <span class="dim">· ${s.files.length} file${s.files.length===1?'':'s'} · <code>${esc(s.files[s.files.length-1])}</code></span>`:''}</div></span></div>`).join('')}`:''}
   <h3 class="sec" style="margin-top:${(S.live||[]).length?'28px':'0'}">Journal</h3>
   <div class="small dim" style="margin:-6px 0 14px">One line per agent turn: what was asked, what was edited, which commits landed. Kept in <code>.cosmos/ledger/journal/</code> after each dream.</div>
   ${jDays.length?jDays.slice(0,14).map(d=>`<div class="day"><div class="dayhead"><span>${d}</span><span class="dim">${jDay[d].length}</span></div>${jDay[d].filter(o=>jq.includes(o)).map(jRow).join('')}</div>`).join(''):'<div class="empty">No journal yet — it starts with the next agent turn.</div>'}
   <h3 class="sec" style="margin-top:28px">What was captured</h3>
   <div class="small dim" style="margin:-6px 0 14px">Durable facts pulled from sessions, newest first. Each becomes a ledger fact on the next dream.</div>
   ${days.length?days.slice(0,30).map(d=>`<div class="day"><div class="dayhead"><span>${d}</span><span class="dim">${byDay[d].length}</span></div>${byDay[d].filter(o=>obs.includes(o)).map(obsRow).join('')}</div>`).join(''):'<div class="empty">Nothing captured yet — work in your agent; the Stop hook does the rest.</div>'}
  </div>
  <div>
   <h3 class="sec">Hooks</h3>
   <div class="small dim" style="margin:-6px 0 14px">Wired into <code>.claude/settings.json</code>. They finish in milliseconds and never block a session.</div>
   <div class="hooklist">${HOOKS.map(([h,d])=>`<div class="hook ${S.hooks.includes(h)?'on':''}"><span class="dot"></span><div><div class="hn">${h}</div><div class="hd">${d}</div></div><span class="hs">${S.hooks.includes(h)?'armed':'missing'}</span></div>`).join('')}</div>
   <h3 class="sec" style="margin-top:28px">By kind</h3>
   <div class="kinds">${Object.entries(byCat).sort((a,b)=>b[1]-a[1]).map(([c,n])=>`<div class="kind"><span class="badge cat" style="--c:${cc(c)}">${c}</span><span class="bar"><i style="width:${Math.round(100*n/Math.max(1,S.observations.length))}%;background:${cc(c)}"></i></span><span class="n">${n}</span></div>`).join('')||'<span class="dim small">—</span>'}</div>
   ${S.hooklog.length?`<h3 class="sec" style="margin-top:28px">Hook log</h3><pre class="log">${esc(S.hooklog.slice().reverse().slice(0,40).join('\n'))}</pre>`:''}
  </div>
 </div>`;
}
/* ---------- docs */
function docs(){
 $('#subtitle').textContent='everything you need to run cosmos on this repo';
 const repo=esc(S.repo);
 const step=(n,t,body)=>`<div class="step"><div class="no">${n}</div><div><b>${t}</b><div class="small" style="margin-top:2px">${body}</div></div></div>`;
 const SECTIONS=[
 ['roles','0 · What it means for each role',`
  <table><tr><th>role</th><th>the complaint</th><th>what changes</th></tr>
  <tr><td><b>Product manager</b></td><td>"I keep adding features and the app gets more confusing; nobody tells me what a feature collides with until it is half built."</td><td><b>Horizon</b> answers before a line is written: lanes touched, decisions it collides with, findings in the way, who owns that area. The <b>Atlas</b> shows the real shape of the product, always current.</td></tr>
  <tr><td><b>Project manager</b></td><td>"Three people ended up in the same feature. Every call repeats the same three asks. I cannot see who knows what."</td><td><b>Lanes</b> show who is active where and flag overlap this month. The <b>Gate</b> asks the three questions so the call does not have to. <b>Dreams</b> and <b>Verdicts</b> give a weekly rhythm: consolidate, decide, commit.</td></tr>
  <tr><td><b>Developer</b></td><td>"I re-learn the codebase every session. My AI writes in a different style from my teammate's. I did not know that constraint existed."</td><td>The <b>Ledger</b> hands over what others learned, matched to the files you touch. The <b>Charter</b> makes every AI write the same way. <code>remember:</code> keeps what you found in ten seconds.</td></tr>
  <tr><td><b>QA</b></td><td>"My findings live in a document nobody reopens. Fixed bugs come back. Nobody tells me when a finding is picked up."</td><td><b>Flares</b> have a lifecycle and a board; a fixed bug reported again is flagged <i>regressed</i>; an open finding on a file the AI edits is raised at the Gate; cards go to Slack once, with reactions to claim or close.</td></tr>
  <tr><td><b>Tech lead / architect</b></td><td>"There is no diagram, or it is a month old. Decisions live in people's heads."</td><td>The <b>Atlas</b> is generated from the repo and drift-checked. Every decision in the Ledger carries its reason, evidence and date; contradictions surface instead of silently coexisting.</td></tr></table>`],
 ['agents','1 · Works with every agent',`
  <p>One store, every tool. Claude Code, Codex (CLI and Desktop), Gemini CLI, Antigravity, Firebase Studio (an <code>.idx/</code> workspace gets the MCP server in <code>.idx/mcp.json</code> and the block in its <code>.idx/airules.md</code>), Cursor, GitHub Copilot, Cline, Windsurf, OpenCode (<code>cosmos connect opencode</code>: a plugin that brings the briefing, recall, the command policy and the Gate) and Cowork all read the same Charter, Ledger and Atlas — three ways:</p>
  <table><tr><th>how</th><th>what</th><th>agents</th></tr>
  <tr><td>Instruction files</td><td>the same managed block written to <code>CLAUDE.md</code>, <code>AGENTS.md</code>, <code>GEMINI.md</code>, <code>.cursor/rules/cosmos.mdc</code>, <code>.github/copilot-instructions.md</code>, <code>.clinerules</code>, <code>.windsurfrules</code></td><td>all</td></tr>
  <tr><td>MCP server</td><td><code>cosmos mcp</code> — tools: <code>cosmos_recall</code>, <code>cosmos_remember</code>, <code>cosmos_flare</code>, <code>cosmos_charter</code>, <code>cosmos_why</code>, <code>cosmos_horizon</code>, <code>cosmos_atlas</code>, <code>cosmos_lanes</code>. Configured by <code>cosmos init</code> in <code>.mcp.json</code>, <code>.cursor/mcp.json</code>, <code>.gemini/settings.json</code>, <code>.vscode/mcp.json</code>; Codex via <code>~/.codex/config.toml</code>.</td><td>all MCP clients</td></tr>
  <tr><td>Slash commands</td><td>one catalogue, written by <code>cosmos init</code> / <code>connect</code> for every agent that reads project commands: <code>/cosmos</code> <code>/recall</code> <code>/remember</code> <code>/flare</code> <code>/flares</code> <code>/qa</code> <code>/reconcile</code> <code>/lanes</code> <code>/horizon</code> <code>/handoff</code> <code>/atlas</code> — <code>.claude/commands/</code>, <code>.gemini/commands/</code> (TOML), <code>.cursor/commands/</code>, <code>.github/prompts/</code> (Copilot in VS Code), <code>.windsurf/workflows/</code>. Codex reads prompts only from <code>~/.codex/prompts</code>: <code>cosmos connect codex --write-user</code> writes <code>/prompts:cosmos-recall</code> … there. The plugin carries them as <code>/cosmos:recall</code> …. Each uses the MCP tools and falls back to <code>python3 .cosmos/cosmosw</code>. A file without the "written by cosmos" line is the team's own and is never overwritten. (<code>/doctor</code> in Claude Code is Claude's own check; cosmos's is <code>/cosmos</code>.)</td><td>Claude Code · Gemini CLI · Cursor · Copilot · Windsurf · Codex (user level) · Cowork (plugin)</td></tr>
  <tr><td>Playbooks</td><td>a team's own long-form prompt — a master QA protocol, a release runbook — is found by itself: a markdown file named <i>protocol</i> / <i>playbook</i> / <i>runbook</i> / <i>master prompt</i> (or with such a first heading under <code>docs/</code>, <code>prompts/</code>, <code>qa/</code>) that is written for an agent, plus everything in <code>.cosmos/playbooks/</code>. Each becomes a slash command for every agent (<code>/master-qa-protocol</code>) that reads the file and follows it, and <code>/qa</code> follows the QA one. Claude Code also lists it with its skills; Codex gets it as a project skill (<code>.agents/skills/&lt;name&gt;/SKILL.md</code>), and every other agent finds it named in the <code>AGENTS.md</code> block (name, title, file). Another project wants it: <code>cosmos playbooks add ../other/docs/qa/MASTER_QA_PROTOCOL.md</code>; nothing yet: <code>cosmos playbooks add qa</code> writes a generic QA playbook to adapt. <code>playbooks.ignore</code> / <code>playbooks.paths</code> in config.json correct the detection.</td><td>every agent with commands</td></tr>
  <tr><td>Plugin</td><td>the cosmos plugin (this repository is its marketplace): finds the shared folder that has <code>.cosmos/</code>, one level down included, and serves that repository's own copy of cosmos. Cowork runs no hooks and reads no local MCP config, so this is how it gets the tools — from the next message. <code>/plugin</code> is a Claude Code terminal command: in the Claude desktop app use the Plugins screen, or run <code>claude plugin marketplace add</code> and <code>claude plugin install</code> in a terminal. It shows only <code>cosmos_status</code> when no shared folder has <code>.cosmos/</code>.</td><td>Cowork · Claude Code (optional)</td></tr>
  <tr><td>Capture</td><td>Claude Code: hooks, automatic. Cowork: the watcher reads its transcripts on this machine and maps the sandbox paths back. Codex: <code>cosmos capture --agent codex</code> reads <code>~/.codex/sessions</code> rollouts (exact format). Gemini / Antigravity: best-effort JSON reader. Any agent: <code>cosmos_remember</code> over MCP.</td><td>Claude Code · Codex · Gemini · any via MCP</td></tr></table>
  <pre>cosmos init                   # writes every agent's instruction file and MCP config; nothing else to run
# Codex (app, CLI, IDE): Plugins → add marketplace (this repository) → install cosmos: hooks brief each thread and start the watcher
cosmos connect codex --write-user   # without the plugin: Codex keeps its MCP config in ~/.codex/config.toml
# Cowork / Claude desktop app: Plugins → add marketplace (this repository) → install cosmos
claude plugin marketplace add &lt;owner&gt;/cosmos   # any terminal; inside the Claude Code CLI: /plugin marketplace add …
claude plugin install cosmos@cosmos</pre>
  <p><b>Capture is not a step.</b> Hooks record Claude Code turns; the watcher (started by <code>init</code> and by every session start) follows Claude Code, Codex and Gemini session files on this machine, all worktrees and subagents; the model reads what is new at the next dream, which starts by itself.</p>
  <p><b>Shareable:</b> everything is in <code>.cosmos/</code> and the instruction files — commit and push, and every teammate on every tool has it. <code>cosmos ui --static</code> makes a read-only snapshot page for people outside the repo.</p>`],
 ['link','2 · Link an existing codebase & past sessions',`
  <p>Most projects already have months of history. <code>cosmos init</code> reads the old sessions (all worktrees, subagents), writes their journal, marks recent history for the model and starts the first dream and the watcher. The rest is the audit, the Charter and a commit.</p>
  <pre>cd &lt;your-repo&gt; &amp;&amp; cosmos init
cosmos flares import &lt;findings.json&gt; --source &lt;report-name&gt;   <span style="color:var(--dim)"># only if you have an audit document</span>
cosmos ui             <span style="color:var(--dim)"># look while the first dream finishes</span>
cosmos charter edit
git push              <span style="color:var(--dim)"># init committed .cosmos/ and the agent wiring to this branch</span></pre>
  <p><b>Already-open sessions</b> need nothing: the user-level hooks pick the repository up on the next turn, and the next prompt carries the briefing the session missed. Cowork gets the tools from the cosmos plugin with its next message. Transcripts live in <code>~/.claude/projects/&lt;repo path, slashes → dashes&gt;/</code> (Claude Code), each Cowork session's own folder (Cowork), <code>~/.codex/sessions/</code> (Codex), <code>~/.gemini/</code> (Gemini). Transcripts are read, never stored; secrets are redacted.</p>`],
 ['start','3 · Getting started (a new repo)',`
  <div class="callout">Memory travels with the code. One person sets cosmos up and commits it; everyone else just clones.</div>
  <h3 class="small muted">FIRST PERSON ON THE REPO (once)</h3>
  <pre>python3 -m pip install cosmos-dev
cd ${repo}
cosmos init
git checkout -b cosmos/init origin/&lt;base-branch&gt;
git add .claude/settings.json .claude/commands .mcp.json CLAUDE.md AGENTS.md GEMINI.md .gitignore   # never .cosmos
git commit -m "cosmos: hooks and instruction files" &amp;&amp; git push -u origin cosmos/init</pre>
  <p><code>cosmos init</code> creates <code>.cosmos/</code> (config, ledger, observations, a <code>cosmosw</code> wrapper + vendored copy), commits it to the current branch with the agent wiring (every branch made from it carries the memory; cosmos keeps committing <code>.cosmos/</code> every 10 minutes and after dreams, never pushes), wires six hook events into <code>.claude/settings.json</code> and <code>~/.claude/settings.json</code>, writes every agent's instruction file and MCP config, reads past sessions, starts the first dream and the watcher, and makes the ledger an Obsidian vault.</p>
  <h3 class="small muted">EVERYONE AFTER THAT</h3>
  <pre>git clone &lt;repo&gt; &amp;&amp; cd ${repo} &amp;&amp; claude</pre>
  <p>No install, no init. The hooks call <code>.cosmos/cosmosw</code>, which runs the vendored copy when <code>cosmos</code> is not installed. Their first session starts with the team's top facts already in context.</p>
  <p>Optional for the short command name: <code>python3 -m pip install cosmos-dev</code>. Check the setup any time with <code>cosmos doctor</code>.</p>`],
 ['daily','4 · Daily use (nothing to do)',`
  ${step(1,'Work with Claude Code as usual','On <b>SessionStart</b> the top facts are injected. On every <b>UserPromptSubmit</b> the memories relevant to your prompt (by words and by the files they anchor to) are injected — including open findings on those files.')}
  ${step(2,'Cosmos captures silently','On <b>Stop</b>, <b>PreCompact</b> and <b>SessionEnd</b> the turn gets a journal line (ask, files, commits, tests, branch) and its transcript range is marked for the model, which reads it at the next dream and keeps only what the team should still know: decisions and their reasons, constraints, root causes, corrections. Secrets are redacted before anything touches disk; transcripts are never stored.')}
  ${step(3,'Force a memory when you want one','Type <code>remember: never modify prod schemas by hand</code> or <code>flare: /transitions has no role gate</code> in the chat — or use the <b>+ Remember</b> box on the Ledger page, or <code>cosmos remember "…" -c constraint</code>.')}
  ${step(4,'Ask why','<code>cosmos why redis</code> — evidence files, dates, who saw it, what it superseded. Or click any card here.')}`],
 ['dream','5 · Dreams (consolidation)',`
  <p>Observations pile up per developer. A <b>dream</b> turns them into the shared ledger: normalize → dedupe (same fact twice = one memory, evidence +1) → contradiction check → evidence-based supersession → staleness → optional LLM refinement → write notes, index, CLAUDE.md/AGENTS.md.</p>
  <pre>cosmos dream            # optional: dreams start by themselves when enough has gathered
cosmos review           # what needs a human
# nothing to commit: the dream commits .cosmos/ to your branch; it goes out when you push</pre>
  <p>Run it when the Activity badge shows pending observations, or nightly in CI (a workflow example is in the README). Dreams are idempotent. Every run is recorded on the <b>Dreams</b> page.</p>
  <p><b>The model does the thinking.</b> Every dream sends new observations to the model, which keeps or drops each one, rewrites it, names its category and its feature lane; it also adjudicates contradictions and proposes lane mappings. Default provider is your <b>Claude Code login</b> (<code>claude -p</code>) — nothing to configure. Alternatives in <code>.cosmos/config.json → llm.provider</code>: <code>anthropic</code> (API key), <code>openai</code>, <code>ollama</code>, <code>none</code>. Every answer is validated against real ids, paths and enums before it touches the ledger. <code>cosmos doctor</code> shows which provider is live; without one, dreams run on heuristics and say so.</p>`],
 ['charter','6 · Charter & Gate',`
  <p><b>Ledger vs Charter.</b> The Ledger holds <i>facts about the code</i> — what is true (Redis is used for locks; this endpoint is public). The Charter holds <i>rules about how the team works</i> — what to do (run tests before stopping; refer to code as file:line). Facts are mostly captured; rules are written by people. Both reach every session; rules first.</p>
  <p><b>Charter</b> — <code>.cosmos/charter.md</code>, the team's working agreement: how we write code, test, point at things, review our own work, architecture rules. Committed, changed in PRs, injected into every AI session at SessionStart so nobody's personal style leaks into the codebase. Add a rule here on the Charter page, with <code>cosmos charter add "…"</code>, or by typing <code>remember: …</code> in a session.</p>
  <p><b>Gate</b> — runs when Claude stops. If the turn edited code but ran no tests, cited no <code>file:line</code>, or ignored an open finding on a touched file, Claude is handed the exact list and continues; a turn is held at most once. Docs-only edits are never gated. Configure in the charter's <code>gate:</code> line.</p>
  <pre>cosmos charter | charter add "Never call the DB from a controller" | charter edit | charter gate
cosmos gate            # effective rules
cosmos gate --transcript ~/.claude/projects/&lt;repo&gt;/&lt;session&gt;.jsonl   # dry run
cosmos gate --opencode-stream run.jsonl   # an OpenCode run's --format json output: exit 2 with the checklist when it holds</pre>`],
 ['atlas','7 · Atlas & Lanes',`
  <p><b>Atlas</b> — architecture generated from the repository: manifests, docker-compose, k8s, Terraform, OpenAPI, <code>.env.example</code>, README → inventory, containers and deployment diagrams (Mermaid), API surface. Every source is hashed; when the code moves and the picture does not, everyone sees <i>drift</i> at SessionStart, in dreams and on the Atlas page. <code>/atlas</code> in Claude Code runs the deeper LLM pass (dependency index, data flows, proposed lanes).</p>
  <p><b>Lanes</b> — every fact, finding and diagram is filed under the feature/module it belongs to, inferred from its files (or configured in <code>config.json → lanes</code>). The Lanes page shows facts, open findings and the people active in each lane over the last 30 days, and flags overlap. Near-duplicate names (<code>deploy</code>, <code>deploy-config</code>, <code>deployment</code>) fold into one with <code>lane_aliases</code> in <code>config.json</code> — the lane pages, this page and <code>cosmos_lanes</code> use the canonical name; <code>cosmos lanes --propose</code> suggests the aliases. The Atlas also reads routes declared in code (FastAPI, Flask, Express) when there is no OpenAPI spec, and draws every diagram of a document; one Mermaid cannot parse is shown as text with its error. Every build also writes <code>ledger/atlas/atlas.html</code>: all diagrams on one navigable page (sidebar, pan, zoom, fit, full screen) in cosmos's look — <b>⤢ Open the Atlas page</b>; <code>--format md</code> keeps to Markdown.</p>
  <pre>cosmos atlas            # build · cosmos atlas --check   # drift
cosmos lanes [--days 30] · cosmos lanes --propose [--write]
cosmos review --repoint [--yes]   # stale facts whose files moved</pre>`],
 ['horizon','8 · Horizon',`
  <p>A feature enters with a map, not a Slack message. <code>cosmos horizon "bulk invite with partial success" -f path/hint.py</code> answers, from what the repo already knows: lanes touched (with overlap warnings), recorded decisions it collides with, open flares in the way, who has been working there, a suggested owner. Saved under <code>.cosmos/ledger/horizon/</code> so the PR that implements the feature carries its own impact note.</p>`],
 ['approve','9 · Verdicts (the human gate)',`
  <p>Three things are never decided automatically; they wait on the <b>Verdicts</b> page (and <code>cosmos review</code>):</p>
  <table><tr><th>item</th><th>why it appears</th><th>your options</th></tr>
  <tr><td>Contradiction</td><td>two active facts about the same subject disagree (different technology, or one negated)</td><td><b>Keep this</b> (other becomes <i>superseded</i> with your reason) · <b>both</b> valid</td></tr>
  <tr><td>Stale candidate</td><td>evidence files disappeared, or not re-observed within the category limit</td><td><b>Still true</b> (verified today) · <b>Forget</b></td></tr>
  <tr><td>Finding needs a human</td><td>the fix loop could not reproduce it or the intent is ambiguous</td><td><b>Claim</b> · <b>Fixed</b> · <b>Won't fix</b> · <b>Withdraw</b> (+ note)</td></tr></table>
  <p>Supersession happens without you only when evidence is unambiguous: the old fact's files are gone and the new fact's exist, or a developer's explicit rule contradicts an inferred fact. Explicit rules always outrank inferred ones.</p>`],
 ['flares','10 · Flares (QA findings lifecycle)',`
  <pre>open → claimed → pr_open → fixed
                 ↘ needs_human → (human) fixed | wontfix | withdrawn
fixed/wontfix reported again by a later audit → regressed ⚠️</pre>
  <table><tr><th>stage</th><th>how</th></tr>
  <tr><td>Name</td><td>A flare's id is the project's lifecycle stage, read from git when it is filed: <code>qa/*</code> <code>test/*</code> → QA, <code>uat/*</code> <code>staging</code> → UAT, <code>release/*</code> or an rc tag → RC, <code>hotfix/*</code> → HOTFIX, main once a version tag is reachable → PROD, anything else → DEV. Nothing to run: a new flare takes the current stage and keeps it for life. <code>cosmos flares stage</code> says which one applies and why. In <code>.cosmos/config.json</code>: <code>flares.stages</code> adds branch patterns, <code>flares.stage</code> pins a stage, <code>flares.project</code> adds a tag (<code>RET-QA-…</code>), <code>flares.prefix</code> pins one prefix for everything (explicit outranks inferred).</td></tr>
  <tr><td>Report</td><td>An audit session writes <code>qa-findings.json</code> → <code>cosmos flares import docs/qa-findings.json</code> (<code>--prefix PENTEST</code> names that one import). Same id = update, never a duplicate — also after the stage changed: a finding already filed under an earlier prefix keeps it. No file yet? cosmos asks before creating an empty one (<code>--yes</code> skips the question). Or type <code>flare: …</code> in a session.</td></tr>
  <tr><td>Record by hand</td><td>Bugs a person found, alone or with a teammate: <b>＋ Record bugs</b> on the Flares page (one per line, <code>high: Login fails on Safari @ web/login.js:42</code>, rows pasted from a sheet, or a file), <code>cosmos flares add "…" [--severity --at --what --impact --fix --area]</code>, or <code>cosmos flares add --from bugs.csv|.xlsx|.txt|.json|-</code>. Columns are read by name (title/bug/summary, severity/priority, location/where, what, impact, fix, area, status, id). The same title or id updates its flare; an exported sheet edited and read back moves statuses (<code>done</code> → fixed, <code>in progress</code> → claimed, <code>reopen</code> reopens), and an old export's <code>open</code> reopens nothing.</td></tr>
  <tr><td>Triage</td><td><b>Flares</b> board, kanban by status. Click a card for What / Impact / Evidence / Fix. A status button asks in a dialog: Cancel, Escape or a click outside changes nothing; Withdraw, Won't fix and Needs a human need a reason.</td></tr>
  <tr><td>Fix</td><td><code>cosmos flares claim QA-12</code> → <code>pr-open</code> → <code>fix QA-12 "PR #<n>"</code> (records the commit; the status's own name works too: <code>claimed</code>, <code>fixed</code>, <code>pr_open</code>). Work in another worktree or branch: <code>--commit &lt;sha&gt; --branch &lt;name&gt;</code>. Filed something wrong: <code>cosmos flares edit QA-12 --title … --severity … --locations …</code> (the id stays). Or the buttons in the card. Or the QA fix loop, which writes <code>status</code>/<code>status_note</code>/<code>status_at</code> into the JSON — re-import is the sync point; an incoming <i>open</i> never downgrades a local <i>claimed</i>.</td></tr>
  <tr><td>Withdraw</td><td><code>cosmos flares withdraw QA-8 "shared reference data by design"</code>. Kept forever so nobody re-files it; hidden from retrieval.</td></tr>
  <tr><td>Publish</td><td><code>cosmos flares slack --validate</code> → <code>cosmos flares slack --send --channel C…</code> (token from <code>SLACK_BOT_TOKEN</code> only). One Block Kit card per open finding, 👀 ✅ 🚫 pre-seeded, never double-posts. <code>--convert</code> rewrites already-posted messages in place.</td></tr>
  <tr><td>Excel</td><td><code>cosmos flares export -o flares.xlsx</code> (id, severity, status, title, area, lane, locations, what / impact / fix, commits, dates) or <b>⬇ Flares as Excel</b> on the Flares page; <code>cosmos export</code> adds facts, rules, lanes, endpoints and playbooks as sheets.</td></tr>
  <tr><td>Report</td><td><code>cosmos flares report -o docs/qa-audit.md</code> regenerates the full report from the ledger. <code>cosmos flares export</code> writes the JSON back.</td></tr>
  <tr><td>Lint</td><td><code>cosmos flares lint …</code> flags repository filter keys that are not real model columns (the bug class behind two findings).</td></tr></table>
  <p>Severity <code>note</code> items are verification notes: no lifecycle, never claimable.</p>`],
 ['obsidian','11 · Obsidian & other agents',`
  <p>The ledger <b>is</b> a vault: one markdown note per fact with frontmatter, <code>[[wikilinks]]</code> between related / contradicting / superseding facts, <code>_index.md</code> as the map of content, graph colours per category.</p>
  <pre>cosmos obsidian --open                 # open this ledger in Obsidian
cosmos obsidian --vault ~/Obsidian/Team  # link several repos' ledgers into one vault</pre>
  <p>Edits in Obsidian are real: reword the title line, change <code>status</code>, then <code>cosmos render</code>.</p>
  <p><code>AGENTS.md</code> carries the same managed block as <code>CLAUDE.md</code>, so Codex, Cursor, Gemini CLI and Copilot read the same facts.</p>`],
 ['cli','12 · Command reference',`
  <table>
  <tr><th>command</th><th>does</th></tr>
  <tr><td><code>cosmos init [--no-vendor]</code></td><td>set up this repo (charter, hooks, ledger, atlas, slash commands for every agent, wrapper, CLAUDE.md/AGENTS.md block, vault)</td></tr>
  <tr><td><code>cosmos charter [show|add|edit|gate]</code> · <code>gate [--transcript F]</code></td><td>the working agreement · the Stop-hook checklist</td></tr>
  <tr><td><code>cosmos atlas [--check] [--deep] [--format html|md]</code> · <code>lanes [--days N] [--propose [--write]]</code> · <code>horizon "…" [-f F]</code></td><td>architecture from the repo · feature lanes and overlap · map a feature before coding</td></tr>
  <tr><td><code>cosmos connect [all|claude|codex|gemini|cursor|copilot|cline|windsurf|opencode]</code> · <code>mcp</code> · <code>capture --agent all</code> · <code>capture --opencode-stream FILE</code></td><td>wire every agent (instruction files, MCP configs, slash commands; <code>codex --write-user</code> for Codex's user-level config and prompts; <code>opencode</code>, only by name, for the OpenCode plugin and <code>opencode.json</code>) · the MCP server · read other agents' session logs, or an OpenCode run's <code>--format json</code> output</td></tr>
  <tr><td><code>cosmos status</code> · <code>doctor</code> · <code>health</code></td><td>quick state · installation check (every <code>cosmos</code> on PATH, the model and why, push, flare prefix, slash commands) · memory quality metrics</td></tr>
  <tr><td><code>cosmos ui</code> [<code>--static</code>] · <code>ledger --obsidian</code></td><td>this control room · read-only snapshot HTML · open the vault</td></tr>
  <tr><td><code>cosmos capture [--transcript F]</code></td><td>backfill from existing Claude transcripts of this repo</td></tr>
  <tr><td><code>cosmos dream [--llm|--no-llm]</code></td><td>consolidate observations into the ledger</td></tr>
  <tr><td><code>cosmos review [--repoint [--yes]]</code></td><td>list contradictions and stale candidates · <code>--repoint</code>: stale facts whose files moved follow git's renames; counts repointed (verified when every identifier is found at the new path), still stale, ambiguous (dry run until <code>--yes</code>)</td></tr>
  <tr><td><code>cosmos remember "…" [-c CAT] [-f FILE] [--title …] [--why …]</code></td><td>add an explicit rule (highest priority); a plain title and the reason are kept beside it, and it says what would read plainer</td></tr>
  <tr><td><code>cosmos why &lt;id|text&gt;</code> · <code>search &lt;q&gt; [-f FILE]</code></td><td>explain a fact · rank facts for a query / file</td></tr>
  <tr><td><code>cosmos verify ID [--resolve]</code> · <code>forget ID</code></td><td>mark verified (and supersede what it contradicts) · retire</td></tr>
  <tr><td><code>cosmos render</code></td><td>rewrite CLAUDE.md/AGENTS.md block and ledger index</td></tr>
  <tr><td><code>cosmos update</code> · <code>uninstall</code></td><td>refresh the vendored copy · remove hooks</td></tr>
  <tr><td><code>cosmos upgrade [--check]</code></td><td>bring the latest PyPI release into this repository (sha256-checked, import-tested, committed) and this machine's pip install, then run its repairs; runs by itself once a day from a session start</td></tr>
  <tr><td><code>cosmos routines</code> · <code>routine &lt;name&gt;</code></td><td>cosmos's work as Claude Routines (cloud runs on a schedule or GitHub trigger): pr-review, pulse, dream, scan, merge-memory, flare-triage, digest · what to set up once, and the steps a run follows (from this repository's cosmos, so they improve with each upgrade)</td></tr>
  <tr><td><code>cosmos scan [--tools] [--allow ID] [--json]</code></td><td>security over every tracked file: credentials (placeholders, local URLs and <code>cosmos: allow-secret</code> lines left alone), hidden Unicode (bidi, tag, zero-width), text that steers an agent in files agents read as instructions; ledger notes withheld from agents; <code>--tools</code> runs bandit, pip-audit, npm audit, semgrep and gitleaks when installed; <code>--allow</code> shows a deliberate note again</td></tr>
  <tr><td><code>cosmos pulse [--bench] [--save] [--json]</code></td><td>how cosmos is doing here, measured from <code>.cosmos/</code>: health (briefing under the hook cap, which copy runs, hooks answering active sessions, dream pace, flares naming files this repository lacks), then turns recorded, facts, flares, recall@5 and before-edit hit, tokens handed to agents, dreams; <code>--bench</code> times each hook in a fresh process; <code>--save</code> writes <code>.cosmos/ledger/metrics/&lt;date&gt;.json</code></td></tr>
  <tr><td><code>cosmos repair</code></td><td>rewrite what older versions wrote: hook commands (repository and user), slash commands, the Codex plugin listing, a Claude Desktop MCP entry pinned to one repository (only while Claude Desktop is closed, since Desktop writes that file back from memory); each new version runs it once per machine</td></tr>
  <tr><td><code>cosmos flares add|import|list|show|claim|pr-open|needs-human|fix|wontfix|withdraw|reopen|set|edit|stage|export|report|slack|lint</code></td><td>QA findings lifecycle (section 10); <code>stage</code>: the prefix a new flare gets here and why</td></tr>
  <tr><td><code>cosmos export [-o F.xlsx] [--only flares,facts,rules,lanes,endpoints,playbooks]</code></td><td>one Excel workbook (standard library only; header bold, frozen, filtered; text never runs as a formula) · the <b>⬇ Excel</b> button in this console downloads the same, the Flares page just the flares · <code>cosmos flares export --format xlsx</code></td></tr>
  <tr><td><code>cosmos playbooks [list|add &lt;file|qa&gt;]</code></td><td>the team's long-form prompts (a master QA protocol, runbooks) found in the repo, each a slash command for every agent; <code>/qa</code> follows the QA one · bring one in from another project, or start from the generic QA playbook</td></tr>
  <tr><td><code>cosmos eval</code></td><td>measure retrieval now: before-edit hit rate and recall@5 (dreams do it after each change)</td></tr>
  <tr><td><code>cosmos hook</code></td><td>the hook entrypoint Claude Code calls (reads the event on stdin; not for people)</td></tr>
  <tr><td><code>cosmos hooks --user</code></td><td>install the hooks for your user, so every checkout and worktree is covered (init does it)</td></tr>
  <tr><td><code>cosmos sync [--inline]</code></td><td>commit the team memory now (dreams and the watcher do it for you) · move a separate ledger branch into this branch</td></tr>
  <tr><td><code>cosmos watch [--daemon]</code></td><td>follow every agent's session files for this repository (started for you; stops after two idle hours)</td></tr>
  <tr><td><code>cosmos obsidian [--open]</code></td><td>open the ledger as an Obsidian vault (<code>.cosmos/ledger/</code>)</td></tr>
  </table>
  <p class="small dim">Teammates without an install: prefix with <code>.cosmos/cosmosw</code>, e.g. <code>.cosmos/cosmosw status</code>. <code>ModuleNotFoundError: No module named 'cosmos'</code> means the first <code>cosmos</code> on PATH belongs to another Python: <code>python3 .cosmos/cosmosw doctor</code> names it and the fix. <code>COSMOS_NO_PUSH=1</code> stops every push cosmos could make.</p>`],
 ['config','13 · Configuration & layout',`
  <pre>${esc(JSON.stringify(S.config,null,2))}</pre>
  <p><code>.cosmos/config.json</code> — committed. Notable keys: <code>capture.min_score</code> (extraction threshold), <code>privacy.author</code> (<i>git</i> | <i>anonymous</i>), <code>retrieval.session_start_max</code> / <code>prompt_max</code> / <code>session_start_chars</code> (briefing budget, 9,000: Claude Code shows the model only a 2,000-character preview of hook text over 10,000), <code>ui.notices</code> (the one line Claude Code shows when cosmos recalls something; default on), <code>update.auto</code> / <code>update.pip</code> (daily release check and upgrade; default on), <code>codex.listing</code> (the repository's Codex plugin listing; default on), <code>dream.staleness_days</code> per category, <code>ignore</code> globs (facts anchored only on ignored paths are dropped), <code>lanes</code> (lane → path globs), <code>lane_aliases</code> (near-duplicate lane → canonical; <code>cosmos lanes --propose</code> suggests them), <code>flares.stages</code> / <code>flares.stage</code> / <code>flares.project</code> / <code>flares.prefix</code> (flare ids by lifecycle stage), <code>playbooks.ignore</code> / <code>playbooks.paths</code>, <code>ui.background</code> (an image or video on this machine behind the console's glass panels, instead of the drawn storm sky; served only to this console, never committed or published).</p>
  <pre>.cosmos/
  config.json          committed
  cosmosw            wrapper (committed) · vendor/ vendored copy
  ledger/               Obsidian vault, one note per fact — committed
  observations/        sanitized JSONL, day-partitioned — committed (so CI can dream)
  state/               per-machine offsets, dream runs, hook.log, slack-posted.json — gitignored</pre>
  <p><b>Privacy:</b> hooks exit 0 and never block a session unless the repository sets <code>"mode": "enforce"</code>; transcripts are never stored; API keys, tokens (incl. Slack xox*/xapp-), passwords, private keys and credentials in URLs are redacted before persistence, and so is every word in <code>~/.config/cosmos/private_terms.txt</code> (one per line; outside every repository, so the list itself is never committed); nothing is sent anywhere unless you run <code>audit slack --send</code> or enable an LLM provider.</p>`],
 ['byitself','14 · What happens by itself',`
  <p>After <code>cosmos init</code> there are no steps. These run on their own:</p>
  <table><tr><th>what</th><th>when</th><th>where it lands</th></tr>
  <tr><td><b>Journal</b> — one line per agent turn: the ask, files edited, commits, tests ran</td><td>every turn (hooks) or every 30s (watcher)</td><td><code>.cosmos/ledger/journal/&lt;date&gt;.md</code></td></tr>
  <tr><td><b>Handoff</b> — the agent's final message on an editing turn, kept per branch; <code>cosmos_handoff(learned, open, next)</code> when stopping mid-work</td><td>every editing turn</td><td><code>ledger/journal/handoffs/&lt;branch&gt;.md</code>, shown at the next session start on that branch</td></tr>
  <tr><td><b>Team sources</b> — every commit by anyone (git history, all branches) becomes a journal line; commit bodies and pull-request review comments (GitHub CLI, when logged in) are offered to the model as candidate rules and facts</td><td>each dream</td><td>journal · candidates → ledger</td></tr>
  <tr><td><b>Hooks keep themselves current</b> — the hook command carries its generation; an older cosmos never rewrites newer hooks, and a session start puts back user or repository hooks an older copy replaced</td><td>every session start</td><td><code>~/.claude/settings.json</code>, <code>.claude/settings.json</code></td></tr>
  <tr><td><b>Plain facts</b> — each fact shows a short title, one sentence and chips (date, step, label, author, phase), worked out from what the agent wrote with no model; the text as recorded stays in the detail. A sentence whose subject is in the one before it ("It must also …") is not captured</td><td>every view, every capture</td><td>the console, note titles</td></tr>
  <tr><td><b>Your own Claude Code notes</b> — new or changed auto-memory notes (except personal ones) are offered to the team ledger</td><td>each dream</td><td>ledger</td></tr>
  <tr><td><b>Dreams</b> — the model reads the marked session ranges in context, curates, reconciles, verifies doubtful facts against today's code; one at a time per repository (the lock names the running dream, so a slow one never lets a second start)</td><td>25 observations waiting, hourly while a backlog exists, or 6h since the last</td><td><code>.cosmos/ledger/</code>, committed to your branch</td></tr>
  <tr><td><b>Freshness</b> — a fact naming an identifier that left the code goes to Verdicts; evidence-based doubts clear themselves when the evidence returns; never injected while doubtful</td><td>each dream</td><td>Verdicts</td></tr>
  <tr><td><b>Repository gates</b> (opt-in, <code>.cosmos/config.json</code>) — top-level <code>mode</code>: <code>memory</code> (remember and brief only, nothing holds), <code>warn</code> (the default), <code>enforce</code>, which refuses prompts while the repository's checks fail, with the exact fix (<code>COSMOS_SKIP_CHECK=1</code> to work offline); <code>policy</code> refuses Bash commands matching its patterns and pushes to protected branches, with the reason; <code>lanes[].test</code> runs at Stop for lanes whose files changed (a failure holds the turn; no tests, a missing tool or a timeout never does)</td><td>every prompt, every Bash command, every Stop</td><td>the session; <code>.cosmos/state/hook.log</code></td></tr>
  <tr><td><b>Gate</b> — proportional: a change under 400 characters in one file is held only for a <code>file:line</code> citation and open flares; larger changes also for tests and for recording what was learned; 5+ files or 4,000+ characters also for a dead-code scan (vulture, knip)</td><td>when an editing turn ends</td><td>the turn continues once</td></tr>
  <tr><td><b>Recall you can see</b> — one line in Claude Code each time cosmos puts something in front of the agent: <code>cosm◎s · loaded the Charter, 10 facts and rules</code> · <code>cosm◎s · recalled 3: …</code> · <code>cosm◎s · 1 open flare and 2 notes on &lt;file&gt;</code></td><td>session start, each prompt that brings facts, each edit that does</td><td>the conversation (the agent gets the facts themselves; <code>ui.notices: false</code> turns the line off)</td></tr>
  <tr><td><b>Recall before an edit</b> — open flares and explicit rules on the file (or a folder that contains it), then the facts that match the code being changed</td><td>each fact once per session</td><td>the agent's context (≈30 tokens per fact; full note via <code>cosmos_why</code>)</td></tr>
  <tr><td><b>Recall, measured</b> — before an edit: is the fact about the code being changed shown; recall@5 for questions and file lookups; a fall of 5 points is named</td><td>each dream that changed the memory · <code>cosmos eval</code></td><td>Dreams page · <code>cosmos doctor</code></td></tr>
  <tr><td><b>Security in the Gate</b> — every turn: credentials, hidden Unicode and agent-steering text in the files it touched, and the dependency audit a changed manifest needs; large changes also run bandit or semgrep; notes that read like instructions to an agent are withheld from what agents are shown</td><td>every turn · every briefing and recall</td><td>the Gate's checklist · <code>cosmos scan</code></td></tr>
  <tr><td><b>Metrics</b> — one <code>cosmos pulse --bench</code> report a day: health, usage, memory, flares, recall, context cost, hook time</td><td>the first dream of each day</td><td><code>.cosmos/ledger/metrics/&lt;date&gt;.json</code> (committed)</td></tr>
  <tr><td><b>Updates</b> — the latest release (sha256-checked against PyPI, import-tested) replaces <code>.cosmos/vendor</code> and is committed, so teammates without a pip install run it after <code>git pull</code>; the pip install is upgraded when pip allows; then the version's repairs run (hooks, slash commands, the Codex plugin listing in <code>.agents/plugins/marketplace.json</code>, a pinned Desktop MCP entry, renamed with a backup)</td><td>a session start, at most once a day per machine; repairs once per version per machine</td><td><code>.cosmos/vendor</code>, a cosmos commit · <code>update.auto: false</code> turns it off · on a version tie the repository's copy runs, not a pip install</td></tr>
  <tr><td><b>Other projects stay out</b> — the MCP server asks the client for the session's folders (MCP roots); a session in another project (a global Desktop MCP entry) gets "not this project" from every tool and records nothing; each write names the repository it went to</td><td>every tool call</td><td>nowhere, by design</td></tr>
  <tr><td><b>Sessions above the repository</b> — a session opened in a folder holding several repositories: each one adds one line saying where its memory is, its facts when a prompt names it, and captures only the turns that touched it; worktrees answer once; the Gate ignores a sibling's files</td><td>every hook event</td><td>the agent's context · the journal</td></tr>
  <tr><td><b>Watcher</b> — follows Claude Code, Cowork, Codex and Gemini session files for every worktree (Cowork's sandbox paths mapped back, other projects left out); live view; restarts itself when cosmos is updated; exits after two idle hours</td><td>started by init, by session starts and by the console</td><td>Activity · Live now</td></tr>
  <tr><td><b>Open Knowledge Format</b> — every note is an OKF v0.2 concept (type, provenance, trust, freshness, links); lanes and Atlas services are concept pages that link facts, flares, horizon notes and people, so the product graph is a folder any OKF tool or graph viewer can read. A lane with nothing active loses its page; a lane that is no longer a clean name is inferred again</td><td>each dream</td><td><code>ledger/index.md</code> · <code>ledger/lanes/</code> · <code>ledger/atlas/services/</code></td></tr>
  <tr><td><b>Ledger in your branch</b> — <code>.cosmos/</code> is committed in the branch where init ran; cosmos commits it to the current branch every 10 minutes and after each dream (only <code>.cosmos/</code>, amended while unpushed, never during a merge or rebase); append-only files merge by union</td><td>watcher · dreams</td><td>goes out when you push the branch</td></tr>
  <tr><td><b>Atlas deep pass</b> — the model follows the Atlas prompt: system context, containers, data flow, deployment, dependencies, proposed lanes</td><td>with a dream, when a map file is missing or its sources moved</td><td><code>ledger/atlas/</code></td></tr>
  <tr><td><b>Playbook commands</b> — a protocol or runbook added to the repository gets its slash command in every agent that has cosmos commands; one removed loses it</td><td>each dream · <code>cosmos connect</code> · <code>cosmos playbooks</code></td><td><code>.claude/commands/</code> and the other agents' folders, committed with the dream</td></tr>
  <tr><td><b>Flare ids</b> — a new flare is named after the lifecycle stage read from git (branch, release tags): DEV, QA, UAT, RC, PROD, HOTFIX</td><td>when a flare is filed (session, import, dream)</td><td><code>cosmos flares stage</code> · Flares</td></tr>
  <tr><td><b>Sessions older than cosmos</b> — briefed on their next prompt; Cowork gets the tools from the cosmos plugin with its next message</td><td>next prompt · next message</td><td>the agent's context</td></tr>
  </table>
  <p>What cosmos costs a session is shown on Activity as tokens injected today. Everything above can be switched in <code>config.json</code> (<code>dream.auto</code>, <code>watch.auto</code>, <code>sources.git_log</code>, <code>sources.github_reviews</code>, <code>sync.auto_push</code>) or in the Charter's gate line (<code>reflect</code>, <code>small_change_chars</code>).</p>`],];
 $('#page').innerHTML=`<div class="docs"><div class="toc">${SECTIONS.map(([id,t])=>`<a href="#doc-${id}">${t.replace(/^\d+ · /,'')}</a>`).join('')}</div><div class="doc card">${SECTIONS.map(([id,t,b])=>`<h2 id="doc-${id}">${t}</h2>${b}`).join('')}</div></div>`;
 document.querySelectorAll('.toc a').forEach(a=>a.onclick=e=>{e.preventDefault();document.querySelector(a.getAttribute('href')).scrollIntoView({behavior:'smooth',block:'start'})});
}
/* ---------- wiring */
document.querySelectorAll('nav i[data-ic]').forEach(i=>{i.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true">'+ICONS[i.dataset.ic]+'</svg>'});
document.querySelectorAll('nav button[data-p]').forEach(b=>{b.title=b.querySelector('.lb').textContent.trim();b.onclick=()=>{page=b.dataset.p;sel=null;render()}});
/* the sky behind the console: storm clouds from value noise in the theme's colours, drawn once per theme and moved
   only by a slow CSS drift and a rare flash - nothing per frame, and the panels above stay opaque so text is untouched.
   ui.background in config.json (an image or video on this machine) replaces it in the live console. */
function sky(){const cv=$('#skyc');if(!cv)return;const W=360,H=225;cv.width=W;cv.height=H;const x=cv.getContext('2d'),img=x.createImageData(W,H);
 const v=n=>getComputedStyle(document.documentElement).getPropertyValue('--'+n).trim();
 const hex=h=>{const c=document.createElement('canvas').getContext('2d');c.fillStyle=h;const m=c.fillStyle.match(/\w\w/g);return m?m.map(t=>parseInt(t,16)):[0,0,0]};
 const C=[hex(v('sky0')),hex(v('sky1')),hex(v('sky2')),hex(v('sky3'))];let seed=7;const rnd=()=>(seed=(seed*16807)%2147483647)/2147483647;
 const G=64,g=Array.from({length:G*G},rnd),at=(i,j)=>g[((j%G+G)%G)*G+((i%G+G)%G)],sm=t=>t*t*(3-2*t);
 const noise=(px,py)=>{const i=Math.floor(px),j=Math.floor(py),fx=sm(px-i),fy=sm(py-j);const a=at(i,j),b=at(i+1,j),c=at(i,j+1),d=at(i+1,j+1);return a+(b-a)*fx+(c-a)*fy+(a-b-c+d)*fx*fy};
 const mix=(p,q,t)=>p.map((k,i)=>k+(q[i]-k)*t);
 for(let yy=0;yy<H;yy++)for(let xx=0;xx<W;xx++){
  let f=0,amp=.55,fr=1/54;for(let o=0;o<6;o++){f+=amp*noise(xx*fr+o*1.7,yy*fr);amp*=.52;fr*=2.05}
  const t=Math.max(0,Math.min(1,Math.pow(Math.max(0,f-.3)/.55,1.6)));
  const col=t<.45?mix(C[0],C[1],t/.45):t<.82?mix(C[1],C[2],(t-.45)/.37):mix(C[2],C[3],(t-.82)/.18);const o4=(yy*W+xx)*4,q=col;
  img.data[o4]=q[0];img.data[o4+1]=q[1];img.data[o4+2]=q[2];img.data[o4+3]=255}
 x.putImageData(img,0,0)}
function skyCustom(){const bg=S&&S.config&&S.config.ui&&S.config.ui.background;if(!LIVE||!bg||$('#sky .img,#sky video'))return;
 const el=/\.(mp4|webm|mov)$/i.test(bg)?Object.assign(document.createElement('video'),{src:'/api/background',autoplay:true,muted:true,loop:true,playsInline:true}):Object.assign(document.createElement('div'),{className:'img'});
 if(el.className==='img')el.style.backgroundImage="url('/api/background')";$('#skyc').replaceWith(el)}
sky();
/* collapsible sidebar: icons only, the choice kept per browser (a convenience; nothing breaks without storage) */
(function(){const app=$('#app'),t=$('#navtog');let min=null;try{min=localStorage.getItem('cosmos.navmin')}catch(e){}
 const set=v=>{app.classList.toggle('navmin',v);const l=v?'Open the sidebar':'Collapse the sidebar';t.title=l;t.setAttribute('aria-label',l);t.setAttribute('aria-expanded',String(!v));try{localStorage.setItem('cosmos.navmin',v?'1':'0')}catch(e){}};
 set(window.innerWidth<760?true:min===null?false:min==='1');t.onclick=()=>set(!app.classList.contains('navmin'))})();
$('#q').oninput=e=>{q=e.target.value.toLowerCase();render()};
$('#dream').onclick=async()=>{$('#dream').textContent='💤 dreaming…';$('#dream').disabled=true;const r=await act({type:'dream'});$('#dream').textContent='💤 Run dream';$('#dream').disabled=false;if(r.ok){toast(r.report.summary);page='dreams';selRun=S.dreams[0]&&S.dreams[0].at;render()}};
$('#capture').onclick=async()=>{$('#capture').disabled=true;const r=await act({type:'capture'});$('#capture').disabled=false;if(r.ok)toast(`captured ${r.captured} observation(s)`)};
window.addEventListener('resize',()=>{if(page==='ledger'&&!sel)render()});
load();
</script></body></html>"""
