from typing import TypedDict, Literal


class PrivilegeType(TypedDict):
    privileges: str
    scope: str


class TokenType(TypedDict):
    created_on: str
    key: str
    description: str | None
    expiration_time: Literal["never"] | str  # "never", "2026-12-05T15:55:53Z"
    key: str
    status: Literal["OK"] | Literal["EXPIRED"]


class WhitelistsType(TypedDict):
    procedures: list[str] | None
    rooms: list[str] | None


class UserInfoType(TypedDict):
    name: str
    has_password: bool
    access: list[PrivilegeType]
    created_at: int
    tokens: list[TokenType]
    user_id: int
    whitelists: WhitelistsType
