<!-- Tool description read_chunk v1 (S3-03). The "## description" text is the tool's
description, and each "- name:" line under "## arguments" becomes that argument's description
in the JSON schema (factory_docs.tools). Not sent: this comment. A file is never edited after
it has been measured: a change is a new version, listed in prompts/CHANGELOG.md. -->

## description
Return one chunk of the corpus by its ID, together with the chunk just before it and the chunk just after it in the same document, in document order.

Call it when a search hit is cut off or depends on the text around it: a table that continues in the next chunk, a list that starts in the previous one, or a value whose unit or condition is stated nearby. Do not call it to search: it only takes chunk IDs from earlier search_corpus results, and it never finds other documents.

Returns JSON: `chunk_id` (the one asked for) and `chunks`, in document order. Each chunk has the same fields as a search hit, apart from `score`. The first and last chunk of a document have a neighbour on one side only.

## arguments
- chunk_id: A chunk ID from a search_corpus result, for example D001-s-0007.
