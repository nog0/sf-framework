## Consolidate experiences workflow

For `phase: consolidate`, review the current Wiki draft, then submit one update.

1. **Review active experiences.** Read the complete `wiki/index.md` with `sf_wiki_read`, following `next_offset` as needed. Use the request's `active_experience_ids` to select the experience pages to read.

2. **Merge equivalent active experiences.** Call `sf_experience_merge` with the source IDs in `sources` and a source ID or a new lowercase hyphenated ID in `target`.
   - Supply the complete target page in `content`, preserving all supporting evidence and counterexamples.
   - Use the combined evidence to define the target page's `## Applies when`, `required_tools`, and `## Exceptions`.
   - Set `keyword` to a source topic, or introduce a new term and describe it in `keyword_description`. The tool replaces or creates the target and retires the other sources with links to it.
   - After each successful merge, use the complete returned `active_experience_ids` and `keyword_references` to choose sources for subsequent merges. Use the returned `keywords` and `archived_keywords` mappings when their respective change flags are true.

3. **Submit the consolidation.** Call `sf_submit` with the remaining edits, the complete index from the current draft in `update_index`, and a short summary of the changes in `append_log`. Submit even when the draft contains only merges.

When this review yields no Wiki edits, call `sf_submit` with the unchanged complete `wiki/index.md` in `update_index` and a short explanation in `append_log`. Omit the page edit and keyword fields when they are empty.
