"""OpenCode runs read from their `opencode run --format json` output, for headless runs (containers, CI).

The stream is one JSON object per line: step_start, tool_use (part.tool, part.state.status, part.state.input), text
(part.text) and step_finish (reason, cost, tokens), each with sessionID. It becomes the same transcript the cosmos
OpenCode plugin writes (.cosmos/state/opencode/<session>.jsonl), so capture and the Gate read it unchanged. When the
plugin already recorded the session, its transcript is used and the stream adds nothing, so a run is never counted twice.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

BASH = re.compile(r"^(bash|shell|sh|exec|command|run|terminal)$", re.I)
EDIT = re.compile(r"^(edit|write|patch|apply_patch|multiedit|create|str_replace)", re.I)


def state_dir(root: Path) -> Path:
    return root / ".cosmos" / "state" / "opencode"


def transcript_path(root: Path, session_id: str) -> Path:
    safe = re.sub(r"[^\w.-]", "_", session_id)
    return state_dir(root) / f"{safe}.jsonl"


def _pick(d: Dict, keys: Iterable[str]) -> str:
    return next((d[k] for k in keys if isinstance(d.get(k), str) and d[k]), "")


def tool_use(root: Path, tool: str, inp: Dict, call_id: str = "") -> Optional[Dict]:
    """An OpenCode tool call as the tool_use block cosmos reads (Bash, Edit or Write), or None for other tools."""
    command = _pick(inp, ("command", "cmd", "script"))
    if BASH.match(tool) or (command and not EDIT.match(tool)):
        return {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}
    path = _pick(inp, ("filePath", "file_path", "path", "file"))
    if not (EDIT.match(tool) and path):
        return None
    full = str((root / path).resolve()) if not Path(path).is_absolute() else path
    content = _pick(inp, ("content", "text"))
    if content:
        return {"type": "tool_use", "id": call_id, "name": "Write", "input": {"file_path": full, "content": content}}
    return {"type": "tool_use", "id": call_id, "name": "Edit", "input": {"file_path": full, "old_string": _pick(inp, ("oldString", "old_string")),
                                                                        "new_string": _pick(inp, ("newString", "new_string", "patch", "diff"))}}


def _entry(session: str, role: str, content, ts_ms: Optional[int], root: Path, n: int) -> Dict:
    ts = datetime.fromtimestamp((ts_ms or 0) / 1000, timezone.utc).isoformat().replace("+00:00", "Z") if ts_ms else ""
    return {"type": role, "uuid": f"ocs-{session}-{n}", "sessionId": session, "timestamp": ts, "cwd": str(root),
            "message": {"role": role, "content": content}}


def entries_from_stream(lines: Iterable[str], root: Path, prompt: str = "") -> Tuple[str, List[Dict]]:
    """(session id, transcript entries) from a --format json stream. Lines that are not JSON events are skipped."""
    session, out = "", []
    for raw in lines:
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        part = ev.get("part") or {}
        session = session or str(ev.get("sessionID") or part.get("sessionID") or "")
        kind = ev.get("type")
        if kind == "tool_use" and part.get("type") == "tool":
            st = part.get("state") or {}
            if st.get("status") not in (None, "completed"):
                continue
            use = tool_use(root, str(part.get("tool") or ""), st.get("input") or {}, str(part.get("id") or ""))
            if use:
                out.append(("assistant", [use], ev.get("timestamp")))
        elif kind == "text":
            text = part.get("text") if isinstance(part, dict) else None
            text = text or ev.get("text")
            if isinstance(text, str) and text.strip():
                out.append(("assistant", [{"type": "text", "text": text}], ev.get("timestamp")))
    session = session or "opencode-run"
    first_ts = out[0][2] if out else None
    head = [("user", prompt, first_ts)] if prompt else []
    return session, [_entry(session, role, content, ts, root, i) for i, (role, content, ts) in enumerate(head + out)]


def transcript_from_stream(root: Path, stream: Path, prompt: str = "") -> Tuple[str, Path, bool]:
    """(session, transcript path, written): the plugin's transcript when it recorded the session, else one built from
    the stream."""
    with stream.open(errors="ignore") as fh:
        session, entries = entries_from_stream(fh, root, prompt)
    tp = transcript_path(root, session)
    if tp.exists() and tp.stat().st_size:
        return session, tp, False
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    return session, tp, True


def write_gate_result(tp: Path, session: str, res: Dict, checklist: str) -> Path:
    p = tp.with_name(tp.name[: -len(".jsonl")] + ".gate.json")
    p.write_text(json.dumps({"session": session, "held": bool(res.get("block")), "checklist": checklist,
                             "at": datetime.now(timezone.utc).isoformat()}, indent=2))
    return p
