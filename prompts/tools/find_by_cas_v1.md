<!-- Tool description find_by_cas v1 (S3-07, decision 23), served by our MCP server (the SDS
registry). The "## description" text is the tool's description, and each "- name:" line under
"## arguments" becomes that argument's description in the JSON schema (factory_docs.tools). Not
sent: this comment. A file is never edited after it has been measured: a change is a new
version, listed in prompts/CHANGELOG.md. -->

## description
Find the products in the SDS registry that list a substance with this CAS number among their section 3 components. The registry holds one structured record per safety data sheet in the corpus (35 SDS), extracted earlier: product name, language, signal word, physical state, flash point, UN number, revision date, hazard statements and components.

Call it when the user gives a CAS number and asks which products contain that substance, or asks about the products that contain it. Do not call it with a substance name (it takes CAS numbers only), and do not call it to find one named product: use lookup_product for that. Only the main CAS number of each component is in the registry, and some components have none, so an empty result means that no record lists this number, not that no product contains the substance.

Returns JSON: `records` (at most 5, each with `doc_id`, the fields above and its `components`), `more` (more records matched than were returned), `withheld` and `withheld_groups` (matches you are not allowed to see) and `message` (what to do next). Cite a record by its `doc_id`.

Access: some records need an access group this caller does not have. They are never shown, and when every match is one of them the reply is an `access_denied` error. Then do not look for the same data in another way, through another tool, the document search or what you know: tell the user that access to the record was denied and that you cannot answer from it. When only some matches are withheld, answer from the records you got and say that the others were withheld.

## arguments
- cas: The CAS number, digits and hyphens only, for example 7727-37-9. A number with a wrong check digit is refused.
