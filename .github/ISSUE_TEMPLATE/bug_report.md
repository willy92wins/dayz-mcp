---
name: Bug report
about: Report a reproducible DayZ-MCP problem
title: "[Bug] "
labels: bug
assignees: ""
---

> **Before you paste anything:** a tool call can carry a lease token as an argument (`lease_token`); a tool answer, the `doctor` output and the log lines can carry folder names of your PC and, with them, your Windows user name (a `dayz_test_run` answer carries them in `artifacts_paths`, a `logs_since` answer in `files[].path` and `marker`), and answers can carry Steam IDs (the `uid` of a player). Read what you paste and cover those names and values. Never paste API keys, lease tokens or Steam IDs.

## Summary

Describe the problem and its impact.

## Reproduction steps

1.
2.
3.

## Expected result

What did you expect to happen?

## Actual result

What happened instead? Include the exact error text.

## The call and its answer

The tool that was called, with its arguments, and the whole answer (the complete JSON):

```text

```

## Doctor output

Before you paste doctor output: it carries folder names of your PC and, with them, your Windows user name (the fields `path`, `manifest_path`, `pack_dir`, `renewal_policy.path`, `remedy` and `command`, among others). Read it and cover those names. Never paste API keys, lease tokens or Steam IDs.

Paste the complete output. From the venv's `Scripts` folder, for an installation from the release wheel:

```powershell
.\dayz-mcp.exe doctor --daemon-policy normal --json
```

From a clone, in the repository root:

```powershell
.\tools\.venv-mcp\Scripts\python.exe -m dayz_mcp.doctor --daemon-policy normal --json
```

If you installed with `--instance <token>` or with `--item "<folder>"`, add the same option: without it, doctor looks at the default installation, or for the Workshop subscription.

```text

```

## Environment

- DayZ-MCP version (`version` in the answer of `setup --json`; `VERSION.json` of the installed package):
- Installed how: Steam Workshop / addon zip with the release wheel / clone
- MCP client: Claude Code / Codex / another (say which)
- DayZ version:

## Relevant logs

Paste only the log lines needed to reproduce or diagnose the problem, with the same care as above: cover folder names and the Windows user name, and never paste API keys, lease tokens or Steam IDs.
