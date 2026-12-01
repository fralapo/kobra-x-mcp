# Contributing

Thanks for your interest in improving kobra-x-mcp. Issues and pull requests are welcome.

## Ground rules

- **Test only with the fake printer.** Run the suite with a loopback `KOBRA_HOST`; it refuses to start otherwise:

  ```bash
  env KOBRA_HOST=127.0.0.1 .venv/bin/python -m unittest discover -s tests
  ```

  Never point the tests, or experimental code, at a real printer, and never while it is printing. Every new test
  module must import `loopback_guard` as its first import (a test enforces this).
- **Every new physical command follows the existing pattern**, with no shortcuts:
  1. a pure, validated builder for the message, with hard limits enforced in code;
  2. a plan built from a freshly read state, with the same guards (idle-only where it makes sense);
  3. `confirm=true` as a strict boolean, the confirmation step (human confirmation through elicitation in `ask`
     mode; the server owner may choose `auto` mode, which skips only that prompt), and `dry_run` support;
  4. the rebuild-and-compare recheck inside the action lock right before sending, no retries, and an outcome judged
     from the reply and, where possible, by reading the value back;
  5. an entry in `COMMAND_CHANNEL` (anything missing from that table is refused);
  6. tests against the fake printer for acceptance, refusals, limits and the confirmation barriers.
- **Be honest about verification.** Do not mark a tool as verified on the Kobra X unless the behaviour was observed
  on a real printer, and say which firmware version.
- **No secrets or personal data** in code, tests, fixtures or commits: use synthetic values (see `tests/spy.py` and
  `tests/fake_lan.py`) and documentation addresses.
- **English only**, in code, comments, messages and documentation.

## Development setup

```bash
uv venv --python 3.13
uv pip install -r requirements.lock
```

If you change a dependency, update both `pyproject.toml` and `requirements.lock`, and run the whole suite.
