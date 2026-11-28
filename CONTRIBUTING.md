# Contributing to UEFN Agent Bridge

Thanks for helping. The bridge is small, stdlib-only Python, and most of it can be worked on without UEFN open, so a first contribution does not need a Fortnite project.

New here? Pick an issue labeled [`good first issue`](https://github.com/Valid/uefn-agent-bridge/labels/good%20first%20issue), say in a comment that you are taking it, and ask anything in the issue or on [Discord](https://discord.gg/fchq).

## Ground rules

- **Stdlib only.** `bridge/` runs inside UEFN's embedded Python 3.11, which has no package manager. Do not add third-party imports there. Tests and tools follow the same rule.
- **Python 3.11 syntax.** Code must run on UEFN's Python 3.11 even if you develop on a newer version.
- **Never replay a mutation.** A call that may have started on one route must not be retried on another. Read "How Routing Works" in the README before touching `server.py` routing or `mcp_client.py`.
- **Do not widen the tool policy from guesses.** `bridge/uefn_tool_policy.py` lists the exact toolsets Epic exposes to creators. Changes there need a link to Epic's published schema or a log from a real UEFN version.
- **One change per pull request.** Small PRs get reviewed fast.

## Set up

```sh
git clone https://github.com/<you>/uefn-agent-bridge
cd uefn-agent-bridge
python -m unittest discover -s tests
```

All tests run outside UEFN against fakes, on Windows, macOS or Linux. They take about a minute.

To try a change in the editor, copy `bridge/` into `<YourProject>/Content/Python/` and run `bridge/server.py` from `Tools > Execute Python Script` (README, "Run the bridge"). Running from a git checkout works too; the bridge then leaves updates to `git pull`.

## Make a change

1. Fork the repository and create a branch.
2. Write or update a test in `tests/` first. Look at a neighbor test for the fake objects already available.
3. Make the change.
4. If you changed any file in `bridge/` (or `VERSION` in `bridge/server.py`), run:

   ```sh
   python tools/write_release_manifest.py
   ```

   `tests/test_updates.py` fails until the manifest matches, because installed bridges verify their downloads against it. Leave `VERSION` alone; the maintainer bumps it when releasing.
5. Run the tests again.
6. Update `README.md` and `RULES.md` when behavior or commands change.
7. Open a pull request using the template. Say which UEFN version you tested in, or "not tested in UEFN" if the change is covered by unit tests only. Both are fine.

### Adding a direct Python command

1. Add a function with `@command("category.name")` in `bridge/server.py`.
2. Add the command to `PYTHON_COMMANDS` in `bridge/routes.py`.
3. Add tests and, where it helps, an example in `examples/`.
4. Document it in `README.md` and `RULES.md`.
5. Regenerate the manifest (step 4 above).

### Adding a working UEFN pattern to RULES.md

`RULES.md` is the context AI agents read before driving UEFN. A pattern you confirmed in the editor (an API that works, one that UEFN strips, a property name that changed) is a valuable contribution on its own. Say which UEFN version you confirmed it in.

## Reporting bugs

Use the bug report template. The most useful things to include are the bridge version (`status` returns it), the UEFN version, the exact request you sent and the full response envelope, including `route` and `outcome_unknown`.

Security problems: please do not open a public issue. Message the maintainer on [Discord](https://discord.gg/fchq) instead.

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
