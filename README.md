# automata-repl-tool-knowledge

Private repository. Python REPL-Tool `knowledge`: retrieval and knowledge helpers.

- Pre-production active/default branch: `main` (direct pushes allowed; single squashed `chore: init v0.1` history). Production branch and release policy activates later.
- Commits: Angular format with DCO sign-off; PR title checked with the same checker.
- Required check: `ci-required` (fail-closed aggregate). Local gate: `bash scripts/ci/gates.sh`; hygiene: `python3 scripts/ci/hygiene.py`; commits: `python3 scripts/ci/check_commits.py`.
- All repositories remain private. No crates.io/PyPI/npm/Pages/public release while private; publishing checks are dry-run only.
- Package/module layout and configuration contract: see `docs/` in the umbrella repository and the root plan in `~/.opencode/plan/automata-private-multirepo-todolist.md`.

## Affected tests

`knowledge.affected_tests(changes=..., diff=..., paths=..., depth=3, max_tests=500, explain=False)` selects tests that can reach symbols changed by a diff. Pass structured changes from `git.changes`, unified diff text, or coarse workspace paths. The answer includes `changed_symbols`, `direct` and `transitive` tests (hops and confidence), `changed_tests`, `added_tests`, `unattributed`, named `unknown` blind spots, `fallback`, and an `envelope` with the claim: "A subset for iteration; the merge gate runs the full suite." Changed, added and unattributed tests are always included. Deleted/renamed paths without a base snapshot, binary/config/data/unindexed paths, and languages without call extraction set `fallback.full_suite` with named reasons; run the full suite then. Call coverage is currently Python and C; other indexed languages stay explicit blind spots. The tool is read-only and never runs git or subprocesses.
