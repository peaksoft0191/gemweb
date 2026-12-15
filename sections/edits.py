"""Thin re-export: the smart edit section now lives in gemweb.py (single file). Kept so older imports
(`from sections import edits`) keep working; edit gemweb.py, not this file."""
from gemweb import (EDIT_FALLBACK_WORDS, EDIT_REASONS, EDIT_RECORD_MAX, EDIT_RECORD_MAX_AGE,  # noqa: F401
                    EDIT_TEMP_CHAT_TTL, EDIT_WAIT, ChatLock, ChatRecords, chat_lock, chat_lock_async,
                    fallback_note, file_sha256, lookup_for_edit, record_chain, record_text_turn)
