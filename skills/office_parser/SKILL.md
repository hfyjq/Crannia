---
name: office-parser
description: Parse Microsoft Office documents — Word (.docx), PowerPoint (.pptx), and Excel (.xlsx) — with streaming extraction and chunking. Use when working with Office documents, spreadsheets, presentations, or when the user mentions docx, pptx, xlsx, Word, Excel, PowerPoint, Office files.
metadata:
  kind: skill
  loader: manifest.yaml
  tools: parse_docx, parse_pptx, parse_xlsx, extract_document_structure, create_document, add_block, add_slide, export_document, read_excel_data, write_excel_data, apply_formula, format_excel_range, create_excel_chart, create_excel_pivot, merge_excel_cells, copy_excel_range, get_document_text, copy_document, merge_documents, add_word_heading, add_word_paragraph, apply_table_of_contents, delete_paragraph, search_and_replace_text, insert_content_near_text, format_paragraph_text, format_word_table, set_table_cell_shading, apply_table_alternating_rows, highlight_table_header, merge_table_cells, set_table_cell_alignment, set_table_width, format_table_cell_text, set_table_cell_padding, add_footnote, convert_to_pdf, convert_from_pdf, mock_image, create_svg_slide, svgs_to_pptx, set_slide_design, get_design_context, set_excel_conditional_format, add_excel_data_validation, profile_excel_data, find_excel_value, sort_excel_range, filter_excel_data, remove_excel_duplicates, export_excel_to_csv, merge_excel_workbooks, recalculate_excel_formulas, plot_excel_data, set_excel_print_setup, set_excel_outline, set_word_page_setup, add_word_section, set_word_header_footer, set_ppt_background, crop_ppt_picture, add_ppt_audio, set_ppt_master_text_style, extract_pptx_identity, pptx_to_outline, add_word_caption, add_word_cross_reference, replace_manual_captions, insert_excel_cells, delete_excel_cells, manage_worksheet, add_table_cells, delete_table_cells, delete_worksheet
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

### export_document
Rename the Word working file to its final name, or render an SVG-PPT session into a
native .pptx.

## Shared tools
After parsing with any tool above, use these shared tools (from file-parser skill):
- **search_chunks**: BM25 keyword search across parsed content
- **summarize_document**: Iterative aggregation summary

## Notes
- File path resolution: bare filenames are auto-resolved under `workspace/`
- All paths validated by SecurityGuard before any file is opened
- openpyxl read_only mode ensures Excel files are never fully loaded into memory
- python-docx and python-pptx iterate one element at a time — no bulk reads
