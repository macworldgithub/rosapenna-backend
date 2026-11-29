"""Guest-facing labels for OPERA room types and rate plans.

The room labels in ROOM_LABELS are PROVISIONAL guesses from the OPERA room-type letters.
Owner approved them on 2026-11-27. They wait on client question 5.
Only the guest-facing label depends on them. OPERA room codes and rate plan codes
are still sent unchanged to OPERA on every reservation write.
"""

ROOM_LABELS = {
    "PHKN": "Penthouse Suite (King)",
    "BVTW": "Bay View Room (Twin)",
    "JSKN": "Junior Suite (King)",
    "JSTW": "Junior Suite (Twin)",
    "SSKN": "Superior Suite (King)",
    "FAMY": "Family Room",
}

RATE_PLAN_NAMES = {"RBBR": "Bed & Breakfast"}


def room_label(code: str) -> str:
    """Return the guest-facing label for an OPERA room type code. Never raises."""
    normalized = str(code or "").strip().upper()
    return ROOM_LABELS.get(normalized, f"Room type {normalized}")


def rate_plan_name(code: str) -> str:
    """Return the guest-facing name for an OPERA rate plan code. Falls back to the code."""
    normalized = str(code or "").strip().upper()
    return RATE_PLAN_NAMES.get(normalized, normalized)
