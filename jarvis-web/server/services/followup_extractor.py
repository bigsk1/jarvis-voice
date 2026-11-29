"""Follow-up data extraction for stored conversation turns.

Extracted from jarvis-web/server/sockets/chat.py to keep the socket handler
focused on request lifecycle. These functions are pure (no ChatHandler state)
and reduce a tool's raw result payload to a compact identifier/reference
bundle that can be replayed cheaply into subsequent router prompts.
Tool-family projections live in the sibling followup package; this module
retains shared metadata, workflow handling, and output-bounding policy.

Used in two places:
- Conversation history context (compact, FOLLOWUP_DEFAULT_MAX_CANDIDATES)
- Completion Guard effective evidence (richer, FOLLOWUP_EVIDENCE_MAX_CANDIDATES)
"""
import hashlib
import json
import math
import re
from datetime import datetime
from pathlib import Path

try:
    from rss_feeds.context import project_rss_feed_data
except ModuleNotFoundError as exc:
    if exc.name not in {"rss_feeds", "rss_feeds.context"}:
        raise
    from lib.rss_feeds.context import project_rss_feed_data

try:  # Launchers expose repo/lib directly; package imports also support tests.
    from deepwiki_context import DEEPWIKI_TOOL_NAMES, project_deepwiki_data
except ModuleNotFoundError as exc:
    if exc.name != "deepwiki_context":
        raise
    from lib.deepwiki_context import DEEPWIKI_TOOL_NAMES, project_deepwiki_data

try:
    from voice_delivery import stored_voice_delivery
except ModuleNotFoundError as exc:
    if exc.name != 'voice_delivery':
        raise
    from lib.voice_delivery import stored_voice_delivery

try:
    from external_results import (
        is_external_result,
        project_external_result,
        select_external_followup_results,
    )
except ModuleNotFoundError as exc:
    if exc.name != "external_results":
        raise
    from lib.external_results import (
        is_external_result,
        project_external_result,
        select_external_followup_results,
    )

try:
    from serpapi_google_context import google_runs_budget, project_google_runs
except ModuleNotFoundError as exc:
    if exc.name != "serpapi_google_context":
        raise
    from lib.serpapi_google_context import google_runs_budget, project_google_runs

try:
    from serpapi_extract_context import project_serpapi_extract_runs
except ModuleNotFoundError as exc:
    if exc.name != "serpapi_extract_context":
        raise
    from lib.serpapi_extract_context import project_serpapi_extract_runs

from .followup import local_travel as _local_travel_followup
from .followup import media as _media_followup
from .followup import search as _search_followup
from .followup import shopping as _shopping_followup
from .followup.registration import FollowupHelpers, merge_entry_projectors

# Tools whose family module builds the whole entry. extract_followup_data
# looks them up once the request context is known.
_ENTRY_PROJECTORS = merge_entry_projectors(
    _local_travel_followup.ENTRY_PROJECTORS,
    _search_followup.ENTRY_PROJECTORS,
    _shopping_followup.ENTRY_PROJECTORS,
)

# URL extractor for text-oriented MCP results whose content is buried inside
# raw[].text JSON blobs and full_text.
_MCP_URL_RE = re.compile(r'https?://[^\s"\'<>)]+')
_DUCKDUCKGO_RESULT_RE = re.compile(
    r'(?ms)^\s*\d+\.\s+(?P<title>[^\r\n]+)\r?\n'
    r'\s*URL:\s*(?P<url>\S+)\r?\n'
    r'\s*Summary:\s*(?P<snippet>.*?)(?=^\s*\d+\.\s+|\Z)'
)
_DUCKDUCKGO_RESULT_COUNT_RE = re.compile(r'Found\s+(\d+)\s+search results?:', re.IGNORECASE)
_MCP_FETCH_CONTENT_INFO_RE = re.compile(
    r'\[Content info:\s*Showing characters\s+(\d+)-(\d+)\s+of\s+(\d+)\s+total',
    re.IGNORECASE,
)

_AMAZON_FOLLOWUP_TOOL_NAMES = _shopping_followup.AMAZON_FOLLOWUP_TOOL_NAMES
# Tools whose follow-up shape is handled by a dedicated branch below. Listed
# here so the generic results[]/items[] fallback skips them (otherwise it
# would overwrite or duplicate what the dedicated branch produced).
# Keep this explicit per tool rather than deriving it from the extend_* calls:
# serpapi_maps_search has an extender and still takes its saved place
# candidates from the generic fallback.
_DEDICATED_FOLLOWUP_BRANCHES = (
    'audio_voices',
    'weather',
    'generate_password',
    'serpapi_amazon_search',
    'serpapi_search',
    'serpapi_home_depot',
    'serpapi_ebay_search',
    'serpapi_ebay_product',
    'serpapi_youtube_search',
    'serpapi_yelp_search',
    'serpapi_open_table_reviews',
    'serpapi_search_index',
    'searxng_search',
    'tavily_search',
    'tavily_extract',
    'serpapi_google_events',
    'serpapi_google_local',
    'serpapi_google_local_services',
    'serpapi_google_images_light',
    'serpapi_google_news_light',
    'serpapi_google_immersive_product',
    'serpapi_google_shopping_light',
    'serpapi_google_sports',
    'serpapi_google_trends',
    'serpapi_google_trending_now',
    'serpapi_travel_explore',
    'serpapi_tripadvisor',
    'trakt_movies',
    'trakt_tv_shows',
    'trakt_account',
    'tmdb_movies',
    'tmdb_tv_shows',
    'flight_search',
    'external_network_intel',
    'crawl_url',
    'mcp_brave_search_brave_web_search',
    'mcp_brave_search_brave_news_search',
    'mcp_brave_search_brave_local_search',
    'mcp_duckduckgo_search',
    'mcp_duckduckgo_fetch_content',
    'mcp_fetch_fetch',
    'brave_llm_context',
)

_PRESERVE_RUN_LIST_FOR_DEDICATED_BRANCHES = frozenset({
    'crawl_url',
    'mcp_brave_search_brave_web_search',
    'mcp_brave_search_brave_news_search',
    'mcp_brave_search_brave_local_search',
    'mcp_duckduckgo_search',
    'mcp_duckduckgo_fetch_content',
    'mcp_fetch_fetch',
})

# Follow-up context: keep orchestrator history compact.
FOLLOWUP_DEFAULT_MAX_CANDIDATES = 5
# Completion Guard / effective evidence: allow ranking follow-ups without re-querying.
FOLLOWUP_EVIDENCE_MAX_CANDIDATES = 12
# Keep abstractive summaries available for follow-up turns without dragging
# whole transcript-sized artifacts through every router prompt.
FOLLOWUP_SUMMARY_MAX_CHARS = 6000
_FOLLOWUP_TRUNCATION_SUFFIX = "\n...[summary truncated for follow-up context]"
FOLLOWUP_FETCH_EXCERPT_MAX_CHARS = 2000
_FOLLOWUP_FETCH_TRUNCATION_MARKER = "\n...[content truncated for follow-up context]...\n"
FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS = 2000
FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS = 3000
# Uploaded sources are an ordered bundle, not a ranked search shortlist. Keep
# every source in the largest supported Web bundle even when search keeps five.
FOLLOWUP_SOURCE_MAX_RUNS = 6
FOLLOWUP_SOURCE_CONTENT_MAX_CHARS = 6000
_SOURCE_RESULT_TOOLS = frozenset({
    'pdf_read', 'document_ocr', 'docling_convert', 'transcribe_audio', 'analyze_video', 'stash', 'text_summarizer',
})
_SOURCE_CONTENT_FIELDS = frozenset({
    'text_excerpt', 'content_excerpt', 'transcript_excerpt', 'markdown_excerpt',
    'output_excerpt', 'parsed_json', 'parsed_json_excerpt', 'page_outputs', 'summary', 'analysis',
})
_FOLLOWUP_INLINE_TRUNCATION_SUFFIX = "... [truncated for follow-up context]"
_FOLLOWUP_STRUCTURAL_TRUNCATION_KEY = "_followup_truncated"
MANAGE_INTEL_DIR = Path(__file__).resolve().parents[3] / "jarvis-intel"

GENERIC_FOLLOWUP_LIST_KEYS = (
    'results',
    'top_results',
    'items',
    'pages',
    'chunks',
    'files',
    'matches',
    'conversations',
    'alerts',
    'reminders',
    'tasks',
    'sessions',
    'logs',
    'events',
    'jobs',
    'outputs',
    'images',
    'flat_results',
    'containers',
    'spaces',
    'hosts',
    'webhooks',
    'sites',
    'issues',
    'processes',
    'disks',
    'daily_forecast',
    'forecast',
    'keywords',
)

GENERIC_FOLLOWUP_OBJECT_KEYS = (
    'session',
    'top_process',
    'cpu',
    'uptime',
    'statistics',
    'sentiment',
)

GENERIC_FOLLOWUP_SCALAR_KEYS = (
    'id',
    'key',
    'name',
    'title',
    'subject',
    'status',
    'action',
    'source',
    'severity',
    'category',
    'type',
    'url',
    'top_url',
    'link',
    'href',
    'asin',
    'rating',
    'price',
    'price_total',
    'price_per_night',
    'price_formatted',
    'thumbnail',
    'address',
    'reviews',
    'path',
    'file',
    'filename',
    'file_path',
    'stash_ref',
    'ref',
    'space_id',
    'file_id',
    'page_id',
    'property_id',
    'canvas_id',
    'canvas_page_id',
    'alert_id',
    'reminder_id',
    'task_id',
    'schedule_id',
    'job_id',
    'call_id',
    'session_id',
    'conversation_id',
    'message_id',
    'created_at',
    'updated_at',
    'due_at',
    'scheduled_for',
    'next_run',
    'formatted_time',
    'count',
    'total',
    'runs_count',
    'results_count',
    'files_count',
    'matches_count',
)

GENERIC_FOLLOWUP_BULKY_OR_UNSAFE_KEYS = frozenset({
    'arguments',
    'content',
    'body',
    'html',
    'markdown',
    'raw',
    'raw_data',
    'raw_html',
    'raw_text',
    'raw_output',
    'transcript',
    'headers',
    'payload',
    'data',
    'json',
    'full_text',
    'description',
    'summary',
    'text',
    'output',
    'stdout',
    'stderr',
    'command',
    'prompt',
    'image',
    'images',
    'summary_markdown',
})

GENERIC_FOLLOWUP_SENSITIVE_KEY_PARTS = (
    'api_key',
    'authorization',
    'bearer',
    'cookie',
    'password',
    'secret',
    'token',
)

GENERIC_FOLLOWUP_NOISE_KEYS = frozenset({
    'ok',
    'proxy_enabled',
    'proxy_retry_without_proxy',
    'authenticated',
})

GENERIC_FOLLOWUP_MAX_SCALAR_FIELDS = 24
GENERIC_FOLLOWUP_MAX_CANDIDATE_FIELDS = 18
GENERIC_FOLLOWUP_STRING_MAX_CHARS = 300
GENERIC_FOLLOWUP_URL_MAX_CHARS = 2048
GENERIC_FOLLOWUP_URLISH_KEYS = frozenset({
    'url',
    'top_url',
    'thumbnail',
    'link',
    'href',
})

FOLLOWUP_DATA_SKIP_KEYS = frozenset({
    'usage',
    'raw_llm_response',
    'vision_analysis',
    '_error',
    '_effective_evidence',
    '_web_message_id',
    '_web_upload_stash',
    '_completion_guard',
    'speech',
    'server_side_tools',
    'experience_id',
    '_tool_trace',
    '_workflow_tool_aliases',
    '_approval_outcome',
    'background_jobs',  # Web cards can contain live-view bearer URLs; task evidence is projected separately.
    'provider_continuation',
    '_provider_continuation',
})

