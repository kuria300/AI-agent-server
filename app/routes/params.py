from typing import Annotated
from fastapi import Query

SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"

SessionId = Annotated[
    str,
    Query(
        min_length=1,
        max_length=64,
        pattern=SESSION_ID_PATTERN,
        description="Chat session id: 1-64 letters, digits, '_' or '-'",
    ),
]
