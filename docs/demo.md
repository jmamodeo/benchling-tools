# Fixture demo

![Scripted playback of the offline fixture demo: an MCP read, two previews, one apply, a stale plan and a replay](demo.gif)

Each `>` shows an MCP tool name and its JSON arguments, followed by selected fields from the response. The server accepts the first plan, refuses the stale second plan and blocks a replay. For a real tenant, use [client configuration](setup.md) and approve only the preview you intend to apply.

The picture and [asciinema cast](demo.cast) show one run of `uv run python scripts/demo.py`. The script uses an in-memory MCP client, the real server and `tests/fake_benchling.py` with mock HTTP. No real credentials or network are involved. `scripts/render_demo.py` builds both files from that transcript. The cast is scripted playback, not a capture from the asciinema recorder. Plan IDs differ on every run.

<!-- demo-transcript:start -->
```console
# 1. Read an entry (responses trimmed for readability)

> entry_inspect {
  "reference": "etr_abc123"
}
{
  "ok": true,
  "data": {
    "version_id": "ver_1",
    "project_id": "src_abc123"
  }
}

# 2. Preview two changes against the same entry version

> changes_plan {
  "entry": "etr_abc123",
  "family": "table",
  "spec": {
    "operation": "set_cells",
    "table_part_id": "docpart_table1",
    "updates": [
      {
        "row": 0,
        "column": 1,
        "value": "1.25"
      }
    ]
  }
}
{
  "ok": true,
  "data": {
    "id": "50206812bed644cea76cf8792ccecea9",
    "preconditions": {
      "entry_version": "ver_1",
      "entry_id": "etr_abc123"
    },
    "warnings": [
      "Updating a cell or appending rows resets table evaluation until Benchling evaluates the table again"
    ]
  }
}

> changes_plan {
  "entry": "etr_abc123",
  "family": "table",
  "spec": {
    "operation": "set_cells",
    "table_part_id": "docpart_table1",
    "updates": [
      {
        "row": 0,
        "column": 1,
        "value": "1.50"
      }
    ]
  }
}
{
  "ok": true,
  "data": {
    "id": "1fc0e0b6d3c1457c8fe7319fdde1cc97",
    "preconditions": {
      "entry_version": "ver_1",
      "entry_id": "etr_abc123"
    },
    "warnings": [
      "Updating a cell or appending rows resets table evaluation until Benchling evaluates the table again"
    ]
  }
}

remote writes so far: 0

# 3. Apply only the approved first preview

> changes_apply {
  "plan_id": "50206812bed644cea76cf8792ccecea9"
}
{
  "ok": true,
  "data": {
    "journal": {
      "status": "succeeded"
    }
  }
}

# 4. The second preview is stale

> changes_apply {
  "plan_id": "1fc0e0b6d3c1457c8fe7319fdde1cc97"
}
{
  "ok": false,
  "error": {
    "code": "conflict",
    "message": "Entry version changed after the plan was created",
    "retryable": false,
    "details": {
      "expected": "ver_1",
      "actual": "ver_2"
    }
  }
}

# 5. The first plan cannot be applied twice

> changes_apply {
  "plan_id": "50206812bed644cea76cf8792ccecea9"
}
{
  "ok": false,
  "error": {
    "code": "conflict",
    "message": "Plan has already been applied or attempted",
    "retryable": false,
    "details": {
      "plan_id": "50206812bed644cea76cf8792ccecea9",
      "status": "succeeded"
    }
  }
}

remote writes in total: 1
```
<!-- demo-transcript:end -->
