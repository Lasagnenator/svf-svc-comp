
## Local setup

Ensure you have `clang` and `python3` installed. SVF-SVC requires `clang-21` to be on the `PATH` and expects `python-3.14` as the default Python version. Other versions may work but are unsupported.

Install the dependencies into a virtual environment:

```sh
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
```

You can test that your local setup is working by executing `./smoketest.sh` which runs SVF-SVC against `./tests/basic_reach.c` and `./tests/basic_mem.c`. There should be no errors in the output. The equivalent commands are:
* `python3 ./svf_run.py --prop ./tests/unreach-call.prp ./tests/basic_reach.c`
* `python3 ./svf_run.py --prop ./tests/valid-memsafety.prp ./tests/basic_mem.c`

You can build a packaged competition archive using the `./build.sh` script. The output is `dist/svf-svc.zip` and is suitable to upload to the competition. This bundles the Python requirements, required tool files and mandatory competition files. The script requires the `zip` command to be available.

## Docker usage
Attached is a dockerfile that when built into an image, provides an environment similar to the competition. It provides SSH access with the profile already setup for use.

Generate your own SSH key (skip if you already have your own):
```sh
ssh-keygen -t ed25519 -C "your.email@example.com"
```

Then copy your public key to `authorized_keys`.:
```sh
cat ~/.ssh/id_ed25519.pub > authorized_keys
```

Build the docker image and run the container as so:
```sh
docker build -t svf-comp:01 .
docker run -itd -p 2222:22 --name svf-comp -v $(pwd):/home/svf/svf-svc-comp svf-comp:01
```

Then connect via SSH:
```sh
ssh svf@localhost -p 2222
```

If you rebuild and reconnect to the same host/port, you may see a "host key
has changed" warning. This is expected. Clear it with:
```sh
ssh-keygen -R "[localhost]:2222"
```

To run the tool, use the following commands. Please note that the directory `svf-svc-comp` is likely not be writeable so the witness output should be somewhere else. This depends on host permissions.
```sh
python3 ./svf-svc-comp/svf_run.py --witness ~/witness.yml --prop prop_file_path c_source_file_path
```

## Local benchmark scoring

The runner reproduces SV-COMP 2027 scoring for the C meta categories svf-svc competes in:
`reachsafety`, `memsafety`, `memcleanup`, and `softwaresystems`. Leaf categories mirror `benchmark-defs/svf-svc.xml`.

### Fetching benchmarks

The corpus is large, so it is fetched on demand. `tests/fetch_benchmarks.py`
performs a blobless sparse checkout and materialises only what is needed. The default destination
is `../sv-benchmarks`, outside the repository. The corpus defaults to `svcomp27-freeze`.

```sh
# Task definitions and property files only (no C sources).
python tests/fetch_benchmarks.py --category reachsafety --metadata-only

# Or everything for a category.
python tests/fetch_benchmarks.py --category reachsafety
```

For a sampled run, fetch metadata first, select the sample, then materialise only those sources:

```sh
python tests/fetch_benchmarks.py --category reachsafety --metadata-only
python tests/tester.py ../sv-benchmarks "$PWD" \
  --category reachsafety --sample-count 50 --seed 0 --dry-run --results-dir /tmp/sample
python tests/fetch_benchmarks.py --from-manifest /tmp/sample/manifest.json --dest ../sv-benchmarks
```

### Running

Activate the SVF-Python environment so the runner and `svf_run.py` share bindings, then run the
same command without `--dry-run` and a dfferent output destination to execute the identical selection:

```sh
python tests/tester.py ../sv-benchmarks "$PWD" \
  --category reachsafety --sample-count 50 --seed 0
```

Repeat `--category` to combine meta categories. Sampling is deterministic and stratified by leaf
category, data model, and expected verdict, and every leaf category is represented when the sample
is large enough. Use `--sample 1%` for a proportional sample, omit both for the full population, or
add `--dry-run` to inspect `manifest.json` without executing the tool.

