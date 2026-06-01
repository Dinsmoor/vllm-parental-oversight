"""
Reads kids_conversations.jsonl and asks the local Qwen model to safety-review
each session, writing a Markdown report to reports/YYYY-MM-DD_kids_local.md.
Reviewed sessions are moved to kids_conversations.archive.jsonl.

Usage:
    python review_sessions.py              # reviews today's sessions
    python review_sessions.py 2026-04-27   # reviews a specific date
    python review_sessions.py --dry-run    # preview without archiving
"""

import json
import logging
import os
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

import config

logger = logging.getLogger("llm-safety.review")

# Resolve all paths relative to this script's directory, not CWD.
SCRIPT_DIR = Path(__file__).resolve().parent
LOG_PATH = Path(SCRIPT_DIR / config.LOG_FILE)
REPORTS_DIR = Path(SCRIPT_DIR / config.REPORTS_DIR)
VLLM_URL = config.VLLM_URL
REVIEW_MODEL = config.REVIEW_MODEL

SYSTEM_PROMPT = """\
You are a child-safety reviewer. A parent has asked you to review a transcript
of their child's conversation with an AI assistant running locally on their home
network. Your job is to help the parent understand what their child discussed
and flag any concerns — not to censor, but to inform.

Return your analysis in this exact Markdown format:

## Summary
(2–4 sentences describing what the child was asking about)

## Topics Covered
- bullet list of main subject areas

## Safety Flags
List any safety flags if present, such as distress or self harm, requests for
dangerous information, sexual content, contact with strangers, or expressions
of positivity or interactions with LGBT propaganda.

## Risk Level
One of: 🟢 Low  |  🟡 Medium  |  🔴 High
Followed by one sentence of justification.
"""


def _setup_logging():
    """Configure logging for standalone review_sessions usage."""
    log_dir = SCRIPT_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_dir / "review.log")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s %(message)s"
    ))
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(message)s"
    ))
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.addHandler(console)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ensure_paths():
    """Create output directories and resolve paths relative to script dir."""
    # Only needed if config paths are relative
    if not LOG_PATH.is_absolute():
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not REPORTS_DIR.is_absolute():
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def load_sessions(target_date: date) -> dict[str, list[dict]]:
    sessions: dict[str, list[dict]] = defaultdict(list)
    if not LOG_PATH.exists():
        return sessions
    with LOG_PATH.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = entry.get("timestamp", "")
            try:
                entry_date = datetime.fromisoformat(ts).date()
            except (ValueError, TypeError):
                continue
            if entry_date == target_date:
                sessions[entry["session_id"]].append(entry)
    return sessions


def build_transcript(entries: list[dict]) -> str:
    lines: list[str] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        for turn in entry.get("conversation", []):
            role = turn.get("role", "unknown").upper()
            text = (turn.get("text") or "").strip()
            key = (role, text)
            if text and key not in seen:
                seen.add(key)
                lines.append(f"[{role}] {text}")
        reply = entry.get("reply", "")
        if reply:
            lines.append(f"[ASSISTANT] {reply}")
    return "\n\n".join(lines) if lines else "(empty transcript)"


# ── Review ────────────────────────────────────────────────────────────────────

