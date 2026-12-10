---
name: office-parser
description: Parse Microsoft Office documents — Word (.docx), PowerPoint (.pptx), and Excel (.xlsx) — with streaming extraction and chunking. Use when working with Office documents, spreadsheets, presentations, or when the user mentions docx, pptx, xlsx, Word, Excel, PowerPoint, Office files.
metadata:
  kind: skill
  loader: manifest.yaml
  tools: parse_docx, parse_pptx, parse_xlsx, extract_document_structure, create_document, add_block, add_slide, convert_pdf, convert_document, read_excel_data, write_excel_data, apply_formula, excel_format, create_excel_chart, create_excel_pivot, excel_structure, get_document_text, copy_document, merge_documents, add_word_heading, add_word_paragraph, apply_table_of_contents, delete_paragraph, search_and_replace_text, insert_content_near_text, format_paragraph_text, word_table_format, add_footnote, mock_image, create_svg_slide, svgs_to_pptx, ppt_design, get_design_context, profile_excel_data, find_excel_value, sort_excel_range, filter_excel_data, remove_excel_duplicates, recalculate_excel_formulas, plot_excel_data, set_word_page_setup, add_word_section, set_word_header_footer, extract_pptx_identity, pptx_to_outline, word_captions, delete_excel_cells, add_table_cells, delete_table_cells, delete_worksheet
  mcp_note: >
    Directory name is office_parser (underscore) for Python import compatibility.
    SKILL.md name uses office-parser (hyphen) per agentskills.io standard.
    A thin adapter layer (see MCP_ADAPTATION.md) will map these when
    publishing to the MCP ecosystem.
---

# Office Document Parser Skill

## When to use
Use this skill when the user needs to read, search, or summarize Microsoft Office documents.
Supports Word (.docx), PowerPoint (.pptx), and Excel (.xlsx) formats.

## Tools

`metadata.tools` 是权威清单；这里只写最常走的入口，其余按 `manifest.yaml`。

### parse_docx
Stream-parse a Word document. Paragraphs are read one at a time via python-docx iterator,
accumulated into pseudo-pages (50 paragraphs each), and fed through the unified chunker.
Tables are also extracted and included inline.

### parse_pptx
Extract text from PowerPoint slides. Each slide is treated as one page. Text from all
shapes on each slide is collected, then chunked by the unified chunker.

### parse_xlsx
Stream-read an Excel spreadsheet using openpyxl read_only mode. Rows are read one at a time
via `iter_rows()`, accumulated into pseudo-pages (100 rows each), and chunked.
Optionally specify a sheet name; defaults to the active sheet.

### extract_document_structure
Extract document outline/structure from Word or PowerPoint files. For Word (.docx):
returns heading hierarchy (level, text, paragraph position). For PowerPoint (.pptx):
returns slide numbers, titles, layout types, and text preview. Use to quickly
understand document organization before doing a full parse.

## Write Tools

### create_document
Create a Word / PPT / TXT document in one call. The recommended path: put the whole body
into `content` (light Markdown: headings, lists, tables, KPI cards, callouts) plus an
`output_name` — create → write → export in a single call.

### add_block
Append one structured block to a Word document under construction (heading / paragraph /
table / list / image / page_break). Intended for structured blocks such as tables and
images; whole-text documents go through `create_document(content=...)`. Max 20 blocks.

### add_slide
Append a slide to a PowerPoint presentation under construction.

### convert_pdf
Convert an Office file to PDF (`op=to_pdf`) or a PDF to Word / Excel (`op=from_pdf`).

### convert_document
Export a session to its final file (`op=export`: rename the Word working file, or render
an SVG-PPT session into a native .pptx), export a sheet to CSV (`op=to_csv`), or merge
workbooks (`op=merge`).

## Shared tools
After parsing with any tool above, use these shared tools (from file-parser skill):
- **search_chunks**: BM25 keyword search across parsed content
- **summarize_document**: Iterative aggregation summary

## Notes
- File path resolution: bare filenames are auto-resolved under `workspace/`
- All paths validated by SecurityGuard before any file is opened
- openpyxl read_only mode ensures Excel files are never fully loaded into memory
- python-docx and python-pptx iterate one element at a time — no bulk reads
