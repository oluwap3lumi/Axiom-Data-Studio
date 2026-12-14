# Qualitative workspace (P5C)

Pure functions live in `packages/engine/src/axiom_engine/qualitative/`, the API in `routes/qualitative.py`, and the tables in migration `0008_qualitative`. No new dependencies. Nothing is sent outside the machine.

## Documents

| Topic | Rule |
|---|---|
| Sources | Plain text (pasted, or a UTF-8 `.txt` file), or one document per row of an imported dataset: a text column, a respondent id column and optional attribute columns. CSV transcripts therefore go through the normal validated import. |
| Immutability | The exact text is stored as a checksummed blob, including line endings and combining characters. There is no edit endpoint. |
| Versions | The respondent or source id is the version key. Adding the same id with different text or attributes creates a new version. Identical content is reported as unchanged. |
| Refused | Empty or duplicate respondent ids; more than 5,000 rows per import; more than 2,000,000 characters per document; NUL characters; text that is not valid Unicode. Rows with empty text are skipped and counted. |

## Codebook

Codes form a hierarchy of at most 6 levels below the top. Each has a name, a definition and optional keywords.
- Every save creates a **new revision**: a full snapshot plus a list of what changed. Earlier revisions are never modified.
- Code ids survive renames and moves.
- Codes cannot be deleted, only **retired**, because evidence refers to them. Retired codes accept no new evidence.
- Saving from an outdated revision is refused (`codebook_revision_conflict`).

## Evidence

An annotation stores the document version, `start` and `end`, a copy of the quote, its SHA-256, the codebook revision, the coder and a memo.
- **Offsets count Unicode code points**, not bytes or UTF-16 units. The browser converts its selections, and the server refuses any quote that differs from the stored text at those offsets (`span_mismatch`).
- Evidence stays on the document version it was made on.
- Evidence is never deleted. Approved passages can be retracted; the record remains.

| Status | Meaning | Counted |
|---|---|---|
| approved | applied by a person, or a suggestion a person approved | yes |
| suggested | machine suggestion awaiting review | no |
| rejected / retracted | reviewed and turned down / withdrawn | no |

**Machine suggestions** are whole-word, case-insensitive matches of the codebook's own keywords. There is no model. Each request needs explicit consent (`consent_required` otherwise). Suggestions keep `origin = machine` and the matching rule after approval.

## Analysis

Counts cover approved evidence on the latest version of each document, for codes that are not retired. Whatever is left out (unreviewed suggestions, older versions, retired codes) is reported as a count beside the results.
- **Co-occurrence:** either documents containing both codes, or pairs of overlapping passages. The diagonal counts documents or passages with the code.
- **Codes by attribute:** documents with the code per attribute value, and their share of that group's documents. Missing attributes form their own group. These are descriptive; no significance test is offered.

## Exports

- Codebook: CSV (current revision) or JSON (all revisions).
- Evidence: CSV or JSON, approved only by default or with all statuses. Rows carry document id, version and hash, offsets, quote and quote hash, origin, status and revision.

Every quote is checked against the stored text again before export; a mismatch stops the export. CSV cells are protected against spreadsheet formulas.

## Joining codes to a dataset (mixed methods)

Approved counts per respondent are joined to a dataset version on a key column you choose. Keys are compared as exact, case-sensitive text.
- Every dataset row is kept. Rows without a document get empty counts (not zero) and `has_document = false`.
- Documents without a dataset row are listed.
- Duplicate keys in the dataset are refused.
- The result is a new immutable dataset version that records the codebook revision and the join report.

## Validation

| Requirement (Build.md P5 gate) | Test |
|---|---|
| Spans resolve to exact original immutable text | `test_spans_resolve_to_exact_immutable_text`: text with CRLF, an emoji and a combining accent; UTF-16 offsets refused; evidence stays on version 1 after version 2 is added; tampered evidence stops the export |
| Codebook revisions preserve history | `test_codebook_revisions_preserve_history`: revision 1 is unchanged after a rename and a retirement; deletion and stale saves are refused |
| Exports match annotations | `test_exports_match_annotations`: field by field, and against the source text |
| Suggestions never appear as approved codes | `test_suggestions_need_consent_and_never_count_until_approved` |
| Mixed-method join checked | `test_csv_transcripts_crosstab_and_mixed_join`, `tests/qualitative/test_mixed.py`: matches, misses on both sides, native types, duplicate keys |

Co-occurrence and cross-tab numbers are checked against hand counts. The browser test `p5c-qualitative.spec.ts` covers the whole flow.

## Not included

PDF and DOCX extraction, topic models, agreement between coders, audio or video, and importing projects from other tools. Build.md lists the first three as later work.
