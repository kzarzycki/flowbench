---
name: handoff
description: Write the current conversation into a handoff document for a fresh agent to pick up, in another session, harness or directory.
argument-hint: "What will the next session be used for?"
disable-model-invocation: true
---

Write a handoff document that lets a fresh agent continue the work, and save it in the OS temporary directory (`$TMPDIR`, else `/tmp`; `%TEMP%` on Windows), not the workspace.

- Open it with the date and time you wrote it, and tell the next agent that every claim was true then but may have moved on, so it checks any state (branches, PRs, issues) before acting on it.
- Treat any arguments as what the next session will focus on, and tailor the document to it.
- Include a "Suggested skills" section naming the skills the next agent should load.
- Point to specs, plans, ADRs, issues, commits and diffs by path or URL instead of copying them.
- Redact secrets and personal data.