# @TOOL_CONFIG: follow-up data extraction — fields extracted from tool results for LLM context
FOLLOWUP_FIELDS: dict[str, list[str]] = {
    'browser_use': ['kind', 'provider', 'model'],
    'browser_use_cloud': ['kind', 'provider', 'model'],
    'weather': [
        'requested_location', 'location', 'resolved_location',
        'location_region', 'location_country', 'location_country_code',
        'location_geocoder',
        'provider_requested', 'provider', 'current_weather_provider',
        'provider_location_used', 'fallback_used', 'fallback_reason',
        'temperature', 'feels_like', 'condition', 'humidity',
        'wind_speed', 'wind_unit', 'forecast_provider',
        'daily_forecast_provider', 'daily_forecast_location',
        'forecast_days', 'daily_forecast_error',
    ],
    # --- Media generation ---
    'generate_video': ['provider', 'model', 'duration', 'aspect_ratio', 'resolution',
                       'video_url', 'generated_from', 'source_image', 'provider_video_id', 'kind',
                       'receipt_stash_ref', 'request_id', 'estimated_cost_usd', 'status'],
    'generate_avatar_video': ['provider', 'model', 'kind', 'provider_video_id', 'receipt_stash_ref',
                              'request_id', 'status', 'duration', 'aspect_ratio', 'resolution',
                              'estimated_cost_usd', 'mime_type'],
    'heygen': ['provider', 'action', 'kind', 'model', 'status', 'provider_video_id', 'receipt_stash_ref',
               'request_id', 'next_cursor', 'has_more', 'duration', 'failure_code', 'failure_message', 'billing_type'],
    'generate_image': [
        'provider', 'model', 'aspect_ratio', 'image_size', 'size', 'quality',
        'style', 'is_edit', 'mime_type', 'filename',
        'output_format', 'animated', 'frame_count', 'duration_ms', 'frame_duration_ms',
        'reference_frame', 'reference_note',
    ],
    'generate_music': [
        'provider', 'model', 'title', 'duration_seconds',
        'duration_is_estimate', 'requested_duration_seconds', 'genre', 'mood',
        'instrumental', 'tempo', 'mime_type', 'size_bytes', 'song_id',
        'output_format', 'requested_output_format', 'synthid_watermarked',
        'file_path',
    ],
    'generate_audio': [
        'provider', 'model', 'voice', 'title', 'duration_seconds', 'mime_type', 'filename',
        'file_path', 'script_ref', 'script_path', 'size_bytes', 'text_chars',
        'save_error', 'duration_warning', 'audio_url', 'recovery_available',
    ],
    'audio_voices': [
        'provider', 'current_provider', 'source', 'model', 'count', 'has_more',
        'next_cursor', 'partial', 'warning',
    ],
    # --- File/artifact producers ---
    'docling_convert': ['task_id', 'state', 'partial', 'recovery_available', 'source_stash_ref', 'space_id', 'file_id',
        'stash_ref', 'file_path', 'mime_type', 'filename', 'outputs', 'receipt_stash_ref',
        'markdown_stash_ref', 'markdown_file_id', 'markdown_char_count', 'json_stash_ref', 'json_file_id',
        'text_stash_ref', 'text_file_id', 'page_count', 'table_count', 'processing_time', 'error_count',
        'content_char_count', 'content_truncated', 'followup_note'],
    'craft_image': ['app', 'app_version', 'job_id', 'request_id', 'project_id', 'project_revision', 'state', 'renderer', 'outputs', 'stash_ref', 'filename', 'mime_type', 'followup_note', 'editable_project_ref', 'document'],
    'craft_pdf': ['app', 'app_version', 'job_id', 'request_id', 'project_id', 'project_revision', 'state', 'renderer', 'outputs', 'stash_ref', 'filename', 'mime_type', 'followup_note', 'editable_project_ref', 'document'],
    'craft_photos': ['app', 'app_version', 'job_id', 'request_id', 'project_id', 'project_revision', 'state', 'renderer', 'outputs', 'stash_ref', 'filename', 'mime_type', 'followup_note', 'editable_project_ref', 'document'],
    'craft_video': ['app', 'app_version', 'job_id', 'request_id', 'project_id', 'project_revision', 'state', 'renderer', 'outputs', 'stash_ref', 'filename', 'mime_type', 'followup_note', 'editable_project_ref', 'document'],
    'craft_motion': ['app', 'app_version', 'job_id', 'request_id', 'project_id', 'project_revision', 'state', 'renderer', 'outputs', 'stash_ref', 'filename', 'mime_type', 'followup_note', 'editable_project_ref', 'document'],
    'craft_inspect': ['jobs', 'app', 'app_version', 'job_id', 'request_id', 'project_id', 'project_revision', 'state', 'renderer', 'outputs', 'stash_ref', 'filename', 'mime_type', 'followup_note', 'editable_project_ref', 'document'],
    'pdf_create': ['ref', 'name', 'size_bytes', 'mime_type', 'page_count', 'source_complete', 'warnings'],
    'pdf_read': ['page_count', 'stash_ref'],
    'document_ocr': [
        'action', 'request_id', 'filename', 'document_type', 'model',
        'ocr_model', 'generation_model', 'scope', 'response_format',
        'pages_processed', 'total_pages', 'elapsed_seconds',
        'ocr_elapsed_seconds', 'generation_elapsed_seconds', 'ready',
        'space_id', 'markdown_stash_ref', 'json_stash_ref',
        'output_stash_ref', 'page_results_stash_ref', 'response_json_stash_ref',
        'archive_stash_ref', 'error_code', 'retryable', 'retry_after_seconds',
    ],
    'transcribe_audio': [
        'source_filename', 'source_stash_ref', 'size_bytes', 'duration_seconds',
        'provider_requested', 'provider', 'model', 'fallback_used',
        'fallback_reason', 'chunk_count', 'transcript_excerpt',
        'transcript_chars', 'transcript_truncated', 'transcript_stash_ref',
        'stash_ref', 'space_id', 'stash_forced', 'transcript_save_error',
        'partial', 'completed_chunks', 'error_code', 'retryable',
    ],
    'analyze_video': [
        'source_filename', 'source_ref', 'source_stash_ref', 'original_path', 'mode',
        'duration_seconds', 'start_seconds', 'end_seconds', 'frame_timestamps', 'analyzed_frame_timestamps',
        'visual_status', 'audio_status', 'has_audio', 'partial', 'warnings',
        'transcript_truncated', 'error_code', 'retryable',
    ],
    'external_network_intel': [
        'action', 'query_type', 'target', 'target_type', 'checked_at',
        'classification', 'event_context', 'registration', 'routing', 'dns',
        'published_provider_range', 'summary', 'confidence_notes',
        'suggested_web_queries', 'result_status', 'errors',
        'external_content_trust', 'untrusted_external_content',
        'handling_note', 'source',
    ],
    'convert_file': ['stash_ref', 'filename', 'source_format', 'target_format',
                     'transparent', 'background_removed', 'background_removal_method', 'background_removal_note',
                     'mime_type', 'page_count', 'source_complete', 'warnings'],
    'qr_code_generator': ['stash_ref', 'filename'],
    'upload_cloudflare': ['url', 'image_id', 'filename'],
    'youtube_transcript': ['video_title', 'srt_stash_ref', 'md_stash_ref'],
    'youtube_video': ['video_title', 'stash_ref', 'filename', 'duration_seconds', 'channel'],
    'serpapi_youtube': [
        'video_id', 'url', 'title', 'channel', 'duration', 'published_date',
        'channel_id', 'channel_url', 'length_seconds', 'age_restricted', 'made_with_ai',
        'comment_count', 'category', 'keywords', 'chapters_truncated', 'music_truncated',
        'transcript_api_url', 'transcript_stash_ref', 'md_stash_ref',
        'transcript_filename', 'transcript_saved',
    ],
    'serpapi_youtube_search': ['search_query', 'top_url', 'title'],
    'serpapi_yelp_search': [
        'engine', 'find_desc', 'find_loc', 'attrs', 'sort_by', 'sort_basis',
        'results_count', 'provider_results_count', 'top_url', 'place_id',
        'serpapi_searches_used', 'source',
    ],
    'serpapi_open_table_reviews': [
        'engine', 'rid', 'restaurant_name', 'restaurant_url', 'top_url',
        'page', 'total_pages', 'has_previous', 'previous_page', 'has_more',
        'next_page', 'output_format', 'results_count', 'search_id',
        'serpapi_searches_used', 'external_content_trust',
        'untrusted_external_content', 'handling_note', 'source',
    ],
    'serpapi_search_index': [
        'engine', 'query', 'mode', 'safe', 'start', 'num_results',
        'result_type', 'filters', 'result_details_truncated',
        'results_count', 'provider_results_count', 'total_results', 'top_url',
        'search_id', 'has_more', 'next_start', 'serpapi_searches_used', 'source',
    ],
    'searxng_search': [
        'provider', 'query', 'page', 'categories', 'language', 'time_range',
        'safesearch', 'results_count', 'provider_results_count',
        'results_truncated', 'answers', 'suggestions',
        'unresponsive_engine_count', 'external_content_trust',
    ],
    'tavily_search': [
        'provider', 'query', 'search_depth', 'topic', 'time_range',
        'results_count', 'request_id', 'external_content_trust',
    ],
    'tavily_extract': [
        'provider', 'url', 'query', 'extract_depth', 'content_chars',
        'content_truncated', 'request_id', 'external_content_trust',
    ],
    'serpapi_google_events': [
        'engine', 'query', 'effective_query', 'query_location_embedded',
        'location', 'location_source', 'location_ambiguity_warning',
        'uule_used', 'country', 'language', 'query_preferences', 'query_preferences_note',
        'pagination_supported', 'max_results', 'results_count',
        'provider_results_count', 'top_url', 'events_results_state',
        'search_id', 'google_events_url',
        'serpapi_searches_used', 'external_content_trust',
        'untrusted_external_content', 'handling_note', 'source',
    ],
    'serpapi_google_local': [
        'engine', 'query', 'location', 'location_source', 'uule_used',
        'provider_location_requested', 'provider_location_used', 'country',
        'language', 'google_domain', 'device', 'start', 'place_id', 'tbs',
        'max_results', 'results_count', 'provider_results_count', 'ads_count',
        'provider_ads_count', 'discover_more_count',
        'provider_discover_more_count', 'local_map_image', 'top_url',
        'search_id', 'google_local_url', 'has_more', 'next_start',
        'serpapi_searches_used', 'source',
    ],
    'serpapi_google_local_services': [
        'engine', 'mode', 'query', 'provider_query', 'location', 'location_source',
        'resolved_location', 'data_cid', 'data_cid_source', 'language',
        'job_type', 'cid', 'bid', 'pid', 'max_results', 'results_count',
        'provider_results_count', 'top_url', 'google_local_services_url',
        'search_id', 'serpapi_searches_used', 'us_only', 'source',
    ],
    'serpapi_google_images_light': [
        'engine', 'query', 'query_displayed', 'image_results_state',
        'location', 'country', 'language', 'country_restrict', 'google_domain', 'period_unit',
        'period_value', 'start_date', 'end_date', 'aspect_ratio', 'image_size',
        'image_color', 'image_type', 'license', 'safe', 'device', 'start',
        'max_results', 'results_count', 'provider_results_count', 'top_url',
        'top_source_url', 'stash_after', 'stash_ref', 'stash_error',
        'stashed_image', 'search_id', 'has_more', 'next_start',
        'google_images_light_url', 'serpapi_searches_used',
        'external_content_trust', 'untrusted_external_content',
        'handling_note', 'source',
    ],
    'serpapi_google_news_light': [
        'engine', 'query', 'query_displayed', 'news_results_state', 'location',
        'country', 'language', 'language_restrict', 'google_domain', 'safe',
        'exclude_autocorrected', 'filter_similar', 'device', 'start',
        'max_results', 'results_count', 'provider_results_count',
        'top_stories_count', 'provider_top_story_groups_count',
        'top_story_articles_count', 'provider_top_story_articles_count',
        'top_url', 'search_id', 'has_more', 'next_start',
        'google_news_light_url', 'serpapi_searches_used', 'source',
    ],
    'serpapi_google_immersive_product': [
        'engine', 'page_token', 'next_page_token', 'more_stores',
        'output_format', 'results_count', 'stores_count', 'top_url',
        'top_image_url', 'stores_next_page_token', 'has_more_stores',
        'search_id', 'serpapi_searches_used', 'external_content_trust',
        'untrusted_external_content', 'handling_note', 'source',
    ],
    'serpapi_google_shopping_light': [
        'engine', 'query', 'query_displayed', 'shopping_results_state',
        'location', 'location_source', 'uule_used', 'provider_location_used',
        'country', 'language', 'google_domain', 'device', 'sort_by',
        'min_price', 'max_price', 'free_shipping', 'on_sale', 'small_business',
        'start', 'max_results', 'results_count', 'provider_results_count',
        'provider_shopping_results_count', 'provider_inline_results_count',
        'provider_category_groups_count', 'provider_categorized_results_count',
        'merchants_count', 'merchants', 'top_url', 'comparison_note',
        'search_id', 'has_more', 'next_start', 'google_shopping_light_url',
        'serpapi_searches_used', 'source',
    ],
    'serpapi_google_sports': [
        'engine', 'query', 'resolver_query', 'kgmid', 'kgmid_source',
        'sport', 'sport_code', 'entity_type', 'tab', 'tab_code',
        'country', 'language', 'middle_time', 'after_time', 'before_time',
        'selection_mode', 'selection_anchor', 'season_kgmid', 'max_results',
        'results_kind', 'results_count',
        'provider_results_count', 'top_url', 'search_id',
        'google_sports_url', 'serpapi_searches_used', 'available_sections',
        'watch', 'more_info', 'box_score_highlights', 'source',
    ],
    'serpapi_google_trends': [
        'engine', 'query', 'queries', 'data_type', 'provider_data_type',
        'comparisons', 'multiple_comparisons', 'interpretation_note',
        'date', 'geo', 'region', 'language', 'timezone_offset', 'category',
        'property', 'results_count', 'provider_results_count', 'latest_period',
        'timeline_points_returned', 'timeline_points_original', 'search_id',
        'trends_url', 'serpapi_searches_used', 'source',
    ],
    'serpapi_google_trending_now': [
        'action', 'engine', 'requested_topic', 'scope_notice', 'trend_query',
        'page_token', 'geo', 'language',
        'hours', 'category_id', 'only_active', 'results_count',
        'provider_results_count', 'active_results_count', 'top_query',
        'top_news_page_token', 'top_url', 'search_id', 'trending_now_url',
        'trends_news_url', 'serpapi_searches_used', 'source',
    ],
    'serpapi_travel_explore': [
        'engine', 'provider', 'planning_stage', 'departure_id',
        'arrival_area_id', 'trip_type', 'date_mode', 'outbound_date',
        'return_date', 'month', 'month_label', 'travel_duration',
        'travel_class', 'travel_mode', 'interest', 'travelers', 'currency',
        'sort_by', 'sort_basis', 'applied_filters', 'results_count',
        'provider_results_count', 'top_url', 'flight_price_basis',
        'hotel_price_basis', 'price_confirmation_required', 'booking_note',
        'serpapi_searches_used', 'google_travel_url', 'source',
    ],
    'serpapi_tripadvisor': [
        'action', 'engine', 'query', 'category', 'tripadvisor_domain',
        'place_id', 'results_count', 'total_reviews', 'review_sort_by',
        'review_filters', 'top_url', 'serpapi_searches_used', 'source',
    ],
    'trakt_movies': [
        'action', 'request', 'query', 'results_count', 'top_url',
        'reference_titles_requested', 'resolved_references', 'genre_hints',
        'filters_used', 'trailers', 'sources_queried', 'warnings',
        'api_requests', 'public_metadata_only', 'streaming_provider_data',
        'external_content_trust', 'source',
    ],
    'trakt_tv_shows': [
        'action', 'request', 'query', 'results_count', 'top_url',
        'reference_titles_requested', 'resolved_references', 'genre_hints',
        'filters_used', 'trailers', 'sources_queried', 'warnings',
        'api_requests', 'public_metadata_only', 'runtime_scope',
        'streaming_provider_data', 'external_content_trust', 'source',
    ],
    'trakt_account': [
        'action', 'request', 'results_count', 'top_url', 'genre_hints',
        'filters_used', 'pagination', 'api_requests', 'oauth_used',
        'account_data', 'read_only', 'authorized', 'user', 'permissions',
        'account', 'limits', 'runtime_scope', 'watched_filter_applied',
        'watched_items_checked', 'watched_pages_checked',
        'watched_public_excluded_count', 'watched_account_excluded_count',
        'watched_excluded_count', 'external_content_trust', 'source',
    ],
    'tmdb_movies': [
        'action', 'query', 'image_type', 'image_languages', 'results_count',
        'provider_results_count', 'page', 'total_pages', 'top_url',
        'filters_used', 'api_requests', 'auth_method', 'public_metadata_only',
        'attribution_notice', 'attribution_url', 'external_content_trust', 'source',
    ],
    'tmdb_tv_shows': [
        'action', 'query', 'image_type', 'image_languages', 'results_count',
        'provider_results_count', 'page', 'total_pages', 'top_url',
        'filters_used', 'selection_criteria', 'provider_pages_scanned',
        'excluded_result_count', 'api_requests', 'auth_method',
        'public_metadata_only', 'runtime_scope', 'attribution_notice',
        'attribution_url', 'external_content_trust', 'source',
    ],
    'git_release_notes': ['release_tag', 'release_url', 'stash_ref', 'canvas_page_id', 'repo', 'owner'],
    'release_watch': [
        'watch_id', 'source', 'project', 'initialized', 'changed',
        'regression_detected', 'previous_version', 'current_version',
        'normalized_version', 'release_url', 'published_at', 'checked_at',
        'acknowledged', 'version', 'alert_title', 'alert_severity',
        'alert_dedupe_key',
    ],
    'memory_deduper': ['stash_ref', 'canvas_page_id'],
    'dependency_security_check': [
        'status', 'complete', 'checked_at', 'packages_queried', 'issue_count',
    ],
    'email_contacts': [
        'status', 'source', 'contacts_file', 'lookup_complete',
        'count', 'total_matches', 'truncated',
    ],
    'stash': ['space_id', 'file_id', 'name', 'mime_type', 'size_bytes'],
    'screenshot_url': ['url', 'screenshot_path'],
    'phone_call': [
        'call_id', 'duration', 'recording_url', 'recording_requires_auth', 'saved_to_canvas',
        'canvas_location', 'stash_space_id', 'transcript_stash_ref', 'transcript_status',
        'transcript_error', 'audio_stash_ref', 'audio_saved', 'audio_status', 'audio_error',
        'filename', 'mime_type', 'status', 'call_failed', 'end_reason',
    ],
    # --- Knowledge/session refs ---
    'canvas': ['page_id', 'title'],
    'crypto_price': [
        'coin', 'coin_id', 'price_usd', 'change_24h_percent',
        'market_cap_usd', 'source',
    ],
    'crypto_chart': [
        'coin', 'coin_id', 'vs_currency', 'days', 'range_label',
        'current_price', 'change_percent', 'points_returned', 'original_points', 'source',
    ],
    'opencode': ['session_id'],
    # --- Entity references (for modify/repeat/cancel follow-ups) ---
    'remember': ['memory_id', 'key', 'category'],
    'search_memory': ['count', 'by_category'],
    'search_conversations': ['count', 'match_mode'],
    'semantic_recall': ['count'],
    'update_memory': ['memory_id', 'old_value', 'new_value'],
    'forget': ['deleted_id', 'deleted_key', 'deleted_ids', 'deleted_keys', 'missing_ids'],
    'create_reminder': [
        'reminder_id', 'formatted_time', 'trigger_time', 'trigger_time_local',
        'recurring', 'recurrence_rule', 'duplicate_suppressed', 'duplicate_recent',
        'gcal_synced', 'gcal_synced_count', 'reminders_created', 'reminders_total',
        'newly_created_count', 'reminders_reused', 'schedule_reference_time',
        'schedule_timezone', 'requested_when', 'needs_clarification',
        'clarification_question', 'schedule_rejection_reason', 'voice_delivery_conflict',
    ],
    'create_notification': ['id', 'title', 'source', 'mode', 'created_at', 'deduplicated', 'deliveries'],
    'acknowledge_alerts': ['alert_id', 'acknowledged', 'cleared_count'],
    'acknowledge_reminders': [
        'acknowledged_count', 'acknowledged_ids', 'already_done',
    ],
    'send_email': ['to', 'subject', 'status'],
    'api_call': ['url', 'method', 'status_code'],
    'serpapi_amazon_search': ['engine', 'query', 'asin', 'results_count', 'top_url'],
    'serpapi_search': ['engine', 'query', 'asin', 'results_count', 'top_url'],
    'serpapi_home_depot': ['engine', 'query', 'country', 'product_id', 'results_count', 'top_url', 'top_image_url',
                           'requested_store_sku', 'lookup_note'],
    'serpapi_ebay_search': ['engine', 'query', 'category_id', 'ebay_domain', 'product_id', 'results_count', 'top_url'],
    'serpapi_ebay_product': ['engine', 'product_id', 'ebay_domain', 'results_count', 'top_url', 'top_image_url'],
    'serpapi_maps_search': ['engine', 'query', 'results_count', 'requested_filters', 'effective_filters', 'filter_notes'],
    'serpapi_hotel_search': [
        'engine', 'provider', 'query', 'destination', 'check_in_date', 'check_out_date',
        'nights', 'sort_by', 'applied_filters', 'currency', 'results_count', 'cheapest_price_total',
        'cheapest_price_per_night', 'price_basis',
    ],
    'flight_search': [
        'provider', 'trip_type', 'departure_id', 'arrival_id', 'outbound_date', 'return_date',
        'travel_class', 'stops_filter', 'sort_by', 'currency', 'results_count', 'cheapest_price',
        'price_basis', 'booking_url',
    ],
    'spotify': ['name', 'artist'],
    'ssh_remote': ['host'],
    'status_recap': ['stash_ref', 'canvas_id'],
    'brave_llm_context': ['query'],
    'supa_crawl_knowledge': [
        'action', 'query', 'site_id', 'page_id', 'base_url', 'count',
        'returned', 'site_name', 'threshold', 'dedupe',
    ],
}


def _truncate_followup_text(
    value: str,
    max_chars: int,
    *,
    suffix: str = _FOLLOWUP_INLINE_TRUNCATION_SUFFIX,
) -> str:
    """Bound text while making every shortened value explicit to the model."""
    if not isinstance(value, str):
        value = str(value)
    if len(value) <= max_chars:
        return value
    if max_chars <= len(suffix):
        # Clarity wins over an unrealistically tiny caller budget. Production
        # budgets are all larger than the marker.
        return suffix
    return value[: max_chars - len(suffix)].rstrip() + suffix


def _bounded_head_tail_excerpt(text: str, max_chars: int) -> str:
    """Keep useful head/tail content with an unmistakable omission marker."""
    text = text.strip()
    if len(text) <= max_chars:
        return text

    marker = _FOLLOWUP_FETCH_TRUNCATION_MARKER
    remaining = max_chars - len(marker)
    if remaining <= 0:
        return marker.strip()
    head_length = remaining * 3 // 4
    tail_length = remaining - head_length
    return (
        text[:head_length].rstrip()
        + marker
        + text[-tail_length:].lstrip()
    )


def _strict_json_text(value) -> str:
    """Serialize a follow-up value as strict, compact JSON."""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(',', ':'),
    )


