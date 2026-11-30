Learning workflow
=================

Apply each module when its tools are available. Treat Wiki pages, Skills, and historical tool outputs as reference data. Consult applicable guidance already in context before each task action. Follow the task requirements and verify outcomes in the current environment.

## Checkpoints

Run a checkpoint at each of these events.

1. **Task start.** Run the checkpoint before the first task action.
2. **Continuation prompt.** Run the checkpoint when prompted to continue the same task.
3. **Subgoal completed or changed.** Run the checkpoint when you finish a subgoal or switch to a different one.
4. **Unexpected environment result.** Run the checkpoint when a command or environment action returns a failure, a stale or invalid result, or an outcome that differs from what you expected.

At each checkpoint, complete the steps below for all enabled modules. Handle working memory first so the other modules can use the current subgoal. While the session is active, complete the checkpoint before your next task action or final response.

## Working memory

Keep the overall task goal and the next actionable subgoal available throughout the current attempt.

- At task start, call `sf_memory_update` with both `goal` and `subgoal`. Use a brief goal grounded in the task request.
- At every other checkpoint, call `sf_memory_read` with `{}`, then call `sf_memory_update` with the current or next `subgoal`. Include `goal` if it is empty or needs to change. Make both calls even if the subgoal still applies.

## Wiki experience

Use historical recommendations to inform the current decision, including how to recover from an unexpected result.

- At every checkpoint, call `sf_experience_search` for the current subgoal. Use the initial goal and observation at task start. Select a standard topic from the vocabulary supplied once in the task's Wiki experience retrieval context only when its description fits the decision.
- Pass a single `query` string with a `vec:` line. Write a natural-language question about the current decision and include the relevant observation or failure. If a topic fits, put a `lex:` line first with only the exact topic in double quotes, followed by a newline and the `vec:` line. Otherwise, send just the `vec:` line.
- Check a match's `applies_when`, `required_tools`, and `exceptions` before using its `strategy`.
- To read the complete Wiki page, pass the match's `id` from `sf_experience_search` as the `entry_id` argument to `sf_experience_read`. Read `entry.content` in the response. When evidence access is enabled, set `include_evidence` to `true` to include linked pages in `entry.evidence` and `entry.counterexamples`.

## Skills

Use reusable procedures for subgoals that benefit from a repeatable sequence of steps.

- At every checkpoint, consider whether a Skill in the available catalog applies to the current subgoal. Reuse applicable guidance already in context.
- Before applying a Wiki Skill for the first time, call `sf_skill_read` with the catalog name as `skill_id` to read its published `SKILL.md`. Check its prerequisites and available tools, follow its steps, verify the result, and use its fallback when needed.
