---
name: judge-calibration
description: Audit SpecForge judge calibration and compare blinded decisions with independent human labels before promoting a scorer.
---

Freeze the prompt, model snapshot and scoring weights. Use separate controls containing
two defects on one line, a paraphrase, a disproved claim and an incomplete remedy.
Then check a mixed pair, a requirement change alone and two equivalent valid remedies.
Inspect both the per-option results and the aggregate. Require the identity to remain
stable even if the proposed fix is harmful.
Compare identity, misses and fix ratings against the withheld key using the local scorer.
Stop on a failed control. Never tune against final evaluation examples.
Have a reviewer label the blind audit samples without reading model verdicts. Report
sample count, exact identity agreement, disagreements by target and any P1 disagreement.
Distinguish synthetic control results from human agreement. Escalate unresolved items
and keep the candidate out of production until reviewed.
