# Proposed global instruction for ~/.claude/CLAUDE.md

Proposed text for `~/.claude/CLAUDE.md`. Everything between the lines below is the text to paste.

---

## Signalling the Grok Bots
`grokbot-signal` (on PATH) tells the Grok Bots, the user's assistants, that this session needs attention. Use it only at these moments:
- Finished the task: `grokbot-signal done "<one-line summary>"`
- Stuck, or hit the same error twice: `grokbot-signal stuck "<what is blocking>"`
- Need an answer from the user to continue: `grokbot-signal needs-answer "<the question>"`

Run it once, just before your final message (work committed, report ready). Keep the note to one line.
Do not signal routine progress, milestones, or intermediate commits.
Signalling never replaces your normal final report; write that as usual.
If `grokbot-signal` is missing or not permitted, carry on without it and mention that in your report.

---
