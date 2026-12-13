

<!-- AgentSkills Common Rules: BEGIN -->
Read and follow `.agentskills/AGENTS.md` before project work.
`::<name> [arguments]` means: use the AgentSkills skill of that name (`.agentskills/skills/<name>/SKILL.md`); if your tool has not loaded it, read that file before acting. Repository-specific .agents/rules.md is optional; do not create placeholders. Missing required references and unresolved conflicts block processing.
Six names use a different folder: `::plan` is `.agentskills/skills/task-plan/SKILL.md`, `::review` is `.agentskills/skills/change-review/SKILL.md`, `::run` is `.agentskills/skills/run-task/SKILL.md`, `::status` is `.agentskills/skills/task-status/SKILL.md`, `::model` is `.agentskills/skills/model-config/SKILL.md` and `::help` is `.agentskills/skills/kit-help/SKILL.md` (the folder names task-plan, change-review, run-task, task-status and model-config are accepted as aliases; write the short names in guidance). Use `::help` for the nine skills (plan, run, review, test, merge, ask, status, model, help); a removed name (for example `::impl`, `::fix`, `::check`, `::publish`, `::multi-run`, `::pr-review` or `::inspect`) gets its replacement from `::help` and is not run in its place. Preserve project-specific instructions.
<!-- AgentSkills Common Rules: END -->
