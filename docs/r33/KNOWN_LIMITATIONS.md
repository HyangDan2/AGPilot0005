# R3.3 known limitations

| # | Area | Limitation | Effect / mitigation |
|---|---|---|---|
| L1 | Visual verification | The vision verdict depends on the Gateway-bound model; answers vary between samples. | Every visual **fail** is re-judged once and must repeat to count; a disagreement becomes UNVERIFIED (never GO, never a NO-GO from one sample). Deterministic checks are required for GO. Stability measured in QUALIFICATION_REPORT. |
| L2 | Visual verification | Loosely worded requirements (e.g. naming a table by a title it does not carry) are judged literally. | Write concrete requirements (columns, values, sections). The UI says so. |
| L3 | Office rendering | Office layout needs LibreOffice. Hosts without it report `fidelity: none` → visual criteria UNVERIFIED, layout preview "사용 불가", PDF export falls back to complete structured content. | Installed on the Pi (7.4.7, 2026-12-02). Desktop/other hosts: `AGTOOLS_SOFFICE` or `soffice` on PATH. |
| L4 | Office rendering | LibreOffice output can differ slightly from Microsoft Office (fonts, metrics). | Labelled "LibreOffice <version>" in every render; Korean fonts on the Pi: Nanum/UnFonts. |
| L5 | Chromium | Hosted Ubuntu CI runners forbid the Chromium sandbox; CI sets `AGTOOLS_CHROMIUM_NO_SANDBOX=1`. | Production keeps the sandbox (the Pi renders with it on). Don't set the opt-out on a shared host. |
| L6 | Web UI capture | One viewport screenshot (1280×900), not a full-page capture; only loopback or allow-listed hosts. | `fidelity: viewport` is reported as such. |
| L7 | Markdown/text | Rendered through AGTools' own PDF path (`fidelity: export`), i.e. what the user exports, not a browser. | Stated in evidence. Needs a Korean font; without one the capture is reported unavailable. |
| L8 | Correction loop | Correction uses the Omni agent; it is refused when it changes any other file and stops on no progress. It cannot fix a requirement the source data does not support. | Off by default (`auto_correct`); never used by the `artifact.verify` workflow capability. |
| L9 | Browser folders | `local_browser` workspaces keep a server snapshot: `.agcore` is read-only in the UI. | Edit in the folder and re-sync (stated in the panel). |
| L10 | Session memory | In-process only; lost on restart (by design: no conversation notes on disk). | Use project memory for anything that must persist. |
| L11 | Skill learning | Extraction sends tool names and argument names (no values) to the Gateway model; with the model unavailable, a deterministic outline from the tool sequence is proposed. | Human approval and editing before anything is written. |
| L12 | Tool profile | `artifact.verify` must be added to the stored Beta tool profile at deploy (the default profile applies only on first boot). | DEPLOYMENT_AND_ROLLBACK step 3. |
| L13 | MCP | `.agcore/mcp.json` holds definitions only; registering a server stays an admin action on the existing MCP API. Windows stdio MCP stays fail-closed; HTTP MCP policy unchanged. | By design. |
| L14 | Library overlay | Production edits live in the overlay until exported and committed to Git; drift is reported, not auto-synced. | Console banner + `/library/drift`; export bundle to commit. |
| L15 | Export range | A document above `AGTOOLS_EXPORT_MAX_CELLS` (250 000) needs a sheet/row range (XLSX) or the layout renderer; DOCX/PPTX above it cannot be split. | Explicit error and range dialog; nothing is cut silently. |
