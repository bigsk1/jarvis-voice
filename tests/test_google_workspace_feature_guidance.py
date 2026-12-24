"""Workspace feature discovery and upstream argument contracts without Google calls."""

import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator"))

import test_mcp_discovery_graceful as discovery_helpers
from google_workspace import normalize_workspace_result, project_workspace_data
from mcp_client import MCPRemoteClient
from router_v2 import expand_prerequisite_tool_names

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "mcp_google_workspace_"


def _nullable(kind: str) -> dict:
    return {"anyOf": [{"type": kind}, {"type": "null"}], "default": None}


# Representative added fields from the tagged upstream schemas. The local
# metadata must supplement discovery without replacing those schemas.
FEATURE_PARAMETERS = {
    "search_gmail_messages": {
        "query": {"type": "string"},
        "include_headers": {"type": "boolean", "default": False},
        "group_by_thread": {"type": "boolean", "default": False},
    },
    "inspect_doc_structure": {
        "document_id": {"type": "string"},
        "find_text": {"type": "string"},
    },
    "get_events": {
        "event_types": {"type": "array", "items": {"type": "string"}},
        "order_by": {"type": "string", "enum": ["startTime", "updated"]},
    },
    "get_contact": {
        "contact_id": {"type": "string"},
        "raw": {"type": "boolean", "default": False},
    },
    "manage_contact": {
        "action": {"type": "string"},
        "contact_id": {"type": "string"},
        "person": {"type": "object", "additionalProperties": True},
        "file_path": {"type": "string"},
    },
    "get_gmail_message_content": {
        "message_id": {"type": "string"},
        "body_format": {"type": "string", "enum": ["text", "html", "raw"], "default": "text"},
        "format": {"type": "string", "enum": ["full", "metadata"], "default": "full"},
        "full": {"type": "boolean", "default": False},
        "include_headers": {"type": "boolean", "default": True},
        "include_links": {"type": "boolean", "default": False},
        "page_offset": _nullable("integer"),
        "page_size": {"type": "integer", "default": 20000},
        "expected_sha256": _nullable("string"),
    },
    "get_gmail_messages_content_batch": {
        "message_ids": {"type": "array", "items": {"type": "string"}},
        "format": {"type": "string", "enum": ["full", "metadata"], "default": "full"},
        "body_format": {"type": "string", "enum": ["text", "html", "raw"], "default": "text"},
        "include_links": {"type": "boolean", "default": False},
    },
    "get_gmail_thread_content": {
        "thread_id": {"type": "string"},
        "body_format": {"type": "string", "enum": ["text", "html", "raw"], "default": "text"},
        "include_analysis": {"type": "boolean", "default": False},
        "include_links": {"type": "boolean", "default": False},
    },
    "get_gmail_threads_content_batch": {
        "thread_ids": {"type": "array", "items": {"type": "string"}},
        "body_format": {"type": "string", "enum": ["text", "html", "raw"], "default": "text"},
        "include_links": {"type": "boolean", "default": False},
    },
    "send_gmail_message": {
        "draft_id": {"type": "string"},
        "to": _nullable("string"),
        "subject": _nullable("string"),
        "body": _nullable("string"),
        "thread_id": _nullable("string"),
        "reply_all": {"type": "boolean", "default": False},
        "from_email": _nullable("string"),
        "direction": {"type": "string", "enum": ["auto", "ltr", "rtl"], "default": "auto"},
        "priority": {"type": "string", "enum": ["high", "normal", "low"], "default": "normal"},
        "quote_original": {"type": "boolean", "default": False},
    },
    "draft_gmail_message": {
        "action": {"type": "string", "enum": ["create", "update", "delete", "list"], "default": "create"},
        "draft_id": {"type": "string"},
        "query": {"type": "string"},
        "page_size": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100},
        "page_token": {"type": "string"},
        "clear_fields": {"type": "array", "items": {"type": "string",
                         "enum": ["to", "cc", "bcc", "subject", "attachments"]}},
        "to": _nullable("string"),
        "subject": _nullable("string"),
        "body": _nullable("string"),
        "thread_id": _nullable("string"),
        "reply_all": {"type": "boolean", "default": False},
        "direction": {"type": "string", "enum": ["auto", "ltr", "rtl"], "default": "auto"},
        "priority": {"type": "string", "enum": ["high", "normal", "low"]},
    },
    "read_sheet_values": {
        "spreadsheet_id": {"type": "string"},
        "range_name": {"type": "string", "default": "A1:Z1000"},
        "include_validation": {"type": "boolean", "default": False},
    },
    "modify_sheet_values": {
        "append": {"type": "boolean", "default": False},
        "spreadsheet_id": {"type": "string"},
        "range_name": {"type": "string"},
        "source_range": _nullable("string"),
        "paste_type": {"type": "string", "default": "PASTE_NORMAL"},
        "file_path": {"type": "string", "default": None},
    },
    "modify_doc_text": {
        "document_id": {"type": "string"},
        "start_index": _nullable("integer"),
        "end_index": _nullable("integer"),
        "text": _nullable("string"),
        "heading": _nullable("string"),
        "heading_level": _nullable("integer"),
        "tab_id": _nullable("string"),
        "end_of_segment": {"type": "boolean", "default": False},
        "write_mode": {"type": "string", "default": "EDIT"},
    },
    "find_and_replace_doc": {
        "document_id": {"type": "string"},
        "write_mode": {"type": "string", "default": "EDIT"},
    },
    "search_contacts": {
        "query": {"type": "string"},
        "source": {"type": "string", "enum": ["saved", "other"], "default": "saved"},
    },
    "get_doc_as_markdown": {
        "document_id": {"type": "string"},
        "tab_id": _nullable("string"),
        "include_colors": {"type": "boolean", "default": False},
        "suggestions_view_mode": {"type": "string", "default": "DEFAULT_FOR_CURRENT_ACCESS"},
        "heading": _nullable("string"),
        "heading_level": _nullable("integer"),
    },
    "get_doc_content": {
        "document_id": {"type": "string"},
        "tab_id": _nullable("string"),
        "preserve_context": {"type": "boolean", "default": False},
        "suggestions_view_mode": {"type": "string", "default": "DEFAULT_FOR_CURRENT_ACCESS"},
        "heading": _nullable("string"),
        "heading_level": _nullable("integer"),
    },
    "manage_calendar": {
        "action": {"type": "string"},
        **{name: _nullable("string") for name in (
            "summary", "description", "timezone", "role", "scope_value", "rule_id", "page_token",
        )},
        "calendar_id": {"type": "string", "default": "primary"},
        "scope_type": {"type": "string", "default": "user"},
        "send_notifications": {"type": "boolean", "default": True},
    },
    "create_sheet": {
        "spreadsheet_id": {"type": "string"},
        "sheet_name": _nullable("string"),
        "source_sheet_name": _nullable("string"),
        "insert_sheet_index": _nullable("integer"),
        "destination_spreadsheet_id": _nullable("string"),
    },
    "create_drive_file": {
        "file_name": {"type": "string"},
        "folder_id": {"type": "string", "default": "root"},
        "content": _nullable("string"),
        "mime_type": _nullable("string"),
        "fileUrl": _nullable("string"),
        "shortcut_target_id": _nullable("string"),
    },
    "list_contacts": {
        "page_size": {"type": "integer", "default": 100},
        "page_token": _nullable("string"),
        "sort_order": _nullable("string"),
        "request_sync_token": {"type": "boolean", "default": False},
        "sync_token": _nullable("string"),
    },
    "manage_event": {
        "action": {"type": "string"},
        "calendar_id": {"type": "string", "default": "primary"},
        "event_id": _nullable("string"),
        "this_and_following": {"type": "boolean", "default": False},
        **{name: _nullable("string") for name in (
            "color_id", "timezone", "start_timezone", "end_timezone", "start_time", "end_time",
            "destination_calendar_id", "send_updates",
        )},
    },
    "get_presentation": {
        "presentation_id": {"type": "string"},
        "action": {"type": "string", "default": "deck"},
        "page_id": _nullable("string"),
        "targets": {
            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}],
            "default": None,
        },
        "raw": {"type": "boolean", "default": False},
        "offset": {"type": "integer", "default": 0},
        "after": _nullable("string"),
    },
    "render_page_to_image": {
        "presentation_id": {"type": "string"},
        "page_object_id": {"type": "string"},
        "size": {"type": "string", "default": "MEDIUM"},
    },
    "get_drive_file_content": {
        "file_id": {"type": "string"},
        "offset": {"type": "integer", "default": 0},
        "full_content": {"type": "boolean", "default": False},
    },
    "batch_modify_gmail_message_labels": {
        name: {"type": "array", "items": {"type": "string"}, "default": None}
        for name in ("message_ids", "thread_ids", "add_label_ids", "remove_label_ids")
    },
    "format_sheet_range": {
        "spreadsheet_id": {"type": "string"},
        "range_name": {"type": "string"},
        **{name: _nullable("boolean") for name in (
            "merge_cells", "dropdown_strict", "clear_dropdown",
        )},
        **{name: _nullable("string") for name in (
            "merge_type", "borders", "border_style", "border_color",
        )},
        "dropdown_values": {
            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}],
            "default": None,
        },
    },
    "manage_sheet_tab": {
        "spreadsheet_id": {"type": "string"},
        "sheet_name": {"type": "string"},
        "action": {"type": "string"},
        "tab_color": _nullable("string"),
        "show_gridlines": _nullable("boolean"),
    },
    "manage_doc_tab": {
        "document_id": {"type": "string"},
        "tab_id": _nullable("string"),
        "action": {"type": "string", "enum": [
            "create", "rename", "delete", "populate_from_markdown",
        ]},
        "markdown_text": _nullable("string"),
        "replace_existing": {"type": "boolean", "default": True},
    },
    "debug_table_structure": {
        "document_id": {"type": "string"},
        "tab_id": _nullable("string"),
    },
    "copy_drive_file": {
        "file_id": {"type": "string"},
        "parent_folder_id": {"type": "string", "default": "root"},
        "copy_comments": {"type": "boolean", "default": False},
    },
    "import_to_google_doc": {
        "file_name": {"type": "string"},
        "content": _nullable("string"),
        "source_format": _nullable("string"),
    },
    "batch_update_doc": {
        "document_id": {"type": "string"},
        "write_mode": {"type": "string", "default": "EDIT"},
        "operations": {"type": "array", "items": {"anyOf": [{
            "type": "object", "properties": {
                "type": {"type": "string", "const": "insert_person"},
                "email": {"type": "string", "minLength": 1},
                "index": _nullable("integer"), "tab_id": _nullable("string"),
                "end_of_segment": {"type": "boolean", "default": False},
            }, "required": ["type", "email"],
        }, {
            "type": "object", "properties": {
                "type": {"type": "string", "const": "insert_date"},
                "date": {"type": "string"},
                "index": _nullable("integer"), "tab_id": _nullable("string"),
                "end_of_segment": {"type": "boolean", "default": False},
                "timezone": _nullable("string"),
            }, "required": ["type", "date"],
        }]}},
    },
    **{
        f"manage_{app}_comment": {
            f"{app}_id": {"type": "string"},
            "action": {"type": "string"},
            "comment_id": _nullable("string"),
            "comment_content": _nullable("string"),
            **({"cell": _nullable("string")} if app == "spreadsheet" else {}),
        }
        for app in ("document", "spreadsheet", "presentation")
    },
}