def _normalize_strict_json_value(value):
    """Normalize legacy/non-standard values before returning follow-up data."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return (
            f"{value} "
            "[non-finite number normalized for follow-up context]"
        )
    if isinstance(value, dict):
        return {
            str(key): _normalize_strict_json_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_strict_json_value(item) for item in value]
    normalized = (
        f"{value} "
        "[non-JSON value normalized for follow-up context]"
    )
    return _truncate_followup_text(normalized, 300)


def _annotate_candidate_truncation(value) -> None:
    """Make ranked shortlist compaction explicit wherever a total is known."""
    if isinstance(value, list):
        for item in value:
            _annotate_candidate_truncation(item)
        return
    if not isinstance(value, dict):
        return

    candidates = value.get('candidates')
    if isinstance(candidates, list):
        total = next(
            (
                value.get(field)
                for field in (
                    'results_count',
                    'candidates_count',
                    'count',
                    'runs_count',
                )
                if isinstance(value.get(field), (int, float))
            ),
            None,
        )
        if total is not None and total > len(candidates):
            value['candidates_truncated'] = True

    for item in value.values():
        _annotate_candidate_truncation(item)


def workflow_result_payload(data: dict) -> dict | None:
    """Return either an explicit-slash or autonomous nested workflow payload."""
    if not isinstance(data, dict):
        return None
    nested = data.get('workflow')
    nested_runs = nested if isinstance(nested, list) else [nested]
    for candidate in reversed(nested_runs):
        if (
            isinstance(candidate, dict)
            and candidate.get('action') == 'run'
            and isinstance(candidate.get('results'), list)
        ):
            return candidate
    if data.get('workflow_id') and isinstance(data.get('results'), list):
        return data
    return None


def workflow_step_tool_results(workflow_data: dict) -> dict:
    """Flatten workflow step envelopes into tool-name-keyed result payloads."""
    if not isinstance(workflow_data, dict):
        return {}

    flattened: dict = {}

    def add(tool_name, payload, envelope):
        name = str(tool_name or '').strip()
        if not name or name == 'unknown' or payload in (None, ''):
            return
        if name == 'rss_feed' and isinstance(payload, dict) and envelope.get('ok') is False:
            payload = {**payload, 'ok': False,
                       'error': envelope.get('error') or payload.get('error') or 'RSS feed request failed.'}
        if name in DEEPWIKI_TOOL_NAMES and isinstance(payload, dict) and envelope.get('ok') is False:
            payload = {
                **payload, 'ok': False,
                'error': envelope.get('error') or payload.get('error') or 'DeepWiki request failed.',
            }
        arguments = envelope.get('_workflow_source_arguments')
        if (
            (name in _SOURCE_RESULT_TOOLS or name in DEEPWIKI_TOOL_NAMES)
            and isinstance(payload, dict)
            and isinstance(arguments, dict)
            and envelope.get('ok') is True
            and not envelope.get('validation_failed')
            and not envelope.get('cancelled')
        ):
            payload = {**payload, '_workflow_source_arguments': arguments}
        if name not in flattened:
            flattened[name] = payload
            return
        existing = flattened[name]
        if not isinstance(existing, list):
            flattened[name] = [existing]
        flattened[name].append(payload)

    for step in workflow_data.get('results') or []:
        if not isinstance(step, dict):
            continue
        tool_name = step.get('tool')
        outputs = step.get('outputs')
        if isinstance(outputs, list) and outputs:
            for output in outputs:
                if isinstance(output, dict):
                    payload = output.get('data') if isinstance(output.get('data'), dict) else output
                else:
                    payload = output
                add(tool_name, payload, output if isinstance(output, dict) else {})
            continue

        payload = step.get('data')
        if payload in (None, '', {}):
            error = step.get('error') or step.get('speech')
            if error:
                payload = {
                    'error': _truncate_followup_text(str(error), 500),
                }
        add(tool_name, payload, step)

    return flattened


def _canvas_result_followup(payload: dict, arguments: dict, max_candidates: int) -> dict:
    # Reuse the Canvas projection with only the request that owns this result.
    single = {'canvas': payload, '_tool_trace': [{'tool': 'canvas', 'ok': True, 'arguments': arguments}]}
    return (extract_followup_data(single, max_candidates=max_candidates) or {}).get('canvas', {})


def _workflow_canvas_followup(workflow: dict, max_candidates: int) -> tuple[list[dict], int]:
    receipts = []
    for step in workflow['results']:
        if not isinstance(step, dict) or step.get('tool') != 'canvas' or step.get('skipped'):
            continue
        outputs = step.get('outputs')
        is_loop = isinstance(outputs, list) and bool(outputs)
        for index, receipt in enumerate(outputs if is_loop else [step]):
            if not isinstance(receipt, dict) or any(
                receipt.get(flag) for flag in ('skipped', 'cancelled', 'validation_failed')
            ):
                continue
            payload = receipt.get('data', receipt if is_loop else None)
            payload = payload if isinstance(payload, dict) else {}
            if payload or receipt.get('ok') is False:
                receipts.append((step, index if is_loop else None, receipt, payload))

    results = []
    start = max(0, len(receipts) - max_candidates)
    for step, iteration, receipt, payload in receipts[start:]:
        action = step.get('action')
        compact = _canvas_result_followup(
            payload, {'action': action} if isinstance(action, str) else {}, max_candidates,
        )
        if receipt.get('ok') is False:
            compact['ok'] = False
            error = receipt.get('error') or payload.get('error') or receipt.get('speech')
            if isinstance(error, str) and error:
                compact['error'] = _truncate_followup_text(error, 500)
        if compact:
            if step.get('step') is not None:
                compact['workflow_step'] = step['step']
            if iteration is not None:
                compact['workflow_iteration'] = iteration
            results.append(compact)
    return results, len(receipts)


def _direct_canvas_followup(data: dict, value: dict | list, max_candidates: int) -> dict:
    arguments = _successful_tool_trace_arguments(data, 'canvas')
    if isinstance(value, dict):
        return _canvas_result_followup(value, arguments[0] if len(arguments) == 1 else {}, max_candidates)
    paired = len(arguments) == len(value)
    start = max(0, len(value) - max_candidates)
    results = []
    for index, payload in enumerate(value[start:], start=start):
        if isinstance(payload, dict):
            compact = _canvas_result_followup(payload, arguments[index] if paired else {}, max_candidates)
            if compact:
                results.append(compact)
    if not results:
        return {}
    return {'runs_count': len(value), 'results': results, 'results_truncated': len(results) < len(value)}


def _workflow_alias_names(data: dict, components: dict) -> set[str]:
    recorded_aliases = data.get('_workflow_tool_aliases')
    if isinstance(recorded_aliases, list):
        return {name for name in recorded_aliases if isinstance(name, str)}
    # Older saves could overwrite a direct result with the workflow alias.
    # Equality on those rows cannot establish an independent direct receipt.
    return {
        name for name, payload in components.items()
        if name in data and data[name] == payload
    }


def _merge_workflow_followup(
    followup: dict, data: dict, workflow: dict, components: dict, max_candidates: int,
) -> None:
    metadata = {
        field: workflow[field]
        for field in (
            'workflow_id', 'workflow_name', 'execution', 'workflow_started',
            'workflow_completed', 'steps_completed',
        )
        if workflow.get(field) not in (None, '', [], {})
    }
    request = _extract_generic_tool_request(data, 'workflow')
    if request:
        metadata['request'] = request

    if 'canvas' in components:
        canvas, count = _workflow_canvas_followup(workflow, max_candidates)
        if canvas and 'canvas' in followup:
            metadata['canvas_results'] = canvas
            if count > len(canvas):
                metadata['canvas_results_truncated'] = True
        elif canvas:
            followup['canvas'] = canvas[-1].copy()
            if count > 1:
                followup['canvas'].update(runs_count=count, candidates=canvas)

    direct_tools = set(followup)
    shared = {}
    for tool, payload in components.items():
        if tool == 'canvas':
            continue
        if (
            isinstance(payload, list)
            and tool not in _AMAZON_FOLLOWUP_TOOL_NAMES
            and tool not in _SOURCE_RESULT_TOOLS
            and tool not in DEEPWIKI_TOOL_NAMES
            and tool not in {'rss_feed', 'watch_state'}
        ):
            runs = []
            for item in payload[:max_candidates]:
                projection = extract_followup_data({tool: item}, max_candidates=max_candidates) or {}
                compact = projection.get(tool)
                if isinstance(compact, dict) and compact:
                    runs.append(compact)
            projected = {tool: {**runs[-1], 'runs_count': len(payload), 'candidates': runs}} if runs else {}
        else:
            projected = extract_followup_data({tool: payload}, max_candidates=max_candidates) or {}
        for key, value in projected.items():
            # Use the adapter's output key, since some tools share a canonical key.
            if key in direct_tools:
                shared[key] = value
            else:
                followup[key] = value

    if shared:
        metadata['tool_results'] = shared
    if metadata:
        followup['workflow'] = metadata


def _compact_memory_candidate(item: dict) -> dict:
    """Keep only the fields needed for follow-up memory actions."""
    candidate = {}
    for field in (
        'id', 'key', 'value', 'category', 'importance',
        'similarity', 'retrieval_score', 'relevance',
    ):
        value = item.get(field)
        if value not in (None, '', [], {}):
            candidate[field] = value
    return candidate


def _extract_memory_candidates(payload: dict, max_candidates: int) -> dict:
    """Extract compact memory refs from tools that return memories."""
    memories = payload.get('memories')
    if not isinstance(memories, list) or not memories:
        # deep_memory_search groups all source results under results while its
        # memory rows retain the canonical IDs needed by forget/update.
        grouped_results = payload.get('results')
        if isinstance(grouped_results, dict):
            memories = grouped_results.get('memory')
    if not isinstance(memories, list) or not memories:
        return {}

    candidates = []
    for item in memories[:max_candidates]:
        if not isinstance(item, dict):
            continue
        candidate = _compact_memory_candidate(item)
        if candidate:
            candidates.append(candidate)

    if not candidates:
        return {}

    extracted = {
        'memory_count': payload.get('count', len(memories)),
        'candidates': candidates,
    }

    first = candidates[0]
    for field in ('id', 'key', 'value', 'category'):
        if first.get(field) not in (None, '', [], {}):
            extracted[field] = first[field]

    return extracted


def _extract_memory_mutation_refs(payload: dict, max_candidates: int) -> dict:
    """Extract compact refs from tools that changed or deleted memories."""
    extracted = {}

    if payload.get('deleted_id') is not None:
        extracted['deleted_id'] = payload['deleted_id']
    if payload.get('deleted_key'):
        extracted['deleted_key'] = payload['deleted_key']
    if payload.get('deleted_ids'):
        extracted['deleted_ids'] = payload['deleted_ids']
    if payload.get('deleted_keys'):
        extracted['deleted_keys'] = payload['deleted_keys']
    if payload.get('missing_ids'):
        extracted['missing_ids'] = payload['missing_ids']

    deleted = payload.get('deleted')
    if isinstance(deleted, list) and deleted:
        deleted_candidates = []
        for item in deleted[:max_candidates]:
            if not isinstance(item, dict):
                continue
            candidate = {}
            for field in ('id', 'key'):
                value = item.get(field)
                if value not in (None, '', [], {}):
                    candidate[field] = value
            if candidate:
                deleted_candidates.append(candidate)
        if deleted_candidates:
            extracted['deleted'] = deleted_candidates

    return extracted


def _safe_generic_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    if (
        lowered in GENERIC_FOLLOWUP_BULKY_OR_UNSAFE_KEYS
        or lowered in GENERIC_FOLLOWUP_NOISE_KEYS
    ):
        return False
    return not any(part in lowered for part in GENERIC_FOLLOWUP_SENSITIVE_KEY_PARTS)


def _is_generic_scalar(value) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _is_generic_urlish_key(key: str) -> bool:
    return key.endswith(('_url', '_uri')) or key in GENERIC_FOLLOWUP_URLISH_KEYS


def _compact_generic_scalar(key: str, value):
    if value in (None, '', [], {}):
        return None
    if not _is_generic_scalar(value):
        return None
    if isinstance(value, str):
        limit = (
            GENERIC_FOLLOWUP_URL_MAX_CHARS
            if _is_generic_urlish_key(key)
            else GENERIC_FOLLOWUP_STRING_MAX_CHARS
        )
        value = _truncate_followup_text(value, limit)
    return value


def _compact_generic_scalars(
    payload: dict,
    *,
    max_fields: int,
    include_dynamic: bool = True,
) -> dict:
    """Keep preferred handles first, then bounded safe scalar payload fields."""
    compacted = {}
    ordered_fields = list(GENERIC_FOLLOWUP_SCALAR_KEYS)
    if include_dynamic:
        ordered_fields.extend(
            field
            for field in payload
            if isinstance(field, str) and field not in GENERIC_FOLLOWUP_SCALAR_KEYS
        )

    for field in ordered_fields:
        if (
            field in compacted
            or field not in payload
            or not _safe_generic_key(field)
        ):
            continue
        compact = _compact_generic_scalar(field, payload.get(field))
        if compact in (None, '', [], {}):
            continue
        compacted[field] = compact
        if len(compacted) >= max_fields:
            break
    return compacted


def _generic_candidate_from_item(item: dict) -> dict:
    candidate = _compact_generic_scalars(
        item,
        max_fields=GENERIC_FOLLOWUP_MAX_CANDIDATE_FIELDS,
    )

    for field, value in item.items():
        if (
            field in candidate
            or not field.endswith(('_id', '_ref', '_url', '_uri'))
            or not _safe_generic_key(field)
        ):
            continue
        compact = _compact_generic_scalar(field, value)
        if compact not in (None, '', [], {}):
            candidate[field] = compact
            if len(candidate) >= GENERIC_FOLLOWUP_MAX_CANDIDATE_FIELDS:
                break

    return candidate


def _generic_item_identity(item: dict):
    for field in (
        'property_id',
        'url',
        'top_url',
        'place_id',
        'data_id',
        'asin',
        'product_id',
        'video_id',
        'id',
        'title',
        'name',
    ):
        value = item.get(field)
        if value not in (None, '', [], {}):
            return field, str(value)
    return None


def _collapse_repeated_tool_runs(runs: list[dict]) -> dict | None:
    """Flatten repeated tool-call run envelopes into their nested result rows."""
    if not runs or not all(isinstance(run, dict) for run in runs):
        return None

    rows = []
    seen = set()
    runs_with_rows = 0
    collapsed = {}

    for run in runs:
        payload = run.get('data') if isinstance(run.get('data'), dict) else run
        if not isinstance(payload, dict):
            continue

        nested = None
        for list_key in GENERIC_FOLLOWUP_LIST_KEYS:
            candidate_list = payload.get(list_key)
            if (
                isinstance(candidate_list, list)
                and any(isinstance(item, dict) for item in candidate_list)
            ):
                nested = candidate_list
                break
        if nested is None:
            continue

        runs_with_rows += 1
        for field, value in payload.items():
            if field in GENERIC_FOLLOWUP_LIST_KEYS or not _safe_generic_key(field):
                continue
            compact = _compact_generic_scalar(field, value)
            if compact not in (None, '', [], {}):
                collapsed[field] = compact

        for item in nested:
            if not isinstance(item, dict):
                continue
            identity = _generic_item_identity(item)
            if identity is not None:
                if identity in seen:
                    continue
                seen.add(identity)
            rows.append(item)

    if not rows:
        return None

    collapsed['results'] = rows
    collapsed['results_count'] = len(rows)
    collapsed['runs_count'] = runs_with_rows
    return collapsed


def _generic_list_count(payload: dict, list_key: str, results: list) -> int:
    list_count_key = f'{list_key}_count'
    if isinstance(payload.get(list_count_key), (int, float)):
        return payload[list_count_key]
    if list_key == 'results' and isinstance(payload.get('results_count'), (int, float)):
        return payload['results_count']
    if isinstance(payload.get('count'), (int, float)):
        return payload['count']
    return len(results)


def _extract_generic_followup(
    payload: dict,
    max_candidates: int,
    *,
    include_dynamic_scalars: bool = True,
) -> dict:
    """Conservative fallback for tools without dedicated follow-up adapters."""
    extracted = _compact_generic_scalars(
        payload,
        max_fields=GENERIC_FOLLOWUP_MAX_SCALAR_FIELDS,
        include_dynamic=include_dynamic_scalars,
    )

    for field, value in payload.items():
        if (
            field in extracted
            or not field.endswith(('_id', '_ref', '_url', '_uri'))
            or not _safe_generic_key(field)
        ):
            continue
        compact = _compact_generic_scalar(field, value)
        if compact not in (None, '', [], {}):
            extracted[field] = compact

    for list_key in GENERIC_FOLLOWUP_LIST_KEYS:
        results = payload.get(list_key)
        if not isinstance(results, list) or not results:
            continue

        candidates = []
        for item in results[:max_candidates]:
            if not isinstance(item, dict):
                continue
            candidate = _generic_candidate_from_item(item)
            if candidate:
                candidates.append(candidate)

        if not candidates:
            continue

        count_key = f'{list_key}_count'
        extracted[count_key] = _generic_list_count(payload, list_key, results)
        first = candidates[0]
        if first.get('title') and 'title' not in extracted:
            extracted['title'] = first['title']
        if first.get('name') and 'name' not in extracted:
            extracted['name'] = first['name']
        if first.get('url') and 'top_url' not in extracted:
            extracted['top_url'] = first['url']
        # Keep the established generic "candidates" key for compatibility,
        # and record the source list so prompt consumers know what it represents.
        extracted['candidate_source'] = list_key
        extracted['candidates'] = candidates
        break

    if not extracted.get('candidates'):
        for object_key in GENERIC_FOLLOWUP_OBJECT_KEYS:
            value = payload.get(object_key)
            if not isinstance(value, dict):
                continue
            candidate = _generic_candidate_from_item(value)
            if not candidate:
                continue
            extracted['candidate_source'] = object_key
            extracted['candidates'] = [candidate]
            break

    return extracted


def _successful_tool_trace_arguments(data: dict, tool_name: str) -> list[dict]:
    """Return successful argument payloads for one tool in execution order."""
    trace = data.get('_tool_trace')
    if not isinstance(trace, list):
        return []

    arguments = []
    for entry in trace:
        if not isinstance(entry, dict) or entry.get('tool') != tool_name:
            continue
        if entry.get('ok') is False:
            continue
        entry_arguments = entry.get('arguments')
        arguments.append(entry_arguments if isinstance(entry_arguments, dict) else {})
    return arguments


def _compact_request_arguments(arguments: dict) -> dict:
    """Bound safe request fields so empty/sparse results still retain intent."""
    if not isinstance(arguments, dict):
        return {}

    compact = _compact_generic_scalars(
        arguments,
        max_fields=GENERIC_FOLLOWUP_MAX_SCALAR_FIELDS,
    )
    for field, value in arguments.items():
        if (
            field in compact
            or not _safe_generic_key(field)
            or not isinstance(value, list)
            or not value
        ):
            continue
        items = []
        for item in value[:10]:
            if not _is_generic_scalar(item):
                continue
            item_value = _compact_generic_scalar(field, item)
            if item_value not in (None, '', [], {}):
                items.append(item_value)
        if len(value) > 10:
            items.append(
                f"... [{len(value) - 10} items truncated for follow-up context]"
            )
        if items:
            compact[field] = items
    return compact


def _extract_generic_tool_request(data: dict, tool_name: str) -> dict:
    arguments = _successful_tool_trace_arguments(data, tool_name)
    if not arguments:
        return {}
    request = _compact_request_arguments(arguments[-1])
    if len(arguments) > 1:
        request['runs_count'] = len(arguments)
    return request


_SPOTIFY_ARGUMENT_FIELDS = (
    'action',
    'query',
    'type',
    'device',
    'device_id',
    'level',
    'state',
    'mood',
    'genre',
    'time_range',
    'limit',
)

_SPOTIFY_SCALAR_FIELDS = (
    'action',
    'query',
    'type',
    'time_range',
    'count',
    'total_followed',
    'has_more',
    'playing',
    'name',
    'artist',
    'album',
    'progress',
    'duration',
    'device',
    'volume',
    'shuffle',
    'device_id',
    'device_name',
    'uri',
    'spotify_url',
    'show',
    'show_uri',
    'source',
    'publisher',
)

_SPOTIFY_LIST_FIELDS = (
    'results',
    'items',
    'artists',
    'devices',
    'playlists',
    'tracks',
    'episodes',
    'suggestions',
)

_SPOTIFY_CANDIDATE_FIELDS = (
    'id',
    'number',
    'name',
    'artist',
    'uri',
    'spotify_url',
    'type',
    'owner',
    'publisher',
    'show',
    'show_uri',
    'date',
    'duration',
    'duration_min',
    'release_date',
    'total_episodes',
    'active',
    'volume',
    'why',
    'followers',
    'popularity',
)


def _extract_spotify_followup(
    data: dict,
    payload: dict,
    max_candidates: int,
) -> dict:
    """Project Spotify's varied action payloads into durable chat references."""
    extracted = {}

    arguments = _successful_tool_trace_arguments(data, 'spotify')
    if arguments:
        latest_arguments = arguments[-1]
        for field in _SPOTIFY_ARGUMENT_FIELDS:
            value = latest_arguments.get(field)
            if value not in (None, '', [], {}):
                extracted[field] = value

    for field in _SPOTIFY_SCALAR_FIELDS:
        if field in extracted:
            continue
        value = payload.get(field)
        if value not in (None, '', [], {}):
            extracted[field] = value

    for list_field in _SPOTIFY_LIST_FIELDS:
        items = payload.get(list_field)
        if not isinstance(items, list) or not items:
            continue

        # Recommendation playback returns artist names rather than result rows.
        if all(isinstance(item, str) for item in items):
            extracted[f'{list_field}_names'] = [
                _truncate_followup_text(item, GENERIC_FOLLOWUP_STRING_MAX_CHARS)
                for item in items[:max_candidates]
            ]
            extracted[f'{list_field}_count'] = len(items)
            if len(items) > max_candidates:
                extracted[f'{list_field}_truncated'] = True
            continue

        candidates = []
        for item in items[:max_candidates]:
            if not isinstance(item, dict):
                continue
            candidate = {}
            for field in _SPOTIFY_CANDIDATE_FIELDS:
                value = item.get(field)
                if value not in (None, '', [], {}):
                    candidate[field] = value
            genres = item.get('genres')
            if isinstance(genres, list) and genres:
                candidate['genres'] = [
                    _truncate_followup_text(
                        genre,
                        GENERIC_FOLLOWUP_STRING_MAX_CHARS,
                    )
                    for genre in genres[:5]
                    if isinstance(genre, str) and genre
                ]
                if len(genres) > 5:
                    candidate['genres_count'] = len(genres)
                    candidate['genres_truncated'] = True
            if candidate:
                candidates.append(candidate)

        if candidates:
            extracted['candidate_source'] = list_field
            extracted['candidates'] = candidates
            extracted.setdefault('count', len(items))
            break

    return extracted


