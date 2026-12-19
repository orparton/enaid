# Contributing to enaid

Copyright (C) 2026 Pronotra Entertainment. Licensed under the GNU GPLv3.

## Branching strategy

We use a simple branch model:

- `main` is the **stable release branch**. It must always build and pass tests.
  Do not commit directly to `main` (except for release and hotfix merges).
- `dev` is the **integration branch**. Completed features are merged here first.
- New work goes on **short-lived feature branches** created from `dev`:
  - `feat/<short-name>` for new features, for example `feat/chat-commands`
  - `fix/<short-name>` for bug fixes, for example `fix/relay-timeout`
- Merge back into `dev` (or `main` for a hotfix) through a **Pull Request**
  after CI passes.

## Workflow

```sh
git checkout dev
git pull
git checkout -b feat/my-feature
# ... make changes and commit ...
git push -u origin feat/my-feature
# Open a Pull Request into dev; wait for the Tests workflow to pass.
```

When `dev` is stable and tested, open a Pull Request from `dev` into `main`
and merge it to cut a release. Delete feature branches after they are merged.

## Running tests locally

Use Python 3.10 or newer and install the dependencies:

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests
```

All tests must pass before you open a Pull Request. CI runs the same command
on every push and pull request to `main` and `dev`.

## Pull Requests

Use the checklist in `.github/PULL_REQUEST_TEMPLATE.md`. Keep each PR small and
focused. Solo PRs into `main` should still fill in the summary, local test
status, and the security/relay checks.

## Security and relay changes

Changes that touch authentication, passcodes, moderation, bans, the sandbox
filter, the relay (`relay/`) or the mirrors (`mirror/`) need extra care:

- Never log or commit secret values or `.env` files.
- Validate and limit all input from the feed and relay.
- Keep relay forwards transparent: do not add credential storage.
