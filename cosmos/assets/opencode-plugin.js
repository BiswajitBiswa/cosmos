// cosmos for OpenCode (2.6.6 plugin API: a plugin is { id, setup(context) } that registers hooks per domain).
//
// OpenCode keeps its sessions in a database, not in files cosmos can read, so this plugin writes each session as a
// transcript in the format cosmos already reads (.cosmos/state/opencode/<session>.jsonl) and hands every event to the
// repository's own committed cosmos (`.cosmos/cosmosw hook`) in the shape it already handles. The briefing, recall
// before an edit, the command policy, enforce mode, the Gate, capture and the journal then behave as under Claude Code,
// with the repository's own version and rules.
//
//   prompt               -> UserPromptSubmit (the briefing on the first prompt); refused in enforce mode
//   experimental.step    -> the context cosmos returned is added to the step as a message
//   tool execute.before  -> PreToolUse: a command the policy refuses fails that tool call; an edit gets its file's context
//   tool execute.after   -> the edit or command is written to the transcript
//   experimental.idle    -> Stop: the Gate; when it holds, the checklist is admitted so the agent goes on, once
//
// It never fails a session by itself: an error in this plugin is logged and the session goes on. COSMOS_NO_BACKGROUND
// (set it for container and one-off runs) keeps cosmos from starting watchers, dreams or commits inside the run.
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const PY = process.env.COSMOS_PYTHON || "python3";
const HOOK_TIMEOUT_MS = 10_000;
const STOP_TIMEOUT_MS = 600_000;
const BASH = /^(bash|shell|sh|exec|command|run|terminal)$/i;
const EDIT = /^(edit|write|patch|apply_patch|multiedit|create|str_replace)/i;

function findRepo(start) {
  let p = path.resolve(start || process.cwd());
  for (;;) {
    if (fs.existsSync(path.join(p, ".cosmos", "cosmosw"))) return p;
    const up = path.dirname(p);
    if (up === p) return null;
    p = up;
  }
}

function textOf(value, depth = 0) {
  // the text inside a prompt or event, whatever its exact shape: a string, {text}, or parts with text
  if (value == null || depth > 4) return "";
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map((v) => textOf(v, depth + 1)).filter(Boolean).join("\n");
  if (typeof value === "object") {
    if (typeof value.text === "string") return value.text;
    for (const k of ["parts", "content", "prompt", "message", "properties"]) {
      const t = textOf(value[k], depth + 1);
      if (t) return t;
    }
  }
  return "";
}

function refuse(message) {
  // a refusal cosmos means (enforce mode, the command policy): it fails the prompt or the tool call, never logged away
  const e = new Error(message);
  e.cosmosRefusal = true;
  return e;
}

function pick(obj, keys) {
  for (const k of keys) if (obj && typeof obj[k] === "string" && obj[k]) return obj[k];
  return "";
}