def _config() -> dict:
    return json.loads((ROOT / "config/mcp-servers.json").read_text())["mcpServers"][
        "google_workspace"
    ]


def _tools() -> list[dict]:
    names = json.loads((ROOT / "tests/fixtures/google_workspace_tool_names.json").read_text())[
        "tools"
    ]
    return [{
        "name": name,
        "description": f"Upstream {name} contract.",
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_google_email": {"type": "string"},
                **deepcopy(FEATURE_PARAMETERS.get(name, {})),
            },
            "required": ["user_google_email", *{
                "manage_calendar": ["action"],
                "search_gmail_messages": ["query"],
                "inspect_doc_structure": ["document_id"],
                "get_contact": ["contact_id"],
                "manage_contact": ["action"],
                "get_doc_content": ["document_id"],
                "get_doc_as_markdown": ["document_id"],
                "get_presentation": ["presentation_id"],
                "read_sheet_values": ["spreadsheet_id"],
                "create_sheet": ["spreadsheet_id"],
                "create_drive_file": ["file_name"],
                "modify_sheet_values": ["spreadsheet_id", "range_name"],
            }.get(name, [])],
        },
    } for name in names]


class _FeatureClient(discovery_helpers.FakeRemoteClient):
    def __init__(self):
        super().__init__()
        self.name = "google_workspace"
        self.tool_defaults = {"user_google_email": "dedicated@example.test"}

    def list_tools(self):
        return _tools()


