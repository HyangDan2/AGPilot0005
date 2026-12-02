---
name: report-generation
version: 1.0.0
description: Assemble a sourced report from workspace research.
scope: global
required_capabilities:
  - workspace.rag.search
  - workspace.file.write
references:
  - report-outline.md
tags:
  - report
  - generation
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
# Report Generation

1. Search the workspace and keep a source list before writing prose.
2. Every factual sentence carries a source path.
3. Separate findings, interpretation and recommendation headings.
4. If sources disagree, present both and mark the uncertainty.
5. Write the finished report into the workspace and return the path.
