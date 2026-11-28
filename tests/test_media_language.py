"""Exercise the original-language preference through the real discovery paths."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "skills"))

import tmdb_movies  # noqa: E402
import tmdb_tv_shows  # noqa: E402
from config_loader import config_scope  # noqa: E402
from tool_child_environment import RESTRICTED_ENV_MARKER  # noqa: E402


@pytest.mark.parametrize("script", ["tmdb_movies.py", "tmdb_tv_shows.py"])
@pytest.mark.parametrize("action", ["discover", "details"])
def test_tmdb_cli_reports_invalid_media_language(script, action, tmp_path):
    (tmp_path / "sitecustomize.py").write_text(
        "import socket\n"
        "def deny_connection(*args, **kwargs):\n"
        "    raise AssertionError('Unexpected network request')\n"
        "socket.socket.connect = deny_connection\n"
        "socket.socket.connect_ex = deny_connection\n"
    )
    arguments = {"action": action}
    if action == "details":
        arguments["query"] = "Example title"
    run = subprocess.run(
        [sys.executable, str(ROOT / "skills" / script), json.dumps(arguments)],
        env={
            "JARVIS_MODE": "cloud",
            RESTRICTED_ENV_MARKER: "1",
            "TMDB_API_KEY": "fixture",
            "JARVIS_OVERRIDE_JARVIS_MEDIA_ORIGINAL_LANGUAGE": "English",
            "PYTHONPATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert run.returncode == 1
    expected = "Original media language must be a two-letter code or 'any'."
    output = json.loads(run.stdout)
    assert output["ok"] is False
    assert output["error"] == expected
    assert output["speech"] == expected


@pytest.mark.parametrize(("module", "kind", "name_field"), [
    (tmdb_movies, "movie", "title"),
    (tmdb_tv_shows, "tv", "name"),
])
@pytest.mark.parametrize(("override", "expected_filter", "ids"), [
    (None, "en", [3]),
    ("ko", "ko", [1]),
    ("any", None, [1, 2, 3]),
])
def test_discover_applies_language_before_selecting_candidates(
    module, kind, name_field, override, expected_filter, ids,
):
    client = module.TMDBClient(api_key="fixture")
    payload = {
        "page": 1, "total_pages": 1, "total_results": 3,
        "results": [
            {"id": 1, name_field: "Korean title", "original_language": "ko"},
            {"id": 2, name_field: "Unknown language"},
            {"id": 3, name_field: "English title", "original_language": "en"},
        ],
    }
    args = {"action": "discover", "language": "en-US"}
    if override is not None:
        args["original_language"] = override

    with (
        config_scope("cloud", overrides={"JARVIS_MEDIA_ORIGINAL_LANGUAGE": "en"}),
        patch.object(client, "configuration", return_value={}),
        patch.object(client, "genre_map", return_value={}),
        patch.object(client, "get", return_value=payload) as get,
    ):
        result = module.execute_action(client, args)

    assert get.call_args.args[0] == f"/discover/{kind}"
    assert get.call_args.args[1].get("with_original_language") == expected_filter
    assert get.call_args.args[1]["language"] == "en-US"
    assert result["selection_criteria"].get("original_language") == expected_filter
    assert [item["tmdb_id"] for item in result["results"]] == ids


@pytest.mark.parametrize(("module", "key", "name_field"), [
    (tmdb_movies, "movie_id", "title"),
    (tmdb_tv_shows, "show_id", "name"),
])
def test_related_titles_filter_before_limit_and_keep_the_reference(module, key, name_field):
    client = module.TMDBClient(api_key="fixture")
    bundle = {
        "id": 4, name_field: "Named reference", "original_language": "ko",
        "recommendations": {"results": [
            {"id": 5, name_field: "Korean candidate", "original_language": "ko"},
            {"id": 6, name_field: "English candidate", "original_language": "en"},
        ]},
    }
    with (
        config_scope("cloud", overrides={"JARVIS_MEDIA_ORIGINAL_LANGUAGE": "en"}),
        patch.object(client, "configuration", return_value={}),
        patch.object(client, "genre_map", return_value={}),
        patch.object(client, "get", return_value=bundle),
    ):
        result = module.execute_action(client, {
            "action": "recommendations", key: 4, "max_results": 1,
        })

    assert result["filters_used"]["original_language"] == "en"
    assert len(result["results"]) == 1
    assert result["results"][0]["tmdb_id"] == 6
    reference_key = "movie" if key == "movie_id" else "show"
    assert result[reference_key]["original_language"] == "ko"
