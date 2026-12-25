# Rules for changing this repository

These rules apply to anyone, person or agent, who changes `muse-pool`.

## Pull requests and tests

- Every change goes through a pull request, and CI must pass before merge.
- Before every pull request, run the test suite twice from the repository root: once with Python 3.9 (on macOS, `/usr/bin/python3`) and once with a newer Python (such as 3.12 or 3.14):

  ```bash
  python3 -m unittest discover -s tests -p "test_*.py" -v
  ```

- No test reads or writes outside a temporary home folder, opens a network connection, or sends an email. The mail tests use the fake in `tests/support.py`.
- Bump `version` in `.claude-plugin/plugin.json` in every pull request that changes a file outside `tests/` and `.github/`. Plugin users keep their cached copy until the version changes. Use semantic versioning: a new command, option or setting is a minor bump, a fix is a patch.

## Code compatibility

- Standard library only, Python 3.9 compatible:
  - no `match` statement;
  - no `X | Y` union type annotations;
  - no `hashlib.file_digest`;
  - no backslash inside an f-string expression;
  - match ids with `fullmatch`, never with `$` (`$` lets a trailing newline through).
- `worker/hook.sh` is bash 3.2 compatible and needs no `jq`.

## Security boundary

- `bin/muse-gate`, `muse_pool/gate.py`, `muse_pool/runs.py`, `muse_pool/paths.py`, and `muse_pool/keys.py` are the security and run-control boundary for queue workers:
  - any change to `muse_pool/gate.py`, `muse_pool/runs.py`, `muse_pool/paths.py`, or `muse_pool/keys.py` comes with a test that fails without the change;
  - `docs/security.md` stays true;
  - a refusal never names a folder of the computer;
  - the gate log never holds a file's contents.

## Documentation and hygiene

- Keep the texts true. A new verb, command, exit code, or setting updates `SKILL.md`, the relevant file in `docs/`, and `worker/how-to-work.md` or `worker/charter.md` (where it applies) in the same pull request. `tests/test_docs.py` checks that each verb, command, option, setting, limit, and exit code is named.
- Put nothing personal in any file: no home folder path, personal name, personal email address, tailnet address, host-key fingerprint, issue key, or thread id. The only email addresses allowed are `example.com` addresses and `you@` placeholders (such as `you@gmail.com` and `you@muse.ai`). `tests/test_docs.py` scans every file. To have it also look for your own private words, put one regular expression a line in a file named `denylist.private.txt` in the `tests/` folder, which git ignores.
- Use made-up values in samples and tests: no real output of a Muse account, no real task id, no real time zone or date of your own use.
- Cite a section number of Muse's terms only after checking its text against Muse's current terms.
