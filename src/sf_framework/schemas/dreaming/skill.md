## Propose a Skill Workflow

For `phase: skill`, use the current Wiki and Skill history to decide whether a Skill change is supported.

1. **Review the Wiki index and Skill history.** Use `sf_wiki_read` to read the complete `wiki/index.md` and `wiki/skills/skill-history.md`, following `next_offset` as needed.
   - Use the index and the request's `active_experience_ids` and `active_skill_ids` to identify candidate strategies and existing Skills that cover them.
   - Check what earlier proposals changed and how they performed in validation. Build on accepted behavior. Revisit a rejected change when the proposal or its supporting evidence has changed in a way that justifies another evaluation.

2. **Check the evidence for the candidate.** Read the relevant experience and Skill pages with `sf_wiki_read`. Follow evidence links when you need to verify the conditions, the executor's action, or the observed result. Use observations from successful and failed attempts to decide when the procedure applies and which checks it needs. Inspect a saved input or output with an available viewer when its contents can resolve a specific question.
   - For a new or revised procedure, write steps the executor can repeat and check. Cite at least one active experience with supporting evidence in `experience_ids`. Cite other experiences when they provide relevant context.
   - In the Skill's `required_tools`, list only essential tools supported by evidence from a cited active experience. Use `required_tools: []` when the procedure has no tool dependency.
   - For a revision, choose an existing Skill from `active_skill_ids`.
   - If you find no Skill change supported by the available evidence, finish with a brief explanation.

3. **Submit one change to one Skill.** Call `sf_skill_submit` with the Skill name.
   - For `create`, include the complete `SKILL.md`. For `patch`, provide the smallest precise edits.
   - In `purpose`, explain which cited experiences justify the change and what executor behavior the change is meant to improve. When revisiting an earlier rejection, state what changed.

The framework records the proposal's purpose, cited experiences, edits, and validation outcome in `wiki/skills/skill-history.md`. Each validation task contributes a score to the mean. Execution errors, timeouts, and missing usable scores contribute zero. The framework accepts a candidate when its mean score meets or exceeds the historical best for that validation setup. The first evaluation uses the baseline mean as the threshold.
