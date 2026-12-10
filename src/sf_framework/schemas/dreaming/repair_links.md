## Link orphan evidence workflow

For `phase: lint`, review the orphan evidence in the current Wiki draft, then submit one update.

1. **Inspect the orphan evidence.** Use `sf_wiki_read` to inspect the paths in the request's `orphan_evidence` list.
   - When a claim needs verification, call `sf_raw_tool_result` with `raw/<attempt-id>` as `path` and the evidence page's `tool_call_id`.
   - When a claim depends on a saved file, use `sf_raw_list` and a viewer if the session provides them.

2. **Compare the evidence with relevant active experiences.**
   - Read the complete `wiki/index.md` with `sf_wiki_read`, following `next_offset` as needed. Use the index entries to select active experiences with related applicability or strategies.
   - Read those experience pages and compare their applicability, strategy, and exceptions with the observations in the orphan evidence. Follow their evidence links when the comparison depends on a detail.
   - Add a link under `## Evidence` when the observation supports the strategy under its stated conditions. Add a link under `## Counterexamples` when those conditions hold, the executor follows the strategy, and the result conflicts with its expected effect.
   - Create an active experience when the evidence supports a distinct reusable decision. State when the strategy applies and what the executor should do. Link the evidence using `../evidences/<id>.md`.

3. **Submit the repairs.** Use `sf_submit` to submit the edits with the complete experience index in `update_index` and a short summary of the repairs in `append_log`.

When this review yields no Wiki edits, call `sf_submit` with the unchanged complete `wiki/index.md` in `update_index` and a short explanation in `append_log`. Omit the page edit and keyword fields when they are empty.
