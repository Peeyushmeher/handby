# Agents

Handby is agent-agnostic. The relay hands each thing you say to an **adapter**, which passes it to the coding
agent you chose. The agent does the work on your PC and answers.

> **Status.** The adapters and presets are shipped with unit tests, and the relay uses the configured adapter
> (`headless` by default, `herdr` if you choose it).

Labels: **verified** = run on the developer's Windows PC. **experimental** / **inferred** = the flags come from
the vendor's docs or memory and have not been run here.

## Adapters

| Adapter | How your words reach the agent | Use it when |
|---|---|---|
| `headless` (default) | one non-interactive agent run per utterance, with the text on **stdin**, resuming the same session each time so context carries over. Runs are strictly one at a time; anything you say during a run queues and goes next, in order | almost always |
| `herdr` | types the text into an agent running in a herdr-core (`hc`) terminal with `hc send` | you already run your agent in `hc`, or you use the boss kit |

Utterance text is never put on a command line and never goes through a shell, so `&`, `%`, `"`, newlines or
non-ASCII reach the agent verbatim (verified by `tests/test_agents.py::test_headless_stdin_verbatim`, which uses a
`.cmd` shim that would create a marker file if `&` were executed).

## Presets

The authoritative list is `relay/agent_presets.json`. Each preset has the command for the first turn (`first`),
for later turns (`next`), whether the text goes on stdin, whether the reply is captured (R2, below), and the
instruction file the agent reads.

| Preset | First turn / later turns | Rules file | Reply path (default) | Status |
|---|---|---|---|---|
| `claude` | `claude -p --dangerously-skip-permissions --session-id {session} ...` / `claude -p --dangerously-skip-permissions --resume {session} ...` (full access, like every agent Handby runs) | `CLAUDE.md` | R1 | **verified**: Claude Code 2.1.329 reads the prompt from stdin (`echo ... \| claude -p` answered) |
| `codex` | `codex exec --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check -` / `codex exec resume --last --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check -` | `AGENTS.md` | R1 in the shipped preset; may move to R2 (see note) | **verified**: codex-cli 0.167.0, the second turn remembered the first; `--last` is per working folder |
| `gemini` | `gemini` / `gemini --resume latest` | `GEMINI.md` | R1 | experimental (not installed here) |
| `aider` | `aider --message-file {message_file} --yes-always --read CONVENTIONS.md` (no stdin) | `CONVENTIONS.md` | R2 | experimental |
| `opencode` | `opencode run` / `opencode run --continue` | `AGENTS.md` | R1 | experimental |
| `custom` | your command, see below | `AGENTS.md` | R2 | depends on your agent |

`{session}` is filled with a new id that is stored in `~/.handby/agent-session.json` and reused until you change
preset. `{message_file}` (aider only) is `~/.handby/agent-message.txt`.

**Codex note:** Codex's default sandbox is read-only (verified: it could not create a file in its own folder), so the preset runs it with full access, like every agent Handby runs. Setup says so. Replies are captured from its output (R2).

## How the agent answers

- **R1 (preferred): the agent runs commands.** It runs `speak --reply "<at most 2 sentences>"` to talk and
  `show "<path>" "<caption>"` to put a picture, PDF or file on your phone. It learns this from the voice rules
  that `handby init` writes into its rules file, between `<!-- handby:start -->` and `<!-- handby:end -->`
  markers. Your own text in that file is kept; re-running replaces only the marked block (verified,
  `tests/test_render.py`).
- **R2 (fallback): the relay captures the answer.** For agents that can't or won't run shell commands, the
  adapter reads the agent's final output. It speaks the first two sentences and, if there is more, sends the
  whole answer to your phone as a `.txt` file. There is no AI summarising in between.

What the agent receives:

| Starts with | Meaning |
|---|---|
| `[voice] ...` | you spoke |
| `[voice] [text] ...` | you typed or pasted text in the app (exact spelling) |
| `[voice] [image: <path>] ...` | a photo or screenshot from the phone, saved on the PC |
| `[voice] [file: <path>] ...` | a file from the phone, saved on the PC |

