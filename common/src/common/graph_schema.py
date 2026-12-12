"""Access graph schema: vertex types, edge types and the properties ingestion writes.

Ingestion creates these types and indexes in every tenant database, and the agent
shows ``schema_prompt()`` to the LLM so its Cypher uses real labels and properties.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class VertexType:
    name: str
    description: str
    properties: tuple[str, ...] = ()


@dataclass(frozen=True)
class EdgeType:
    name: str
    endpoints: tuple[tuple[str, str], ...]
    description: str
    properties: tuple[str, ...] = field(default=())


# Scope.kind values.
SCOPE_KIND_OBJECT = "object"
SCOPE_KIND_SYSTEM_PERMISSION = "system_permission"
SCOPE_KIND_SETUP_ENTITY = "setup_entity"

VERTEX_TYPES: tuple[VertexType, ...] = (
    VertexType("Tenant", "The customer tenant; every AppConnection belongs to it"),
    VertexType("AppConnection", "One connected app instance (a Salesforce org, a GitHub org)", ("extra",)),
    VertexType(
        "Scope",
        "Something access is granted on as a whole, not one record. kind 'object': a record type "
        "(Salesforce object like Account, GitHub repository); kind 'system_permission': an org-wide "
        "ability with no records (Salesforce 'API Enabled', 'Export Reports'); kind 'setup_entity': something "
        "a user may be allowed to use (Salesforce app, Apex class, Visualforce page, custom permission, connected app)",
        ("kind",),
    ),
    VertexType("Resource", "A concrete record or repository", ("uri", "kind")),
    VertexType(
        "Profile",
        "A bundle of permissions that is assigned (Salesforce profile, permission set or permission set group, GitHub "
        "organization owner role). "
        "attach_label says how a user gets it; activation_required means assigned users hold it only once activated",
        ("description", "attach_label", "activation_required", "extra"),
    ),
    VertexType(
        "Group",
        "Salesforce role/public group/queue or GitHub team; attach_label says how a user gets into it",
        ("description", "attach_label", "extra"),
    ),
    VertexType(
        "AppIdentity",
        "A user account inside one app; external is true for outside users (guests, portal users, outside "
        "collaborators), whom AppConnection org-wide grants do not reach",
        ("kind", "external", "extra"),
    ),
    VertexType("Identity", "A person across apps, keyed by lowercased email in external_id", ("kind",)),
)

EDGE_TYPES: tuple[EdgeType, ...] = (
    EdgeType(
        "BELONGS_TO",
        (
            ("AppConnection", "Tenant"),
            ("Scope", "AppConnection"),
            ("Resource", "AppConnection"),
            ("Profile", "AppConnection"),
            ("Group", "AppConnection"),
            ("AppIdentity", "AppConnection"),
        ),
        "Ownership: node belongs to its app connection, connection to its tenant",
    ),
    EdgeType("IN_SCOPE", (("Resource", "Scope"),), "A record belongs to its object-kind scope (its type)"),
    EdgeType(
        "HAS_PERMISSION",
        (
            ("Profile", "Scope"),
            ("AppConnection", "Scope"),
            ("AppConnection", "Resource"),
            ("Group", "Resource"),
            ("AppIdentity", "Resource"),
        ),
        "Access grant; permission is the level, effect is 'grant' or 'mute', extra is JSON text. access_type is what it "
        "covers: 'object' (the scope as a whole), 'field' (fields in extra), 'system', 'setup', 'all_records' (every "
        "record of the scope), 'record' (the resource), 'related_records' (the resource's child records, not itself). "
        "An AppConnection holds what every non-external identity in it has: AppConnection -> Scope is that level on "
        "every record of the scope (Salesforce org-wide default, GitHub base permission); AppConnection -> Resource "
        "is a record shared with the whole org",
        ("permission", "access_type", "effect", "extra"),
    ),
    EdgeType(
        "MEMBER_OF",
        (("AppIdentity", "Group"), ("Group", "Group"), ("Profile", "Profile")),
        "Membership: user in group, child team in parent team, permission set in permission set group",
    ),
    EdgeType(
        "INHERITS_ACCESS_FROM",
        (("Scope", "Scope"),),
        "Records of the child scope have no grants of their own: access to one follows access to its parent record "
        "through the field (Salesforce master-detail, sharing controlled by parent)",
        ("field",),
    ),
    EdgeType(
        "ASSIGNED_PROFILE",
        (("AppIdentity", "Profile"), ("Group", "Profile")),
        "Profile assignment; expiration_date (ISO date, or null) is when a temporary assignment ends",
        ("expiration_date",),
    ),
    EdgeType("HAS_PROFILE", (("Identity", "AppIdentity"),), "Person to their app accounts"),
    EdgeType(
        "MANAGER_OF",
        (("Group", "Group"),),
        "The people in the first group directly manage the people in the second (a Salesforce role and a role right "
        "below it). Follow MANAGER_OF*1.. for every level. Salesforce managers also have the record access of the "
        "people below them; no HAS_PERMISSION edge is stored for that",
    ),
)


def schema_sql() -> str:
    """Idempotent ArcadeDB ``sqlscript`` creating every type and an external_id index per vertex type.

    Only ``external_id`` is declared (it backs the lookup index); other properties stay
    schemaless so ingestion can write any value type.
    """
    statements: list[str] = []
    for vertex in VERTEX_TYPES:
        statements.append(f"CREATE VERTEX TYPE {vertex.name} IF NOT EXISTS")
        statements.append(f"CREATE PROPERTY {vertex.name}.external_id IF NOT EXISTS STRING")
        statements.append(f"CREATE INDEX IF NOT EXISTS ON {vertex.name} (external_id) NOTUNIQUE")
    statements.extend(f"CREATE EDGE TYPE {edge.name} IF NOT EXISTS" for edge in EDGE_TYPES)
    return ";\n".join(statements) + ";"


def schema_prompt() -> str:
    """Compact schema description for LLM prompts."""
    lines = ["Vertex types (all have app, external_id, name):"]
    for vertex in VERTEX_TYPES:
        extra = f"; also {', '.join(vertex.properties)}" if vertex.properties else ""
        lines.append(f"- {vertex.name}: {vertex.description}{extra}")
    lines.append("Edge types:")
    for edge in EDGE_TYPES:
        shapes = ", ".join(f"({src})-[:{edge.name}]->({dst})" for src, dst in edge.endpoints)
        props = f" Properties: {', '.join(edge.properties)}." if edge.properties else ""
        lines.append(f"- {shapes}. {edge.description}.{props}")
    return "\n".join(lines)
