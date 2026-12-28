# OpenCode

`cosmos connect opencode` wires a repository for OpenCode (plugin API 2.6, `@opencode/cli`). It is not part of
`cosmos init` or `cosmos connect all`, because it adds an `opencode.json` and a plugin file that a repository without
OpenCode does not need.

It writes:

- `.opencode/plugins/cosmos.js`: the cosmos plugin (OpenCode loads the plugins in that folder by itself). Its source
  ships inside cosmos (`cosmos/assets/opencode-plugin.js`), so `cosmos connect opencode` after an upgrade rewrites it.
- `opencode.json → mcp.servers.cosmos`: the cosmos tools (`cosmos_recall`, `cosmos_remember`, `cosmos_flare` …). The
  rest of the file is kept.
- `AGENTS.md`: the Charter, the ledger pointer and the slash commands, as for every agent.

## How it works

OpenCode keeps its sessions in a database (`opencode.db`), not in files cosmos can read. The plugin therefore writes
each session as a transcript in the format cosmos already reads, `.cosmos/state/opencode/<session>.jsonl`, and hands
every event to the repository's own committed cosmos (`.cosmos/cosmosw hook`) in the shape it already handles. The
repository's version, rules and gates apply, exactly as under Claude Code.

| OpenCode hook | cosmos | what happens |
|---|---|---|
| `session` `prompt` | SessionStart (first prompt), UserPromptSubmit | the briefing and the facts for the prompt; refused when the repository enforces its checks and they fail |
| `session` `experimental.step` | | the context cosmos returned is added to the step as a message |
| `tool` `execute.before` | PreToolUse | a command the repository's policy refuses fails that tool call with the reason; an edit gets what the team knows about its file |
| `tool` `execute.after` | | the edit or command is written to the transcript |
| `session` `experimental.idle` | Stop | the Gate; when it holds, its checklist is admitted so the agent goes on, at most once per prompt |
| event `session.text.ended` | | the agent's reply is written to the transcript (the Gate reads its `file:line` references) |

Each stop also leaves `.cosmos/state/opencode/<session>.gate.json` (`held`, the checklist), so a headless run can fail
when the Gate held. `cosmos gate --transcript .cosmos/state/opencode/<session>.jsonl` re-runs the Gate on a session.

An error inside the plugin is logged in `.cosmos/state/hook.log` and the session goes on; only cosmos's own refusals
(enforce mode, the command policy) fail a prompt or a tool call.

## Headless runs

`opencode run --format json` prints one JSON object per line (`step_start`, `tool_use` with `part.tool` and
`part.state`, `text`, `step_finish` with cost and tokens, each with `sessionID`). Save it, and cosmos reads it like a
session:

```bash
opencode run --format json "…" > run.jsonl
python3 .cosmos/cosmosw gate --opencode-stream run.jsonl --prompt "…"     # exit 2 and the checklist when the Gate holds
python3 .cosmos/cosmosw capture --opencode-stream run.jsonl --prompt "…"  # the run into the journal and the ledger
```

The stream does not carry the prompt, so pass it with `--prompt` (the Gate reads the turn from it). When the plugin
already recorded the session, both use its transcript and the stream adds nothing, so a run is never counted twice.
The Gate's result is also written to `.cosmos/state/opencode/<session>.gate.json`. This path needs no plugin, so it
works on any OpenCode build that prints the stream.

## Containers and one-off runs

Set `COSMOS_NO_BACKGROUND=1` in the run's environment: cosmos then starts no watcher, no dream, no auto-commit, no
upgrade and no refresh of the vendored copy inside the run. Capture still happens through the transcript; a dream runs
later on a machine that keeps the repository. `COSMOS_PYTHON` names the Python the plugin starts (`python3` by
default). The model is off unless the repository's config turns it on.

## Not verified yet

That OpenCode 2.6 loads `.opencode/plugins/` by itself comes from its plugin docs; if a build does not, list the file
in the run's config. `experimental.step`, `experimental.idle` and the call that admits the Gate's checklist
(`session.synthetic`) are experimental in OpenCode 2.6. The plugin is tested against the 2.6 hook shapes and a real cosmos, not yet inside a
running OpenCode session. If the checklist cannot be admitted, the Gate's result is still in the `.gate.json` file.
