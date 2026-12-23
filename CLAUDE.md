# Notes for coding agents

- The whole tool is `disk_cleanup.py`; tests are in `tests/`. Run `python3 -m unittest discover -s tests`.
- Never run `--apply` against a real home while developing. Set `HOME` to a temporary folder and point `temp_roots` at another, as the tests do.
- Dry run stays the default. `remove()` is the only function that deletes cleanup targets.
- When in doubt, keep the file and report KEEP or UNKNOWN.
- Update `README.md` and `config.example.toml` with any change in behaviour.
