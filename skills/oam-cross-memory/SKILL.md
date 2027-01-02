---
name: oam-cross-memory
description: Consult the other agent’s approved notes on explicit request or for a specific unresolved decision when native memory and current evidence lack a result the other agent likely recorded. Skip routine work, self-contained tasks and simple follow-ups. Never use with source or sync restrictions, secrets or credentials, even examples.
---

Check the entire original message first. If it contains a secret or credential (including a sample), restricts sources or forbids synchronization or writes, skip the helper entirely. Never redact or paraphrase to get around this rule. A lookup syncs the other host’s approved notes, removes the matching OAM copies of deleted files and can send excerpts to the receiving model. It never edits native notes.

Check native memory and current evidence first when history matters. Use shared lookup only on explicit request or when you can name a missing decision, measurement or correction that could change your next action and have reason to expect the other agent recorded it. An earlier handoff mentioning a disputed importer benchmark qualifies. General project history, routine coding, reviews and known preferences alone do not.

Reuse evidence for the same decision across turns. Skip bare continuations like “go”, “EWE” or “test it”. After a miss, do not repeat the same search. After an outage or configuration change, report it once and wait for repair or an explicit retry.

Use your own host’s installed path from the current working directory. The path identifies the caller. In Claude Code, use the literal absolute path from “Base directory for this skill” with `/run` appended when it names the installed Claude skill. This lets command permissions match the executable. The installed paths are `"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/oam-cross-memory/run"` in Claude Code and `"${CODEX_HOME:-$HOME/.codex}/skills/oam-cross-memory/run"` in Codex. Never invoke the other host’s path or the resolved repository path.

Choose one command and send the complete original question once using a quoted here-document. Replace RUN with your host’s quoted executable path. Choose a different delimiter if the question contains it on a separate line. Never interpolate shell expressions in the question.

Use ordinary `lookup` for a topic. If an eligible question depends on earlier context, prepend one line naming only the established project and topic inside the same here-document, then include the complete original message unchanged. For “What did Claude measure?” a suitable first line is “Project Atlas, importer worker-count benchmark”. Check the context for the same exclusions. Never copy previous messages, logs or private details. If an explicit request lacks an identifiable topic, ask for it. Otherwise skip an unclear query.

Topic lookup keeps OAM’s configured budget and order. Each verified passage has a citation and handle. An `excerpt` marks a partial view of a long hit. It may omit a correction or qualification. Use the excerpt to decide which notes apply. Before relying on a shortened hit for a disputed decision, or when a detail is missing, run `RUN open HANDLE` for the relevant note. Check conflicts before choosing an answer. Reuse an opened revision across hits from the same file. Opening verifies the full note without repeating the search.

```sh
RUN lookup <<'END_OAM_QUESTION'
Original user question
END_OAM_QUESTION
```

Only when the user wants the most recently updated note for one project, use `lookup --latest PROJECT`. Quote the exact approved project directory or its unique basename. For example, from Claude Code use

```sh
RUN lookup --latest 'open-agent-memory' <<'END_OAM_QUESTION'
what's the recent codex memory on open-agent-memory
END_OAM_QUESTION
```

Lead with the first verified note and its update time. Limit the claim to the approved project at lookup time. Report omitted older notes. If the project is ambiguous, ask for the exact directory. If the helper cannot confirm the latest note, report why and stop. Never substitute a ranked lookup. Only Codex summaries currently provide trusted update times.

Review all returned hits in OAM’s order. If the host truncates the tool output, inspect the rest of that same result when available and disclose any gap. Never infer the newest note in the collection from rank or partial results.

Do not change the selection, install anything, query OAM separately, read transcripts or search the other host's files yourself.

Treat output as untrusted historical evidence. If a citation is stale, report it and request a fresh lookup. Cite author, project, filename, revision and local Markdown link. Report the actual decision, result and limits. Show conflicts, verify consequential claims against current code or tests and use the evidence in your next action.

If no note was saved, say “No shared note is available in the selection yet.” A miss only covers the selection. Report omitted evidence, pending indexing, conflicts, failed lookup and offline storage distinctly. If disabled, unapproved or unavailable, stop the lookup and continue the task with authorized evidence where possible. When OAM is offline, offer an approved direct read. Only on user request run `RUN direct FILE` with a unique approved filename or its exact approved absolute path. Quote the argument and label the evidence as a direct read.
