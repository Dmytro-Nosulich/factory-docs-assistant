<!-- Tool description search_corpus v2 (S3-10): v1 plus `superseded_by`, and the corpus count with D078. The "## description" text is the tool's
description, and each "- name:" line under "## arguments" becomes that argument's description
in the JSON schema (factory_docs.tools). Not sent: this comment. A file is never edited after
it has been measured: a change is a new version, listed in prompts/CHANGELOG.md. -->

## description
Search the document corpus and return the chunks that best match a query, best first. The corpus holds 70 industrial documents in several languages: safety data sheets, manuals, datasheets, certificates, declarations, hazard notices, regulations and guides.

Call it when the answer has to come from the documents: a value, a limit, a rule, a procedure, a hazard, or what a document says. If the results do not answer the question, call it again with other words, in the document's language, or with a filter. Do not call it for greetings, for questions about this conversation, or for facts already in an earlier result.

Returns JSON:
- `hits`: each with `chunk_id`, `doc_id`, `title`, `section`, `pages` (null for formats without pages), `date` (the document's version or date), `supersedes` (the ID of the older document this one replaces, or null), `superseded_by` (the ID of the newer document in the corpus that replaces this one, or null: a hit with an ID here is from an outdated version), `language`, `score` (higher is better) and `text`.
- `left_out`: how many lower-ranked hits did not fit the size limit.
- `weak_match`: true when even the best hit scores below `threshold`. The chunks then probably do not answer the query: search again, or say that the documents do not answer it.
- An empty `hits` list: nothing matches the filters.

Cite a chunk by its `chunk_id`.

## arguments
- query: What to look for, as a short question or key words, in any language. Write product names, CAS numbers and codes such as H226 or UN 1263 as they appear in documents.
- doc_types: Only documents of these types. Leave empty for all types.
- languages: Only documents in these languages (ISO 639-1 codes; mul is a multilingual document). A document in German and English counts as both. Leave empty for all languages.
- since: Only documents dated on or after this day (YYYY-MM-DD). Undated documents drop out.
- until: Only documents dated on or before this day (YYYY-MM-DD). Undated documents drop out.
- latest_only: true leaves out every document that a newer version in the corpus replaces.