def _registry(profile_overrides: dict | None = None):
    return discovery_helpers.TestMCPDiscoveryGraceful()._build_registry(
        _FeatureClient(), tool_metadata=_config()["tool_metadata"],
        profile_overrides=profile_overrides,
    )


@pytest.mark.parametrize("tool_name", FEATURE_PARAMETERS)
def test_feature_metadata_preserves_provider_schemas_and_account_binding(tool_name):
    registry = _registry()
    schema = registry.get_tool(PREFIX + tool_name)
    assert schema is not None
    assert schema.description.endswith(f"Upstream {tool_name} contract.")
    expected = {name: contract for name, contract in FEATURE_PARAMETERS[tool_name].items()
                if name != "file_path"}
    properties = schema.parameters["properties"]
    bridge_fields = {
        "get_gmail_message_content": {"stash", "stash_space_id"},
        "create_drive_file": {"stash_ref"},
        "modify_sheet_values": {"stash_ref"},
        "manage_contact": {"stash_ref"},
    }.get(tool_name, set())
    assert properties.keys() == expected.keys() | bridge_fields
    for name, contract in expected.items():
        assert {key: properties[name][key] for key in contract} == contract
    projections = [
        schema.to_openai_format()["function"]["parameters"],
        schema.to_anthropic_format()["input_schema"],
    ]
    for parameters in projections:
        assert expected.keys() <= parameters["properties"].keys()
        assert "user_google_email" not in parameters["properties"]
        if tool_name == "manage_calendar":
            assert parameters["required"] == ["action"]
    if "direction" in expected:
        assert projections[0]["properties"]["direction"]["enum"] == ["auto", "ltr", "rtl"]
    assert schema.permissions["dangerous"] is True
    assert schema.permissions["auto_approve"] is True


