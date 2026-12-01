---
name: workspace-research
version: 1.0.0
description: Answer a question from workspace documents with citations.
scope: global
required_capabilities:
  - workspace.rag.search
references:
  - query-recipes.md
tags:
  - research
  - rag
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
# Workspace Research

1. Translate the question into 2-4 search queries; run them separately.
2. Prefer primary documents over summaries; note the path of every hit used.
3. Answer in one paragraph, then list evidence with scores.
4. If the workspace has no supporting hit, say "not found in workspace".
