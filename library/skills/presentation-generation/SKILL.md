---
name: presentation-generation
version: 1.0.0
description: Build a presentation deck from a written brief.
scope: global
required_capabilities:
  - office.pptx.generate
  - workspace.file.write
references:
  - slide-budget.md
tags:
  - presentation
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
# Presentation Generation

1. One idea per slide; the title states the conclusion, not the topic.
2. Limit each slide to five bullets and one supporting visual description.
3. Keep a fixed narrative: context → problem → approach → evidence → ask.
4. Save the artifact through the workspace writer and return its artifact id.