def test_sheet_import_guidance_exposes_the_stash_file_source():
    schema = _registry().get_tool(PREFIX + "modify_sheet_values")
    assert schema is not None
    assert "stash_ref" in schema.parameters["properties"]
    assert "file_path" not in schema.parameters["properties"]
    assert "UTF-8 CSV or TSV" in schema.description
    assert "value_input_option=RAW" in schema.description
    assert "Public URLs" not in schema.description


@pytest.mark.parametrize(("tool_name", "argument"), [
    ("search_gmail_messages", {"query": "in:inbox", "group_by_thread": True, "include_headers": True}),
    ("draft_gmail_message", {"action": "list", "query": "subject:fixture", "page_size": 5}),
    ("draft_gmail_message", {"action": "update", "draft_id": "r-123", "clear_fields": ["cc"]}),
    ("draft_gmail_message", {"action": "delete", "draft_id": "r-123"}),
    ("send_gmail_message", {"draft_id": "r-123"}),
    ("inspect_doc_structure", {"document_id": "doc-123", "find_text": "Budget"}),
    ("modify_sheet_values", {"spreadsheet_id": "sheet-123", "range_name": "Budget!A:C",
                             "append": True, "values": [[1, 2, 3]]}),
    ("get_events", {"event_types": ["birthday", "fromGmail"], "order_by": "updated"}),
    ("get_contact", {"contact_id": "c123", "raw": True}),
    ("manage_contact", {"action": "update", "contact_id": "c123", "person": {"events": []}}),
    ("get_drive_file_content", {"file_id": "file-123", "offset": 3200, "full_content": False}),
    ("get_gmail_message_content", {
        "message_id": "18abc123", "page_offset": 0, "page_size": 1800,
        "body_format": "text", "include_links": True,
    }),
    ("get_gmail_message_content", {
        "message_id": "18abc123", "page_offset": 1800, "page_size": 1800,
        "expected_sha256": "a" * 64, "body_format": "text", "include_links": True,
    }),
    ("get_gmail_message_content", {
        "message_id": "18abc123", "include_links": True,
        "include_headers": False, "body_format": "text", "format": "full",
    }),
    ("get_gmail_message_content", {
        "message_id": "18abc123", "include_headers": False,
        "body_format": "raw", "full": True,
    }),
    ("get_gmail_messages_content_batch", {
        "message_ids": ["18abc123"], "include_links": True, "body_format": "text",
    }),
    ("get_gmail_thread_content", {
        "thread_id": "18def456", "include_links": True, "body_format": "text",
    }),
    ("get_gmail_threads_content_batch", {
        "thread_ids": ["18def456"], "include_links": True, "body_format": "text",
    }),
    ("manage_event", {
        "action": "update", "event_id": "series123_20271101T170000Z",
        "this_and_following": True, "summary": "Updated future meetings",
    }),
    ("batch_update_doc", {
        "document_id": "doc-123", "operations": [
            {"type": "insert_person", "email": "person@example.test", "tab_id": "t.1", "end_of_segment": True},
        ],
    }),
    *[
        (f"manage_{app}_comment", {
            f"{app}_id": "owned-file-123", "action": action, "comment_id": "comment-123",
            **({"comment_content": "Corrected comment"} if action == "update" else {}),
        })
        for app in ("document", "spreadsheet", "presentation") for action in ("update", "delete")
    ],
    ("manage_doc_tab", {
        "document_id": "doc-123", "tab_id": "t.1", "action": "populate_from_markdown",
        "markdown_text": "| Name | Status |\n| --- | --- |\n| Test | Open |",
        "replace_existing": False,
    }),
    ("format_sheet_range", {
        "spreadsheet_id": "sheet-123", "range_name": "Report!A1:C1",
        "merge_cells": True, "merge_type": "MERGE_ALL", "borders": "outer",
        "border_style": "SOLID", "border_color": "#000000",
        "dropdown_values": ["Open", "Done"], "dropdown_strict": False,
        "clear_dropdown": False,
    }),
    ("manage_sheet_tab", {
        "spreadsheet_id": "sheet-123", "sheet_name": "Report", "action": "style",
        "tab_color": "#FF0000", "show_gridlines": False,
    }),
    ("copy_drive_file", {
        "file_id": "doc-123", "parent_folder_id": "folder-123", "copy_comments": True,
    }),
    ("batch_modify_gmail_message_labels", {
        "thread_ids": ["1abc", "2def"], "remove_label_ids": ["INBOX"],
    }),
    ("send_gmail_message", {
        "to": "recipient@example.test", "subject": "Test", "body": "Hello",
        "direction": "rtl", "include_signature": False, "priority": "high",
    }),
    ("draft_gmail_message", {
        "to": "recipient@example.test", "subject": "Test", "body": "Hello",
        "direction": "ltr", "priority": "low",
    }),
    ("send_gmail_message", {
        "thread_id": "thread-123", "body": "Reply with inherited subject", "reply_all": True,
    }),
    ("draft_gmail_message", {
        "thread_id": "thread-123", "body": "Unsent reply with inherited subject", "reply_all": True,
    }),
    ("modify_doc_text", {
        "document_id": "doc-123", "heading": "Results", "heading_level": 2,
        "tab_id": "t.1", "text": "**Additional result**", "end_of_segment": True,
    }),
    ("modify_sheet_values", {
        "spreadsheet_id": "sheet-123", "source_range": "Budget!A2:C2",
        "range_name": "'Budget copy'!A3", "paste_type": "PASTE_FORMULA",
    }),
    ("modify_doc_text", {
        "document_id": "doc-123", "heading": "Results", "text": "New line only",
        "end_of_segment": True,
    }),
    ("get_doc_as_markdown", {
        "document_id": "doc-123", "tab_id": "t.1", "include_colors": True,
        "suggestions_view_mode": "PREVIEW_WITHOUT_SUGGESTIONS",
    }),
    *[(tool_name, {
        "document_id": "doc-123", "tab_id": "t.1", "heading": "Results", "heading_level": 2,
    }) for tool_name in ("get_doc_content", "get_doc_as_markdown")],
    ("get_doc_content", {
        "document_id": "doc-123", "tab_id": "t.1", "heading": "Results", "preserve_context": True,
    }),
    ("manage_calendar", {
        "action": "create", "summary": "Project calendar", "description": "Fixture",
        "timezone": "America/Los_Angeles",
    }),
    ("manage_calendar", {
        "action": "list_sharing", "calendar_id": "calendar-123", "page_token": "next-page",
    }),
    ("manage_calendar", {
        "action": "share", "calendar_id": "calendar-123", "role": "reader",
        "scope_type": "user", "scope_value": "reader@example.test", "send_notifications": False,
    }),
    ("manage_calendar", {
        "action": "update_sharing", "calendar_id": "calendar-123",
        "rule_id": "user:reader@example.test", "role": "writerWithoutPrivateAccess",
        "send_notifications": False,
    }),
    ("manage_calendar", {
        "action": "unshare", "calendar_id": "calendar-123", "rule_id": "user:reader@example.test",
    }),
    ("create_sheet", {
        "spreadsheet_id": "source-123", "source_sheet_name": "Budget",
        "destination_spreadsheet_id": "destination-456", "sheet_name": "Copied Budget",
        "insert_sheet_index": 0,
    }),
    ("create_drive_file", {
        "file_name": "Report shortcut", "folder_id": "folder-123", "shortcut_target_id": "report-456",
    }),
    ("list_contacts", {"request_sync_token": True, "page_size": 50, "page_token": "next-page"}),
    ("list_contacts", {"sync_token": "sync-token", "page_size": 50}),
    ("manage_event", {
        "action": "create", "color_id": "tomato", "start_timezone": "Asia/Jerusalem",
        "end_timezone": "Europe/Amsterdam", "start_time": "2027-01-15T13:45:00",
        "end_time": "2027-01-15T17:50:00",
    }),
    ("render_page_to_image", {
        "presentation_id": "slides-123", "page_object_id": "page-123", "size": "LARGE",
    }),
    ("manage_event", {
        "action": "move", "calendar_id": "source@example.test", "event_id": "event123",
        "destination_calendar_id": "destination@example.test", "send_updates": "none",
    }),
    ("get_presentation", {
        "presentation_id": "slides-123", "action": "markup", "page_id": "page-123",
        "targets": ["shape-123", "notes"], "raw": True,
    }),
    ("read_sheet_values", {
        "spreadsheet_id": "sheet-123", "range_name": "Budget!C2:C5", "include_validation": True,
    }),
    ("batch_update_doc", {
        "document_id": "doc-123", "operations": [{
            "type": "insert_date", "date": "2027-01-15", "tab_id": "t.1", "end_of_segment": True,
        }],
    }),
    ("debug_table_structure", {"document_id": "doc-123", "tab_id": "t.1"}),
    ("import_to_google_doc", {
        "file_name": "Report.md", "source_format": "md", "content": "# Report",
    }),
])
def test_feature_arguments_reach_mcp_unchanged(monkeypatch, tool_name, argument):
    client = MCPRemoteClient("google_workspace", "http://localhost/mcp", "http")
    client.tool_defaults = {"user_google_email": "dedicated@example.test"}
    client._tools_cache = _tools()
    sent = []

    def send(method, parameters):
        sent.append((method, deepcopy(parameters)))
        return {"content": [{"type": "text", "text": "ID: receipt-123"}]}

    monkeypatch.setattr(client, "_send_request", send)
    client.call_tool(tool_name, argument)
    assert sent == [("tools/call", {
        "name": tool_name,
        "arguments": {**argument, "user_google_email": "dedicated@example.test"},
    })]


