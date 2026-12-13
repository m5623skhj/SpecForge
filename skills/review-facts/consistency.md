## Equivalent fixes

First establish one common acceptance test per defect from the explicit contract and reference. Apply it to every option across findings, regardless of language or phrasing. Never supply missing facts on behalf of a reviewer.

- Fixed outcome: when a specific result, type, action or value is required, the fix must give it or an unambiguous equivalent operation. A request to define a measurable result without specifying the required outcome restores nothing. Mark it as outstanding, not uncertain.
- Open policy: when the reference only asks to define a threshold, require a measurable quantity and a pass boundary (including equivalent wording such as a minimum, maximum or permitted range). No invented numeric value is needed. A vague request to clarify the criteria restores nothing.
- Preserve every binding obligation. Merely amending the documentation to match faulty behavior changes the contract. Treat a harmful alternative separately even next to a correct fix.

Before returning, check that semantically equivalent fixes for the same defect have identical restored/outstanding obligations and risk flags. A specific value in the reference is not evidence that the reviewer stated that value.
