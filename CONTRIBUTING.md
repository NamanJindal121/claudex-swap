# Contributing to claudex-swap

Bug reports, ideas, documentation fixes and code are welcome.

## Ways to help

- **Report a bug.** Use the bug report form in this repository. It asks for the few things needed to reproduce the problem and tells you what to redact.
- **Report a security problem.** Do it privately; [SECURITY.md](SECURITY.md) says how.
- **Suggest something.** Use the feature request form in this repository.
- **Improve the documentation.** Typos, unclear sentences and missing examples are all worth a pull request.
- **Send code.** The rest of this page is about that.

## Before you write code

For a bug fix, a test or a documentation fix, go ahead and open a pull request.

For a new feature, a new flag or a change to how something is meant to behave, please open an issue first. A short conversation up front saves you from building something that turns out not to fit, and I can usually point you at the right place in the code.

## Setting up

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). It installs the right Python for you.

```bash
# From the root of your claudex-swap checkout:
uv sync
uv run cswap help
```

`uv run cswap ...` runs the code in your checkout, not an installed copy. To work on the macOS menu bar, use `uv sync --extra menubar`.

## Trying your change

The copy in your checkout works on your real accounts, so save a copy of them before you experiment. Keep the file outside the checkout: it holds your logins in plain text.

```bash
cswap export ~/cswap-backup.cswap --full
```

Treat it as a safety net, not an undo button. Login tokens rotate, so an older export can hold a token that no longer works. If an account goes missing, `cswap import ~/cswap-backup.cswap` puts it back and leaves working accounts alone. If an account ends up needing a fresh login, [Refresh expired tokens](README.md#refresh-expired-tokens) in the README says how.

A few things that help when something misbehaves:

- Add `--debug` to a command to see debug logging, for example `uv run cswap list --debug`.
- The log file is `claude-swap.log` in the data directory (its location per platform is in the [README](README.md#data-locations)).
- For VS Code, `.vscode/launch.json` has debugger configurations ready, including one that asks for the arguments.

## Tests

```bash
uv run pytest                                        # everything, in parallel
uv run pytest tests/test_usage_store.py              # one file
uv run pytest tests/test_usage_store.py -n 0 --pdb   # no parallelism, stop in the debugger on a failure
```

The tests never touch your real accounts: they run in a temporary home with a fake Keychain.

A bug fix should come with a test that fails without it. CI runs on Linux and Windows, and on macOS when a change touches the code only a Mac can test; if you could only try one of them, say so in the pull request and that is fine.

If your change is visible on screen, retake the README's screenshots with `uv run python scripts/screenshots.py`. It runs on Linux and needs Chrome or Chromium; the accounts in the pictures are examples, never yours.

There is no formatter or linter to run. Match the code around your change.

## Finding your way around

[docs/architecture.md](docs/architecture.md) says which module owns what and how the main flows run. If you work with a coding agent, [AGENTS.md](AGENTS.md) holds the short rules for it.

## Opening a pull request

Using AI tools is welcome. What matters is that a person stands behind the change:

- Keep a pull request to one problem, together with its tests and documentation. Send unrelated fixes separately; focused pull requests are easier to review.
- Read your whole diff before you ask for review, and be ready to explain it.
- Say what you tested and how, and what you could not test.
- Keep README additions to a line or two. Detail belongs in `docs/`.

## What happens next

Reviews can take me a while. I may ask for changes, or merge and tidy something up in a follow-up commit. Neither is a judgement of your work. If a pull request has been quiet for a while, a ping is welcome.

## Merging, for maintainers

Pull requests are squash-merged. Each one becomes a single commit on `main`, titled like `fix: wait for a lock that Windows is still removing (#22)`: a [Conventional Commit](https://www.conventionalcommits.org) with the pull request's number, and no list of the branch's commits.

Start every branch from `main`, not from another open pull request. Once that one is squashed, a branch built on it conflicts with itself.

### Changes from upstream

claudex-swap builds on [realiti4/claude-swap](https://github.com/realiti4/claude-swap), which releases every few days. Take in its newest release about once a week, or earlier for an urgent fix:

```bash
git fetch origin
git switch -c chore/upstream-v1.2.3 origin/main
git fetch --no-tags https://github.com/realiti4/claude-swap refs/tags/v1.2.3
git merge FETCH_HEAD
```

- **Merge that pull request with a merge commit.** It is the one exception. After a squash or a rebase, Git forgets which upstream changes are already here, and the next merge conflicts with them again.
- **The macOS tests must run on it.** If they didn't start by themselves, start them: Actions → macOS → Run workflow, on that branch.
- **Never push upstream's tags here.** Their versions would mix with ours. `--no-tags` keeps them out of your checkout too.
- **Keep Codex code in `src/claude_swap/codex/`** where you can. The less we change in upstream's files, the fewer conflicts.

## Stuck?

Open a discussion, or a draft pull request with a question in it. Asking early is always fine.