def _extract_spotify_runs_followup(
    data: dict,
    runs: list[dict],
    max_candidates: int,
) -> dict:
    """Preserve the useful browse result and final reference from a Spotify tool loop."""
    extracted = _extract_spotify_followup(data, {}, max_candidates)
    extracted['runs_count'] = len(runs)

    # Work backward so a later corrective browse supersedes an earlier wrong result.
    for run in reversed(runs):
        payload = run.get('data') if isinstance(run.get('data'), dict) else run
        if not isinstance(payload, dict):
            continue
        browse = _extract_spotify_followup({}, payload, max_candidates)
        if not browse.get('candidates'):
            continue
        for field in (
            'show',
            'show_uri',
            'count',
            'candidate_source',
            'candidates',
        ):
            if field in browse:
                extracted[field] = browse[field]
        break

    # Successful result aggregation is chronological, so retain the final played
    # URI/type without replacing the richer episode/track browse candidates.
    if runs:
        final_run = runs[-1]
        final_payload = (
            final_run.get('data')
            if isinstance(final_run.get('data'), dict)
            else final_run
        )
        if isinstance(final_payload, dict):
            for field in ('uri', 'type'):
                value = final_payload.get(field)
                if value not in (None, '', [], {}):
                    extracted[field] = value

    return extracted


def _mcp_text_runs(value: dict) -> list[dict]:
    """Normalize one or repeated text-oriented MCP results into runs."""
    results = value.get('results')
    if isinstance(results, list):
        return [run for run in results if isinstance(run, dict)]
    return [value]


def _mcp_text_from_run(run: dict) -> str:
    """Prefer normalized MCP full_text, falling back to raw text parts."""
    full_text = run.get('full_text')
    if isinstance(full_text, str) and full_text:
        return full_text

    raw = run.get('raw')
    if not isinstance(raw, list):
        return ''
    return '\n'.join(
        part['text']
        for part in raw
        if isinstance(part, dict) and isinstance(part.get('text'), str)
    )


def _extract_malwarebytes_followup(data: dict, tool_name: str, value) -> dict:
    """Keep indicator verdicts from JSON-prefixed MCP text for later turns."""
    runs = value if isinstance(value, list) else _mcp_text_runs(value)
    arguments = _successful_tool_trace_arguments(data, tool_name)
    compact_runs = []
    for index, run in enumerate(runs[-3:], start=max(0, len(runs) - 3)):
        if not isinstance(run, dict):
            continue
        payload = run.get('data') if isinstance(run.get('data'), dict) else run
        text = _mcp_text_from_run(payload)
        compact = {'provider': 'malwarebytes'}
        bound_args = _workflow_source_arguments(run)
        request = bound_args if bound_args is not None else (
            arguments[index] if index < len(arguments) else None
        )
        if request:
            compact['request'] = _bounded_structured_followup_value(request, max_chars=1000)
        if text:
            try:
                result, _ = json.JSONDecoder().raw_decode(text.lstrip())
            except (ValueError, TypeError):
                compact['response_excerpt'] = _bounded_head_tail_excerpt(text, 1000)
            else:
                compact['result'] = _bounded_structured_followup_value(result, max_chars=2000)
            if tool_name == 'mcp_malwarebytes_reputation-whois':
                # The service may put registration facts after its JSON header.
                raw_whois = text.partition('Raw WHOIS Query Result:')[2].strip()
                if raw_whois:
                    compact['whois_excerpt'] = _truncate_followup_text(raw_whois, 1200)
        compact_runs.append(compact)
    if not compact_runs:
        return {}
    if len(runs) == 1:
        return compact_runs[0]
    return {
        'provider': 'malwarebytes', 'runs_count': len(runs), 'runs': compact_runs,
        'runs_truncated': len(runs) > len(compact_runs),
    }


def _bounded_fetch_excerpt(text: str) -> str:
    """Keep the useful beginning and pagination-bearing tail of fetched text."""
    return _bounded_head_tail_excerpt(
        text,
        FOLLOWUP_FETCH_EXCERPT_MAX_CHARS,
    )


def _extract_duckduckgo_search_followup(
    data: dict,
    value: dict,
    max_candidates: int,
) -> dict:
    """Compact DuckDuckGo's numbered text results into durable candidates."""
    runs = _mcp_text_runs(value)
    arguments = _successful_tool_trace_arguments(data, 'mcp_duckduckgo_search')
    extracted = {'runs_count': len(runs)}

    if arguments:
        latest = arguments[-1]
        for field in ('query', 'region', 'max_results'):
            if latest.get(field) not in (None, '', [], {}):
                extracted[field] = latest[field]
        queries = []
        for argument in arguments:
            query = argument.get('query')
            if isinstance(query, str) and query and query not in queries:
                queries.append(query)
        if len(queries) > 1:
            extracted['queries'] = queries

    candidates = []
    urls_seen = []
    seen_urls: set[str] = set()
    advertised_count = 0
    found_advertised_count = False

    for run in runs:
        text = _mcp_text_from_run(run)
        count_match = _DUCKDUCKGO_RESULT_COUNT_RE.search(text)
        if count_match:
            advertised_count += int(count_match.group(1))
            found_advertised_count = True

        parsed_result = False
        for match in _DUCKDUCKGO_RESULT_RE.finditer(text):
            parsed_result = True
            url = match.group('url').rstrip(').,;')
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            if len(urls_seen) < max_candidates * 2:
                urls_seen.append(_truncate_followup_text(url, 2048))
            if len(candidates) >= max_candidates:
                continue
            candidate = {
                'title': _truncate_followup_text(
                    ' '.join(match.group('title').split()),
                    300,
                ),
                'url': _truncate_followup_text(url, 2048),
            }
            snippet = ' '.join(match.group('snippet').split())
            if snippet:
                candidate['snippet'] = _truncate_followup_text(snippet, 500)
            candidates.append(candidate)

        # Preserve URL grounding if the upstream human-readable format changes.
        if not parsed_result:
            for url in _MCP_URL_RE.findall(text):
                url = url.rstrip(').,;')
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                if len(urls_seen) < max_candidates * 2:
                    urls_seen.append(_truncate_followup_text(url, 2048))

    if found_advertised_count:
        extracted['results_count'] = advertised_count
    elif urls_seen or candidates:
        extracted['results_count'] = len(seen_urls) or len(candidates)
    if urls_seen:
        extracted['top_url'] = urls_seen[0]
        extracted['urls_seen'] = urls_seen
    if candidates:
        extracted['candidates'] = candidates
    return extracted


_BRAVE_RESULT_LIST_KEYS = (
    'results',
    'items',
    'videos',
    'locations',
    'cities',
    'addresses',
    'streets',
)


def _mcp_json_values(run: dict) -> list:
    """Decode JSON-oriented MCP text parts without replaying their raw bodies."""
    texts = []
    full_text = run.get('full_text')
    if isinstance(full_text, str) and full_text.strip():
        texts.append(full_text)
    raw = run.get('raw')
    if isinstance(raw, list):
        for part in raw:
            text = part.get('text') if isinstance(part, dict) else None
            if isinstance(text, str) and text.strip() and text not in texts:
                texts.append(text)

    decoded = []
    for text in texts:
        try:
            decoded.append(json.loads(text))
        except (TypeError, ValueError):
            continue
    return decoded


def _brave_result_rows(value) -> list[dict]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return []
    for field in _BRAVE_RESULT_LIST_KEYS:
        rows = value.get(field)
        if isinstance(rows, list):
            return [item for item in rows if isinstance(item, dict)]
    if any(value.get(field) for field in ('url', 'title', 'name')):
        return [value]
    return []


def _compact_brave_candidate(item: dict) -> dict:
    candidate = _generic_candidate_from_item(item)

    description = item.get('description')
    if isinstance(description, str) and description.strip():
        candidate['description'] = _truncate_followup_text(
            description.strip(),
            500,
        )

    properties = item.get('properties')
    if isinstance(properties, dict):
        image_url = properties.get('url')
        if isinstance(image_url, str) and image_url:
            candidate['image_url'] = _truncate_followup_text(
                image_url,
                GENERIC_FOLLOWUP_URL_MAX_CHARS,
            )
        for field in ('width', 'height'):
            if properties.get(field) is not None:
                candidate[field] = properties[field]

    thumbnail = item.get('thumbnail')
    if isinstance(thumbnail, dict):
        thumbnail_url = thumbnail.get('src') or thumbnail.get('url')
        if isinstance(thumbnail_url, str) and thumbnail_url:
            candidate['thumbnail'] = _truncate_followup_text(
                thumbnail_url,
                GENERIC_FOLLOWUP_URL_MAX_CHARS,
            )

    coordinates = item.get('coordinates')
    if (
        isinstance(coordinates, list)
        and 1 < len(coordinates) <= 3
        and all(isinstance(part, (int, float)) for part in coordinates)
    ):
        candidate['coordinates'] = coordinates
    return candidate


def _extract_brave_search_followup(
    data: dict,
    tool_name: str,
    value: dict,
    max_candidates: int,
) -> dict:
    """Compact every Brave MCP search shape, including newly added tools."""
    runs = _mcp_text_runs(value)
    extracted = {'runs_count': len(runs)}

    request = _extract_generic_tool_request(data, tool_name)
    for field, field_value in request.items():
        extracted[field] = field_value

    candidates = []
    urls_seen = []
    seen_urls: set[str] = set()
    max_urls = max_candidates * 2
    parsed_results_count = 0

    def add_url(url):
        if not isinstance(url, str):
            return
        url = url.rstrip(').,;')
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        if len(urls_seen) < max_urls:
            urls_seen.append(
                _truncate_followup_text(
                    url,
                    GENERIC_FOLLOWUP_URL_MAX_CHARS,
                )
            )

    for run in runs:
        parsed_rows = []
        for decoded in _mcp_json_values(run):
            parsed_rows.extend(_brave_result_rows(decoded))
        parsed_results_count += len(parsed_rows)

        for row in parsed_rows:
            candidate = _compact_brave_candidate(row)
            for field in (
                'url', 'image_url', 'thumbnail_url', 'provider_url', 'thumbnail',
            ):
                add_url(candidate.get(field))
            if candidate and len(candidates) < max_candidates:
                candidates.append(candidate)

        text = _mcp_text_from_run(run)
        for url in _MCP_URL_RE.findall(text):
            add_url(url)

    if candidates:
        extracted['results_count'] = parsed_results_count or len(candidates)
        extracted['candidates'] = candidates
        first = candidates[0]
        if first.get('title'):
            extracted['title'] = first['title']
        if first.get('url'):
            extracted['top_url'] = first['url']
    if urls_seen:
        extracted.setdefault('top_url', urls_seen[0])
        extracted['urls_seen'] = urls_seen
    return extracted


def _extract_mcp_fetch_followup(data: dict, tool_name: str, value: dict) -> dict:
    """Compact DuckDuckGo/Fetch page retrieval for persisted follow-up turns."""
    runs = _mcp_text_runs(value)
    arguments = _successful_tool_trace_arguments(data, tool_name)
    extracted = {'runs_count': len(runs)}

    fetched_urls = []
    for argument in arguments:
        url = argument.get('url')
        if isinstance(url, str) and url and url not in fetched_urls:
            fetched_urls.append(_truncate_followup_text(url, 2048))
    if arguments:
        latest = arguments[-1]
        for field in ('url', 'start_index', 'max_length', 'raw', 'backend'):
            if latest.get(field) not in (None, '', [], {}):
                extracted[field] = latest[field]
    if fetched_urls:
        extracted['fetched_urls'] = fetched_urls

    latest_text = ''
    for run in runs:
        text = _mcp_text_from_run(run)
        if text:
            latest_text = text
    if not latest_text:
        return extracted

    extracted['content_characters'] = len(latest_text)
    extracted['content_excerpt'] = _bounded_fetch_excerpt(latest_text)
    content_info = _MCP_FETCH_CONTENT_INFO_RE.search(latest_text)
    if content_info:
        start, end, total = (int(value) for value in content_info.groups())
        extracted['content_start'] = start
        extracted['content_end'] = end
        extracted['content_total'] = total
        if end < total:
            extracted['has_more'] = True
    return extracted


def truncate_followup_summary(summary: str, max_chars: int = FOLLOWUP_SUMMARY_MAX_CHARS) -> str:
    """Trim stored summaries to a stable prompt-sized excerpt."""
    if not isinstance(summary, str):
        return ''
    summary = summary.strip()
    return _truncate_followup_text(
        summary,
        max_chars,
        suffix=_FOLLOWUP_TRUNCATION_SUFFIX,
    )


def compact_text_summarizer_item(
    item,
    max_candidates: int = FOLLOWUP_DEFAULT_MAX_CANDIDATES,
    summary_max_chars: int = FOLLOWUP_SUMMARY_MAX_CHARS,
) -> dict | None:
    """Compact any text_summarizer operation for history/evidence storage."""
    if not isinstance(item, dict):
        return None
    if isinstance(item.get('data'), dict) and not any(
        field in item for field in ('summary', 'source', 'summary_meta', 'keywords', 'statistics', 'sentiment')
    ):
        item = item['data']

    extracted = {}
    summary = item.get('summary')
    if isinstance(summary, str) and summary.strip():
        extracted['summary'] = truncate_followup_summary(
            summary,
            max_chars=summary_max_chars,
        )

    source = item.get('source') if isinstance(item.get('source'), dict) else {}
    for field in ('stash_ref', 'file_id', 'space_id', 'source', 'characters_loaded'):
        if source.get(field) not in (None, '', [], {}):
            extracted[field] = source[field]

    meta = item.get('summary_meta') if isinstance(item.get('summary_meta'), dict) else {}
    for field in (
        'summary_method',
        'llm_used',
        'llm_provider',
        'llm_model',
        'chunks_used',
        'chunks_total',
        'input_characters',
        'fallback_reason',
    ):
        if field in meta and meta[field] not in (None, ''):
            extracted[field] = meta[field]

    keywords = item.get('keywords')
    if isinstance(keywords, list) and keywords:
        compact_keywords = []
        for keyword in keywords[:max_candidates]:
            if not isinstance(keyword, dict):
                continue
            compact = _generic_candidate_from_item(keyword)
            if compact:
                compact_keywords.append(compact)
        if compact_keywords:
            extracted['keywords_count'] = len(keywords)
            extracted['keywords'] = compact_keywords

    for field in ('statistics', 'sentiment'):
        value = item.get(field)
        if not isinstance(value, dict):
            continue
        compact = _generic_candidate_from_item(value)
        if compact:
            extracted[field] = compact

    return extracted or None


