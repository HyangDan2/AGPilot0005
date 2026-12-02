---
name: document-summary
version: 1.0.0
description: Summarise a document into key claims, evidence and open questions.
scope: global
required_capabilities:
  - document.get_outline
  - document.read_section
references:
  - citation-style.md
tags:
  - document
  - summary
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
# Document Summary

1. Read the outline before any section body; never summarise from page one only.
2. Select the sections that carry the argument (skip annexes unless cited).
3. Extract: thesis, 3-5 supporting claims with their evidence, and open questions.
4. Produce a five-sentence executive summary followed by a bullet list of claims.
5. Cite section ids for every claim; do not invent facts missing from the document.
6. If a section is empty or unreadable, say so instead of filling the gap.
