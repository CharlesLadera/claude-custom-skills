# Statusline

Custom Claude Code status line showing model, effort level, context window usage, cache read/write tokens, rate limits, working / engaged / away time, git branch, cost, and the session's name and ID. It wraps onto more lines when the terminal is too narrow.

## What it shows

`🟢 Claude Sonnet 4.6 ● high  |  🧠 Context ●●○○○○ 32% (45,123 tokens)  |  📖 Read 44K (Σ 1.8M)  ✍ Write 1K (Σ 108K)  |  Daily ●○○○○○ 12% → 4h23m  |  Weekly ○○○○○○ 5% → 6d2h  |  ⚙ 9m  👤 3m  💤 2m  |  🌿 main  |  💰 $0.042  |  📨 my-app-d8 (id 1a2b3c4d)`

On an 80-column terminal the same segments wrap:

```
🟢 Claude Sonnet 4.6 ● high  |  🧠 Context ●●○○○○ 32% (45,123 tokens)
📖 Read 44K (Σ 1.8M)  ✍ Write 1K (Σ 108K)  |  Daily ●○○○○○ 12% → 4h23m
Weekly ○○○○○○ 5% → 6d2h  |  ⚙ 9m  👤 3m  💤 2m  |  🌿 main  |  💰 $0.042
📨 my-app-d8 (id 1a2b3c4d)
```

- **Health indicator**: 🟢 / 🟡 / 🔴 based on worst pressure across context + rate limits
- **Model + effort**: current model and effort level setting
- **Context bar**: visual fill bar + percentage + token count
- **Cache tokens**: cache read and cache write tokens of the last request, with session totals (Σ) summed from the transcript. Each refresh scans only what was appended since the last one; totals are kept in `$TMPDIR/claude_tokens_<session_id>`. The first refresh of a resumed long session scans the whole transcript once (~3s for 50MB). Subagent requests are not counted
- **Rate limits**: daily (5-hour) and weekly usage with countdown to reset
- **Time split**: session time in three buckets, from transcript timestamps. ⚙ Claude working: prompt (human or peer) to turn end (`turn_duration` line or interrupt); an in-turn gap over 15 min counts as away. 👤 you engaged: first 5 min of each wait between turns. 💤 away: the rest of each wait. The wait in progress is counted at the next transcript line. Scanned incrementally like the token totals; state in `$TMPDIR/claude_time_<session_id>`. Needs `jq` (tool results carry nested `timestamp` keys, so a regex is not safe)
- **Git branch**: current branch name
- **Cost**: session cost in USD (`cost.total_cost_usd`, estimated at list price)
- **Session name** (📨): the name other sessions message this one by (`SendMessage`, `ListAgents`). It is read from Claude Code's live-session registry, `~/.claude/sessions/<pid>.json` (`sessionId` → `name`), so it follows `/rename`. Give a peer this name, never the ID: the ID is not an address, and sending to it fails with "No agent named '<id>' is reachable". Hidden when the registry has no entry for the session. Only letters, digits, `._ -` are shown, capped at 40 characters
- **Session ID**: first 8 characters, in parentheses after the name (`(id 1a2b3c4d)`), or after 🆔 when the session has no name. It finds the transcript, `ls ~/.claude/projects/*/<first 8>*.jsonl`, and the registry entry, `grep -l <first 8> ~/.claude/sessions/*.json`. The name's two-character suffix is not taken from the ID, so never match a session by suffix: resolve an ID to its name through the registry before sending a message.
- **Wrapping**: segments are packed greedily into lines no wider than the terminal (`COLUMNS`, which Claude Code passes; falls back to `tput cols`, then 100), with 2 columns spare. Width ignores ANSI colors and counts emoji as 2 columns. Needs `perl` (preinstalled on macOS)

## Setup on a new device

### 1. Copy the script

```sh
cp statusline-command.sh ~/.claude/statusline-command.sh
chmod +x ~/.claude/statusline-command.sh
```

### 2. Add to `~/.claude/settings.json`

Open `~/.claude/settings.json` and add (or update) the `statusLine` key:

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash /Users/YOUR_USERNAME/.claude/statusline-command.sh"
  }
}
```

Replace `YOUR_USERNAME` with your actual macOS username (run `whoami` to check).

### 3. Verify

Restart Claude Code. The status line should appear at the bottom of the interface.