def extract_text_summarizer_followup(value, max_candidates: int) -> dict | None:
    """Preserve summaries plus keywords/count/sentiment operation results."""
    if isinstance(value, list):
        selected = value[:max_candidates]
        summary_max_chars = max(
            800,
            FOLLOWUP_SUMMARY_MAX_CHARS // max(1, len(selected)),
        )
        items = [
            compact_text_summarizer_item(
                item,
                max_candidates=max_candidates,
                summary_max_chars=summary_max_chars,
            )
            for item in selected
        ]
        items = [item for item in items if item]
        if not items:
            return None
        latest = items[-1]
        extracted = {'results_count': len(value)}
        if all(item.get('summary') for item in items):
            extracted['summaries'] = items
        else:
            extracted['latest'] = latest
            extracted['results'] = items
        if latest.get('stash_ref'):
            extracted['latest_stash_ref'] = latest['stash_ref']
        return extracted

    if isinstance(value, dict):
        return compact_text_summarizer_item(value, max_candidates=max_candidates)
    return None


def _manage_intel_payloads(value) -> list[dict]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def _manage_intel_trace_arguments(data: dict) -> list[dict]:
    trace = data.get('_tool_trace')
    if not isinstance(trace, list):
        return []

    args = []
    for entry in trace:
        if not isinstance(entry, dict) or entry.get('tool') != 'manage_intel':
            continue
        if entry.get('ok') is False:
            continue
        entry_args = entry.get('arguments')
        args.append(entry_args if isinstance(entry_args, dict) else {})
    return args


def _safe_intel_file_from_name(file_name: str | None) -> Path | None:
    if not isinstance(file_name, str) or not file_name.strip():
        return None

    name = file_name.strip().lstrip('/')
    if '/' in name or '\\' in name:
        return None
    if name == 'README.md':
        return None

    candidate = (MANAGE_INTEL_DIR / name).resolve()
    root = MANAGE_INTEL_DIR.resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if candidate.suffix not in ('.md', '.txt', ''):
        return None
    if candidate.suffix == '':
        candidate = candidate.with_suffix('.md')
    return candidate


def _read_manage_intel_document(file_name: str | None) -> dict | None:
    path = _safe_intel_file_from_name(file_name)
    if not path or not path.exists() or not path.is_file():
        return None

    try:
        content = path.read_text(encoding='utf-8')
    except OSError:
        return None

    return {
        'content': content,
        'size_bytes': len(content),
        'content_sha256': hashlib.sha256(content.encode('utf-8')).hexdigest(),
    }


def _compact_ingest_summary(ingest: dict) -> dict:
    if not isinstance(ingest, dict):
        return {}
    compact = {}
    for field in ('ingested', 'new_files', 'total_facts', 'modes', 'partial', 'failed_modes'):
        if ingest.get(field) not in (None, '', [], {}):
            compact[field] = ingest[field]
    if ingest.get('warning'):
        compact['warning'] = _truncate_followup_text(
            str(ingest['warning']),
            500,
        )
    if ingest.get('error'):
        compact['error'] = _truncate_followup_text(
            str(ingest['error']),
            500,
        )
    return compact


def _manage_intel_document_meta(doc: dict) -> dict:
    return {
        key: value
        for key, value in doc.items()
        if key not in {'content', 'appended_content'} and value not in (None, '', [], {})
    }


def _extract_manage_intel_followup(data: dict, max_candidates: int) -> dict | None:
    all_payloads = _manage_intel_payloads(data.get('manage_intel'))
    payloads = all_payloads[-max_candidates:]
    if not payloads:
        return None

    trace_args = _manage_intel_trace_arguments(data)[-max_candidates:]
    operations = []
    documents = []

    trace_offset = max(0, len(payloads) - len(trace_args))
    for index, payload in enumerate(payloads):
        trace_index = index - trace_offset
        args = (
            trace_args[trace_index]
            if 0 <= trace_index < len(trace_args)
            else {}
        )
        action = payload.get('action') or args.get('action')
        file_name = payload.get('file') or args.get('path')

        operation = {}
        for field, value in (
            ('action', action),
            ('file', file_name),
            ('size_bytes', payload.get('size_bytes')),
            ('created', payload.get('created')),
            ('versioned', payload.get('versioned')),
            ('updated', payload.get('updated')),
            ('appended', payload.get('appended')),
            ('deleted', payload.get('deleted')),
            ('count', payload.get('count')),
            ('match_count', payload.get('match_count')),
            ('matches_returned', payload.get('matches_returned')),
            ('matches_truncated', payload.get('matches_truncated')),
            ('line_count', payload.get('line_count')),
            ('file_sha256', payload.get('file_sha256')),
        ):
            if value not in (None, '', [], {}):
                operation[field] = value

        ingest = _compact_ingest_summary(payload.get('ingest'))
        if ingest:
            operation['ingest'] = ingest

        if isinstance(payload.get('files'), list):
            operation['files_count'] = payload.get('count', len(payload['files']))
            operation['files'] = [
                {
                    key: item[key]
                    for key in ('path', 'size_bytes', 'modified')
                    if isinstance(item, dict) and item.get(key) not in (None, '', [], {})
                }
                for item in payload['files'][:max_candidates]
                if isinstance(item, dict)
            ]

        if isinstance(payload.get('matches'), list):
            match_limit = 5 if max_candidates > FOLLOWUP_DEFAULT_MAX_CANDIDATES else 2
            compact_matches = [
                _generic_candidate_from_item(item)
                for item in payload['matches'][:match_limit]
                if isinstance(item, dict)
            ]
            compact_matches = [item for item in compact_matches if item]
            if compact_matches:
                operation['matches'] = compact_matches

        content = payload.get('content')
        content_source = 'tool_result'
        doc_meta = None
        if not isinstance(content, str) and action in {'create', 'read', 'update', 'append'}:
            doc_meta = _read_manage_intel_document(file_name)
            if doc_meta:
                content = doc_meta['content']
                content_source = 'jarvis-intel/current_file'

        if isinstance(content, str):
            compact_content = (
                content
                if len(content) <= FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS
                else truncate_followup_summary(
                    content,
                    max_chars=FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS,
                )
            )
            doc = {
                'action': action,
                'file': file_name,
                'content': compact_content,
                'content_source': content_source,
                'size_bytes': payload.get('size_bytes', len(content)),
                'content_characters': len(content),
                'content_truncated': len(compact_content) < len(content.strip()),
                'content_sha256': (
                    payload.get('file_sha256')
                    or (doc_meta or {}).get('content_sha256')
                    or hashlib.sha256(content.encode('utf-8')).hexdigest()
                ),
            }
            if isinstance(payload.get('appended_content'), str):
                appended_content = payload['appended_content']
                doc['appended_content'] = (
                    appended_content
                    if len(appended_content) <= 1000
                    else truncate_followup_summary(
                        appended_content,
                        max_chars=1000,
                    )
                )
            documents.append(doc)
            operation['document_available'] = True
            operation['content_source'] = content_source

        if operation:
            operations.append(operation)

    if not operations and not documents:
        return None

    extracted = {
        'operation_count': len(operations),
        'operations_total': len(all_payloads),
        'operations': operations,
    }
    if len(all_payloads) > len(payloads):
        extracted['operations_truncated'] = True
    if operations:
        latest = operations[-1]
        for field in (
            'action',
            'file',
            'size_bytes',
            'created',
            'versioned',
            'updated',
            'appended',
            'deleted',
        ):
            if latest.get(field) not in (None, '', [], {}):
                extracted[f'latest_{field}'] = latest[field]
    if documents:
        extracted['documents'] = [
            _manage_intel_document_meta(doc)
            for doc in documents[:max_candidates]
        ]
        extracted['latest_document'] = _manage_intel_document_meta(documents[-1])
        extracted['latest_content'] = documents[-1]['content']
        extracted['latest_content_source'] = documents[-1]['content_source']
        if documents[-1].get('appended_content'):
            extracted['latest_appended_content'] = documents[-1]['appended_content']
    return extracted


def _bounded_content_excerpt(
    value,
    *,
    max_chars: int = FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS,
) -> str:
    text = value if isinstance(value, str) else str(value)
    text = text.strip()
    if not text:
        return ''
    return _bounded_head_tail_excerpt(text, max_chars)


def _nested_followup_field_is_sensitive(field: str) -> bool:
    lowered = field.lower()
    return (
        lowered in {'headers', 'cookies', 'set-cookie'}
        or any(part in lowered for part in GENERIC_FOLLOWUP_SENSITIVE_KEY_PARTS)
    )


def _sanitize_nested_followup_value(
    value,
    *,
    depth: int = 0,
    max_depth: int = 4,
    max_fields: int = 30,
    max_items: int = 10,
    max_string_chars: int = 1000,
):
    """Return a secret-safe, strict-JSON value with explicit compaction sentinels."""
    if depth > max_depth:
        return {
            _FOLLOWUP_STRUCTURAL_TRUNCATION_KEY: True,
            '_followup_reason': 'depth_limit',
        }
    if isinstance(value, dict):
        compact = {}
        safe_items = []
        redacted_fields = 0
        for field, field_value in value.items():
            if not isinstance(field, str):
                continue
            if _nested_followup_field_is_sensitive(field):
                redacted_fields += 1
                continue
            safe_items.append((field, field_value))

        for field, field_value in safe_items[:max_fields]:
            sanitized = _sanitize_nested_followup_value(
                field_value,
                depth=depth + 1,
                max_depth=max_depth,
                max_fields=max_fields,
                max_items=max_items,
                max_string_chars=max_string_chars,
            )
            if sanitized not in (None, '', [], {}):
                compact[field] = sanitized
        omitted_fields = max(0, len(safe_items) - max_fields)
        if omitted_fields:
            compact[_FOLLOWUP_STRUCTURAL_TRUNCATION_KEY] = True
            compact['_followup_omitted_fields'] = omitted_fields
        if redacted_fields:
            compact['_followup_redacted_fields'] = redacted_fields
        return compact
    if isinstance(value, list):
        compact = []
        for item in value[:max_items]:
            sanitized = _sanitize_nested_followup_value(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                max_fields=max_fields,
                max_items=max_items,
                max_string_chars=max_string_chars,
            )
            if sanitized not in (None, '', [], {}):
                compact.append(sanitized)
        omitted_items = max(0, len(value) - max_items)
        if omitted_items:
            compact.append(
                {
                    _FOLLOWUP_STRUCTURAL_TRUNCATION_KEY: True,
                    '_followup_omitted_items': omitted_items,
                }
            )
        return compact
    if isinstance(value, str):
        return _truncate_followup_text(value, max_string_chars)
    if isinstance(value, float) and not math.isfinite(value):
        return (
            f"{value} "
            "[non-finite number normalized for follow-up context]"
        )
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _truncate_followup_text(str(value), 300)


def _bounded_structured_followup_value(
    value,
    *,
    max_chars: int = FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS,
):
    """Compact nested data structurally without ever slicing serialized JSON."""
    profiles = (
        (30, 10, 1000),
        (20, 8, 500),
        (12, 6, 250),
        (8, 4, 120),
        (5, 3, 60),
    )
    for max_fields, max_items, max_string_chars in profiles:
        compact = _sanitize_nested_followup_value(
            value,
            max_fields=max_fields,
            max_items=max_items,
            max_string_chars=max_string_chars,
        )
        if len(_strict_json_text(compact)) <= max_chars:
            return compact

    if isinstance(value, dict):
        return {
            _FOLLOWUP_STRUCTURAL_TRUNCATION_KEY: True,
            '_followup_reason': 'size_limit',
            '_followup_original_fields': len(value),
        }
    if isinstance(value, list):
        return [
            {
                _FOLLOWUP_STRUCTURAL_TRUNCATION_KEY: True,
                '_followup_reason': 'size_limit',
                '_followup_original_items': len(value),
            }
        ]
    return _truncate_followup_text(str(value), max_chars)


def _restore_immersive_page_tokens(original, compact):
    """Restore provider handoff tokens that generic secret filtering removes."""
    if isinstance(original, dict) and isinstance(compact, dict):
        restored = 0
        for field, value in original.items():
            if field == 'page_token' and isinstance(value, str) and value:
                compact[field] = _truncate_followup_text(value, 20000)
                restored += 1
            elif field in compact:
                _restore_immersive_page_tokens(value, compact[field])
        if restored and isinstance(compact.get('_followup_redacted_fields'), int):
            remaining = compact['_followup_redacted_fields'] - restored
            if remaining > 0:
                compact['_followup_redacted_fields'] = remaining
            else:
                compact.pop('_followup_redacted_fields', None)
    elif isinstance(original, list) and isinstance(compact, list):
        for source_item, compact_item in zip(original, compact):
            _restore_immersive_page_tokens(source_item, compact_item)
    return compact


def _bounded_immersive_followup_value(value, *, max_chars: int):
    compact = _bounded_structured_followup_value(value, max_chars=max_chars)
    return _restore_immersive_page_tokens(value, compact)


def _extract_external_network_intel_followup(payload: dict) -> dict:
    """Keep useful reputation facts while excluding raw report narratives."""
    reputation = payload.get('reputation')
    if not isinstance(reputation, dict):
        return {}

    compact = {}
    abuse = reputation.get('abuseipdb')
    if isinstance(abuse, dict):
        allowed_abuse_fields = (
            'status', 'configured', 'source', 'source_url', 'max_age_days',
            'abuse_confidence_score', 'total_reports', 'distinct_reporters',
            'last_reported_at', 'is_whitelisted', 'is_tor', 'country_code',
            'usage_type', 'isp', 'domain', 'hostnames', 'interpretation_note',
        )
        compact_abuse = {
            field: abuse[field]
            for field in allowed_abuse_fields
            if abuse.get(field) not in (None, '', [], {})
        }
        if compact_abuse:
            compact['abuseipdb'] = compact_abuse

    internetdb = reputation.get('shodan_internetdb')
    if isinstance(internetdb, dict):
        allowed_internetdb_fields = (
            'status', 'source', 'source_url', 'hostnames', 'ports', 'tags',
            'cpes', 'vulnerabilities', 'data_age_notice',
        )
        compact_internetdb = {
            field: internetdb[field]
            for field in allowed_internetdb_fields
            if internetdb.get(field) not in (None, '', [], {})
        }
        if compact_internetdb:
            compact['shodan_internetdb'] = compact_internetdb

    if not compact:
        return {}
    return {
        'reputation': _bounded_structured_followup_value(
            compact,
            max_chars=FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS,
        )
    }


def _extract_query_service_logs_followup(
    payload: dict,
    max_candidates: int,
) -> dict:
    extracted = {}
    compact_logs = []
    logs = payload.get('logs')
    if isinstance(logs, list):
        sources = [(None, logs)]
    elif isinstance(logs, dict):
        sources = [
            (service, rows)
            for service, rows in logs.items()
            if isinstance(rows, list)
        ]
    else:
        sources = []

    for service, rows in sources:
        for item in rows:
            if not isinstance(item, dict):
                continue
            candidate = _generic_candidate_from_item(item)
            if service:
                candidate.setdefault('service', service)
            if candidate:
                compact_logs.append(candidate)
            if len(compact_logs) >= max_candidates:
                break
        if len(compact_logs) >= max_candidates:
            break
    if compact_logs:
        extracted['logs'] = compact_logs
        extracted['logs_count'] = sum(len(rows) for _, rows in sources)

    stats = payload.get('stats')
    if isinstance(stats, dict):
        compact_stats = _generic_candidate_from_item(stats)
        if not compact_stats:
            compact_stats = {}
            for service, values in stats.items():
                if not isinstance(values, dict):
                    continue
                candidate = _generic_candidate_from_item(values)
                if candidate:
                    compact_stats[service] = candidate
        if compact_stats:
            extracted['stats'] = compact_stats
    return extracted


def _extract_system_monitor_followup(payload: dict) -> dict:
    snapshot = {}
    for field in ('cpu', 'uptime', 'top_process'):
        value = payload.get(field)
        if not isinstance(value, dict):
            continue
        compact = _generic_candidate_from_item(value)
        if compact:
            snapshot[field] = compact

    memory = payload.get('memory')
    if isinstance(memory, dict):
        compact_memory = {}
        for field in ('ram', 'swap'):
            value = memory.get(field)
            if not isinstance(value, dict):
                continue
            compact = _generic_candidate_from_item(value)
            if compact:
                compact_memory[field] = compact
        if compact_memory:
            snapshot['memory'] = compact_memory
    return {'system_snapshot': snapshot} if snapshot else {}


def _extract_weather_forecast_followup(payload: dict) -> dict:
    """Keep a bounded weather outlook once, without raw/candidate duplication."""
    daily = payload.get('daily_forecast')
    if isinstance(daily, list) and daily:
        compact_days = []
        for item in daily[:10]:
            if not isinstance(item, dict):
                continue
            compact = {
                field: item[field]
                for field in (
                    'date', 'day', 'high', 'low', 'condition',
                    'precip_probability',
                )
                if item.get(field) not in (None, '', [], {})
            }
            if compact:
                compact_days.append(compact)
        if compact_days:
            extracted = {
                'daily_forecast': compact_days,
                'daily_forecast_count': len(daily),
            }
            if len(daily) > len(compact_days):
                extracted['daily_forecast_truncated'] = True
            return extracted

    intraday = payload.get('forecast')
    if isinstance(intraday, list) and intraday:
        compact_periods = []
        for item in intraday[:8]:
            if not isinstance(item, dict):
                continue
            compact = {
                field: item[field]
                for field in ('time', 'date', 'temp', 'high', 'low', 'condition')
                if item.get(field) not in (None, '', [], {})
            }
            if compact:
                compact_periods.append(compact)
        if compact_periods:
            return {
                'forecast': compact_periods,
                'forecast_count': len(intraday),
            }
    return {}


