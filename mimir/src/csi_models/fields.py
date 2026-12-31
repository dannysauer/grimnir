"""Field types that hold only what PostgreSQL can store.

A value of the right Python type can still fail in the database: text with a
null character, an id too large for its column, or a date the driver can't
convert. Request models use these types so that such a value is refused as bad
input instead of failing later as a server error.

Requires the ``features`` optional extra on ``csi-models``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime, Field

INT32_MAX = 2**31 - 1
MAX_ROOM_NAME_LENGTH = 64
MAX_JSON_DEPTH = 32


def _storable_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("text must not contain a null character")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("text must be valid Unicode") from None
    return value


def _storable_time(value: datetime) -> datetime:
    # Well inside what datetime can hold, so converting to UTC can't overflow.
    if not 1970 <= value.year < 3000:
        raise ValueError("the year must be from 1970 to 2999")
    return value


def _shallow_json(value: dict[str, Any]) -> dict[str, Any]:
    level: list[Any] = [value]
    for _ in range(MAX_JSON_DEPTH):
        children = [
            child
            for parent in level
            for child in (parent.values() if isinstance(parent, dict) else parent)
        ]
        level = [child for child in children if isinstance(child, dict | list)]
        if not level:
            return value
    raise ValueError(f"JSON must be nested at most {MAX_JSON_DEPTH} levels deep")


# Add this last, after any length limit, to a text field of its own.
STORABLE = AfterValidator(_storable_text)

# PostgreSQL stores deeper nesting than pydantic can write back out, so a row
# that got in would break every response that includes it.
JsonObject = Annotated[dict[str, Any], AfterValidator(_shallow_json)]
StorableText = Annotated[str, STORABLE]
ShortText = Annotated[str, Field(min_length=1, max_length=255), STORABLE]
Timestamp = Annotated[AwareDatetime, AfterValidator(_storable_time)]
RowId = Annotated[int, Field(ge=1, le=INT32_MAX)]
RoomName = Annotated[str, Field(min_length=1, max_length=MAX_ROOM_NAME_LENGTH), STORABLE]
