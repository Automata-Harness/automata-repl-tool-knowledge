# automata-repl-tool-knowledge

Python REPL-Tool providing the `automata.knowledge` namespace for a pointer-only workspace knowledge graph and index with incremental freshness.

## Status

Pre-1.0, source-only. The tool is distributed as source, not published to PyPI. `dev` is the default integration branch and `main` is release-only. Feature and fix PRs target `dev` and are squash-merged; release PRs target `main` from `dev` with a merge commit. GitHub Actions workflows are currently disabled; run the local gates.

## Build and test

Prerequisites: Python 3.14. There is no build step; run the tests directly:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_*.py'
```

The local gate checks formatting and lint with the pinned `ruff` and `ty` versions in `requirements-dev.txt`, then runs the unittest suite:

```sh
bash scripts/ci/gates.sh
```

## Package layout

| File                   | Contents                                                                                                        |
| ---------------------- | --------------------------------------------------------------------------------------------------------------- |
| `tool.toml`            | Manifest for package `knowledge`, namespace `automata.knowledge`, tool declarations, prompt and permissions     |
| `knowledge.py`         | SQLite index, extraction, incremental refresh, search, resolution, graph navigation and affected-test selection |
| `tests/`               | Manifest, extraction, incremental freshness and affected-test behavior tests                                    |
| `requirements-dev.txt` | Pinned `ruff` and `ty` versions used by the gate                                                                |

The index lives under `.automata/knowledge` and is read/write confined to `read:.` and `write:.automata/knowledge`, with `network = false` and `subprocess = false`. Tools return pointer targets and never return file bodies. The namespace exposes `status`, `search`, `resolve_many`, `node`, `outline`, `refresh` and `affected_tests`.

## Quickstart

Install the package into a workspace tool layer and validate it:

```sh
mkdir -p .automata/tools/knowledge
cp tool.toml knowledge.py .automata/tools/knowledge/
automata extensions tools validate --root .
```

In a Python terminal, query the index:

```python
automata.knowledge.search(aspects=["tool manifest loader"])
automata.knowledge.outline(target="crates/automata-repl-tools")
```

## Affected tests

`knowledge.affected_tests(changes=..., diff=..., paths=..., depth=3, max_tests=500, explain=False)` selects tests that can reach symbols changed by a diff. Pass structured changes from `automata.git.changes`, unified diff text, or coarse workspace paths. The answer includes `changed_symbols`, `direct` and `transitive` tests (hops and confidence), `changed_tests`, `added_tests`, `unattributed`, named `unknown` blind spots, `fallback`, and an envelope with the claim: "A subset for iteration; the merge gate runs the full suite." Changed, added and unattributed tests are always included. Deleted or renamed paths without a base snapshot, binary/config/data/unindexed paths, and languages without call extraction set `fallback.full_suite` with named reasons; run the full suite then. Call coverage is currently Python and C; other indexed languages stay explicit blind spots. The tool is read-only and never runs git or subprocesses.

## Documentation

- Manifest and tool contracts: [tool.toml](tool.toml), [knowledge.py](knowledge.py)
- Umbrella docs: [extensions](../automata/docs/extensions.md), [repl terminals](../automata/docs/repl-terminals.md), [install](../automata/docs/install.md), [configuration](../automata/docs/configuration.md)

## Contributing

Use Angular commit messages with a DCO `Signed-off-by:` trailer (`git commit -s`), and open PRs against `dev`. See [CONTRIBUTING.md](CONTRIBUTING.md), [GOVERNANCE.md](GOVERNANCE.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

Install hooks with `bash scripts/install-hooks.sh`. Run `bash scripts/ci/gates.sh`, `bash scripts/gates/config.sh` and `python3 scripts/ci/hygiene.py` before review; a missing tool is exit 2, never green. GitHub Actions workflows are currently disabled.

## Security

Follow [SECURITY.md](SECURITY.md) to report vulnerabilities; do not open a public issue for an exploitable defect.

## License

Licensed under MIT OR Apache-2.0. See [LICENSE-MIT](LICENSE-MIT) and [LICENSE-APACHE](LICENSE-APACHE).
