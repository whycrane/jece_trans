# PDF Structured Translation Design

## Goal

Improve PDF document translation for engineering drawings and mixed-layout documents by translating the document structure instead of raw extracted lines.

The first implementation should solve these user-visible problems:

- Repeated headers, footers, page numbers, and running titles should not be translated as body text.
- Drawing title blocks should be retained and translated because they carry drawing number, title, revision, discipline, and sheet metadata.
- Body text should be merged into paragraphs before translation, so line wrapping does not break sentence meaning.
- Large images, drawing regions, and scanned areas should appear in the bilingual reader instead of disappearing from the translated body.
- Image/drawing text should be OCR/VLM-extracted, translated, and shown with the image.
- A translated page image output should be available as a practical first version of "translated images".

## Non-Goals

- Do not promise perfect PDF layout reconstruction for dense P&ID drawings.
- Do not erase original English text from images in the first version.
- Do not introduce a heavy external OCR/layout engine unless the existing vision model path is insufficient after this iteration.
- Do not change Excel translation behavior.

## Product Behavior

### Bilingual Reader

The bilingual reader remains the primary accurate translation experience.

For each PDF, the reader should render:

- Left side: original page images with hover zones.
- Right side: translated content in natural reading order.
- Text blocks: complete paragraph translation, with optional original English display.
- Tables: existing grid-style bilingual rendering.
- Figures/drawings: original cropped image inserted inline, followed by extracted English text and Chinese translation.

Repeated headers and footers are omitted from the right-side body flow by default.

### Layout Comparison

The original-layout comparison should become a reference view, not the accuracy-first output.

It should:

- Use the same structured extraction result as the reader where practical.
- Avoid translating repeated headers and footers as body content.
- Avoid row-by-row translation for body paragraphs when the paragraph can be reconstructed.

Complex drawing pages may still be imperfect in fixed-layout PDF output. The reader and translated page images are the preferred outputs for those files.

### Translated Images

Add a new output variant for PDF jobs: translated page images.

For each page:

- Render the original page as a PNG base image.
- Overlay Chinese translations near the source text or OCR region.
- Preserve the original visual context.
- Do not erase English text in version one.

This gives users a useful translated visual result without requiring fragile background repair.

## Content Model

Introduce an internal structured item model for PDF processing:

```text
PdfItem
  type: body_text | table | figure | repeated_artifact
  page: int
  rects: list[rect]
  text: str
  translated_text: str
  metadata: dict
```

Tables keep their existing row/cell structure.

Figures carry:

- page rect
- cropped PNG bytes or generated image filename
- OCR/VLM extracted text
- translated OCR text
- optional confidence/status metadata

Repeated artifacts carry:

- normalized text
- page occurrence count
- positional band: top, bottom, side, or title_block
- action: omit, keep_as_metadata, or translate

## Classification Rules

### Repeated Headers and Footers

Classify text as `repeated_artifact` when it meets both conditions:

- It appears in the top or bottom page band, initially 10% of page height.
- Its normalized text and approximate x/y position recur across multiple pages.

Normalization should remove page numbers and compress whitespace, so these match:

- `Page 1 of 20`
- `Page 2 of 20`
- `REV. 0 Page 3`

Default action: omit from body translation.

### Drawing Title Blocks

Do not treat bottom repeated blocks as disposable if they look like drawing title blocks.

Preserve and translate blocks containing title-block signals such as:

- `DWG`, `DRAWING`, `TITLE`, `REV`, `SHEET`, `DRAWN`, `CHECKED`, `APPROVED`
- drawing numbers or tag-like dense metadata
- grid/table-like geometry near the page bottom or side

Default action: keep and translate as table or metadata item.

### Body Paragraphs

Merge raw text blocks into paragraph items using:

- reading order by page, column, y, x
- similar left alignment
- line spacing close to local font size
- no large vertical gap
- previous block does not end with sentence-ending punctuation
- cross-page continuation when previous block is near page bottom and next block is near page top

