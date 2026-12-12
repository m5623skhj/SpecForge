---
name: failure-analysis
description: Diagnose SpecForge review misses, duplicates and partial remedies using adjudicated training cases.
---

Compare each confirmed finding with its defect identity, trigger, consequence and remedy.
Separate reviewer errors from annotation errors, location differences and judge errors.
Return a short table with case, failure mechanism, evidence, and a reproducible counterexample.
Report validation and holdout performance separately. Never copy their examples into
an improvement prompt or change the scoring policy. Exclude pending decisions from training.
