"""
Log Streamer Service - Tails multiple JSONL log files and streams to WebSocket clients.
"""

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

# Get project root
JARVIS_ROOT = Path(__file__).parent.parent.parent.parent


@dataclass
class LogEntry:
    """Structured log entry for frontend display."""
    source: str          # Key in LogStreamer.LOG_SOURCES
    timestamp: str       # ISO format
    level: str           # 'info', 'success', 'warning', 'error'
    title: str           # Short summary
    details: dict        # Full parsed data
    raw: str             # Original line (for debugging)
    
    def to_dict(self) -> dict:
        """Only send fields displayed by the panel, never the original JSONL record."""
        return {
            'source': self.source, 'timestamp': self.timestamp, 'level': self.level,
            'title': self.title, 'details': self.details,
        }


class LogStreamer:
    """
    Tails multiple log files and broadcasts parsed entries via callback.
    """

    HELPER_DISPLAY_NAME = 'jarvis-helper-llm'
    
    # Log source configurations
    # NOTE: Paths are relative to JARVIS_ROOT
    LOG_SOURCES = {
        'llm': {
            'pattern': 'logs/llm-calls-{date}.jsonl',  # Direct in logs/
            'enabled': True,
            'parse': '_parse_llm_entry'
        },
        'tool': {
            'pattern': 'logs/tools/tool-calls-{date}.jsonl',
            'enabled': True,
            'parse': '_parse_tool_entry'
        },
        'workflow': {
            'pattern': 'logs/workflows-{date}.jsonl',
            'enabled': True,
            'parse': '_parse_workflow_entry'
        },
        'opencode': {
            'pattern': 'logs/opencode/opencode-{date}.jsonl',
            'enabled': False,  # Enable on demand
            'parse': '_parse_opencode_entry'
        },
        'feedback': {
            'pattern': 'logs/feedback/feedback-{date}.jsonl',
            'enabled': True,  # Enable by default for WebUI feedback feature
            'parse': '_parse_feedback_entry'
        }
    }
    
    HISTORY_LIMIT = 100
    HISTORY_BYTES = 512 * 1024  # Per daily file, even for very large tool logs.

    def __init__(self, callback: Callable[[dict], None]):
        self.callback = callback
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._positions: dict[str, tuple[str, int]] = {}

    @staticmethod
    def _cursor(day: str, position: int) -> str:
        # Lexically sortable, including rows with identical timestamps and content.
        return f'{day}:{position:020d}'

    @contextmanager
    def subscribe(self, sources: list[str], after: dict) -> Iterator[dict]:
        """Keep live delivery behind the snapshot until the socket has joined its rooms."""
        with self._lock:
            date = datetime.now().date()
            today = date.isoformat()
            yesterday = (date - timedelta(days=1)).isoformat()
            history = []
            cursors = {}
            for source in sources:
                since = after.get(source)
                if not isinstance(since, str):
                    since = ''
                # An existing reader may still have unbroadcast lines. Leave those for
                # its next poll so they cannot appear in both history and live events.
                day, offset = self._positions.get(source, (today, None))
                if day != today:
                    # Existing subscribers must see the new day's first writes too.
                    self._poll(source, today)
                    _, offset = self._positions[source]
                recent, end = self._recent(source, today, offset, since)
                self._positions[source] = (today, end)
                cursors[source] = self._cursor(today, end)
                if len(recent) < self.HISTORY_LIMIT and since < today:
                    older, _ = self._recent(source, yesterday, None, since)
                    history.extend(older)
                history.extend(recent)
            if self._positions and self._thread is None:
                self._thread = threading.Thread(target=self._tail_files, daemon=True)
                self._thread.start()
            history.sort(key=lambda row: row['timestamp'])
            # Advance every selected source, including those outside the combined
            # limit. Otherwise each reopen would pull in another batch of older rows.
            yield {'history': history[-self.HISTORY_LIMIT:], 'cursors': cursors}

    def stop(self) -> None:
        self._stopped.set()
        if self._thread:
            self._thread.join()

    def _get_log_path(self, source: str, day: str) -> Path:
        return JARVIS_ROOT / self.LOG_SOURCES[source]['pattern'].format(date=day)

    def _recent(self, source: str, day: str, offset: int | None, since: str) -> tuple[list[dict], int]:
        """Read a bounded tail of complete JSONL records, returning the live byte offset."""
        try:
            with self._get_log_path(source, day).open('rb') as log:
                end = log.seek(0, 2)
                if offset is not None and offset <= end:
                    end = offset
                start = max(0, end - self.HISTORY_BYTES)
                log.seek(start)
                data = log.read(end - start)
        except FileNotFoundError:
            return [], 0
        except OSError as exc:
            print(f"[LOG_STREAMER] Cannot read {source}: {exc}")
            return [], offset or 0

        # A writer can still be finishing the last line. Retry it in the live reader.
        complete = data.rfind(b'\n') + 1
        end = start + complete
        # The byte limit may have landed in the middle of a record.
        first = data.find(b'\n') + 1 if start else 0
        data = data[first:complete]
        rows = []
        pos = end
        for line in reversed(data.split(b'\n')[:-1]):
            if self._cursor(day, pos) <= since:
                break
            pos -= len(line) + 1
            entry = self._parse_line(source, line)
            if entry:
                rows.append(entry.to_dict())
                if len(rows) == self.HISTORY_LIMIT:
                    break
        rows.reverse()
        return rows, end

    def _parse_line(self, source: str, line: bytes) -> LogEntry | None:
        try:
            parse = getattr(self, self.LOG_SOURCES[source]['parse'])
            entry = parse(line.decode('utf-8'), source)
            if entry and isinstance(entry.timestamp, str):
                return entry
        except (AttributeError, LookupError, TypeError, ValueError, OverflowError, RecursionError):
            # An invalid record must not prevent the next valid entry from appearing.
            pass
        return None

    def _tail_files(self) -> None:
        while not self._stopped.wait(0.5):
            with self._lock:
                today = datetime.now().date().isoformat()
                for source in self._positions:
                    try:
                        self._poll(source, today)
                    except OSError as exc:
                        print(f"[LOG_STREAMER] Cannot tail {source}: {exc}")

    def _poll(self, source: str, today: str) -> None:
        """Read complete lines only, including the first write after a new file appears."""
        day, pos = self._positions[source]
        try:
            log = self._get_log_path(source, today).open('rb')
        except FileNotFoundError:
            self._positions[source] = (today, 0)
            return
        with log:
            if day != today or log.seek(0, 2) < pos:
                pos = 0
            log.seek(pos)
            while not self._stopped.is_set():
                line = log.readline()
                if not line.endswith(b'\n'):
                    break
                pos = log.tell()
                entry = self._parse_line(source, line)
                if entry:
                    self.callback({**entry.to_dict(), 'cursor': self._cursor(today, pos)})
            self._positions[source] = (today, pos)

    def _parse_llm_entry(self, line: str, source: str) -> LogEntry | None:
        """Parse LLM call log entry."""
        try:
            data = json.loads(line)
            
            model = data.get('model', 'unknown')
            provider = data.get('provider', '')
            input_tokens = self._safe_number(data.get('input_tokens'), 0)
            output_tokens = self._safe_number(data.get('output_tokens'), 0)
            total_tokens = self._safe_number(data.get('total_tokens'), input_tokens + output_tokens)
            raw_cost = data.get('cost_usd')
            billing_mode = data.get('billing_mode')
            # Ollama Cloud is subscription/compute-metered: unknown cost, not $0.
            cost_unknown = (
                raw_cost is None
                or billing_mode == 'ollama_cloud_subscription'
                or data.get('cost_known') is False
            )
            cost = self._safe_number(raw_cost, 0.0)
            duration = self._safe_number(data.get('duration_ms'), 0.0)  # Correct field name
            success = data.get('success', True)
            
            # Check response for tool info
            response = data.get('response', {})
            response_type = response.get('type', 'text')
            tool_name = response.get('tool_name')
            
            level = 'success' if success else 'error'
            
            # Format duration nicely
            if duration >= 1000:
                duration_str = f"{duration/1000:.1f}s"
            else:
                duration_str = f"{duration:.0f}ms"
            
            # Keep the registry-qualified helper model in details/raw logs while
            # using a compact role label in the collapsed Server Logs row.
            display_identity = (
                self.HELPER_DISPLAY_NAME
                if provider == 'helper'
                else f"{provider}/{model}"
            )
            title = f"{display_identity} → {total_tokens} tokens"
            if cost_unknown and total_tokens:
                if (
                    data.get('prompt_type') in {'decisions', 'decisions_warmup'}
                    and billing_mode != 'ollama_cloud_subscription'
                ):
                    title += " (cost unavailable)"
                else:
                    title += " (subscription)"
            elif cost > 0:
                title += f" (${cost:.4f})"
            if duration > 0:
                title += f" [{duration_str}]"
            
            # Add tool indicator
            if response_type == 'tool_call' and tool_name:
                title += f" 🔧{tool_name}"
            
            return LogEntry(
                source=source,
                timestamp=data.get('timestamp', datetime.now().isoformat()),
                level=level,
                title=title,
                details={
                    'model': model,
                    'provider': provider,
                    'input_tokens': input_tokens,
                    'output_tokens': output_tokens,
                    'total_tokens': total_tokens,
                    'cost_usd': None if cost_unknown else cost,
                    'cost_known': not cost_unknown,
                    'billing_mode': billing_mode,
                    'duration_ms': duration,
                    'reasoning_effort_sent': data.get('reasoning_effort_sent'),
                    'response_type': response_type,
                    'tool_called': tool_name or 'none',
                    'mode': data.get('mode', 'unknown')
                },
                raw=line
            )
        except json.JSONDecodeError:
            return None

    @staticmethod
    def _safe_number(value, default=0):
        """Normalize nullable log numeric fields before title formatting."""
        if value is None:
            return default
        try:
            return float(value) if isinstance(default, float) else int(value)
        except (TypeError, ValueError):
            return default
    
    def _parse_tool_entry(self, line: str, source: str) -> LogEntry | None:
        """Parse tool call log entry."""
        try:
            data = json.loads(line)
            
            tool = data.get('tool', 'unknown')
            # Support both legacy and current tool log schema:
            # - legacy: {args, success, error}
            # - current: {arguments, result:{ok,error,speech}, duration_ms}
            args = data.get('args')
            if args is None:
                args = data.get('arguments', {})
            if not isinstance(args, dict):
                args = {}

            result_obj = data.get('result', {})
            if not isinstance(result_obj, dict):
                result_obj = {}

            success = data.get('success')
            if success is None:
                success = result_obj.get('ok', True)

            duration = data.get('duration_ms', 0)
            error = data.get('error') or result_obj.get('error') or ''
            proxy = data.get('proxy', {})
            if not isinstance(proxy, dict):
                proxy = {}
            
            level = 'success' if success else 'error'
            
            # Format duration nicely
            if duration >= 1000:
                duration_str = f"{duration/1000:.1f}s"
            else:
                duration_str = f"{duration:.0f}ms"
            
            title = f"{tool} → {duration_str}"
            title += " ✓" if success else f" ✗ {str(error)[:40]}"
            
            return LogEntry(
                source=source,
                timestamp=data.get('timestamp', datetime.now().isoformat()),
                level=level,
                title=title,
                details={
                    'tool': tool,
                    'success': success,
                    'duration_ms': duration,
                    # Keep full args object for expandable details view
                    'args': args,
                    # Helpful at-a-glance key for tools like canvas/create-update
                    'action': args.get('action') if isinstance(args, dict) else None,
                    'result_preview': (result_obj.get('speech') or str(result_obj))[:300],
                    'error': error,
                    'mode': data.get('mode', 'unknown'),
                    'proxy_policy': proxy.get('policy'),
                    'proxy_used': (
                        proxy.get('used')
                        if proxy.get('used') is not None
                        else ('unknown' if proxy else None)
                    ),
                    'proxy_slot': proxy.get('slot'),
                    'proxy_direct_reason': proxy.get('direct_reason'),
                    'proxy_basis': proxy.get('basis'),
                },
                raw=line
            )
        except json.JSONDecodeError:
            return None
    
    def _parse_workflow_entry(self, line: str, source: str) -> LogEntry | None:
        """Parse workflow execution log entry."""
        try:
            data = json.loads(line)
            
            workflow_id = data.get('workflow_id', 'unknown')
            workflow_name = data.get('workflow_name', workflow_id)
            result = data.get('result', {})
            success = result.get('ok', False)
            duration = data.get('duration_ms', 0)
            steps = result.get('steps_completed', 0)
            tools = result.get('tools_used', [])
            
            level = 'success' if success else 'error'
            
            # Format duration nicely
            if duration >= 1000:
                duration_str = f"{duration/1000:.1f}s"
            else:
                duration_str = f"{duration:.0f}ms"
            
            title = f"🔄 {workflow_name} ({steps} steps) → {duration_str}"
            title += " ✓" if success else " ✗"
            
            return LogEntry(
                source=source,
                timestamp=data.get('timestamp', datetime.now().isoformat()),
                level=level,
                title=title,
                details={
                    'workflow_id': workflow_id,
                    'workflow_name': workflow_name,
                    'success': success,
                    'duration_ms': duration,
                    'steps_completed': steps,
                    'tools_used': tools,
                    'query': data.get('user_query', ''),
                    'speech': result.get('speech', '')[:200],
                    'mode': data.get('mode', 'unknown')
                },
                raw=line
            )
        except json.JSONDecodeError:
            return None
    
    def _parse_opencode_entry(self, line: str, source: str) -> LogEntry | None:
        """Parse OpenCode session log entry."""
        try:
            data = json.loads(line)
            
            event = data.get('event', 'unknown')
            session_id = (data.get('session_id') or '')[:8]
            status = data.get('status', '')
            
            level = 'info'
            if status == 'completed':
                level = 'success'
            elif status in ('failed', 'error'):
                level = 'error'
            elif status == 'running':
                level = 'warning'
            
            title = f"[{session_id}] {event}"
            if status:
                title += f" → {status}"
            
            return LogEntry(
                source=source,
                timestamp=data.get('timestamp', datetime.now().isoformat()),
                level=level,
                title=title,
                details={
                    'session_id': session_id,
                    'event': event,
                    'status': status,
                    'task': data.get('task', '')[:100],
                    'workspace': data.get('workspace', '')
                },
                raw=line
            )
        except json.JSONDecodeError:
            return None
    
    def _parse_feedback_entry(self, line: str, source: str) -> LogEntry | None:
        """Parse feedback log entry."""
        try:
            data = json.loads(line)
            
            rating = data.get('rating') or 0
            query = data.get('query', '')[:50]
            
            level = 'success' if rating >= 4 else 'warning' if rating >= 2 else 'error'
            
            stars = '⭐' * rating + '☆' * (5 - rating) if 1 <= rating <= 5 else 'Unrated'
            title = f"{stars} {query}..."
            
            return LogEntry(
                source=source,
                timestamp=data.get('timestamp', datetime.now().isoformat()),
                level=level,
                title=title,
                details={
                    'rating': rating,
                    'query': data.get('query', ''),
                    'feedback': data.get('feedback', ''),
                    'tools_used': data.get('tools_used', []),
                    'mode': data.get('mode', 'unknown')
                },
                raw=line
            )
        except json.JSONDecodeError:
            return None