def test_inspection_prerequisites_stay_bounded_and_respect_exclusions():
    registry = _registry()
    dependents = [PREFIX + name for name in (
        "format_sheet_range", "manage_doc_tab", "copy_drive_file",
    )]
    blocked = PREFIX + "read_sheet_values"
    names, added = expand_prerequisite_tool_names(
        dependents, registry, registry.list_tools(), excluded_tools={blocked}, max_added=3,
    )
    assert len(added) == 3
    assert blocked not in names
    assert set(dependents) <= set(names)
    assert names.index(PREFIX + "inspect_doc_structure") < names.index(PREFIX + "manage_doc_tab")
    hidden_registry = _registry({PREFIX + "inspect_doc_structure": False})
    names, _ = expand_prerequisite_tool_names(
        [PREFIX + "manage_doc_tab"], hidden_registry, hidden_registry.list_tools(),
    )
    assert names == [PREFIX + "manage_doc_tab"]


def test_guidance_keeps_gmail_routing_and_destructive_boundaries_explicit():
    metadata = _config()["tool_metadata"]
    assert "prefer the native send_email" in metadata["send_gmail_message"]["description_prefix"]
    assert "only draft_id" in metadata["send_gmail_message"]["description_prefix"]
    assert "bypasses Trash" in metadata["draft_gmail_message"]["description_prefix"]
    assert "clear_fields" in metadata["draft_gmail_message"]["description_prefix"]
    assert "whole rows" in metadata["modify_sheet_values"]["description_prefix"]
    assert "ascending" in metadata["get_events"]["description_prefix"]
    assert "replaces the entire field" in metadata["manage_contact"]["description_prefix"]
    assert "replace_existing=false to append" in metadata["manage_doc_tab"]["description_prefix"]
    assert "top-left value" in metadata["format_sheet_range"]["description_prefix"]
    assert "including checkboxes" in metadata["format_sheet_range"]["description_prefix"]
    assert "partial receipt" in metadata["batch_modify_gmail_message_labels"]["description_prefix"]
    assert "not a named revision or automatic undo" in metadata["copy_drive_file"]["description_prefix"]


