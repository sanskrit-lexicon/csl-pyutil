# Nightly bug hunt — csl-pyutil — 07.12.2026

_Created: 07-12-2026 · Last updated: 07-12-2026_

**Elapsed: ≈38 min wall** (read-only hunt → report → one HIGH fix, PR-first landing).
Executor: DeepSeek V4.1 Flash (`deepseek/deepseek-flash`), nightly bug-hunt lane (MG ruling 26-09-2026).
Repo: [`sanskrit-lexicon/csl-pyutil`](https://github.com/sanskrit-lexicon/csl-pyutil) at `148c353` (`main`, tag `v0.25.2`).

| # | Severity | Area | Finding | State |
|---|----------|------|---------|-------|
| 1 | **HIGH** (crash) | `csl_pyutil/nkrya.py` | Damaged disk-cache entry kills every later call with an unhandled `JSONDecodeError`/`KeyError`; the cache write itself is non-atomic, which is what produces the damage | **FIXED in this run** |
| 2 | MEDIUM | release metadata | `pyproject.toml` / `__init__` / `review_sheet` all say `0.25.1` while the repo is tagged `v0.25.2`; the `<meta name="generator">` stamp that the vote hub compares against release tags is therefore wrong on every sheet | reported only |
| 3 | MEDIUM | `csl_pyutil/evidence.py` | `python -m csl_pyutil.evidence --selftest` is a silent no-op — exit 0, zero checks run, plus the runpy `RuntimeWarning` the package explicitly engineered *out* for the tripwire | reported only |
| 4 | MEDIUM | `csl_pyutil/review_sheet.py` | `generated` means "sheet build date" on three of four export paths and "file save time" on the autosave path | reported only |
| 5 | LOW | `csl_pyutil/review_sheet.py` | V17 ETA layer probes `typeof __timing`, injecting the timing identifier into `timing=False` documents contrary to the layers' own absence contract | reported only |
| 6 | LOW | `csl_pyutil/nkrya.py` | `nkrya sketch` / `freq` with missing arguments raises a raw `TypeError` traceback instead of an argparse error | reported only |
| 7 | LOW | `csl_pyutil/integrity_tripwire.py` | A malformed census predicate raises `KeyError` instead of `TripwireError`, so the CLI exits with a traceback rather than the documented exit 2 | reported only |
| 8 | LOW | `csl_pyutil/anatomy.py` | `legend_html(parts=[...])` raises `KeyError` on an unknown part name instead of a clear message | reported only |

Scope: `csl_pyutil/` (5 modules), `scripts/` (2 CI guards), `tests/`, `.github/workflows/`, `.pre-commit-config.yaml`. Vendored copies, lockfiles, caches and `dist/` skipped. Secrets sweep: none found.

---

## 1. HIGH — a damaged NKRYa cache entry crashes the batch, and the writer is what damages it

[csl_pyutil/nkrya.py:238-260](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/nkrya.py#L238-L260)

The read is bare and the write is not atomic:

```python
if os.path.exists(path):
    with open(path, encoding="utf-8") as f:
        self.used_keys.append(key)
        return json.load(f)["response"]          # line 244 — no guard
...
with open(path, "w", encoding="utf-8") as f:          # line 256 — truncate-then-write
    json.dump(rec, f, ...)
```

Two independent defects with one cause. The cache is documented for **batch runs** (`sketch`/`freq`/`concordance` over many lemmas, cache keyed by request hash), so the same cache dir is a shared, long-lived artifact: a run killed mid-`json.dump`, or two runs on the same cache dir, leaves a truncated file — and every later call on that key then raises `json.JSONDecodeError`, which is **not** an `NkryaError`, so `main()` (which catches only `NkryaError`, [nkrya.py:610](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/nkrya.py#L610)) prints a raw traceback and exits 1. The damage is permanent until a human deletes the file by hand.

Live evidence before the fix (truncated entry, then a valid record with no `response`):

```
truncated JSON                   -> JSONDecodeError: Expecting ':' delimiter: line 1 column 24 | caught by NkryaError? False
valid JSON, no "response" key    -> KeyError: 'response'                                          | caught by NkryaError? False
```

and through the documented CLI (`--offline --cache <dir> freq туча S`):

```
exit= 1
json.decoder.JSONDecodeError: Unterminated string starting at: line 1 column 2 (char 1)
```

The second shape (`{"request": {}}`) is what a *different* partial write leaves behind, and it crashed the same way.

**Fix (this run, same PR):** the read validates the entry and, when it does not parse or carries no `response`, treats it honestly — offline it raises `NkryaError` naming the file and the repair, online it falls through to a refetch; the write goes through a same-directory `tempfile → os.replace()` so no reader can ever see a half-written entry. Three regression tests pin both directions (`tests/test_nkrya.py::test_damaged_cache_entry_is_not_a_crash`, `…_is_refetched_online`, `…_write_is_atomic_and_leaves_no_temp_file`).

After the fix the same CLI repro yields the documented contract instead of a traceback:

```
exit= 2
NKRYa: cache entry /tmp/…/484a329da49ebf4f26eec9a0.json is unreadable (JSONDecodeError: …)
       — delete it, or rerun without --offline to refetch
```

---

## 2. MEDIUM — the package reports `0.25.1` while the release tag says `v0.25.2`

[pyproject.toml:7](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/pyproject.toml#L7) ·
[csl_pyutil/__init__.py:74](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/__init__.py#L74) ·
[csl_pyutil/review_sheet.py:36](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/review_sheet.py#L36)

```
$ python3 -c "import csl_pyutil; print(csl_pyutil.__version__)"   ->  0.25.1
$ git describe --tags --abbrev=0                                  ->  v0.25.2
$ git show v0.25.2 --stat                                         ->  CHANGELOG.md | 4 ++++   (nothing else)
$ grep -m1 '^version' pyproject.toml                              ->  version = "0.25.1"
```

The `v0.25.2` cut moved only `CHANGELOG.md`: the three pinned version strings were never bumped, so the tag and the artifact it would build disagree. `tests/test_version_strings.py` pins the three copies to **each other** ([tests/test_version_strings.py:26-35](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/tests/test_version_strings.py#L26-L35)) and is therefore structurally unable to see a tag, which is exactly the drift it exists to prevent.

Why it is not cosmetic: [`_add_generator_meta`](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/review_sheet.py#L1947-L1952) stamps `csl-pyutil/0.25.1` into every emitted sheet, and its documented consumer is the vote hub's weekly CI staleness check that string-compares a published sheet against the latest **release tag**. Every sheet rendered after the `v0.25.2` cut therefore reads as stale, and a `python -m build` at that tag produces a `0.25.1` wheel.

Not auto-fixed: it is a release-actionable row, not a code defect with a mechanical acceptance test (bumping the strings is trivial, but it re-labels released artifacts and belongs with the release ritual). Filed as a dated GTD `@DO` row.

---

## 3. MEDIUM — the documented evidence self-test is unreachable, and exits green

[csl_pyutil/evidence.py:420](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/evidence.py#L420) ·
[csl_pyutil/__init__.py:31](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/__init__.py#L31)

`selftest()`'s own docstring claims it is "kept executable so the shim's `--selftest` CLI (and any repo that wired it into CI) keeps working", but the module has no `main()`, no argparse and no `__main__` block:

```
$ python3 -m csl_pyutil.evidence --selftest
…/runpy.py:127: RuntimeWarning: 'csl_pyutil.evidence' found in sys.modules after import of
                package 'csl_pyutil', but prior to execution of 'csl_pyutil.evidence'
exit=0
```

Zero assertions ran and the exit status is success — a gate that cannot fail is the failure mode this package's own V9 work was written against. The `RuntimeWarning` is the second half: [`__init__.py`](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/__init__.py#L49-L59) imports `integrity_tripwire` lazily *specifically* to avoid that warning on a gate's GREEN output, while importing `evidence` eagerly reproduces exactly that warning the moment anyone runs the module.

---

## 4. MEDIUM — `generated` means two different things depending on which export path produced the file

[csl_pyutil/review_sheet.py:367 and :428](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/review_sheet.py#L361-L369) vs [:199](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/review_sheet.py#L199), [:468](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/review_sheet.py#L468), [:1110](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/review_sheet.py#L1110)

Rendered from the test fixture, the four payload constructors disagree:

```
var payload = { sheet_id: SHEET_ID, generated: "2026-07-14"          <- download: build date
var payload = { sheet_id: SHEET_ID, generated: GENERATED             <- hand-in: build date
return { sheet_id: SHEET_ID, generated: "2026-07-14", …             <- strict: build date
return JSON.stringify({ sheet_id: SHEET_ID, generated: nowIso, …     <- autosave: SAVE time
```

`decided_at` was added in the pending `[Unreleased]` entry precisely because `generated` was overloaded, but the autosave path keeps writing the save moment into a key the other three keep as the build date, so an applier or an audit that reads `generated` gets a different answer depending on which button produced the file. Values are not lost — the label is — which is why this is MEDIUM and not HIGH.

---

## 5-8. LOW findings

- **`typeof __timing` probe in the V17 layer** — [review_sheet.py:2247](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/review_sheet.py#L2247). `_handin_js` and `_session_flow_js` are both written around an explicit rule ("never probe a neighbouring layer with `typeof`… the emitter already knows which layers are on"), and `test_timing_opt_out` / `test_handin_survives_timing_off` exist to hold it. V17 breaks the rule: on a `timing=False` sheet the identifier `__timing` is still present in the document (the tests only assert ids and payload keys, so nothing catches it). Behaviour is safe (`typeof` on an undeclared name is legal, and `__voteSecs()` correctly returns `[]`), so this is a contract/consistency defect, not a crash.
- **`nkrya` CLI argument handling** — [nkrya.py:602-609](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/nkrya.py#L602-L609). `cli.sketch(*a.args)` / `cli.freq(*a.args)` pass positionals straight through: `python -m csl_pyutil.nkrya sketch` ends in `TypeError: sketch() missing 1 required positional argument: 'lemma'` instead of a usage error.
- **`_clause` on a malformed predicate** — [integrity_tripwire.py:227-258](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/integrity_tripwire.py#L227-L258). `clause["prefix"]` / `clause["values"]` / `clause["field"]` are indexed directly; a spec typo raises `KeyError`, escaping `main()`'s `except TripwireError` and exiting with a traceback instead of the documented exit 2 ("the spec and the data disagree about what the store even is").
- **`legend_html` unknown part** — [anatomy.py:214-217](https://github.com/sanskrit-lexicon/csl-pyutil/blob/main/csl_pyutil/anatomy.py#L214-L217). `PARTS[key]` raises `KeyError` for a caller-supplied `parts=[...]` entry that names no known class; `highlight(tag_parts=...)` degrades gracefully (`parts_map.get(tag, "structure")`), so the two entry points disagree about how to treat an unknown class.

---

## What verified green (live, this run)

| Check | Command | Result |
|---|---|---|
| Full test suite | `python3 -m pytest tests -q` | **362 passed** (359 pre-existing + 3 new regression tests), 440 warnings |
| Undefined-name gate | `ruff check --select F821 .` (CI uses ruff 0.16.5) | All checks passed |
| NKRYa consumer check | `python3 -m csl_pyutil.nkrya --selftest` | `selftest OK (10 checks, offline fixtures: …)` |
| Tripwire CLI contract | `python3 -m csl_pyutil.integrity_tripwire --help` | usage printed, exit 0 |
| **Data-loss guard, positive control** | pin over `tests/fixtures/integrity/atlas_review_baseline.json`, then `check()` | `OK t — 4 reviewed record(s) … match the pin` → **0** |
| **Data-loss guard, negative control** | wipe one reviewed row's `reviewStatus`, re-run `check()` | `TRIPWIRE t — reviewed data changed without a pin bump` + both digests moved → **1** |
| Changelog guards | `python3 scripts/changelog_duplicate_bullets.py`, `…/changelog_released_headings.py` | green on this tree, green after the edit |
| Secrets sweep | `grep -rIE '(ghp_\|github_pat_\|sk-…\|AKIA…\|BEGIN … PRIVATE KEY)'` | no hits |

### Suspicions I raised and then cleared with a live probe (recorded so nobody re-derives them)

- **`EvidenceManifest.scan_prior_art(max_files=…)` looked like a classic "break only breaks the inner loop" bug.** It is not: `seen` is cumulative across directories, so the 401st matching file breaks the walk in every later directory too. Measured on a synthetic tree of 600 `.tsv` files: exactly 400 files were compared, `max_files=400`.
- **The `rating` × `reject_labels` × `timing` item-literal composition looked order-fragile.** It is not: one `strictItems()`/`exportPayload()` literal comes out carrying `time_seconds`, `rating` **and** `reject_label` in the right order, and the download payload carries `time_total_seconds` once.
- **The tripwire's review-projection chain (project → digest → rollup → pin → check).** Both directions fire, and `--check` reports the per-source movement, not one opaque hash.

## Residuals

- Version drift (finding 2) — dated GTD `@DO` row filed in Uprava in this pass; the bump itself is a release action.
- Findings 3, 4, 5, 6, 7, 8 — report-only per the nightly contract (MEDIUM/LOW are never auto-fixed). Each is a small, self-contained follow-up; the two with a real gate consequence are 3 (a green gate that checks nothing) and 4 (a label that misdates a vote file).
- No committed secrets, no money rows, no credential or infra findings — so no `--owner MG` GTD row was required by the credential rule.

_Dr. Mārcis Gasūns_
