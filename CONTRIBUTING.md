# Contributing

## Set up

Only Python 3.10 or newer is needed.

```bash
git clone https://github.com/prabirsh/VarShift.git
cd VarShift
sh install.sh test=yes
```

## Before you open a pull request

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```

On Windows PowerShell:

```powershell
$env:PYTHONPATH = "src"; python -m unittest discover -s tests -t .
```

All tests must pass on both. GitHub runs the same tests with `python tools/run_tests.py`, which also names each failed test in a note on the run's page.

A change to HGVS naming, normalisation or the resolver also needs:

```bash
varshift validate sample=20000 report=validation.md
```

Say in the pull request how the rates moved, and why any group got worse.

If you added or changed a web link, check that it opens. This needs a connection, and takes about a minute:

```bash
python3 tools/check_links.py
```

A `REFUSED` link is on a site that turns programs away: open it in a browser instead. GitHub runs the same check every Wednesday.

## Rules that keep this project trustworthy

1. **No new runtime dependencies.** Standard library only. This is a security and install decision, and `tests/test_security.py` enforces it.
2. **Network code stays in `pipeline/fetch.py`.** Annotation must work with no connection.
3. **Report what sources say.** VarShift does not merge sources into one verdict, and missing data is never treated as benign.
4. **A warning is better than a guess.** If a result might be wrong, add a flag from [the list](docs/input-output.md#flags) instead of hiding it.
5. **Every new source needs a licence note** in `src/varshift/data/sources.json`, and an entry in [docs/data-sources.md](docs/data-sources.md).
6. **Keep the house style.** Options are words (`build=hg19`), and no file in the package has a double hyphen or a long dash. `tests/test_style.py` checks this.
7. **Never commit patient data**, even as a test case. Tests use the hand-written gene in `tests/helpers.py` and the public data in `demo/`.

## Where things are

See [docs/architecture.md](docs/architecture.md).