def test_v220_guidance_explains_new_modes_without_implying_extra_authority():
    metadata = _config()["tool_metadata"]
    heading = metadata["modify_doc_text"]["description_prefix"]
    assert "matches exactly one heading case-insensitively" in heading
    assert "replaces the body below that heading" in heading
    assert "end_of_segment=true appends" in heading
    assert "Multi-tab documents require tab_id" in heading
    assert "Do not combine heading with start_index, end_index or segment_id" in heading
    assert "theme colors are not shown" in metadata["get_doc_as_markdown"]["description_prefix"]
    contacts = metadata["list_contacts"]["description_prefix"]
    assert "Keep all other arguments unchanged" in contacts
    assert "sort_order is not allowed while syncing" in contacts
    assert "expire after seven days" in contacts and "requires a new full sync" in contacts
    assert "does not synchronize or edit config/contacts.json" in contacts
    calendar = metadata["manage_event"]["description_prefix"]
    assert "tomato or numeric IDs 1-11" in calendar
    assert "Explicit RFC3339 offsets preserve the exact instant" in calendar
    assert "All-day end dates are exclusive" in calendar
    for tool_name in ("send_gmail_message", "draft_gmail_message"):
        assert "inherit the parent message's subject" in metadata[tool_name]["description_prefix"]
        assert "explicit to/cc win" in metadata[tool_name]["description_prefix"]


