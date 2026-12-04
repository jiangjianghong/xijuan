# Task 2 Self-Review and Evidence

## Scope

Implemented runtime Skill discovery/loading and the document-research Skill only. Changed files:

- xijuan_agent/skills.py
- xijuan_agent/skills/document-research/SKILL.md
- tests/test_agent_skills.py

No Agent loop, router, schema, event, or UI files were changed. The allowlist is exactly search_context, search_rule, search_chunk_db, search_bm25, search_vector_db, search_page, list_sections, read_section, list_tables, and read_table; it excludes search_section and search_table.

## Spec Clarification

The binding clarification specifies that allowed-tools is a space-separated YAML string, not a YAML list. The loader now rejects non-string values and splits the string on whitespace before checking registered tool names. The checked-in Skill uses the exact required value: allowed-tools: search_context search_rule search_chunk_db search_bm25 search_vector_db search_page list_sections read_section list_tables read_table.

## Self-Review

- SkillMetadata and LoadedSkill are frozen dataclasses with the required fields.
- Discovery scans direct child directories in deterministic name order. It reads each file only through the closing frontmatter delimiter and does not read the body.
- Names are restricted to 1-64 lowercase letters, digits, and single hyphen separators; the metadata name must match the directory.
- Empty or whitespace-only and over-1024-character descriptions, malformed or missing frontmatter, invalid allowed-tools types, unknown tools, and duplicate discovered metadata names are rejected.
- The tool registry is imported lazily from xijuan_agent.tools, not from the Agent loop module.
- Resolved root containment is checked for the Skill directory and SKILL.md during discovery and activation. Invalid activation names and escaped paths raise ValueError.
- Activation reads the full file, returns its body and validated tuple allowlist, and hashes its raw content with SHA-256.
- The Skill guides tool selection, comparison across referenced PDFs, source verification, and reading body, section, and table evidence.

## Test Evidence

- Initial RED before implementation: uv run pytest tests/test_agent_skills.py -v failed during collection with ModuleNotFoundError for xijuan_agent.skills.
- Clarification RED: after changing fixtures to the string format and adding list/non-string rejection cases, uv run pytest tests/test_agent_skills.py -v failed because the current list-only loader rejected the string fixture and accepted the YAML list.
- GREEN: uv run pytest tests/test_agent_skills.py -v passed: 23 passed.
- Production-loader assertions confirm discovery returns document-research and activation returns the exact ten-tool tuple.

## Test Note

Two filesystem directories cannot both have frontmatter names matching their distinct directory names. The duplicate-name defense is exercised by returning duplicate metadata for distinct child directories; directory/frontmatter mismatch is tested separately.

## Residual Scope

This task provides discovery and loading APIs only. Wiring discovery into startup schemas or exposing activation behavior belongs to subsequent tasks and was intentionally not changed here.