The default `quick` profile uses 30 CPU seconds, 45 wall seconds, and 5 GiB. Use `--profile competition`
for the SV-COMP limits of 900 CPU seconds, 900 wall seconds, and 15 GB, or override
individual limits. Wall time applies to the process group; CPU and memory use POSIX per-process
limits, so this approximates rather than replaces BenchExec's aggregate accounting.

Results by default are written under `test-results/<timestamp>/`:

- `manifest.json` records the corpus, categories, limits, sample seed, and exact selected runs.
- `results.jsonl` is flushed after every run and includes verdict, score, witness status,
  termination reason, diagnostic tail, log path, and the direct tool invocation.
- `logs/` retains complete stdout, stderr, generated witnesses, and `.validation.log` validator logs.
- `summary.json` reports the score, normalized leaf-category scores, result counts, verdict metrics, and witness confirmation fraction.
- If `--output FILE.csv` was specified then a CSV is also present.

The console summary and `summary.json` report **verdict coverage** (true or false verdicts divided
by completed runs) and **verdict accuracy** (correct verdicts divided by true or false verdicts).
Both are reported overall, by meta-category, and by leaf category (or by property for runs selected
with flags such as `--reach`). Unknowns, errors, timeouts, and unsupported runs count toward the
coverage denominator but not the accuracy denominator. Unfinished runs count toward neither.
Percentages with a zero denominator are shown as `N/A` (`null` in JSON). Accuracy compares verdicts
with benchmark metadata, regardless of witness validation.

### Scoring and witness validation

Scoring uses the SV-COMP weights: correct true `+2`, correct false `+1`, false alarm `-16`, and
missed violation `-32`. Unknowns, timeouts, crashes, and unsupported tasks score zero.
If the benchmark specifies a memory subproperty for an expected false verdict, the tester also
checks that the reported subproperty matches. A wrong or missing subproperty scores `-16` and
counts as an incorrect verdict for accuracy; the expected and reported values are kept in
`results.jsonl`. When no subproperty is specified, the tester compares only true/false verdicts.

Witnesses are retained under `logs/`. Validation is reported per run in the `witness_validation`
field but does not change the score. Note that SV-COMP itself awards no
positive points for an answer when a required witness is not confirmed, so the score here is
an upper bound on what the competition would award.

To confirm witnesses, supply an external validator. `tests/validate_witness.sh` wraps CPAchecker and
exits zero only on confirmation. It has been tested against CPAchecker 4.2 with compliant YAML 2.0
correctness and violation witnesses on both ILP32 and LP64. CPAchecker 4.2 requires **Java 21 or newer**.

If `CPACHECKER_HOME` is set, then it will be used by default with `tests/validate_witness.sh {witness} {input} {property} {bits}`.
```sh
export CPACHECKER_HOME="$HOME/.local/opt/CPAchecker-4.2-unix"
python tests/tester.py ../sv-benchmarks "$PWD" --category reachsafety
```

An explicit validator checks all emitted witnesses. Limits are 300s for correctness and 90s for
violation witnesses. `summary.json` reports generated/confirmed counts and their fraction under
`witness_validation`; `.validation.log` files retain validator diagnostics. Inspect warnings:
CPAchecker can report TRUE while warning that unsupported function side effects were ignored.

Placeholders are `{witness}`, `{input}`, `{property}`, and `{bits}`. Previously computed results can
be supplied instead with `--validation-results results.json`, a JSON object mapping run IDs to
`correct` or `unconfirmed`.

### Current capability

Benchmark selection covers the supported meta categories: reach-safety, memory-safety and memory-cleanup. All other categories are marked unsupported and scored zero.

### Continuous integration

`.github/workflows/benchmark.yml` runs on all pushes and pull requests. It executes the tester unit
tests, smoketest, then runs a small benchmark with the seed based on the commit hash. Full logs are available as an artifact.

Use the GitHub Actions menu to manually run a larger sample with or without witness validation.
