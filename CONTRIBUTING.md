# Contributing

Pull requests and setup reports are welcome.

## Help we want

- **Testing other setups.** `muse-pool` is tested with Claude Code on macOS, with Gmail and one Muse account. If you try it with Codex, Gemini CLI or another agent, with another mail provider, with several Muse accounts, or on Linux or WSL, open a [setup report](https://github.com/joffreeai/muse-pool/issues/new?template=setup-report.md) with what worked and what broke.
- **Fixes and defaults** for other mail providers, password managers and operating systems.
- **Documentation improvements** that keep setup short and clear.

## Running the tests

From the repository root:

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
```

The tests use a temporary home folder and touch none of your real files. None opens a network connection or sends an email: mail servers are faked in `tests/support.py`.

## Before you open a pull request

Read [AGENTS.md](AGENTS.md) for the coding, security and documentation rules. Run the test suite on Python 3.9 and on a newer Python (such as 3.12) before opening a pull request, and bump the plugin's version when the pull request changes what users install.
