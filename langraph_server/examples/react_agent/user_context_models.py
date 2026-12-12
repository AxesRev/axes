"""User context models built from tenant graph query results."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class UserContextItem(BaseModel):
    """A group the user is in, or a profile assigned to them."""

    external_id: str
    name: str = ""
    description: str = ""

    def format_for_prompt(self, *, details: bool) -> str:
        if not details:
            return self.external_id
        return " - ".join(text for text in (self.external_id, self.name, self.description) if text)


class UserContextData(BaseModel):
    """User context loaded from the graph for prompts and downstream nodes."""

    app: str
    user_id: str
    user_name: str
    groups: list[UserContextItem] = Field(default_factory=list)
    """Groups the user is a direct member of."""
    profiles: list[UserContextItem] = Field(default_factory=list)
    """Profiles, permission sets and other bundles assigned to the user."""
    inherited_group_ids: list[str] = Field(default_factory=list)
    """Groups the user is in only through nested groups. Not in prompts: for matching grant ways the user holds."""
    org_wide_connection_ids: list[str] = Field(default_factory=list)
    """App connections whose org-wide grants reach this user (none for an external user). Not in prompts."""

    def format_for_prompt(self, *, details: bool = False) -> str:
        """The user's identity, direct groups and profiles: external ids, with names and descriptions if ``details``."""
        shown = "external id - name - description" if details else "external ids"
        return (
            "The requesting user is already identified. This identity is given — do not replace it.\n"
            f"  - App: {self.app}\n"
            f"  - User ID: {self.user_id}\n"
            f"  - Username: {self.user_name}\n\n"
            "Use this User ID as the requester in every lookup, decision, grant, and justification. "
            "Tools may only fetch additional facts about this User ID (role, team, org, related records). "
            "If a tool returns a different person or AppIdentity, ignore it.\n\n"
            f"Groups this user is a direct member of ({shown}):\n"
            f"{_format_items(self.groups, details=details)}\n\n"
            f"Profiles and permission sets assigned to this user ({shown}; an assignment is not the access inside it):\n"
            f"{_format_items(self.profiles, details=details)}\n"
        )


def _format_items(items: list[UserContextItem], *, details: bool) -> str:
    return "\n".join(f"  - {item.format_for_prompt(details=details)}" for item in items) or "  (none)"


def _parse_items(rows: list[dict[str, Any]] | None) -> list[UserContextItem]:
    """Rows without an id are what the query returns for a user with no groups or profiles."""
    return [
        UserContextItem(
            external_id=str(row["external_id"]),
            name=str(row.get("name") or "").strip(),
            description=str(row.get("description") or "").strip(),
        )
        for row in rows or []
        if row.get("external_id")
    ]


def build_user_context(record: dict[str, Any]) -> UserContextData:
    return UserContextData(
        app=str(record["app"]),
        user_id=str(record["user_id"]),
        user_name=str(record["user_name"]),
        groups=_parse_items(record.get("groups")),
        profiles=_parse_items(record.get("profiles")),
        inherited_group_ids=[str(item) for item in record.get("inherited_group_ids") or [] if item],
        org_wide_connection_ids=[str(item) for item in record.get("org_wide_connection_ids") or [] if item],
    )
