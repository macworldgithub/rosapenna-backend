"""Guest-facing labels for OPERA room types and rate plans.

ROOM_LABELS and ROOM_COUNTS come from the live OPERA room-type configuration
(GET /rm/config/v1/hotels/ROSA/roomTypes, read on 2026-11-29). Pseudo room types
(PF, PM) are not sellable and are left out. The 10 sellable types hold 70 rooms.
OPERA room codes and rate plan codes are sent unchanged to OPERA on every write.
"""

ROOM_LABELS = {
    "SDTR": "Standard Triple Room",
    "SDDB": "Standard Double Room",
    "FAMY": "Family Room",
    "DXRM": "Deluxe Room",
    "JSKN": "Junior Suite King",
    "JSTW": "Junior Suite Twin",
    "SSKN": "Senior Suite King",
    "BVTW": "Bay View Suite Twin",
    "BVKN": "Bay View Suite King",
    "PHKN": "Penthouse Suite King",
}

# Physical rooms per type in OPERA (sum = 70, the hotel total in the scope).
ROOM_COUNTS = {
    "SDTR": 11, "SDDB": 4, "FAMY": 6, "DXRM": 16, "JSKN": 3,
    "JSTW": 1, "SSKN": 1, "BVTW": 18, "BVKN": 6, "PHKN": 4,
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