export function create(options = {}) {
  const log = options.log || (() => {});
  const pending = new Map();     // sessionID -> context to add at the next step
  const started = new Set();     // sessions that had their briefing
  const held = new Set();        // sessions the Gate held since the last prompt

  function transcript(repo, sid) {
    const dir = path.join(repo, ".cosmos", "state", "opencode");
    fs.mkdirSync(dir, { recursive: true });
    return path.join(dir, `${String(sid).replace(/[^\w.-]/g, "_")}.jsonl`);
  }

  function append(repo, sid, role, content) {
    const entry = { type: role, uuid: `oc-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, sessionId: String(sid),
                    timestamp: new Date().toISOString(), cwd: repo, message: { role, content } };
    fs.appendFileSync(transcript(repo, sid), JSON.stringify(entry) + "\n");
  }

  function hook(repo, event, timeout = HOOK_TIMEOUT_MS) {
    const r = spawnSync(PY, [path.join(repo, ".cosmos", "cosmosw"), "hook"], {
      cwd: repo, input: JSON.stringify({ cwd: repo, ...event }), encoding: "utf8", timeout,
      env: { ...process.env, COSMOS_AGENT: "opencode", CLAUDE_PROJECT_DIR: repo },
    });
    return { code: r.status ?? 0, out: (r.stdout || "").trim(), err: (r.stderr || "").trim() };
  }

  function context(out) {
    if (!out) return "";
    try {
      const j = JSON.parse(out);
      return j?.hookSpecificOutput?.additionalContext || "";
    } catch {
      return out;                                  // plain text: the briefing or recall itself
    }
  }

  function addPending(sid, text) {
    if (text) pending.set(sid, [pending.get(sid), text].filter(Boolean).join("\n\n"));
  }

  return {
    async prompt(repo, ev) {
      const sid = ev.sessionID;
      const text = textOf(ev.prompt);
      held.delete(sid);
      if (!started.has(sid)) {
        started.add(sid);
        addPending(sid, context(hook(repo, { hook_event_name: "SessionStart", session_id: sid, source: "startup" }).out));
      }
      append(repo, sid, "user", text);
      const r = hook(repo, { hook_event_name: "UserPromptSubmit", session_id: sid, prompt: text });
      if (r.code === 2) throw refuse(r.err || "cosm◎s · this repository's checks failed");   // enforce mode: the repository's checks failed
      addPending(sid, context(r.out));
    },

    step(ev) {
      const text = pending.get(ev.sessionID);
      if (!text || !Array.isArray(ev.messages)) return;
      ev.messages.push({ text, description: "cosmos" });
      pending.delete(ev.sessionID);
    },

    toolBefore(repo, ev) {
      const input = ev.input && typeof ev.input === "object" ? ev.input : {};
      const name = String(ev.tool || "");
      const command = pick(input, ["command", "cmd", "script"]);
      if (BASH.test(name) || (command && !EDIT.test(name))) {
        const r = hook(repo, { hook_event_name: "PreToolUse", session_id: ev.sessionID, tool_name: "Bash", tool_input: { command } });
        let decision = {};
        try { decision = JSON.parse(r.out)?.hookSpecificOutput || {}; } catch { /* not a decision */ }
        if (decision.permissionDecision === "deny") throw refuse(decision.permissionDecisionReason || "cosm◎s · refused by the repository's policy");
        return;
      }
      const file = pick(input, ["filePath", "file_path", "path", "file"]);
      if (EDIT.test(name) && file) {
        const r = hook(repo, { hook_event_name: "PreToolUse", session_id: ev.sessionID, tool_name: "Edit",
                               tool_input: { file_path: path.resolve(repo, file) } });
        addPending(ev.sessionID, context(r.out));
      }
    },

    toolAfter(repo, ev) {
      if (ev.status && ev.status !== "completed") return;
      const input = ev.input && typeof ev.input === "object" ? ev.input : {};
      const name = String(ev.tool || "");
      const command = pick(input, ["command", "cmd", "script"]);
      const file = pick(input, ["filePath", "file_path", "path", "file"]);
      let use = null;
      if (BASH.test(name) || (command && !EDIT.test(name))) {
        use = { type: "tool_use", id: String(ev.id || ""), name: "Bash", input: { command } };
      } else if (EDIT.test(name) && file) {
        const content = pick(input, ["content", "text"]);
        use = content
          ? { type: "tool_use", id: String(ev.id || ""), name: "Write", input: { file_path: path.resolve(repo, file), content } }
          : { type: "tool_use", id: String(ev.id || ""), name: "Edit", input: { file_path: path.resolve(repo, file),
              old_string: pick(input, ["oldString", "old_string"]), new_string: pick(input, ["newString", "new_string", "patch", "diff"]) } };
      }
      if (use) append(repo, ev.sessionID, "assistant", [use]);
    },

    said(repo, sid, text) {
      if (text) append(repo, sid, "assistant", [{ type: "text", text }]);
    },

    async idle(repo, ev, admit) {
      const sid = ev.sessionID;
      const tp = transcript(repo, sid);
      const r = hook(repo, { hook_event_name: "Stop", session_id: sid, transcript_path: tp, stop_hook_active: held.has(sid) },
                     STOP_TIMEOUT_MS);
      const result = { session: sid, held: r.code === 2, checklist: r.code === 2 ? r.err : "", at: new Date().toISOString() };
      fs.writeFileSync(tp.replace(/\.jsonl$/, ".gate.json"), JSON.stringify(result, null, 2));   // a headless run can read it
      if (r.code !== 2 || held.has(sid)) return;
      held.add(sid);                                // the Gate holds a session at most once per prompt
      try {
        await admit(sid, r.err);
      } catch (e) {
        log(`cosmos: could not hand the Gate's checklist to the session: ${e}`);
      }
    },
  };
}

const cosmos = {
  id: "cosmos",
  async setup(ctx) {
    const where = ctx?.location?.directory || ctx?.location?.path || ctx?.location?.root || process.cwd();
    const repo = findRepo(typeof where === "string" ? where : process.cwd());
    if (!repo) return;                              // no cosmos in this folder: nothing to do
    const log = (m) => { try { fs.appendFileSync(path.join(repo, ".cosmos", "state", "hook.log"), `${new Date().toISOString()} ${m}\n`); } catch { /* ignore */ } };
    const c = create({ log });
    // A cosmos refusal fails the prompt or tool call; any other error is logged and the session goes on.
    const guarded = (fn) => async (ev) => {
      try { return await fn(ev); } catch (e) {
        if (e && e.cosmosRefusal) throw e;
        log(`cosmos opencode plugin: ${e && e.stack || e}`);
      }
    };
    const admit = async (sid, text) => {
      // Admitting input during experimental.idle runs it in the same execution instead of going idle.
      if (typeof ctx?.session?.synthetic !== "function") throw new Error("session.synthetic is not available");
      try { await ctx.session.synthetic({ sessionID: sid, text }); }
      catch { await ctx.session.synthetic({ sessionID: sid, parts: [{ type: "text", text }] }); }
    };
    await ctx.session.hook("prompt", guarded((ev) => c.prompt(repo, ev)));
    await ctx.session.hook("experimental.step", guarded((ev) => c.step(ev)));
    await ctx.tool.hook("execute.before", guarded((ev) => c.toolBefore(repo, ev)));
    await ctx.tool.hook("execute.after", guarded((ev) => c.toolAfter(repo, ev)));
    await ctx.session.hook("experimental.idle", guarded((ev) => c.idle(repo, ev, admit)));
    if (ctx?.event?.subscribe) {
      (async () => {
        try {
          for await (const ev of ctx.event.subscribe({ type: "session.text.ended" })) {
            const p = ev?.properties || ev?.data || ev || {};
            c.said(repo, p.sessionID || p.sessionId, textOf(p));
          }
        } catch (e) { log(`cosmos opencode plugin: event stream ended: ${e}`); }
      })();
    }
  },
};

export default cosmos;
export { cosmos as plugin };
