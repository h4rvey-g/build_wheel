# CHARLS Cardiology Example

This is an example `build_wheel` plan for a reproducible cardiology study using
CHARLS. It is intentionally a plan, not a copy of the dataset or a claim that a
novel result exists.

## Run It

Create a separate working directory so downloaded data and analysis outputs do
not enter the `build_wheel` repository:

```bash
mkdir -p ~/build-wheel-charls/.build_wheel
cp examples/charls-cardiology/plan.json ~/build-wheel-charls/.build_wheel/plan.json
build-wheel prepare ~/build-wheel-charls
build-wheel start ~/build-wheel-charls
build-wheel tui ~/build-wheel-charls
```

The plan uses existing authorized CHARLS access only. It does not bypass
registration, licensing, or data-use requirements. Raw restricted data should
remain outside Git.

The study is not allowed to manufacture a novelty claim. If the data cannot be
accessed or the analysis does not beat a defensible baseline and prior-work
comparison, QA must report the run as incomplete.
