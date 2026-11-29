<!-- Tool description lookup_product v1 (S3-07, decision 23), served by our MCP server (the SDS
registry). The "## description" text is the tool's description, and each "- name:" line under
"## arguments" becomes that argument's description in the JSON schema (factory_docs.tools). Not
sent: this comment. A file is never edited after it has been measured: a change is a new
version, listed in prompts/CHANGELOG.md. -->

## description
Look up a product in the SDS registry by its name. The registry holds one structured record per safety data sheet in the corpus (35 SDS), extracted earlier: product name, language, signal word, physical state, flash point, UN number, revision date, hazard statements (code and text) and the section 3 components (name, CAS number, concentration).

Call it for a fact about a named product that is one of those fields, for example its flash point, UN number or hazard codes. Do not call it for anything else in the SDS (storage, first aid, exposure limits, disposal), for documents that are not safety data sheets, or to search by topic: use the document search for those. Use find_by_cas when you have a CAS number instead of a product name.

The name may be the full trade name or some of its words, in any letter case and word order. Extra words, such as a brand the record name leaves out, are fine when every word of the record name is in your text. Records are found by the words of the name, not by meaning or spelling variants, so if nothing matches, try a shorter form of the name once.

Returns JSON: `records` (at most 5, each with `doc_id` and the fields above; a range has `min`, `max` and `unit`, and null means the SDS does not state it), `more` (more records matched than were returned), `withheld` and `withheld_groups` (matches you are not allowed to see) and `message` (what to do next). Cite a record by its `doc_id`.

Access: some records need an access group this caller does not have. They are never shown, and when every match is one of them the reply is an `access_denied` error. Then do not look for the same data in another way, through another tool, the document search or what you know: tell the user that access to the record was denied and that you cannot answer from it.

## arguments
- name: The product name as the user wrote it, for example "PressurePro Systempflege RM 110". 3 to 100 characters.