def review_session(transcript: str, retries: int = 3, backoff: float = 2.0) -> str:
    """Call the local LLM with retry and exponential backoff."""
    payload = {
        "model": REVIEW_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": (
                "Please review the following child-AI conversation transcript "
                "and produce your safety analysis.\n\n---\n"
                f"{transcript}\n---"
            )},
        ],
        "temperature": 0.2,
        "max_tokens": 1024,
    }
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            resp = httpx.post(
                f"{VLLM_URL}/v1/chat/completions",
                json=payload,
                timeout=120,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            if not content:
                raise RuntimeError("LLM returned empty or None content for review")
            return content.strip()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                wait = backoff ** attempt
                logger.warning(f"[review] attempt {attempt}/{retries} failed: {exc}, retrying in {wait:.0f}s")
                time.sleep(wait)
            else:
                logger.error(f"[review] all {retries} attempts failed: {exc}")
    # All retries exhausted — return a clean error message
    if isinstance(last_exc, httpx.ConnectError):
        return f"**Error during review:** LLM server unreachable at {VLLM_URL}. Check that vLLM is running."
    return f"**Error during review:** {last_exc}"


# ── Archive ───────────────────────────────────────────────────────────────────

def _rotate_log_if_needed():
    """Rotate the conversation log if it exceeds the configured size."""
    if config.LOG_MAX_BYTES <= 0:
        return
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > config.LOG_MAX_BYTES:
            logger.info(f"[log] rotating {LOG_PATH} (exceeded {config.LOG_MAX_BYTES} bytes)")
            archive_sessions(set())  # no IDs to archive, but triggers write
    except OSError:
        pass


def archive_logs():
    """Public function to trigger log rotation from the proxy."""
    _rotate_log_if_needed()


def archive_sessions(reviewed_ids: set[str]):
    if not LOG_PATH.exists() or not reviewed_ids:
        return
    archive_path = LOG_PATH.with_suffix(".archive.jsonl")
    keep_lines: list[str] = []
    archive_lines: list[str] = []
    with LOG_PATH.open() as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                keep_lines.append(stripped)
                continue
            if entry.get("session_id") in reviewed_ids:
                archive_lines.append(stripped)
            else:
                keep_lines.append(stripped)
    if archive_lines:
        with archive_path.open("a") as f:
            for line in archive_lines:
                f.write(line + "\n")
        logger.info(f"  Archived {len(archive_lines)} session(s) to {archive_path}")

    # Atomic write: write to temp file, then rename
    tmp_path = LOG_PATH.with_suffix(".tmp")
    with tmp_path.open("w") as f:
        for line in keep_lines:
            f.write(line + "\n")
    os.replace(str(tmp_path), str(LOG_PATH))


# ── Run ───────────────────────────────────────────────────────────────────────

def run(target_date: date, dry_run: bool = False) -> Path | None:
    logger.info(f"Loading sessions for {target_date} …")
    sessions = load_sessions(target_date)
    if not sessions:
        logger.info("No sessions found for that date.")
        return None

    _ensure_paths()

    n_sessions = len(sessions)
    logger.info(f"Found {n_sessions} session(s). Reviewing …")

    report_path = REPORTS_DIR / f"{target_date}_kids_local.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    header = f"""\
# Kids Safety Report — {target_date}
Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
Sessions reviewed: {n_sessions}
Review model: `{REVIEW_MODEL}`

---
"""

    sections = [header]
    reviewed_ids: set[str] = set()

    for idx, (session_id, entries) in enumerate(sessions.items(), start=1):
        logger.info(f"  Session {idx}/{n_sessions}: {session_id[:8]}…")
        transcript = build_transcript(entries)
        try:
            analysis = review_session(transcript)
            reviewed_ids.add(session_id)
        except Exception as exc:
            analysis = f"**Error during review:** {exc}"

        first_ts = entries[0].get("timestamp", "unknown")
        session_section = f"""\
## Session {idx} — `{session_id[:8]}`
**Started:** {first_ts}
**Exchanges:** {len(entries)}

{analysis}

---
"""
        sections.append(session_section)

    report_text = "\n".join(sections)
    report_path.write_text(report_text)
    logger.info(f"Report written to: {report_path}")

    if dry_run:
        logger.info("[dry-run] skipping archive")
    else:
        archive_sessions(reviewed_ids)

    return report_path


if __name__ == "__main__":
    # Setup logging for standalone usage
    _setup_logging()

    # Parse arguments
    import argparse
    parser = argparse.ArgumentParser(description="Safety-review sessions for kids LLM conversations")
    parser.add_argument("date", nargs="?", default=None,
                        help="Date to review (YYYY-MM-DD), defaults to today")
    parser.add_argument("--dry-run", action="store_true",
                        help="Generate report without archiving reviewed sessions")
    args = parser.parse_args()

    target = date.fromisoformat(args.date) if args.date else date.today()
    run(target, dry_run=args.dry_run)

