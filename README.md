# precommit-critic

Review a staged git diff before you commit. Deterministic rules always run. A
local model adds a second pass when Ollama is available. The diff never leaves
your machine.

A commit is the last cheap moment to catch a debug print, a key, or a TODO.
This tool reads the staged diff, runs eight rules on the added lines, and stops
the commit when you ask it to. A local model can add notes about logic, but the
rules work alone.

## Contents

- [The problem](#the-problem)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Rules](#rules)
- [Examples](#examples)
- [The model pass](#the-model-pass)
- [Options](#options)
- [How it works](#how-it-works)
- [Limits](#limits)
- [Troubleshooting](#troubleshooting)
- [Tests](#tests)
- [Project layout](#project-layout)
- [Licence](#licence)
- [Credits](#credits)

## The problem

A pre-commit hook usually checks formatting. It does not read the code. A
reviewer reads the code, but a week later, and not for a one-line fix.

This tool reads the diff at commit time. It finds the mistakes that are easy to
miss and cheap to fix: a `print()` left in, a hardcoded password, a merge
marker, a test file with no new test.

## Requirements

- Python 3.9 or newer. No packages to install.
- `git`.
- Optional: [Ollama](https://ollama.com) with a model, for the second pass.

## Install

**1. Install the command, then the hook:**

```sh
pipx install git+https://github.com/Quantico-code/precommit-critic
cd ~/your-project
precommit-critic install
```

**2. No pipx? Clone it and call the script by path:**

```sh
git clone https://github.com/Quantico-code/precommit-critic ~/tools/precommit-critic
cd ~/your-project
python3 ~/tools/precommit-critic/precommit_critic.py install
```

**3. Run it by hand, with no hook:**

```sh
python3 precommit_critic.py --staged
```

## Quick start

Install it once, then turn it on inside the repo you work in:

```sh
pipx install git+https://github.com/Quantico-code/precommit-critic
cd ~/your-project
precommit-critic install
```

Then commit as usual. The hook runs on every commit:

```sh
git add -A
git commit -m "try it"
```

```
precommit-critic: 2 file(s), 14 added line(s)
CRIT001 src/app.py:5  debug leftover: print()
    print("loading", path)
CRIT003 src/app.py:6  possible secret: hardcoded password
    password = "hunter2prod"
CRIT004 src/app.py:11  added TODO
    # TODO: add backoff
CRIT008 tests/test_app.py:4  test file changed but no test function was added

4 rule finding(s), 0 model note(s)
```

That output is real. Run it yourself on the sample diff, from the tool folder:

```sh
python3 precommit_critic.py --diff-file examples/sample.diff --rules-only
```

The hook calls `python3`. If your project needs a different interpreter, edit
the three-line hook in `.git/hooks/pre-commit`.

## Rules

| Rule | What it catches |
|---|---|
| CRIT001 | `console.log`, `print()`, `pdb.set_trace`, `breakpoint()`, `debugger;`, `fmt.Println` |
| CRIT002 | Merge conflict markers |
| CRIT003 | AWS keys, `sk-` keys, GitHub tokens, private keys, hardcoded passwords, high-entropy strings |
| CRIT004 | New `TODO`, `FIXME`, `XXX` |
| CRIT005 | A file that adds more than 500 lines |
| CRIT006 | An added line longer than 200 characters |
| CRIT007 | Trailing whitespace, or tabs mixed with spaces, in `.py` files |
| CRIT008 | A test file changed with no new test function |

Rules are heuristics. CRIT001 flags `print()` on purpose, so a CLI tool will
trip it. Turn a rule off by editing `run_rules()`.

## Examples

**Review the staged diff, rules only:**

```sh
precommit-critic --staged --rules-only
```

**Review everything since a branch point:**

```sh
precommit-critic --range main
```

**Review a range of commits:**

```sh
precommit-critic --range v1.0..v1.1
```

**Review a saved diff, in CI:**

```sh
precommit-critic --diff-file changes.diff --rules-only --json
```

**Stop the commit when there is a finding:**

```sh
precommit-critic --staged --block
```

**Remove the hook:**

```sh
precommit-critic uninstall
```

**Replace a hook you already have:**

```sh
precommit-critic install --force
```

Without `--force`, the tool refuses to overwrite a hook that is not its own.

## The model pass

If Ollama answers on `127.0.0.1:11434`, the tool sends each file's added lines
to it in chunks of 6000 bytes. The prompt asks for real problems only: bugs,
wrong logic, missing error handling, unsafe input, resource leaks. Style and
naming are excluded.

The model must answer as `path:line: problem`. Any line that does not cite a
line number from the chunk is dropped. This keeps the model from inventing
findings about code it did not see.

```sh
ollama pull qwen3:4b
```

Without Ollama the tool prints one note and runs the rules only. It never
crashes and never waits on the network for more than two seconds. If the model
is installed but slow, the pass stops at the budget and says how many chunks it
skipped. A cold model load is the usual cause; the next run is faster.

## Options

```
precommit-critic [run] [--staged | --range REV] [--diff-file PATH]
                       [--rules-only] [--block] [--max-bytes N]
                       [--timeout SEC] [--budget SEC]
                       [--model NAME] [--host URL] [--json] [--quiet]
precommit-critic install [--force]
precommit-critic uninstall
```

| Flag | Default | Meaning |
|---|---|---|
| `--staged` | on | review staged changes |
| `--range REV` | — | review changes since `REV`, or between `A..B` |
| `--diff-file PATH` | — | review a saved diff |
| `--rules-only` | off | skip the model pass |
| `--block` | off | exit 1 when anything is found |
| `--max-bytes N` | `6000` | model chunk size |
| `--timeout N` | `60` | seconds for one model answer |
| `--budget N` | `90` | seconds for the whole model pass |
| `--model NAME` | `qwen3:4b` | Ollama model |
| `--host URL` | `http://127.0.0.1:11434` | Ollama host |
| `--json` | off | machine-readable output |
| `--quiet` | off | summary line only |

The installed hook uses `--timeout 20 --budget 25`, so a commit never waits
long.

## How it works

1. `git diff --staged` (or `--range`, or a saved file) gives a unified diff.
2. `parse_diff()` walks the diff and tracks the old and new line numbers from
   each hunk header. It does not use a regex over the whole text, so a removed
   line that starts with `---` is not mistaken for a file header.
3. Each rule reads only the added lines of a file and returns findings with a
   path and a line number.
4. The model pass chunks the same added lines, calls Ollama once per chunk, and
   filters the answer against the line numbers it sent.
5. The hook is a three-line shell script with a marker comment, so `uninstall`
   can tell its own hook from yours.

Binary files, lock files, minified files and vendored folders are skipped.

## Limits

- The rules are pattern matches. They can miss real problems and they can be
  noisy. CRIT003 can flag a random string that is not a secret.
- The model can be wrong. It sees only the added lines, not the whole file.
  Treat its notes as a second opinion, not a gate.
- Only text diffs are reviewed. Images, PDFs and other binary files are skipped.
- Removed code is not reviewed. A commit that only deletes lines gets no
  findings.
- The hook runs `python3`. A project with a different interpreter needs an edit.

## Troubleshooting

**The hook does not run.** Check that `.git/hooks/pre-commit` exists and is
executable. Run `precommit-critic install` again.

**`hook already exists`** — the repo has its own hook. Merge the two by hand, or
use `--force` to replace it.

**The commit is slow.** The model pass has a budget. Lower it with
`--budget 10`, or install with `--rules-only` in the hook.

**`Ollama is not running`** — the rules still run. That is normal.

**Too many findings on a CLI tool.** CRIT001 flags `print()` on purpose. Edit
`run_rules()` to drop the rule for that repo.

**A finding points at the wrong line.** The diff parser tracks hunk headers. A
diff edited by hand can confuse it. Use the real `git diff` output.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

42 tests. No network access is needed.

## Project layout

```
precommit-critic/
  precommit_critic.py     the whole tool
  examples/sample.diff    a diff with known findings
  tests/test_precommit_critic.py
  README.md
  LICENSE
  pyproject.toml
```

## Licence

The No-Selling Licence v1.0. Copyright (c) 2026 Quanti. Founded by Lucas Owen.
Free to use, not free to sell. See `LICENSE`.
Commercial use needs a written licence and the credit terms in section 4.

## Credits

- `git` for the diff. No library.
- [Ollama](https://ollama.com) (MIT) for the optional model pass. Any model
  that follows the `/api/generate` format works.

No other dependencies. Python 3.9 or newer, standard library only. This tool is
not affiliated with Ollama.