def test_image_guidance_uses_stash_analysis_instead_of_claiming_automatic_vision():
    metadata = _config()["tool_metadata"]
    for tool_name in ("render_page_to_image", "get_drive_file_content"):
        text = metadata[tool_name]["description_prefix"]
        assert "Stash" in text and "analyze_image" in text
        assert "not automatically" in text
    assert "size=MEDIUM" in metadata["render_page_to_image"]["description_prefix"]
    assert "do not share" in metadata["render_page_to_image"]["description_prefix"]


def test_current_catalog_keeps_calendar_and_slide_replacements():
    fixture = json.loads((ROOT / "tests/fixtures/google_workspace_tool_names.json").read_text())
    dockerfile = (ROOT / "google-workspace/Dockerfile").read_text()
    assert f"FROM {fixture['image']}@sha256:" in dockerfile
    assert f"reviewed source: {fixture['upstream_commit']}." in dockerfile
    assert len(fixture['tools']) == len(set(fixture['tools'])) == 110
    assert 'render_page_to_image' in fixture['tools']
    assert 'get_presentation' in fixture['tools']
    assert {'get_page_thumbnail', 'get_page'}.isdisjoint(fixture['tools'])
    assert 'manage_calendar' in fixture['tools']
    assert 'create_calendar' not in fixture['tools']
    registry = _registry()
    assert registry.get_tool(PREFIX + 'create_calendar') is None
    assert registry.get_tool(PREFIX + 'manage_calendar').requires_confirmation() is False


@pytest.mark.parametrize(("tool_name", "arguments", "text"), [
    ("draft_gmail_message", {"action": "update", "draft_id": "r123", "clear_fields": ["cc"]}, "Draft ID: r123"),
    ("get_events", {"event_types": ["birthday"], "order_by": "updated", "single_events": False}, "Events"),
    ("modify_sheet_values", {"spreadsheet_id": "sheet-123", "range_name": "Budget!A:C", "append": True}, "Appended"),
    ("get_contact", {"contact_id": "c123", "raw": True}, "Contact"),
    ("manage_event", {
        "action": "move", "calendar_id": "source@example.test", "event_id": "event123",
        "destination_calendar_id": "destination@example.test", "send_updates": "none",
    }, "Moved event 'Fixture' (ID: moved456) from calendar 'source@example.test' to "
       "'destination@example.test'. Link: https://calendar.google.com/calendar/event?eid=fixture"),
    ("get_presentation", {
        "presentation_id": "slides-123", "action": "markup", "page_id": "page-123",
        "targets": ["shape-123", "notes"], "raw": True,
    }, '{"objectId":"page-123"}'),
    ("read_sheet_values", {
        "spreadsheet_id": "sheet-123", "range_name": "Budget!C2:C5", "include_validation": True,
    }, "Data validation for 'Budget!C2:C5'"),
    ("draft_gmail_message", {"priority": "high"}, "Draft ID: r123"),
])
def test_new_feature_selectors_survive_bounded_followup_projection(tool_name, arguments, text):
    result = normalize_workspace_result(tool_name, {
        "content": [{"type": "text", "text": text}],
    }, arguments)
    projected = project_workspace_data(result)
    assert projected["request"] == arguments
    assert projected["response_excerpt"] == text
    assert projected["context_truncated"] is False
    if tool_name == "manage_event":
        assert projected["references"] == [{"label": "ID", "id": "moved456"}]


