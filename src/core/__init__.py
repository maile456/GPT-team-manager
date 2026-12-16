"""Modular core architecture for GPT Team Manager (v2)."""
from .event_bus import EventBus
from .health import FATAL_ACCOUNT_CODES, classify_protocol_error
from .models import AccountState, SeatState, classify_account_state, classify_seat_state
from .owner_pool import DynamicOwnerPool

__all__ = [
    "AccountState",
    "SeatState",
    "classify_account_state",
    "classify_seat_state",
    "EventBus",
    "FATAL_ACCOUNT_CODES",
    "classify_protocol_error",
    "DynamicOwnerPool",
]
