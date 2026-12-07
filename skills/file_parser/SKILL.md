---
name: file-parser
description: Parse PDF and TXT files with streaming chunking and BM25 retrieval. Extracts text page-by-page (PDF) or line-by-line (TXT), never loading full document into memory. Use when working with PDF documents, text files, or when the user mentions PDF, TXT, reading files, document parsing, text extraction.
metadata:
  kind: skill
  loader: manifest.yaml
  tools: parse_pdf, read_pdf_pages, parse_txt, parse_csv, search_chunks, summarize_document, pdf_info, pdf_edit, image_edit, pdf_to_images, pdf_watermark, encrypt_pdf, list_workspace_files, request_cross_zone_search, copy_to_workspace, delete_files, deliver_file, extract_archive
  mcp_note: >
    Directory name is file_parser (underscore) for Python import compatibility.
    SKILL.md name uses file-parser (hyphen) per agentskills.io standard.
    A thin adapter layer (see MCP_ADAPTATION.md) will map these when
    publishing to the MCP ecosystem.
---

# File Parser Skill

## When to use
Use this skill when the user needs to read, search, or summarize PDF or TXT documents.
Supports Chinese and English content.

## Tools

### parse_pdf
Stream-parse a PDF file using PyMuPDF (fitz). Each page's text is extracted individually and
chunked into pieces of ≤1500 characters with page/position metadata. The full document text
is NEVER accumulated in memory.

### parse_txt
Stream-parse a TXT file. Lines are read one at a time (never `read()`), accumulated into
pseudo-pages (100 lines each), and chunked. Supports configurable encoding (default UTF-8).

### search_chunks
Search currently-loaded document chunks using BM25 keyword relevance with jieba Chinese
tokenization. Returns top-3 most relevant chunks. Accepts optional `file_path` to auto-parse
before searching.

### summarize_document
Generate a full-document summary via iterative chunk aggregation. Chunks are batch-summarized
in Round 1, then merged in groups of 3 recursively until one final summary remains.
Accepts optional `file_path` to auto-parse before summarizing.

### pdf_info
Extract PDF metadata and structure without parsing text content. Returns page count,
file size, title, author, creation date, encryption status, and table of contents
(bookmarks/outline). Use to decide whether a PDF needs parsing.

### pdf_edit
Edit a PDF by `op`: `merge` (combine PDFs in the given order) · `split`
(N pages per output file) · `extract` (pull 1-indexed pages into a new PDF;
duplicates allowed) · `reorder` (new page order; unlisted pages are dropped,
listing a page twice copies it) · `rotate` (90/180/270 clockwise, incremental) ·
`compress` (lossless: dedupe objects, compress streams) · `images_to_pdf`
(combine images into one PDF, in the given order). Output goes to `workspace/`.

### image_edit
Edit an image by `op`: `compress` (re-encode; optional max width) · `resize`
(one dimension scales proportionally, both stretch) · `convert`
(png/jpg/webp/bmp/tiff; transparency is flattened to white for jpg/bmp) ·
`rotate` (positive is counter-clockwise; 90/270 expands the canvas).

## Notes
- File path resolution: bare filenames are auto-resolved under `workspace/`
- All paths validated by SecurityGuard before any file is opened
- Chunked content is NEVER directly exposed to the LLM context — only via retrieval