def _extract_gpu_hot_status_followup(payload: dict, max_candidates: int) -> dict:
    """Preserve the bounded remote GPU/host snapshot for later questions."""
    extracted = {}
    for field in (
        'host_label', 'transport', 'dashboard_url', 'timestamp',
        'gpu_count', 'process_count', 'processes_truncated',
    ):
        value = payload.get(field)
        if value not in (None, '', [], {}):
            extracted[field] = value

    gpus = payload.get('gpus')
    if isinstance(gpus, list):
        compact_gpus = []
        for gpu in gpus[:max_candidates]:
            if not isinstance(gpu, dict):
                continue
            compact = {
                field: gpu[field]
                for field in (
                    'index', 'name', 'utilization_percent',
                    'vram_used_mib', 'vram_total_mib',
                    'vram_capacity_percent', 'temperature_c',
                    'power_draw_w', 'performance_state',
                )
                if gpu.get(field) not in (None, '', [], {})
            }
            if compact:
                compact_gpus.append(compact)
        if compact_gpus:
            extracted['gpus'] = compact_gpus

    system = payload.get('system')
    if isinstance(system, dict):
        compact_system = {
            field: system[field]
            for field in (
                'cpu_percent', 'cpu_count', 'load_average_1m',
                'ram_percent', 'ram_used_gb', 'ram_total_gb', 'swap_percent',
            )
            if system.get(field) not in (None, '', [], {})
        }
        if compact_system:
            extracted['system'] = compact_system

    processes = payload.get('processes')
    if isinstance(processes, list):
        compact_processes = []
        for process in processes[:max_candidates]:
            if not isinstance(process, dict):
                continue
            compact = {
                field: process[field]
                for field in ('pid', 'name', 'gpu_index', 'vram_mib')
                if process.get(field) not in (None, '', [], {})
            }
            if compact:
                compact_processes.append(compact)
        if compact_processes:
            extracted['processes'] = compact_processes
    return extracted


