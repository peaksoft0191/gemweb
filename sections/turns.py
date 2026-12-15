"""Thin re-export: the turn policy section now lives in gemweb.py (single file). Kept so older imports
(`from sections import turns`) keep working; edit gemweb.py, not this file."""
from gemweb import (DONE, GIVE_UP, HICCUP_PHRASES, HICCUP_PLAN, MAX_TURNS, OTHER_PLAN,  # noqa: F401
                    REPLY_KINDS, RETRY_FULL, RETRY_NEW, RETRY_SAME, RETRY_WORD, STICKY_REFS_NEW_CHAT,
                    StickyChats, TurnDecision, WorkerChat, classify_reply, decide_turn, plan_retry,
                    retry_text, same_chat, sticky_reason)
