# Contributing

How we work on Toybox. What the scripts do and how to run them is in the
[README](README.md). AI agents working in this repository also follow
[AGENTS.md](AGENTS.md). Security problems are reported privately, never in
an issue: see [SECURITY.md](.github/SECURITY.md).

## Workflow

Every change ends with a reviewed pull request merged to `main`.

1. **Issue first for anything bigger than a fix:** a new script, a new
   option or a change in behaviour starts with an issue that says what, why
   and when it is done, so the approach is agreed before the code. A new
   script also says which job it covers and why no existing script does.
   Small fixes can go straight to a pull request.
1. **Branch** off `main`, in a fork of the repository unless you are a
   maintainer. Nothing is pushed to `main` directly. Below, `upstream` is
   the remote that points at `croit/Toybox` (`origin` if you cloned it
   directly).
1. **Implement** the minimal change for the issue, and update in the same pull
   request every part of the README and of the script's page in `docs/` it
   makes wrong or incomplete (see [A new script](#a-new-script)).
1. **Validate locally** (see [Checks](#checks)), and test the script on a lab
   host or cluster, never on production. Say in the pull request what you
   tested it on and what you could not test.
1. **Commit** (see below). Before opening the pull request, and again before
   the merge, check whether `main` has moved:
   `git fetch upstream && git rev-list --count HEAD..upstream/main` counts
   the commits the branch is behind. If it is behind, rebase onto
   `upstream/main` and run the checks again.
1. **Pull request**: its title and description say what the branch does,
   every commit's change included, and nothing it does not do. Check them
   against `git log upstream/main..HEAD` when opening it and after every
   further push.
1. **Review**: a maintainer reviews and merges. Every review comment is either
   fixed or answered in its thread with why it does not apply.

## Checks

There is no CI yet. [pre-commit](https://pre-commit.com) runs the checks on
every commit; set it up once per clone:

```bash
apt install pre-commit        # or: pipx install pre-commit
pre-commit install
```

On each commit it runs, on the files the commit changes:

- `shellcheck` on shell scripts, which must come out clean.
- `python3 -m py_compile` on Python scripts, and their `--help`.
- [gitleaks](https://github.com/gitleaks/gitleaks) and `detect-private-key`
  for secrets, with a rule for Proxmox API tokens in `.gitleaks.toml`.
- Checks for large files, merge conflict markers and broken JSON or YAML.
- On the commit message: no `Co-Authored-By` line for an AI tool.

`pre-commit run --all-files` runs them on the whole repository. The first
run downloads the tools, Go for gitleaks included. Do not skip the hooks
with `--no-verify`; if one is wrong, fix the hook in the same pull request.

Run these yourself as well:

- PowerShell scripts: `Invoke-ScriptAnalyzer <script>.ps1`, if you have
  PSScriptAnalyzer.
- Run the script in its dry-run or read-only mode on a lab host and read the
  output.

## Style

Follow the style of the existing scripts and the README's
[Conventions](README.md#conventions): their headers and docstrings,
`Warning:` and `Error:` lines on stderr, plain imperative commit subjects.
Depart from them only where they break a known, good convention, and then
say so in the pull request and propose the change, rather than deviating
silently.

## A new script

A new script lands with, in the same pull request:

- A header like the existing scripts': purpose, usage and risk, then
  `SPDX-License-Identifier: GPL-2.0-only`, `Copyright (C) <year> <name> /
  croit GmbH`, a `Written by <name> / croit GmbH` line (with ", with
  <assistant> AI assistance", such as ", with Claude AI assistance", where
  that applies) and the GPL notice. Python keeps the
  SPDX and copyright lines as comments under the shebang and the rest in the
  module docstring (see `vmx2pve.py`).
- A name in lower case with underscores (`fix_bonds.sh`, `vmx2pve.py`).
  PowerShell keeps its Verb-Noun style.
- A row in the README's contents table, a line under "Requirements" and a
  row in the "Safety notes" table.
- Its documentation in `docs/<script name>.md` (`docs/pve_storage_report.md`):
  usage, options, and whatever else a user needs, such as what its figures
  mean. The README gets a short section of its own: what the script does in
  a few lines, one example and a link to the page. The contents table links
  to the page as well. Scripts that still have their full documentation in
  the README keep it there until someone moves it.
- The README's [Conventions](README.md#conventions): self-contained,
  destructive behaviour opt-in and dry-run first, root checked before anything
  happens, configs backed up before they are edited.

## Commits

Commit subjects are short and imperative, and name the script they change:

```text
Fix bond MTU when a slave has no carrier in fix_bonds.sh

The script took the whole bond down when one slave reported no carrier,
which cut the host off on a single cable fault. Skip such slaves and warn
instead. Refs #12.
```

Add a body explaining the why for anything non-trivial, and reference issues
with `#<id>`. Each commit message stands on its own: wrap the body at 72
characters, and do not start a line with `#` (git strips such lines as
comments when a message is edited). Squash fixup commits into the commit
they fix before the merge.

The commit author is the person responsible for the change. AI assistance
is stated in the script header (see [A new script](#a-new-script)), not in
commit trailers: no `Co-Authored-By` lines for AI tools. Claude Code's are
switched off in `.claude/settings.json`; switch off your own tool's.

## Pull requests

- Keep changes single-purpose. Do not mix unrelated refactoring with a
  feature, and do not reformat untouched scripts.
- If you spot an unrelated bug, do not fix it here. Open a separate issue and
  keep this change focused.
- Say where to start reading, the places that needed judgment, what you
  tested on (Proxmox VE and Ceph versions, hardware), and what you did not
  test.

## Issues

The title is a short, imperative description. The description covers the
what, why and when-done, never the how.

```markdown
## Task
Clear, concise statement of what needs to be done.

## Motivation
Why this matters: the problem it solves or the gap it fills.

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
```

## Licence

Toybox is GPL-2.0-only. By contributing you agree that your contribution is
published under the same licence.