The translation unit is the merged paragraph, not the individual extracted line.

### Figures and Drawings

Classify a region as `figure` when:

- PyMuPDF exposes it as a large image block, or
- the page has little extractable text but contains large raster content, or
- a large graphic/drawing area remains after excluding tables and text.

For each figure:

- Crop the figure image.
- Run existing vision extraction when `vision_model` is configured.
- Translate the extracted text through the normal text model and glossary.
- Insert the image and bilingual extracted text into the reader flow.

If no vision model is configured, still insert the image and mark extracted text empty. Do not fail the whole job unless the entire document has no usable text or image content.

## Architecture

Refactor PDF handling out of `core/doc_translator.py` into focused modules:

- `core/pdf_extract.py`: low-level PyMuPDF extraction of pages, text blocks, image blocks, table candidates, and rendered crops.
- `core/pdf_classify.py`: header/footer detection, title-block preservation, body/table/figure classification.
- `core/pdf_group.py`: paragraph reconstruction and reading-order sorting.
- `core/pdf_translate.py`: item flattening, OCR/VLM calls, glossary-aware translation, and result backfill.
- `core/pdf_render.py`: reader resources, layout viewer resources, fixed-layout PDF output, and translated page image output.

`core/doc_translator.py` should remain the orchestration layer for file type dispatch and progress reporting.

## Data Flow

1. Open PDF and collect page dimensions.
2. Extract raw text blocks, image blocks, and table candidates.
3. Detect repeated top/bottom artifacts.
4. Preserve title blocks, even when repeated.
5. Classify remaining content into body text, table, and figure items.
6. Merge body text into paragraph items.
7. Run OCR/VLM on figures and table crops when configured.
8. Translate paragraph text, table cells, and extracted figure text.
9. Render selected outputs:
   - reader
   - layout viewer
   - bilingual PDF
   - pure Chinese PDF
   - translated page images

## Error Handling

- Encrypted or corrupt PDFs should keep the current clear error messages.
- Missing vision model should degrade gracefully:
  - text PDFs still translate normally
  - figures are inserted as images without OCR translation
  - scanned/image-only PDFs explain that a vision model is required for text extraction
- Failed OCR on one figure should not fail the full document.
- Failed translation for one item should fall back to the source text, matching current behavior.

## UI Changes

Document upload should add one PDF-only output option:

- `翻译图片`
- description: `按页生成带中文覆盖层的 PNG`

The job result area should expose this output as a downloadable directory or zip. If zip packaging is not already available, implement a generated zip file under the job output directory.

In the reader:

- Add figure rendering support.
- Figure items show the cropped image first.
- Under the image, show Chinese translation and optional original OCR text.
- Existing hover/click synchronization should work for figure regions.

## Testing

Add focused tests around pure functions where possible:

- header/footer normalization
- repeated artifact detection
- title-block preservation rule
- paragraph merge decisions
- reading-order sort

Add integration checks with sample PDFs:

- PDF with repeated header/footer and normal body text.
- PDF with a large image/drawing region.
- PDF with title block at the bottom.
- Existing sample PDF to confirm no regression in current reader output.

Manual verification:

- Upload a representative engineering drawing PDF.
- Confirm headers/footers do not appear as body translation.
- Confirm title block appears and is translated.
- Confirm drawing image appears in the reader.
- Confirm translated page PNGs are generated.

## Acceptance Criteria

- Repeated headers, footers, and page numbers no longer appear as right-side body paragraphs in the reader.
- Drawing title blocks are retained and translated.
- Body paragraphs are translated as merged paragraphs, not individual wrapped lines.
- Large figures/drawings appear inline in the reader.
- Figure OCR text is translated when a vision model is configured.
- PDF jobs can produce translated page PNGs with Chinese overlay.
- Existing text, docx, and Excel translation flows continue to work.
