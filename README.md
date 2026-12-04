<p align="center">
  <img alt="SQLParse" src="static/logo.svg" width="560">
</p>

<p align="center">
  <img alt="Lines of Code" src="https://aschey.tech/tokei/github/cmgoffena13/sqlparse?category=code">
  <a href="https://github.com/cmgoffena13/sqlparse/actions"><img alt="Build Status" src="https://github.com/cmgoffena13/sqlparse/actions/workflows/build-release.yml/badge.svg"></a>
  <img alt="License" src="https://img.shields.io/badge/license-MIT-informational?style=flat">
</p>

SQLParse is a SQLMesh project indexer that gives agents fast, accurate, and compact context while reducing token usage. It parses your SQLMesh project and stores those relationships in a local SQLite database.

> Recommendation: Enable SQLMesh's ``AmbiguousOrInvalidColumn`` linter rule to to get qualified column names and proper data types.

## Install MCP Server and Skill

macOS / Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/cmgoffena13/sqlparse/main/install.sh | sh
sqlparse install
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/cmgoffena13/sqlparse/main/install.ps1 | iex
sqlparse install
```

Installs (and overwrites) `~/.local/bin/sqlparse` on macOS/Linux, or `%LOCALAPPDATA%\sqlparse\sqlparse.exe` on Windows. From source: `make compile` → `dist/sqlparse`.

Run `sqlparse init` in your project directory to fully index the project. This greatly speeds up initial MCP server start time.

> Note: The SQLMesh project must match the binary Python version, 3.12, or issues could occur during 3rd party package imports to initialize the config.

## Tools

| Tool | Description |
| --- | --- |
| `list_catalogs` | Return every catalog (DEFAULT marked) with schema and table counts. |
| `list_schemas` | Return schema names in one catalog with table counts. |
| `list_models` | Return the model names in one schema. |
| `get_directory_tree` | Return the project's directory/file tree with line counts. |
| `search` | Full-text search model, query, and column names. |
| `get_model` | Return a model's SQL tree and relevant references. |
| `get_query` | Return a query's definition. |
| `get_query_schema` | Return a query's output schema. |
| `get_span_at_lines` | Return the SQLMesh element that covers a line range. |
| `get_test` | Return a test definition. |
| `get_macro` | Return a macro's definition and the model queries that use it. |
| `get_audit` | Return an audit's definition and the models that use it. |
| `get_signal` | Return a signal's definition and the models that use it. |
| `get_custom_materialization` | Return a custom materialization's definition and the models that use it. |
| `get_model_relations` | Return dependents or dependencies for one model. |
| `get_column_relations` | Return dependents or dependencies for one column. |

## Resources

| Resource | Description |
| --- | --- |
| `skill://sqlparse/SKILL.md` | Guided exploration skill for navigating SQLMesh projects. |
| `workspace://sqlparse/root` | Absolute path of the workspace this MCP server is indexing. |
| `stats://sqlparse/sessions` | Per-session markdown table of files with tool calls and a tokens-saved range. |

## Commands

| Command | Description |
| --- | --- |
| `install` | Register the MCP server in installed clients and write the skill. |
| `uninstall` | Remove the sqlparse MCP server, skill, indexes, and binary. |
| `update` | Replace the binary with the latest release (`--version` optional) and update the skill. |
| `init` | Fully index the workspace. |
| `mcp` | Start the MCP server (used by MCP host). |