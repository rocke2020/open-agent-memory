# Shared memory lookup for Codex and Claude Code

## Overview

Use `oam-cross-memory` to ask one coding agent about a decision or experiment the other saved. Both agents keep their own native memory. Codex searches Claude Code’s notes, and Claude Code searches Codex summaries. The helper sends one query with OAM’s configured retrieval budget. It shows every verified hit in server order. A ranked search can omit newer notes.

## 1. Link the skill

Use a trusted checkout on macOS or Linux with Python 3.10 or later for setup. The installed launcher uses the host’s `python3` and also works with macOS Python 3.9. The helper uses the Python standard library and a standalone OAM service on loopback. Run these commands from the repository root.

```sh
setup="$PWD/skills/oam-cross-memory/configure.py"
python3 -I -B "$setup" install
```

This links `~/.codex/skills/oam-cross-memory` and `~/.claude/skills/oam-cross-memory` to this directory. The installer honors `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. It leaves existing unrelated files and directories untouched. Both hosts run code from this checkout, so changing branches or moving it affects both. Installation alone grants no access to notes.

## 2. Choose what to share

Start a [standalone OAM service](../../deploy/docker/README.md) with trusted embedding settings. The default port is 17333. Use `--port` to change it. OAM manages indexing retries. Preview a global selection locally.

```sh
python3 -I -B "$setup" select --global
```

Global sharing includes current and future Claude Code Markdown files under `projects/*/memory/` and Codex thread summaries under `memories/rollout_summaries/` and `memories_v2/rollout_summaries/`. It works outside Git. To share fewer notes, run `select` in a Git checkout with named files instead of `--global`. For example, use `--claude decisions.md --codex memories/example.md`. Run `select --help` for the options.

New global selections use `<prefix>-claude` and `<prefix>-codex`. The prefix is the first 16 hexadecimal digits of a SHA-256 hash of the two resolved home paths. The suffix names the author. Projects and providers can change without affecting these IDs. Installing the skill preserves the saved selection. If a new preview shows different IDs, plan for new personal keys on a keyed service and reindexing on first use. Approving a selection leaves earlier collections in place.

1. Review the files and destinations. A preview shows at most 600 characters per note. A lookup can submit the full notes to OAM as Light Evidence Resources and send returned evidence to the receiving model provider. Verify all retrieval destinations before a keyed preview, which uses the supplied keys to check collection access. Exclude sensitive material before enabling sharing.
2. On a keyed standalone service, use the preview’s two `selection.users` IDs to [issue separate personal keys](../../docs/authentication.md#3-connect-an-agent-or-application). Save each in its own owner-only file outside the checkout and the note folders. Repeat the preview with `--from-claude-key-file /absolute/path/to/claude-notes.key --from-codex-key-file /absolute/path/to/codex-notes.key`. The names refer to the author. Keep the root key out of the skill. A keyless service offers no server-side isolation. Both tools run under the same OS account and can access files readable by that account.
3. Repeat the preview command with the same arguments and append `--approve` followed by the displayed value. Each approval replaces the previous selection. State and receipts live in `~/.local/share/oam-cross-memory/`.

During lookup and citation opening, the helper checks the selected loopback port, authentication mode and [text retrieval routes](../../docs/api.md) before sending a key or note. Profile settings, indexing recipe changes and provider key rotation leave route approval intact. Changing the endpoint, protocol or model for embeddings, reranking or an active page decision route requires fresh approval. With page embeddings and page decisions enabled, Normal recall can send the query and a short note to the decision provider. The fingerprint detects configuration changes on a trusted local service. It does not authenticate the process listening on that port.

Older servers lack the route fingerprint and still require the approved configuration and index generation to match. When moving from a legacy selection to a server that reports the new fingerprint, verify all retrieval destinations and renew once using the same preview and approval steps above. Confirm that the selected notes, collections and key files are unchanged. If the helper reports `service configuration changed, renew selection`, check those details again before approving.

## 3. Use the skill

Ask explicitly what the other agent found, or continue a handoff with a concrete gap. For example, “Our importer benchmark contradicted the old worker count. What did the other session measure?” The host checks native memory and current evidence first. It can prepend a known project and topic to an ambiguous question. Skip routine work, bare continuations, resolved questions, restricted sources or synchronization, and messages containing secrets or credentials, even examples. Reuse evidence across follow-ups.

The model decides when to invoke the skill. For more consistent discovery, name `oam-cross-memory` in both hosts’ global instructions with the same trigger. No hook loads the archive at startup. An initial lookup may report pending indexing. When the worker finishes, repeating the question reuses unchanged notes.

For a manual check use the installed host path. The launcher uses that path to identify the caller. Calling the repository’s `run` directly cannot identify a host.

```sh
"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/oam-cross-memory/run" lookup 'What did Codex find?'
"${CODEX_HOME:-$HOME/.codex}/skills/oam-cross-memory/run" lookup 'What did Claude Code try?'
```

### Reading a result

A long ranked passage gets a verbatim preview of 600 Unicode characters. The helper looks for the region with the most distinct query terms, or starts at the beginning if none match. The marker `excerpt 150:750/2300` means characters 150 through 749 of a 2,300-character passage, counting from zero. This is a display choice. It leaves the retrieval budget and all later hits intact. Short passages and exact latest-note results appear in full. The host can still truncate a large tool result.

Use `open HANDLE` through the same host to verify a citation and read the entire approved note. For example, if an excerpt mentions an earlier benchmark, check the full note for corrections before acting on it. One open covers all hits from that revision of the file and requires no additional recall. A changed or revoked source cannot be opened with the old handle. When OAM is offline, `direct FILE` reads a currently approved note locally. Use a unique filename or the exact absolute path from the selection when several notes share a name.

### Latest project note

In Claude Code, use `lookup --latest PROJECT` when you want the most recently updated Codex note for one approved project. Continue using ordinary `lookup` for a decision, incident or other topic. The host chooses the intent and sends the original question once.

```sh
"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/oam-cross-memory/run" lookup --latest 'open-agent-memory' <<'END_OAM_QUESTION'
what's the recent codex memory on open-agent-memory
END_OAM_QUESTION
```

Use the exact absolute directory or a unique basename. Global sharing uses the summary’s native `cwd`. A checkout selection uses the approved Git main directory. Ambiguous or unknown projects stop the lookup. The service must advertise `features.resource_update_order` before the helper can sync this project. The helper adds a shared `series:` label derived from the full directory’s SHA-256 hash. Adding a label preserves the per-note label, other existing labels and the indexed revision.

OAM returns the newest eligible note first. The helper checks the leading timestamp against the approved summaries and verifies citations before displaying passages. It reports omitted older notes. Pending indexing, undated notes, incomplete coverage or a first passage too large for the context budget prevent a latest result. Claude Code notes have no trusted update time for this lookup.

### Indexing and updates

The helper sends a Codex summary’s timezone-aware `updated_at` header as `source_updated_at` in UTC. Missing, duplicate or invalid dates stay unknown. It never uses a file’s modification time or guesses from the note body. Claude Code notes are unchanged.

On upgrade, the helper checks the Resource metadata of dated Codex summaries. It replaces an otherwise unchanged revision only when the stored timestamp is missing. An interrupted older submission keeps its original payload and key, so the following lookup may finish the date repair. This one-time repair preserves the text and source ID, can incur indexing costs and invalidates earlier citation handles for those revisions. A new lookup supplies fresh handles. A conflicting stored date requires reconciliation.

The first lookup from each host indexes the other host’s notes on demand. In Memory Inspector, open **Library** in the collection named for the author. Light Resources appear there. The **Original evidence** and **Memories** views can remain empty.

### Removing a note

Deleting a Claude Code note removes its OAM Resource on the next Codex lookup. The reverse applies to Codex summaries when Claude Code looks them up. For example, if Claude Code deletes a topic and edits its `MEMORY.md` index, the next Codex lookup removes the topic and updates the shared index. No background process watches the folders. Neither `open` nor `direct` runs a sync.

Keep each collection dedicated to the skill. Before requesting [Resource deletion](../../docs/api.md), the helper checks the approved folder, missing file, local receipt and current OAM revision. OAM immediately excludes all revisions and schedules cleanup. The helper records cleanup operation IDs in `events.jsonl`. Restoring a file creates a new Resource. The helper never deletes native files.

An unavailable folder, invalid file or narrower selection does not count as deletion. A Codex thread stays shared while another approved copy exists. If the helper cannot verify that all known copies are gone, it keeps the Resource. An ordinary lookup reports conflicting revisions and continues syncing unrelated notes. A successful `--latest` lookup syncs only its selected project. Use ordinary lookup if the last note in a project was removed. Older receipts acquire file locations on the next refresh. When a file is already gone, the helper can identify an older Claude note by its checked path or a named summary by its approved key. It leaves an older thread with no verifiable mapping in place.

To stop both hosts, run `python3 -I -B "$setup" disable`. This stops synchronization and keeps existing Resources in OAM.