def test_v221_guidance_uses_optin_links_and_retains_headerless_message_identity():
    metadata = _config()["tool_metadata"]
    for tool in ("get_gmail_message_content", "get_gmail_messages_content_batch",
                 "get_gmail_thread_content", "get_gmail_threads_content_batch"):
        text = metadata[tool]["description_prefix"]
        assert "include_links=true" in text
        assert 'body_format="text"' in text
        assert FEATURE_PARAMETERS[tool]["include_links"]["default"] is False
    message = metadata["get_gmail_message_content"]["description_prefix"]
    assert "include_headers=false" in message
    assert "retain the original Message ID" in message
    assert "inline raw MIME cannot hide headers" in message
    for tool in ("get_gmail_messages_content_batch", "get_gmail_thread_content",
                 "get_gmail_threads_content_batch"):
        assert "does not accept include_headers" in metadata[tool]["description_prefix"]
        assert "include_headers" not in FEATURE_PARAMETERS[tool]


def test_v221_guidance_distinguishes_series_split_from_whole_series_rewrite():
    calendar = _config()["tool_metadata"]["manage_event"]["description_prefix"]
    assert "this_and_following=true" in calendar
    assert 'action="update"' in calendar
    assert "recurring instance ID from get_events" in calendar
    assert "preserving earlier occurrences" in calendar
    assert "Fixed-COUNT" in calendar and "RDATE" in calendar
    assert "Do not silently switch" in calendar


@pytest.mark.parametrize("app", ["document", "spreadsheet", "presentation"])
def test_comment_actions_keep_dedicated_account_autonomy_and_lookup_prerequisites(app):
    registry = _registry()
    name = f"manage_{app}_comment"
    schema = registry.get_tool(PREFIX + name)
    assert schema is not None
    assert schema.permissions["dangerous"] is True
    assert schema.permissions["auto_approve"] is True
    assert schema.requires_confirmation() is False
    text = schema.description
    assert "update requires comment_id and comment_content" in text
    assert "top-level comments written by the dedicated account" in text
    assert "not another author or a reply ID" in text
    assert "do not describe it as resolving" in text
    metadata = _config()["tool_metadata"][name]
    assert metadata["prerequisite_tools"] == [PREFIX + f"list_{app}_comments"]


def test_person_chips_and_dropdown_reading_do_not_imply_new_sharing_or_writes():
    metadata = _config()["tool_metadata"]
    person = metadata["batch_update_doc"]["description_prefix"]
    assert '"type":"insert_person"' in person
    assert '"end_of_segment":true' in person
    assert "inspect_doc_structure first" in person
    assert "not a sharing permission grant" in person
    dropdown = metadata["get_doc_as_markdown"]["description_prefix"]
    assert "selected label" in dropdown
    assert "does not expose all dropdown choices or edit" in dropdown


def test_comment_lookup_prerequisites_respect_profiles_and_router_bounds():
    blocked = PREFIX + "list_document_comments"
    registry = _registry({blocked: False})
    comments = [PREFIX + f"manage_{app}_comment" for app in ("document", "spreadsheet", "presentation")]
    names, added = expand_prerequisite_tool_names(
        comments, registry, registry.list_tools(), max_added=2,
    )
    assert blocked not in names
    assert set(comments) <= set(names)
    assert len(added) == 2
    assert {edge.split(":", 1)[1] for edge in added} == {
        PREFIX + "list_spreadsheet_comments", PREFIX + "list_presentation_comments",
    }
    assert names.index(PREFIX + "list_spreadsheet_comments") < names.index(PREFIX + "manage_spreadsheet_comment")