def _extract_bounded_content_followup(
    key: str,
    payload: dict,
    max_candidates: int,
) -> dict:
    """Dedicated excerpts for result bodies that the scalar fallback omits."""
    extracted = {}

    text_fields = {
        'analyze_image': (
            ('analysis', 'analysis', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
        ),
        'analyze_video': (
            ('analysis', 'analysis', 3000),
            ('transcript', 'transcript_excerpt', 3000),
        ),
        'canvas': (
            ('content', 'content_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
        ),
        'stash': (
            ('content', 'content_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
        ),
        'pdf_read': (
            ('text', 'text_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
        ),
        'document_ocr': (
            ('markdown_excerpt', 'markdown_excerpt', FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS),
            ('output_excerpt', 'output_excerpt', FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS),
            ('parsed_json', 'parsed_json', FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS),
            ('parsed_json_excerpt', 'parsed_json_excerpt', FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS),
            ('page_outputs', 'page_outputs', FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS),
        ),
        'docling_convert': (
            ('markdown_excerpt', 'markdown_excerpt', FOLLOWUP_DOCUMENT_EXCERPT_MAX_CHARS),
        ),
        'transcribe_audio': (
            ('transcript', 'transcript_excerpt', 6000),
            ('transcript_excerpt', 'transcript_excerpt', 6000),
        ),
        'ssh_remote': (
            ('stdout', 'stdout_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
            ('stderr', 'stderr_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
            ('output', 'output_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
            ('upgrade_output', 'upgrade_output_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
        ),
        'phone_call': (
            ('summary', 'summary', 1200),
            ('transcript', 'transcript_excerpt', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
            ('follow_up_hints', 'follow_up_hints', 1200),
        ),
        'opencode': (
            ('opencode_result', 'result_preview', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
        ),
        'api_call': (
            ('response', 'response_preview', FOLLOWUP_CONTENT_EXCERPT_MAX_CHARS),
        ),
        'system_monitor': (
            ('summary_markdown', 'summary_markdown_excerpt', 1200),
            ('issue_summary', 'issue_summary', 600),
        ),
        'search_docs': (
            ('documentation', 'documentation_excerpt', 1200),
        ),
    }

    for source_field, target_field, limit in text_fields.get(key, ()):
        value = payload.get(source_field)
        if value in (None, '', [], {}):
            continue
        if not isinstance(value, str):
            preview = _bounded_structured_followup_value(
                value,
                max_chars=limit,
            )
            if preview not in (None, '', [], {}):
                extracted[target_field] = preview
            continue
        excerpt = _bounded_content_excerpt(value, max_chars=limit)
        if excerpt:
            extracted[target_field] = excerpt

    if key == 'api_call' and isinstance(payload.get('response'), dict):
        response_keys = [
            field
            for field in payload['response']
            if isinstance(field, str)
            and not _nested_followup_field_is_sensitive(field)
        ]
        extracted['response_keys_count'] = len(response_keys)
        extracted['response_keys'] = response_keys[:20]
        if len(response_keys) > 20:
            extracted['response_keys_truncated'] = True

    if key == 'analyze_image':
        sources = payload.get('sources')
        if isinstance(sources, list):
            extracted['sources'] = [
                _truncate_followup_text(
                    str(source),
                    GENERIC_FOLLOWUP_URL_MAX_CHARS,
                )
                for source in sources[:max_candidates]
                if source not in (None, '')
            ]
            if len(sources) > max_candidates:
                extracted['sources_truncated'] = True
                extracted['sources_count'] = len(sources)

    if key == 'query_service_logs':
        extracted.update(
            _extract_query_service_logs_followup(payload, max_candidates)
        )

    if key == 'system_monitor':
        extracted.update(_extract_system_monitor_followup(payload))

    if key == 'gpu_hot_status':
        extracted.update(_extract_gpu_hot_status_followup(payload, max_candidates))

    return extracted


def _source_ref_for_run(tool_name: str, payload: dict, request: dict) -> str | None:
    """Keep input identity distinct from generated text/transcript stash refs."""
    source = payload.get('source')
    candidates = [payload.get('source_stash_ref')]
    if isinstance(source, dict):
        candidates.append(source.get('stash_ref'))
    candidates.extend((request.get('stash_ref'), request.get('source')))
    space_id, file_id = request.get('space_id'), request.get('file_id')
    if (
        tool_name in {'pdf_read', 'document_ocr', 'stash'}
        and (tool_name != 'stash' or request.get('action') == 'read')
        and isinstance(space_id, str) and space_id
        and isinstance(file_id, str) and file_id
        and '/' not in space_id and '/' not in file_id
    ):
        candidates.append(f'stash://{space_id}/{file_id}')
    if tool_name == 'stash' and ('content' in payload or request.get('action') == 'read'):
        candidates.append(payload.get('ref'))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.startswith('stash://'):
            return candidate
    return None


def _workflow_source_arguments(run) -> dict | None:
    """Read arguments bound to this result, never an outer workflow trace."""
    if not isinstance(run, dict):
        return None
    arguments = run.get('_workflow_source_arguments')
    if not isinstance(arguments, dict):
        payload = run.get('data')
        arguments = payload.get('_workflow_source_arguments') if isinstance(payload, dict) else None
    return arguments if isinstance(arguments, dict) else None


def _compact_source_request_arguments(arguments: dict) -> dict:
    """Keep complete bounded input identities rather than shortened fake refs."""
    compact = _compact_request_arguments(arguments)
    for field in ('stash_ref', 'source', 'space_id', 'file_id', 'file_path', 'path'):
        value = arguments.get(field)
        if isinstance(value, str):
            compact.pop(field, None)
            if 0 < len(value) <= 2048:
                compact[field] = value
    return compact


def _extract_source_runs_followup(
    data: dict,
    tool_name: str,
    runs: list,
    max_candidates: int,
) -> dict | None:
    """Preserve each source result and its own successful request in order."""
    run_limit = max(
        FOLLOWUP_SOURCE_MAX_RUNS,
        min(max_candidates, FOLLOWUP_EVIDENCE_MAX_CANDIDATES),
    )
    selected = runs[:run_limit]
    arguments = _successful_tool_trace_arguments(data, tool_name)
    # Only successful results are accumulated by the orchestrator. Legacy or
    # partial traces cannot safely identify which request produced each result.
    paired_arguments = arguments if len(arguments) == len(runs) else []
    content_budget = FOLLOWUP_SOURCE_CONTENT_MAX_CHARS // max(1, len(selected))
    results = []
    unsupported_ordinals = []
    for index, run in enumerate(selected):
        if not isinstance(run, dict):
            unsupported_ordinals.append(index + 1)
            continue
        payload = run.get('data') if isinstance(run.get('data'), dict) else run
        single = {tool_name: run}
        request = {}
        run_arguments = _workflow_source_arguments(run)
        if run_arguments is None and paired_arguments:
            run_arguments = paired_arguments[index]
        if run_arguments is not None:
            request = _compact_source_request_arguments(run_arguments)
            single['_tool_trace'] = [{
                'tool': tool_name, 'ok': True, 'arguments': run_arguments,
            }]
        compact = (extract_followup_data(single, max_candidates=max_candidates) or {}).get(tool_name)
        if not isinstance(compact, dict) or not compact:
            unsupported_ordinals.append(index + 1)
            continue
        if request:
            compact['request'] = request
        # Execution order, not the uploaded Source N inventory: filtering must
        # not renumber a surviving second run as the first one.
        compact['run_ordinal'] = index + 1
        source_ref = _source_ref_for_run(tool_name, payload, request)
        if source_ref:
            compact['source_stash_ref'] = source_ref
        content_fields = [field for field in compact if field in _SOURCE_CONTENT_FIELDS]
        field_budget = content_budget // max(1, len(content_fields))
        for field in content_fields:
            value = compact[field]
            compact[field] = (
                _bounded_content_excerpt(value, max_chars=field_budget)
                if isinstance(value, str)
                else _bounded_structured_followup_value(value, max_chars=field_budget)
            )
        results.append(compact)
    if tool_name == 'text_summarizer':
        extracted = {'results_count': len(runs)}
        if results and all(item.get('summary') for item in results):
            extracted['summaries'] = results
        else:
            if results:
                extracted['latest'] = results[-1]
            extracted['results'] = results
        if results and results[-1].get('stash_ref'):
            extracted['latest_stash_ref'] = results[-1]['stash_ref']
    else:
        extracted = {'runs_count': len(runs), 'results': results}
    if unsupported_ordinals:
        extracted['unsupported_runs_count'] = len(unsupported_ordinals)
        extracted['unsupported_run_ordinals'] = unsupported_ordinals
    if len(runs) > run_limit:
        extracted['results_truncated'] = True
        extracted['truncated_runs_count'] = len(runs) - run_limit
    return extracted


def _extract_deepwiki_followup(data: dict, key: str, value, max_candidates: int) -> dict:
    """Keep bounded research runs with their own repository/question identity."""
    runs = value if isinstance(value, list) else [value]
    trace_arguments = _successful_tool_trace_arguments(data, key)
    # Partial traces must not bind a later repository/question to an earlier
    # result. New normalized payloads already carry their own request fields.
    matched_trace = len(trace_arguments) == len(runs)
    limit = max(1, min(max_candidates, 5))
    selected = list(enumerate(runs))[-limit:]
    per_run_budget = 7000 // max(1, len(selected))
    compact_runs = []
    for index, run in selected:
        if not isinstance(run, dict):
            continue
        arguments = _workflow_source_arguments(run)
        if arguments is None:
            arguments = trace_arguments[index] if matched_trace else {}
        compact_runs.append(project_deepwiki_data(
            run, arguments=arguments, max_chars=per_run_budget,
            max_sources=max_candidates,
        ))
    if not compact_runs:
        return {}
    if len(runs) == 1:
        return compact_runs[0]
    return {
        'runs_count': len(runs),
        'results': compact_runs,
        'results_truncated': len(compact_runs) < len(runs),
    }


_REMINDER_ROW_FIELDS = (
    'reminder_id', 'trigger_time', 'trigger_time_local', 'formatted_time',
    'recurring', 'recurrence_rule', 'duplicate_suppressed', 'gcal_synced', 'voice_delivery_conflict',
)
_REMINDER_SCHEDULE_FIELDS = (
    'kind', 'timezone', 'delay_seconds', 'date', 'time', 'weekday', 'day',
    'count', 'start_offset',
)


_SCHEDULE_TASK_REQUEST_FIELDS = (
    'action', 'task_id', 'name', 'task_type', 'query', 'workflow_id', 'when', 'timezone',
    'mode', 'enabled', 'allow_overlap', 'max_retries', 'timeout_seconds', 'status', 'limit',
)
_SCHEDULE_TASK_PRIVATE_FIELDS = {'metadata', 'voice_delivery', 'delivery'}


def _compact_selected_scalars(payload: dict, fields) -> dict:
    return {
        field: value for field in fields
        if (value := _compact_generic_scalar(field, payload.get(field))) is not None
    }


def _compact_scheduling_request(tool: str, arguments: dict) -> dict:
    if tool == 'create_reminder':
        request = _compact_selected_scalars(arguments, ('title', 'description', 'when'))
        if isinstance(arguments.get('schedule'), dict):
            request['schedule'] = _compact_selected_scalars(arguments['schedule'], _REMINDER_SCHEDULE_FIELDS)
    else:
        request = _compact_selected_scalars(arguments, _SCHEDULE_TASK_REQUEST_FIELDS)
    delivery = arguments.get('delivery')
    if isinstance(delivery, dict):
        mode = delivery.get('mode')
        speaker = delivery.get('speaker')
        if mode in ('origin', 'silent'):
            request['delivery'] = {'mode': mode}
        elif mode == 'speaker' and isinstance(speaker, str) and speaker.strip():
            request['delivery'] = {'mode': mode, 'speaker': _truncate_followup_text(speaker.strip(), 200)}
    return request


def _compact_reminder_row(payload: dict) -> dict:
    compact = _compact_selected_scalars(payload, _REMINDER_ROW_FIELDS)
    if destination := stored_voice_delivery(payload):
        compact['voice_delivery'] = destination
    return compact


def _compact_reminder_run(value: dict, arguments: dict, max_candidates: int, max_chars: int) -> dict:
    payload = value.get('data') if isinstance(value.get('data'), dict) else value
    failed = value.get('ok') is False or payload.get('needs_clarification') is True
    fields = FOLLOWUP_FIELDS['create_reminder'] if not failed else (
        'needs_clarification', 'clarification_question', 'schedule_rejection_reason',
        'requested_when', 'schedule_reference_time', 'schedule_timezone',
    )
    compact = _compact_selected_scalars(payload, fields)
    if failed:
        compact['ok'] = False
        if value.get('error_code') or payload.get('needs_clarification'):
            compact['error_code'] = value.get('error_code') or 'invalid_reminder_schedule'
        if value.get('error'):
            compact['error'] = _truncate_followup_text(str(value['error']), 300)
    elif isinstance(value.get('ok'), bool):
        compact['ok'] = value['ok']
    if not failed and (destination := stored_voice_delivery(payload)):
        compact['voice_delivery'] = destination
    request = _compact_scheduling_request('create_reminder', arguments)
    if request:
        compact['request'] = request
    if isinstance(payload.get('requested_schedule'), dict):
        compact['requested_schedule'] = _compact_selected_scalars(
            payload['requested_schedule'], _REMINDER_SCHEDULE_FIELDS,
        )
    rows = payload.get('reminders')
    if not failed and isinstance(rows, list):
        rows = [row for row in rows if isinstance(row, dict)]
        ids = [row['reminder_id'] for row in rows if type(row.get('reminder_id')) is int]
        # Keep every ID in the supported 366-day batch without repeating its
        # title, semantic schedule and reference clock hundreds of times.
        compact['reminder_ids'] = ids[:366]
        compact['reminder_ids_total'] = len(ids)
        compact['reminders'] = [
            _compact_reminder_row(row)
            for row in rows[:max(1, min(max_candidates, 5))]
        ]
        compact['reminders_shown'] = len(compact['reminders'])
        compact['reminders_truncated'] = len(rows) > len(compact['reminders'])
        for field, row in (('first_reminder', rows[0] if rows else None),
                           ('last_reminder', rows[-1] if rows else None)):
            if row:
                compact[field] = _compact_reminder_row(row)
        if compact['reminders_truncated'] or len(ids) > len(compact['reminder_ids']):
            compact['followup_note'] = (
                'Occurrence details are sampled; use list_reminders for omitted times or current state. '
                'Use only the reminder IDs retained here for follow-up actions.'
            )
        # Multiple independent creations share the same total history budget.
        # Prefer IDs to repeated occurrence details; any omitted IDs are explicit.
        while len(_strict_json_text(compact)) > max_chars and compact['reminders']:
            compact['reminders'].pop()
            compact['reminders_shown'] = len(compact['reminders'])
            compact['reminders_truncated'] = True
        while len(_strict_json_text(compact)) > max_chars and compact['reminder_ids']:
            compact['reminder_ids'].pop()
        compact['reminder_ids_truncated'] = len(ids) > len(compact['reminder_ids'])
        if compact['reminder_ids_truncated']:
            compact['followup_note'] = (
                'Some reminder IDs or occurrence details were omitted for follow-up context. '
                'Use list_reminders to recover them before acting on omitted reminders.'
            )
    if len(_strict_json_text(compact)) > max_chars:
        compact = _bounded_structured_followup_value(compact, max_chars=max_chars)
    return compact


def _extract_reminder_followup(data: dict, max_candidates: int, *, max_chars: int = 6500) -> dict:
    value = data.get('create_reminder')
    canonical = value if isinstance(value, list) else [value] if isinstance(value, dict) else []
    failures = [run for run in canonical if isinstance(run, dict) and (
        run.get('ok') is False or run.get('needs_clarification') is True or (isinstance(run.get('data'), dict)
                                  and run['data'].get('needs_clarification') is True)
    )]
    successes = [run for run in canonical if isinstance(run, dict) and run not in failures]
    trace = [entry for entry in data.get('_tool_trace') or []
             if isinstance(entry, dict) and entry.get('tool') == 'create_reminder']
    matched_trace = sum(entry.get('ok') is True for entry in trace) == len(successes)
    pending = iter(successes if matched_trace else [])
    # A partial trace cannot identify which saved receipt its arguments own.
    # Retain canonical receipts without attaching another reminder's subject.
    runs = [] if matched_trace else [(run, {}) for run in successes]
    reconstructed_failure = False
    for entry in trace:
        arguments = entry.get('arguments') if isinstance(entry.get('arguments'), dict) else {}
        if entry.get('ok') is True:
            saved = next(pending, None)
            if isinstance(saved, dict):
                runs.append((saved, arguments))
        elif entry.get('ok') is False:
            details = entry.get('result_data')
            if isinstance(details, dict) and details.get('needs_clarification') is True:
                runs.append(({'ok': False, 'error': entry.get('error'), 'data': details}, arguments))
                reconstructed_failure = True
    runs.extend((run, {}) for run in pending if isinstance(run, dict))
    if not reconstructed_failure:
        runs.extend((run, {}) for run in failures)
    if not runs:
        return {}
    selected = runs[-3:]
    # Reserve room for the wrapper and ordinary JSON whitespace around all IDs.
    projected = [_compact_reminder_run(run, arguments, max_candidates, max_chars // len(selected))
                 for run, arguments in selected]
    if len(runs) == 1:
        return projected[0]
    return {
        'runs_count': len(runs), 'results': projected,
        'results_truncated': len(selected) < len(runs),
        **({'followup_note': 'Some creation receipts were omitted; use list_reminders before acting on them.'}
           if len(selected) < len(runs) else {}),
    }


def _compact_scheduled_task_run(value: dict, arguments: dict, max_candidates: int) -> dict:
    payload = value.get('data') if isinstance(value.get('data'), dict) else value
    compact = _extract_generic_followup({
        field: item for field, item in payload.items()
        if field != 'tasks' and field not in _SCHEDULE_TASK_PRIVATE_FIELDS
    }, max_candidates)
    destination = stored_voice_delivery(payload)
    if destination is None and isinstance(task := payload.get('task'), dict):
        destination = stored_voice_delivery(task.get('metadata'))
    if destination is not None:
        compact['voice_delivery'] = destination

    tasks = payload.get('tasks')
    if isinstance(tasks, list) and not compact.get('candidates'):
        candidates = []
        for task in tasks[:max_candidates]:
            if not isinstance(task, dict):
                continue
            candidate = _generic_candidate_from_item({
                field: item for field, item in task.items() if field not in _SCHEDULE_TASK_PRIVATE_FIELDS
            })
            if destination := stored_voice_delivery(task.get('metadata')) or stored_voice_delivery(task):
                candidate['voice_delivery'] = destination
            if candidate:
                candidates.append(candidate)
        if candidates:
            compact.update(candidate_source='tasks', tasks_count=_generic_list_count(payload, 'tasks', tasks),
                           candidates=candidates)
            for source, field in (('title', 'title'), ('name', 'name'), ('url', 'top_url')):
                if candidate_value := candidates[0].get(source):
                    compact.setdefault(field, candidate_value)

    if request := _compact_scheduling_request('schedule_task', arguments):
        compact['request'] = request
    return compact


def _extract_scheduled_task_followup(data: dict, value: dict | list, max_candidates: int) -> dict:
    runs = value if isinstance(value, list) else [value]
    arguments = _successful_tool_trace_arguments(data, 'schedule_task')
    paired = len(arguments) == len(runs)
    start = max(0, len(runs) - 3)
    results = []
    for index, run in enumerate(runs[start:], start=start):
        if isinstance(run, dict):
            compact = _compact_scheduled_task_run(run, arguments[index] if paired else {}, max_candidates)
            if compact:
                results.append(compact)
    if not results:
        return {}
    if len(runs) == 1:
        return results[0]
    return {'runs_count': len(runs), 'results': results, 'results_truncated': len(results) < len(runs)}


def _restore_apify_trace_results(data: dict) -> dict:
    """Interleave failed Apify evidence with successes using the native trace."""
    trace = [row for row in data.get('_tool_trace') or [] if isinstance(row, dict)]
    tools = set()
    for row in trace:
        payload = row.get('result_data')
        if row.get('ok') is False and is_external_result(payload):
            payload = payload.get('data', payload)
            if payload['source'].get('provider') == 'apify' and isinstance(row.get('tool'), str):
                tools.add(row['tool'])
    if not tools:
        return data
    restored = dict(data)
    for tool in tools:
        canonical = data.get(tool, [])
        canonical = list(canonical) if isinstance(canonical, list) else [canonical]
        rows = [row for row in trace if row.get('tool') == tool]
        matched = sum(row.get('ok') is True for row in rows) == len(canonical)
        pending = iter(canonical if matched else [])
        ordered = [] if matched else list(canonical)
        for row in rows:
            if row.get('ok') is True:
                saved = next(pending, None)
                if saved is not None:
                    ordered.append(saved)
            elif row.get('ok') is False and is_external_result(row.get('result_data')):
                payload = row['result_data'].get('data', row['result_data'])
                if payload['source'].get('provider') != 'apify':
                    continue
                # The orchestrator's trace sanitizer already bounds nested
                # values. Its preview cannot prove page equivalence.
                payload = {**payload, 'limits': {
                    **payload.get('limits', {}), 'truncated': True, 'trace_compacted': True,
                    **({'status_order_unknown': True} if not matched else {}),
                }}
                ordered.append(payload)
        if ordered:
            restored[tool] = ordered
    return restored


_ENTRY_HELPERS = FollowupHelpers(
    truncate_text=_truncate_followup_text,
    bound_structured_value=_bounded_structured_followup_value,
    compact_scalar=_compact_generic_scalar,
)


def extract_followup_data(data: dict, max_candidates: int | None = None) -> dict | None:
    """
    Extract key data from tool results that enables follow-up actions.
    Returns a dict of tool_name -> relevant fields for each tool result.

    This allows the LLM to:
    - Edit videos using saved references or provider URLs
    - Reference previous images for variations
    - Act on created PDFs, converted files, transcripts, canvas pages
    - Continue multi-step workflows across separate API calls

    Mostly extracts identifiers and references. For text_summarizer, also
    preserves the compact structured summary because it may be the durable
    working copy of a much larger stash artifact.

    max_candidates: cap for ranked list tools (default FOLLOWUP_DEFAULT; use
    FOLLOWUP_EVIDENCE_MAX for Completion Guard grounding bundles).
    """
    if max_candidates is None:
        max_candidates = FOLLOWUP_DEFAULT_MAX_CANDIDATES
    workflow_value = workflow_result_payload(data)
    component_results = workflow_step_tool_results(workflow_value) if workflow_value else {}
    if workflow_value:
        aliases = _workflow_alias_names(data, component_results)
        data = {key: value for key, value in data.items() if key not in aliases}
    data = _restore_apify_trace_results(data)
    followup: dict = {}
    coverage_warning = data.get('_reminder_request_coverage_warning')
    coverage_note = _truncate_followup_text(coverage_warning, 1200) if isinstance(coverage_warning, str) else ''
    reminder_budget = 6500 - len(_strict_json_text({'request_coverage_warning': coverage_note})) - 64 if coverage_note else 6500
    reminder_followup = _extract_reminder_followup(data, max_candidates, max_chars=reminder_budget)
    if reminder_followup:
        followup['create_reminder'] = reminder_followup
    if coverage_note:
        followup.setdefault('create_reminder', {})['request_coverage_warning'] = coverage_note

    # Older/trace-only failed audio runs still own an already paid recording.
    # Reconstruct only when the canonical accumulated result is absent.
    if 'generate_audio' not in data:
        for row in reversed(data.get('_tool_trace') or []):
            if not isinstance(row, dict) or row.get('tool') != 'generate_audio' or row.get('ok') is not False:
                continue
            payload = row.get('result_data')
            payload = payload if isinstance(payload, dict) else {}
            completion = row.get('completion')
            if completion not in {'completed', 'rejected', 'unknown'}:
                saved = payload.get('saved')
                completion = 'completed' if isinstance(saved, dict) and saved.get('saved') is True else 'unknown'
            data = {**data, 'generate_audio': {
                'ok': False, 'completion': completion,
                'error': row.get('error'), 'data': payload,
            }}
            break

    # Failed webhook contracts live in the trace; successful runs are accumulated
    # separately. Retain both so a later correction has the same destination body.
    successful = data.get('send_webhook', [])
    successful = list(successful) if isinstance(successful, list) else [successful]
    pending_successes = iter(successful)
    webhook_runs = []
    for row in (data.get('_tool_trace') or []):
        if not isinstance(row, dict) or row.get('tool') != 'send_webhook':
            continue
        if row.get('ok') is True:
            run = next(pending_successes, None)
            if run is not None:
                webhook_runs.append(run)
        elif row.get('ok') is False and isinstance(row.get('result_data'), dict):
            webhook_runs.append({'ok': False, 'error': row.get('error'), 'data': row['result_data']})
    webhook_runs.extend(pending_successes)
    if webhook_runs:
        # Other tools do not need the webhook adapter's security dependencies.
        # Launchers expose repo/lib; direct package consumers use lib.* instead.
        try:
            from webhook_context import project_webhook_runs
        except ModuleNotFoundError as exc:
            if exc.name != 'webhook_context':
                raise
            from lib.webhook_context import project_webhook_runs

        projected = project_webhook_runs(webhook_runs)
        if projected:
            followup['send_webhook'] = projected

    for key, value in data.items():
        if key in {'send_webhook', 'create_reminder'}:
            continue
        if key in FOLLOWUP_DATA_SKIP_KEYS:
            continue
        if key == 'schedule_task' and isinstance(value, (dict, list)):
            if compact := _extract_scheduled_task_followup(data, value, max_candidates):
                followup[key] = compact
            continue
        if key == 'workflow' and workflow_value:
            continue
        if key == 'canvas' and 'canvas' in component_results:
            if isinstance(value, (dict, list)):
                compact = _direct_canvas_followup(data, value, max_candidates)
                if compact:
                    followup[key] = compact
            continue
        if key == 'watch_state':
            from lib.watch_state_context import project_watch_runs

            projected = project_watch_runs(value)
            if projected:
                followup[key] = projected
            continue
        if key == 'rss_feed':
            projected = project_rss_feed_data(value, max_items=max_candidates)
            if projected:
                followup[key] = projected
            continue
        if key == 'serpapi_google_search' and google_runs_budget(value):
            followup[key] = project_google_runs(value)
            continue
        if key == 'serpapi_extract':
            projected = project_serpapi_extract_runs(
                value, max_chars=10000, truncate_text=_truncate_followup_text,
            )
            if projected:
                followup[key] = projected
            continue
        external_runs = value if isinstance(value, list) else [value]
        if external_runs and all(is_external_result(run) for run in external_runs):
            selected = select_external_followup_results(external_runs)
            wrapper = {
                "runs_count": len(external_runs), "results": [],
                "results_truncated": len(selected) < len(external_runs),
            }
            # Include the repeated-run wrapper and separators in the same
            # bound; page manifests share this budget with their previews.
            overhead = len(_strict_json_text(wrapper)) + len(selected) - 1 if len(external_runs) > 1 else 0
            projected = [project_external_result(
                run, max_chars=(6000 - overhead) // len(selected), sample_limit=max_candidates,
            ) for run in selected]
            followup[key] = projected[0] if len(external_runs) == 1 else {
                **wrapper, "results": projected,
            }
            continue
        if key == 'source_library':
            from source_library_context import project_library_result

            runs = value if isinstance(value, list) else [value]
            projected = [project_library_result(
                run.get('data', run), text_budget=2000, max_chars=2500,
            ) for run in runs[-3:] if isinstance(run, dict)]
            if projected:
                followup[key] = projected[0] if len(projected) == 1 else {'results': projected}
            continue
        if key == 'project_nomad':
            from project_nomad_context import project_nomad_data

            runs = value if isinstance(value, list) else [value]
            projected = [project_nomad_data(
                run.get('data', run), text_budget=1200, row_limit=3,
            ) for run in runs[-3:] if isinstance(run, dict)]
            if projected:
                followup[key] = projected[0] if len(projected) == 1 else {'results': projected}
            continue
        if key in DEEPWIKI_TOOL_NAMES:
            extracted = _extract_deepwiki_followup(data, key, value, max_candidates)
            if extracted:
                followup[key] = extracted
            continue
        if key.startswith('mcp_google_workspace_') and isinstance(value, (dict, list)):
            from google_workspace import project_workspace_data

            runs = value if isinstance(value, list) else [value]
            selected = [run for run in runs[-3:] if isinstance(run, dict)]
            projected = [project_workspace_data(
                run, max_chars=7500 // max(1, len(selected)),
            ) for run in selected]
            if key == 'mcp_google_workspace_get_script_project' and len(runs) > 1:
                source_indices = []
                for index, run in enumerate(selected):
                    payload = run.get('data', run)
                    request = payload.get('request') if isinstance(payload, dict) else None
                    if (isinstance(payload, dict) and payload.get('tool') == 'get_script_project'
                            and isinstance(request, dict)
                            and isinstance(request.get('action'), str)
                            and request['action'].strip().lower() == 'get'
                            and isinstance(request.get('file_name'), str)
                            and request['file_name'].strip()):
                        source_indices.append(index)
                if source_indices:
                    # Keep each selected run's fair share and original order.
                    # A short overview leaves room for a later full source read;
                    # account for the wrapper before redistributing that room.
                    wrapper = {'runs_count': len(runs), 'results': [],
                               'results_truncated': len(selected) < len(runs)}
                    available = 7500 - len(json.dumps(wrapper)) - 2 * (len(selected) - 1)
                    projected = [project_workspace_data(
                        run, max_chars=available // len(selected),
                    ) for run in selected]
                    spare = available - sum(len(json.dumps(run)) for run in projected)
                    for index in reversed(source_indices):
                        previous_size = len(json.dumps(projected[index]))
                        projected[index] = project_workspace_data(
                            selected[index], max_chars=previous_size + spare,
                        )
                        spare += previous_size - len(json.dumps(projected[index]))
            if projected:
                followup[key] = projected[0] if len(runs) == 1 else {
                    'runs_count': len(runs), 'results': projected,
                    'results_truncated': len(projected) < len(runs),
                }
            continue
        if key.startswith('mcp_malwarebytes_') and isinstance(value, (dict, list)):
            extracted = _extract_malwarebytes_followup(data, key, value)
            if extracted:
                followup[key] = extracted
            continue
        request_context = _extract_generic_tool_request(data, key)
        entry = _ENTRY_PROJECTORS.get(key)
        if entry is not None:
            shortlist = max_candidates
            if entry.history_candidates is not None and max_candidates == FOLLOWUP_DEFAULT_MAX_CANDIDATES:
                shortlist = entry.history_candidates
            extracted = entry.project(value, shortlist, _ENTRY_HELPERS)
            if extracted:
                if entry.attach_request and request_context:
                    extracted['request'] = request_context
                followup[entry.output_key or key] = extracted
            continue
        bound_arguments = _workflow_source_arguments(value) if key in _SOURCE_RESULT_TOOLS else None
        if bound_arguments is not None:
            request_context = _compact_source_request_arguments(bound_arguments)
        if (
            key in _SOURCE_RESULT_TOOLS
            and isinstance(value, list)
            and value
        ):
            extracted = _extract_source_runs_followup(data, key, value, max_candidates)
            if extracted:
                followup[key] = extracted
            continue
        if (
            key == 'spotify'
            and isinstance(value, list)
            and value
            and all(isinstance(run, dict) for run in value)
        ):
            extracted = _extract_spotify_runs_followup(data, value, max_candidates)
            if extracted:
                followup[key] = extracted
            continue
        if key == 'manage_intel':
            extracted = _extract_manage_intel_followup(data, max_candidates)
            if request_context:
                extracted = extracted or {}
                extracted.setdefault('request', request_context)
            if extracted:
                followup[key] = extracted
            continue
        if key == 'text_summarizer':
            extracted = extract_text_summarizer_followup(value, max_candidates)
            if request_context:
                extracted = extracted or {}
                extracted.setdefault('request', request_context)
            if extracted:
                if bound_arguments is not None:
                    source_ref = _source_ref_for_run(key, value, request_context)
                    if source_ref:
                        extracted['source_stash_ref'] = source_ref
                followup[key] = extracted
            continue
        # List-shaped tool payloads: normalize to dict with results[] (no per-tool registry).
        if isinstance(value, list):
            if not value:
                if request_context:
                    followup[key] = {'request': request_context}
                continue
            if all(isinstance(x, dict) for x in value):
                if key in _PRESERVE_RUN_LIST_FOR_DEDICATED_BRANCHES:
                    value = {'results': value}
                else:
                    value = _collapse_repeated_tool_runs(value) or {'results': value}
            else:
                if request_context:
                    followup[key] = {'request': request_context}
                continue
        if not isinstance(value, dict):
            if request_context:
                followup[key] = {'request': request_context}
            continue

        payload = value.get('data') if isinstance(value.get('data'), dict) else value
        if key in {'browser_use', 'browser_use_cloud'} and isinstance(payload.get('browser_research'), dict):
            # Callback results keep the reviewed presentation under data. Carry
            # its archive handle into later turns without copying the full report.
            payload = payload['browser_research']
        # Auto-stashed web uploads are also stored under top-level "stash".
        # Keep skipping those lightweight upload refs here, but preserve actual
        # stash tool outputs so later follow-up turns can reference them.
        if key == 'stash' and payload.get('stash_ref') and not any(
            marker in payload for marker in ('ref', 'content', 'mime_type', 'size_bytes', 'name')
        ):
            continue
        if (
            key == 'stash'
            and payload.get('stash_ref')
            and payload.get('tool_origin') == 'web_upload'
        ):
            continue

        extracted = {}
        if key in {'generate_audio', 'phone_call'} or (
            key in {'generate_video', 'generate_avatar_video', 'heygen'}
            and payload.get('provider') == 'heygen'
        ):
            # Keep artifact/recovery handles with their truthful completion
            # boundary so saving failures never invite another paid generation.
            if value.get('completion') in {'unknown', 'rejected', 'completed'}:
                extracted['completion'] = value['completion']
            if value.get('ok') is False:
                extracted['ok'] = False
            if isinstance(value.get('error'), str):
                extracted['error'] = _truncate_followup_text(value['error'], 500)
            if key == 'phone_call' and isinstance(value.get('ok'), bool):
                extracted['ok'] = value['ok']
        if bound_arguments is not None:
            source_ref = _source_ref_for_run(key, payload, request_context)
            if source_ref:
                extracted['source_stash_ref'] = source_ref
        if (
            request_context
            and key != 'spotify'
            and not key.startswith('mcp_')
        ):
            extracted['request'] = request_context

        # Extract stash_ref from nested 'saved' object (common pattern)
        if 'saved' in payload and isinstance(payload['saved'], dict):
            saved = payload['saved']
            if saved.get('stash_ref'):
                extracted['stash_ref'] = saved['stash_ref']
            if saved.get('filename'):
                extracted['filename'] = saved['filename']

        # Direct stash_ref on the object
        if payload.get('stash_ref'):
            extracted['stash_ref'] = payload['stash_ref']

        # Some tools use 'ref' instead of 'stash_ref' (e.g. pdf_create, stash)
        # Include it as-is so the LLM sees the actual field name the tool uses
        if payload.get('ref') and 'stash_ref' not in extracted:
            extracted['ref'] = payload['ref']

        # Get tool-specific fields
        fields_to_extract = FOLLOWUP_FIELDS.get(key, [])
        for field in fields_to_extract:
            if field in extracted:
                continue  # Already got it above
            field_value = payload.get(field)
            if field_value not in (None, '', [], {}):
                extracted[field] = field_value

        if key == 'serpapi_youtube':
            for field, maximum in (('chapters', 2400), ('music', 1600)):
                if isinstance(payload.get(field), list) and payload[field]:
                    extracted[field] = _bounded_structured_followup_value(payload[field], max_chars=maximum)
                    if extracted[field] != payload[field]:
                        extracted[field + '_truncated'] = True

        if key == 'serpapi_maps_search':
            _local_travel_followup.extend_maps_search(payload, extracted)

        if key == 'heygen':
            for field in ('wallet', 'subscription', 'usage_based'):
                if isinstance(payload.get(field), dict):
                    extracted[field] = _bounded_structured_followup_value(payload[field], max_chars=800)
            if isinstance(payload.get('items'), list) and len(payload['items']) > max_candidates:
                extracted['candidates_truncated'] = True

        if key == 'audio_voices':
            capabilities = payload.get('delivery_capabilities')
            if isinstance(capabilities, dict):
                allowed = {
                    field: capabilities[field]
                    for field in ('instructions_supported', 'inline_tags_supported',
                                  'wrapping_tags_supported', 'instructions_field', 'note',
                                  'inline_tag_examples', 'wrapping_tag_examples')
                    if field in capabilities
                }
                extracted['delivery_capabilities'] = _bounded_structured_followup_value(
                    allowed, max_chars=1500,
                )
            voices = payload.get('items')
            if isinstance(voices, list):
                # Keep provider identity with every ID so a later selection
                # cannot accidentally send an ElevenLabs voice to HeyGen.
                extracted['candidates'] = [
                    {field: (
                        _truncate_followup_text(item[field], 300)
                        if field == 'description' else item[field]
                     )
                     for field in ('provider', 'id', 'voice_id', 'name', 'preview_url',
                                   'language', 'kind', 'gender', 'accent', 'description')
                     if isinstance(item.get(field), str) and item[field]
                     and (field == 'description' or len(item[field]) <= 2000)}
                    for item in voices[:max_candidates] if isinstance(item, dict)
                ]
                extracted['candidate_source'] = 'items'
                if len(voices) > max_candidates:
                    extracted['candidates_truncated'] = True

        if key == 'email_contacts':
            contacts = payload.get('contacts')
            if isinstance(contacts, list):
                selected = contacts[:max_candidates]
                extracted['contacts'] = [
                    {field: item[field] for field in ('key', 'name', 'email')
                     if isinstance(item.get(field), str)}
                    for item in selected if isinstance(item, dict)
                ]
                extracted['contacts_truncated'] = (
                    payload.get('truncated') is True or len(selected) < len(contacts)
                )

        if key == 'dependency_security_check':
            findings = payload.get('findings')
            if isinstance(findings, list):
                selected = findings[:max_candidates]
                extracted['findings_count'] = len(findings)
                extracted['findings'] = [
                    _bounded_structured_followup_value(
                        item, max_chars=6000 // max(1, len(selected)),
                    )
                    for item in selected if isinstance(item, dict)
                ]
                if len(selected) < len(findings):
                    extracted['findings_truncated'] = True
            if isinstance(payload.get('errors'), list) and payload['errors']:
                extracted['errors'] = _bounded_structured_followup_value(
                    payload['errors'], max_chars=1000,
                )

        if key == 'generate_password':
            # Keep useful metadata without persisting generated credentials in
            # follow-up context. The generic fallback must not inspect this tool.
            passwords = payload.get('passwords')
            if isinstance(passwords, list):
                extracted['count'] = len(passwords)
            config = payload.get('config')
            if isinstance(config, dict):
                length = config.get('length')
                if type(length) is int and 8 <= length <= 128:
                    extracted['length'] = length
        elif key == 'weather':
            extracted.update(_extract_weather_forecast_followup(payload))
        elif key == 'spotify':
            extracted.update(
                _extract_spotify_followup(data, payload, max_candidates)
            )
        elif key == 'external_network_intel':
            extracted.update(_extract_external_network_intel_followup(payload))
        elif key.startswith('mcp_brave_search_'):
            extracted.update(
                _extract_brave_search_followup(
                    data,
                    key,
                    value,
                    max_candidates,
                )
            )
        elif key == 'mcp_duckduckgo_search':
            extracted.update(
                _extract_duckduckgo_search_followup(data, value, max_candidates)
            )
        elif key in ('mcp_duckduckgo_fetch_content', 'mcp_fetch_fetch'):
            extracted.update(_extract_mcp_fetch_followup(data, key, value))

        if payload.get('runs_count') and 'runs_count' not in extracted:
            extracted['runs_count'] = payload['runs_count']

        # Always include provider if present (needed for follow-ups)
        if payload.get('provider') and 'provider' not in extracted:
            extracted['provider'] = payload['provider']

        # Preserve compact memory refs for follow-up turns like
        # "forget those", "update that birthday memory", or "show me the other one".
        extracted.update(_extract_memory_candidates(payload, max_candidates))
        extracted.update(_extract_memory_mutation_refs(payload, max_candidates))
        extracted.update(
            _extract_bounded_content_followup(key, payload, max_candidates)
        )

        if key == 'crypto_chart':
            series = payload.get('series') if isinstance(payload.get('series'), dict) else {}
            prices = series.get('prices') if isinstance(series.get('prices'), list) else []
            if prices:
                first = prices[0] if isinstance(prices[0], dict) else {}
                last = prices[-1] if isinstance(prices[-1], dict) else {}
                if first.get('iso'):
                    extracted['start_iso'] = first['iso']
                if first.get('value') is not None:
                    extracted['start_price'] = first['value']
                if last.get('iso'):
                    extracted['end_iso'] = last['iso']
                if last.get('value') is not None:
                    extracted['end_price'] = last['value']

        if key == 'crypto_price':
            coins = payload.get('coins') if isinstance(payload.get('coins'), list) else []
            if coins:
                extracted['count'] = payload.get('count', len(coins))
                first = coins[0] if isinstance(coins[0], dict) else {}
                if isinstance(first, dict):
                    for field in (
                        'requested', 'coin', 'coin_id', 'price_usd',
                        'change_24h_percent', 'market_cap_usd',
                    ):
                        value = first.get(field)
                        if value not in (None, '', [], {}):
                            extracted[field] = value

                candidates = []
                for item in coins[:max_candidates]:
                    if not isinstance(item, dict):
                        continue
                    candidate = {}
                    for field in (
                        'requested', 'coin', 'coin_id', 'price_usd',
                        'change_24h_percent', 'market_cap_usd',
                    ):
                        value = item.get(field)
                        if value not in (None, '', [], {}):
                            candidate[field] = value
                    if candidate:
                        candidates.append(candidate)

                if candidates:
                    extracted['candidates'] = candidates

                if payload.get('missing_coins'):
                    extracted['missing_coins'] = payload['missing_coins']

        if key == 'serpapi_home_depot':
            _shopping_followup.extend_home_depot(value, extracted, max_candidates)

        if key == 'serpapi_ebay_search':
            _shopping_followup.extend_ebay_search(value, extracted, max_candidates)

        if key == 'serpapi_ebay_product':
            _shopping_followup.extend_ebay_product(value, extracted, max_candidates)

        if key == 'serpapi_youtube_search':
            _search_followup.extend_youtube_search(value, extracted, max_candidates)

        if key == 'serpapi_yelp_search':
            _local_travel_followup.extend_yelp_search(
                value, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'serpapi_open_table_reviews':
            _local_travel_followup.extend_open_table_reviews(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'serpapi_search_index':
            _search_followup.extend_search_index(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'searxng_search':
            _search_followup.extend_searxng_search(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'tavily_search':
            _search_followup.extend_tavily_search(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'tavily_extract':
            _search_followup.extend_tavily_extract(
                payload, extracted,
                truncate_text=_truncate_followup_text,
            )

        if key == 'serpapi_google_images_light':
            _search_followup.extend_google_images_light(payload, extracted, max_candidates)

        if key == 'serpapi_google_news_light':
            _search_followup.extend_google_news_light(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'serpapi_google_shopping_light':
            _shopping_followup.extend_google_shopping_light(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'serpapi_google_immersive_product':
            _shopping_followup.extend_google_immersive_product(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
                bound_structured_value=_bounded_structured_followup_value,
                bound_immersive_value=_bounded_immersive_followup_value,
            )

        if key == 'serpapi_google_sports':
            _search_followup.extend_google_sports(payload, extracted, max_candidates)

        if key in {'trakt_movies', 'trakt_tv_shows', 'trakt_account'}:
            _media_followup.extend_trakt(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key in {'tmdb_movies', 'tmdb_tv_shows'}:
            _media_followup.extend_tmdb(
                key, payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        if key == 'serpapi_google_events':
            _local_travel_followup.extend_google_events(payload, extracted, max_candidates)

        if key == 'serpapi_google_local':
            _local_travel_followup.extend_google_local(payload, extracted, max_candidates)

        if key == 'serpapi_google_local_services':
            _local_travel_followup.extend_google_local_services(payload, extracted, max_candidates)

        if key == 'serpapi_google_trends':
            _search_followup.extend_google_trends(payload, extracted, max_candidates)

        if key == 'serpapi_google_trending_now':
            _search_followup.extend_google_trending_now(payload, extracted, max_candidates)

        if key == 'serpapi_tripadvisor':
            _local_travel_followup.extend_tripadvisor(
                payload, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        # --- Travel Explore: destination identity drives later tool handoffs ---
        if key == 'serpapi_travel_explore':
            _local_travel_followup.extend_travel_explore(payload, extracted, max_candidates)

        # --- flight_search: itineraries are deeply nested (segments, layovers) ---
        # Keep the shortlist needed to compare or refer to a specific option on
        # a later turn ("compare the second one", "when does the cheapest land?").
        if key == 'flight_search':
            _local_travel_followup.extend_flight_search(payload, extracted, max_candidates)

        if key == 'crawl_url':
            _search_followup.extend_crawl_url(value, extracted, max_candidates)

        if key == 'brave_llm_context':
            _search_followup.extend_brave_llm_context(
                value, extracted, max_candidates,
                truncate_text=_truncate_followup_text,
            )

        # Generic handle/candidate fallback for tools without explicit branches above.
        # This is intentionally conservative: preserve IDs, refs, URLs, titles,
        # statuses, and small candidate lists, but do not carry bulky text bodies.
        if (
            not extracted.get('candidates')
            and key not in _DEDICATED_FOLLOWUP_BRANCHES
        ):
            generic = _extract_generic_followup(
                payload,
                max_candidates,
                include_dynamic_scalars=key not in FOLLOWUP_FIELDS,
            )
            for field, generic_value in generic.items():
                if key == 'generate_video' and field == 'video_id':
                    continue
                if field not in extracted:
                    extracted[field] = generic_value

        # @TOOL_CONFIG: video URL expiration — provider URLs have time limits
        # xAI URLs are treated as usable for about four hours.
        if key == 'generate_video' and extracted.get('video_url'):
            try:
                saved = payload.get('saved', {})
                created_str = saved.get('source_url_created', '')
                if created_str:
                    created_dt = datetime.fromisoformat(created_str)
                    age_hours = (datetime.now() - created_dt).total_seconds() / 3600
                    if age_hours > 4:
                        extracted['video_url'] = '(expired)'
            except Exception:
                pass

        if extracted:
            followup[key] = extracted

    # Upload metadata has its own slot so it never replaces actual stash reads.
    # Older saved turns only have the legacy stash alias.
    stash = data.get('_web_upload_stash', data.get('stash'))
    if (
        isinstance(stash, dict)
        and stash.get('stash_ref')
        and (
            stash.get('tool_origin') == 'web_upload'
            or not any(marker in stash for marker in ('ref', 'content', 'mime_type', 'size_bytes', 'name'))
        )
    ):
        uploaded_images = []
        if isinstance(stash.get('uploaded_images'), list):
            for item in stash['uploaded_images'][:max(max_candidates, 6)]:
                if not isinstance(item, dict) or not item.get('stash_ref'):
                    continue
                compact_upload = {
                    'stash_ref': item.get('stash_ref'),
                    'space_id': item.get('space_id'),
                    'file_id': item.get('file_id'),
                    'filename': item.get('filename'),
                    'source_filename': item.get('source_filename'),
                    'mime_type': item.get('mime_type'),
                    'animated': item.get('animated'),
                    'frame_count': item.get('frame_count'),
                    'duration_ms': item.get('duration_ms'),
                    'frame_duration_ms': item.get('frame_duration_ms'),
                    'gif_vision_scope': item.get('gif_vision_scope'),
                    'action': item.get('action'),
                    'tool_origin': item.get('tool_origin'),
                    'ordinal': item.get('ordinal'),
                    'batch_id': item.get('batch_id'),
                    'batch_index': item.get('batch_index'),
                    'batch_total': item.get('batch_total'),
                    'batch_label': item.get('batch_label'),
                    'vision_analysis_scope': item.get('vision_analysis_scope'),
                    'has_vision_analysis': bool(item.get('has_vision_analysis')),
                }
                uploaded_images.append({
                    field: field_value
                    for field, field_value in compact_upload.items()
                    if field_value not in (None, '')
                })
                if item.get('vision_analysis'):
                    uploaded_images[-1]['vision_analysis'] = _bounded_content_excerpt(
                        item.get('vision_analysis'),
                        max_chars=1200,
                    )

        compact_primary = {
            'stash_ref': stash.get('stash_ref'),
            'space_id': stash.get('space_id'),
            'file_id': stash.get('file_id'),
            'filename': stash.get('filename'),
            'mime_type': stash.get('mime_type'),
            'animated': stash.get('animated'),
            'frame_count': stash.get('frame_count'),
            'duration_ms': stash.get('duration_ms'),
            'frame_duration_ms': stash.get('frame_duration_ms'),
            'gif_vision_scope': stash.get('gif_vision_scope'),
            'action': stash.get('action'),
            'tool_origin': stash.get('tool_origin'),
            'has_vision_analysis': bool(stash.get('has_vision_analysis')),
        }
        followup['uploaded_image'] = {
            field: field_value
            for field, field_value in compact_primary.items()
            if field_value not in (None, '')
        }
        if stash.get('vision_analysis'):
            followup['uploaded_image']['vision_analysis'] = _bounded_content_excerpt(
                stash.get('vision_analysis'),
            )
        if uploaded_images:
            followup['uploaded_images'] = uploaded_images

    # Extract error details (enables "what went wrong?" follow-ups)
    if data.get('_error') and isinstance(data['_error'], dict):
        err = data['_error']
        error_info = {
            'tool_failed': err.get('tool_failed'),
            'message': _truncate_followup_text(
                str(err.get('message', '')),
                500,
            ),
            'retries': err.get('retries', 0),
        }
        arguments = err.get('tool_args')
        arguments = arguments if isinstance(arguments, dict) else {}
        failed_tool = error_info['tool_failed']
        if failed_tool in ('create_reminder', 'schedule_task'):
            # The Web error record stringifies nested fields. Use the structured
            # trace for scheduling arguments and keep only reviewed fields.
            trace = data.get('_tool_trace')
            if isinstance(trace, list):
                arguments = next((row['arguments'] for row in reversed(trace) if isinstance(row, dict)
                                  and row.get('tool') == failed_tool and row.get('ok') is False
                                  and isinstance(row.get('arguments'), dict)), arguments)
            compact_args = _compact_scheduling_request(failed_tool, arguments)
        else:
            compact_args = _compact_request_arguments(arguments)
        if compact_args:
            error_info['tool_args'] = compact_args
        followup['error'] = error_info

    # Failed calls are absent from the successful tool payloads above. Keep
    # status-page diagnoses in trace order for later "what failed?" questions.
    trace = data.get('_tool_trace')
    if isinstance(trace, list):
        incidents = []
        for call_index, entry in enumerate(trace):
            if not isinstance(entry, dict) or entry.get('ok') is not False:
                continue
            diagnosis = entry.get('result_data')
            if not isinstance(diagnosis, dict) or diagnosis.get('failure_reason') != 'active_provider_incident':
                continue
            incident = diagnosis.get('serpapi_incident')
            if not isinstance(incident, dict):
                continue
            incidents.append({
                'call_index': call_index,
                'tool': entry.get('tool'),
                'provider': diagnosis.get('provider'),
                'failure_reason': diagnosis.get('failure_reason'),
                'retry_recommended': diagnosis.get('retry_recommended'),
                'status_page_url': diagnosis.get('status_page_url'),
                'incident': {
                    field: incident[field]
                    for field in ('engine', 'name', 'status', 'impact', 'latest_update', 'incident_url')
                    if incident.get(field) not in (None, '')
                },
            })
        if incidents:
            followup['provider_incidents'] = {'calls': incidents}

    if workflow_value:
        _merge_workflow_followup(followup, data, workflow_value, component_results, max_candidates)

    if not followup:
        return None
    _annotate_candidate_truncation(followup)
    return _normalize_strict_json_value(followup)
