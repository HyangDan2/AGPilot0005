---
name: document-comparison
version: 1.0.0
description: Compare two documents and report added, removed and conflicting content.
scope: global
required_capabilities:
  - office.docx.compare
references:
  - diff-taxonomy.md
tags:
  - document
  - comparison
input_schema:
  type: object
  properties:
    request:
      type: string
  required:
    - request
output_schema:
  type: object
---
# Document Comparison

1. Run a structural comparison first (headings), then a paragraph comparison.
2. Classify each difference: added, removed, reworded, contradicts.
3. Report contradictions separately — they need a human decision, not a merge.
4. Never silently pick a winner between contradictory statements.
