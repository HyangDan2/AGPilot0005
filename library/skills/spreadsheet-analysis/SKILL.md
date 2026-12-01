---
name: spreadsheet-analysis
version: 1.0.0
description: "Analyse a spreadsheet: shape, column statistics and anomalies."
scope: global
required_capabilities:
  - office.xlsx.analyze
references:
  - stats-checklist.md
tags:
  - spreadsheet
  - analysis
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
# Spreadsheet Analysis

1. Report sheet shape (rows x columns) and column types before any statistic.
2. Compute only the requested operations; state if a column is non-numeric.
3. Flag anomalies (blank ratio, out-of-range values) as observations, not conclusions.
4. Put the numbers in a table; never round without saying so.