## Adding your own agent

Any program that reads a prompt and does the work can be used. In `~/.handby/config.json`:

```json
{
  "agent": {
    "adapter": "headless",
    "preset": "custom",
    "cmd": ["my-agent", "--prompt-stdin"],
    "cwd": "C:\\Users\\you\\agent-folder",
    "capture_reply": true
  }
}
```

- `cmd` is a list of arguments, run without a shell. It is used for every turn, so the program must keep its own
  context if you want follow-up questions to work.
- The utterance arrives on **stdin** as UTF-8.
- With `capture_reply: true` (the default for `custom`) whatever it prints to stdout is spoken (first two
  sentences) and sent to the phone in full. If your agent can run shell commands, set it to `false` and let the
  agent call `speak` / `show` itself (R1).
- If the program is not found, the relay says "Agent is offline."
- A turn may run up to 30 minutes. After that you hear "Agent is still working; I'll queue the rest." and later
  utterances wait.

## Stopping a turn

`stop()` on the headless adapter kills the running turn's whole process tree and drops queued utterances
(verified, `test_stop_kills_process_tree_and_clears_queue`). For `herdr` it sends Esc to the terminal (that this
interrupts the agent is inferred). The phone's Stop button, "stop stop stop" and the setup page's Stop trigger it.

## After a restart

With the `headless` adapter (the default) there is nothing to bring back: the session id is saved in
`~/.handby/agent-session.json` and the next thing you say carries on from it.

With the `codex` preset, `handby agent start` starts Codex (`codex --dangerously-bypass-approvals-and-sandbox`) in
the Herdr terminal `handby-agent` instead (no hook, no session file). Bringing it back after a restart is off for Codex: run `handby agent start` again.

With Herdr, run `handby agent start` once. It starts Claude Code in a Herdr terminal named `handby-agent`
in your agent folder, points the relay at it and adds a small hook to the folder's `.claude/settings.json` so
Handby always knows the current session (also after `/clear`). After a restart, a sign-out or a Herdr crash, the
relay waits for Herdr (and opens it on Windows after 30 s, or `open -a Herdr` on a Mac), then:

| Agent in that terminal | What happens |
|---|---|
| Claude Code | resumed with `claude --resume <session>`. It adds `--dangerously-skip-permissions` only if Handby started that session with it; a session you started yourself comes back without it |
| anything else (Codex, Gemini, Aider, ...) | the terminal is opened again in its folder, but the agent is not resumed (their interactive resume commands have not been tested) |

- Nothing is typed into the agent after it comes back: it waits for you.
- It happens once per Herdr start. Closing the agent yourself never makes it come back by itself.
- Nothing happens when Stop is on, when the safety helper can't be reached, or when the agent is already running.
- Nothing is started when the saved details don't check out: another folder, a changed folder, a bad session
  id, or a missing transcript. Your phone says why instead.
- When your phone next connects, it tells you what happened. Every attempt is written to the audit log.
- Turn it off with `handby recovery off`; `handby recovery status` shows it.
- It only works for the terminal `handby agent start` made, never a terminal file you pointed at by hand
  or the boss kit's.

**Status:** unit tests and a fake-Herdr end-to-end test (`tests/test_recovery*.py`) pass. No real Windows
restart has been run yet. **Mac: not verified.** `handby agent start` leaves it off on a Mac; turn it on with
`handby recovery on` to try it.

## Boss kit (optional)

`boss-kit/` sets up an orchestrating agent that starts worker agents in herdr-core terminals, in a Claude Code or a
Codex flavour. A Codex boss needs `codex -a never -s danger-full-access`, because the Codex sandbox cannot reach
the herdr pipe (verified on Windows). That mode lets the agent do anything your user can; read the security
section of the [README](../README.md) first. herdr-core publishes Windows, macOS and Linux builds (sourced:
releases.herdr.dev); the boss kit has only been run on Windows.
