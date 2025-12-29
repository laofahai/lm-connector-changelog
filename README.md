# Changelog Connector

Collects RSS/Atom/Markdown changelogs and stores full originals locally.
The host stores only summaries/index entries and can request raw content via `get_raw`.

## Config

Example connector config:

```json
{
  "connector_id": "changelog",
  "enabled": true,
  "config": {
    "sources": [
      {
        "kind": "github",
        "repo": "anthropics/claude-code",
        "name": "Claude Code",
        "enabled": true,
        "max_entries": 20
      },
      {
        "kind": "url",
        "url": "https://raw.githubusercontent.com/anthropics/claude-code/refs/heads/main/CHANGELOG.md",
        "format": "markdown",
        "enabled": true,
        "max_entries": 20
      }
    ],
    "summary_prompt_hint": "Summarize changes with Added/Fixed/Breaking sections."
  }
}
```

## Raw content

`get_raw` expects the `raw_id` stored in `metadata.raw_id` for each collected item.

## Storage

Raw content and state are stored in:

```
<connector_root>/data/changelog.db
```
