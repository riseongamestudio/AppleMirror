# Contributing

Use Python 3.11 and GitHub CLI. Run the offline suite from the repository root after preparing the pinned tooling.

```sh
python -B bootstrap.py
python -m pip install -r .riseon-tooling/tools/riseon/requirements.txt
python -B -m unittest discover -s tests -v
python -B examples/fixture_adapter.py --receipt fixture-receipt.json --summary fixture-summary.md
```

For live read-only discovery use `python -B discover.py --plan plan.json` with a new output path. The generic mirror.py supplies the producer contract. apple_publish.py validates the Apple archives and invokes that producer. Use the GitHub Actions dry run for the complete build and validation path.

Keep upstream compilation isolated from publication. Pin action commits, disable persisted checkout credentials and keep write access exclusively in the publisher. Review the entire source, dependencies, notices and platform matrix before expanding coverage. Preserve immutable releases. Include failed and successful check results with each change.
