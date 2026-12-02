# R3.3 platform matrix

Same code on every row: AGCore `c9a3dd2`, AGTools `a47761c`, AI Gateway `ec2e675`
(AGCore's later commit adds docs only).

| Platform | Where | AGCore | AGTools | Gateway | Portable P1–P6/P7 | Live model |
|---|---|---|---|---|---|---|
| Linux ARM64 (Debian 12, Python 3.11) | Raspberry Pi, `hd2ai-beta-qa` | 1111 passed, 169 skipped | 191 passed | 97 passed, 1 skipped | — (R3.2 harness unchanged) | V1–V10/C1/W1 12/12 ×3, Q1–Q12, W1–W5 |
| Linux x86_64 (Ubuntu, Python 3.12) | GitHub Actions `portable-qualification` run 46813666717 | 1280 tests, 0 failed (169 skipped) | 191, 0 failed (8 skipped) | 97, 0 failed | P1–P6 pass; OCR job P1–P7 pass | — |
| macOS ARM64 (Darwin 24, Python 3.13) | developer Mac | 1111 passed, 169 skipped | 190 passed, 1 skipped (no LibreOffice) | 95 passed, 2 skipped | — | E2E UI stack (fake model) |
| Windows x86_64 (Python 3.12) | GitHub Actions run 46813666717 | 1280, 0 failed (179 skipped) | 191, 0 failed (3 skipped) | 94, 0 failed | P1–P6 pass | — |

CI JUnit gate: `pass: true`, no problems (`evidence/ci-gate-summary.json`, runner platform files
`evidence/ci-platform-*.json`). JUnit test counts include parametrised/skipped cases, hence 1280 vs
1111 + 169.

Renderer availability per platform (verification degrades to UNVERIFIED, never to a stand-in):

| Platform | PDF / image | Markdown | HTML / Web UI | Office layout |
|---|---|---|---|---|
| Pi (production host) | yes | yes (Nanum/UnFonts) | Chromium 155, sandbox on | LibreOffice 7.4.7 |
| Ubuntu CI | yes | unavailable without a Korean font (reported) | Chrome, CI sandbox opt-out | not installed (reported) |
| macOS | yes | yes | Google Chrome | not installed (reported) |
| Windows | yes | per installed fonts | Chrome/Edge when present | when LibreOffice is installed |

Windows stdio MCP remains fail-closed on every platform.
