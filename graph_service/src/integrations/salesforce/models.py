from __future__ import annotations

from typing import Literal

from common.permissions import PERMISSION_ALL
from pydantic import BaseModel, Field, model_validator


class SalesforceRestrictionRule(BaseModel):
    """One active restriction rule: users matching user_criteria only see target_entity records matching record_filter."""

    name: str
    target_entity: str
    user_criteria: str
    record_filter: str
    enforcement_type: str


class SalesforceConnectionExtra(BaseModel):
    """Shape stored on AppConnection.extra for a Salesforce org."""

    org_id: str
    instance_url: str
    owd: dict[str, str]
    restriction_rules: list[SalesforceRestrictionRule] = Field(default_factory=list)
    """Active restriction rules: they narrow which records matching users see, whatever their shares say."""


class SalesforcePermissionExtra(BaseModel):
    """Shape stored on HAS_PERMISSION.extra for Salesforce profile permissions.

    Object and field access to the same SObject are modeled as separate
    HAS_PERMISSION edges from a Profile to one Scope.
    Field-scoped edges list the affected field API names in ``fields``.
    """

    access_type: Literal["object", "field", "system", "all_records", "setup"]
    fields: list[str] | None = None
    api_name: str | None = None
    """Salesforce permission field for ``system`` access (e.g. PermissionsApiEnabled)."""
    entity_type: str | None = None
    """For ``setup``: what the scope is (TabSet = app, ApexClass, ApexPage, CustomPermission, ConnectedApplication)."""
    entity_id: str | None = None
    sharing_model: str | None = None
    """For ``all_records``: the object's internal org-wide default (Read, ReadWrite, ReadWriteTransfer, FullAccess)."""

    @model_validator(mode="after")
    def validate_fields_for_access_type(self) -> SalesforcePermissionExtra:
        if self.access_type == "field":
            if not self.fields:
                msg = "fields is required and must be non-empty when access_type is 'field'"
                raise ValueError(msg)
            return self

        if self.fields:
            msg = f"fields must be omitted when access_type is '{self.access_type}'"
            raise ValueError(msg)
        return self


class SalesforceRecordPermissionExtra(BaseModel):
    """Shape stored on HAS_PERMISSION.extra for record-level Share access."""

    access_type: Literal["record", "related_records"] = "record"
    """``related_records``: the share row's level on the record's child records of ``related_object``."""
    record_id: str
    row_cause: str
    access_level: str
    share_id: str | None = None
    """Id of the Share row (None for ownership)."""
    share_object: str | None = None
    """Share table the row is in, e.g. AccountShare (None for ownership)."""
    related_object: str | None = None
    """For ``related_records``: the child object, e.g. Contact for AccountShare.ContactAccessLevel."""
    via_user_id: str | None = None
    """For row_cause RoleHierarchy: the user below in the role hierarchy whose access this copies."""


def build_object_permission_extra() -> dict[str, object]:
    """Return serialized extra payload for object-level Salesforce access."""
    return SalesforcePermissionExtra(access_type="object").model_dump()


def build_field_permission_extra(*fields: str) -> dict[str, object]:
    """Return serialized extra payload for field-level Salesforce access."""
    return SalesforcePermissionExtra(
        access_type="field",
        fields=list(fields),
    ).model_dump()


def build_system_permission_extra(api_name: str) -> dict[str, object]:
    """Return serialized extra payload for an org-wide system permission (API Enabled, …)."""
    return SalesforcePermissionExtra(access_type="system", api_name=api_name).model_dump()


def build_setup_permission_extra(*, entity_type: str, entity_id: str) -> dict[str, object]:
    """Return serialized extra for access to a setup entity (app, Apex class, page, custom permission, ...)."""
    return SalesforcePermissionExtra(access_type="setup", entity_type=entity_type, entity_id=entity_id).model_dump()


def build_org_wide_default_extra(sharing_model: str) -> dict[str, object]:
    """Return serialized extra for an org-wide default: every internal user has this on every record."""
    return SalesforcePermissionExtra(access_type="all_records", sharing_model=sharing_model).model_dump()


def build_owner_permission_extra(*, record_id: str) -> dict[str, object]:
    """Return serialized extra for record ownership."""
    return SalesforceRecordPermissionExtra(
        record_id=record_id,
        row_cause="Owner",
        access_level=PERMISSION_ALL,
    ).model_dump()


def build_record_permission_extra(
    *,
    record_id: str,
    row_cause: str,
    access_level: str,
    share_id: str,
    share_object: str,
    related_object: str | None = None,
) -> dict[str, object]:
    """Return serialized extra payload for record-level Share access (or its level on related child records)."""
    return SalesforceRecordPermissionExtra(
        access_type="related_records" if related_object else "record",
        related_object=related_object,
        record_id=record_id,
        row_cause=row_cause,
        access_level=access_level,
        share_id=share_id,
        share_object=share_object,
    ).model_dump()


def build_hierarchy_permission_extra(*, record_id: str, access_level: str, via_user_id: str) -> dict[str, object]:
    """Return serialized extra for access a manager gets from a user below them in the role hierarchy."""
    return SalesforceRecordPermissionExtra(
        record_id=record_id,
        row_cause="RoleHierarchy",
        access_level=access_level,
        via_user_id=via_user_id,
    ).model_dump()


class SalesforceGroupExtra(BaseModel):
    """Optional shape stored on Group.extra for Salesforce-backed groups.

    ``role``: users whose role is exactly ``role_id``. ``role_and_subordinates``: that role and every role below it.
    ``organization``: All Internal Users, every active internal (Standard) user.
    ``queue``: a queue; its members see and take the records the queue owns.
    """

    kind: Literal["public_group", "queue", "role", "role_and_subordinates", "organization", "other"]
    role_id: str | None = None
    """UserRole Id (Group.RelatedId) for role and role_and_subordinates groups."""


class SalesforceUserPermissionFlag(BaseModel):
    label: str
    enabled: bool


class SalesforceAppIdentityExtra(BaseModel):
    """Optional shape stored on AppIdentity.extra for Salesforce users."""

    role_id: str | None = None
    role_name: str | None = None
    user_permissions: dict[str, SalesforceUserPermissionFlag] = Field(default_factory=dict)
    user_license: str | None = None
    """The user's license (from their profile), e.g. Salesforce, Salesforce Platform, Identity. It caps what they can
    open: an Identity user cannot open Accounts whatever their permissions."""
    permission_set_licenses: list[str] = Field(default_factory=list)
    """Permission set licenses assigned to the user; some permission sets can only be assigned with one."""


class SalesforceProfileExtra(BaseModel):
    """Optional shape stored on Profile.extra for Salesforce-backed profiles."""

    kind: Literal["profile", "permission_set", "permission_set_group", "muting_permission_set"]
    session_activation_required: bool = False
    license: str | None = None
    """License the profile or permission set belongs to; it can only be assigned to users with that license."""
    """Permission set that applies only in a session where it was activated (HasActivationRequired), not always."""
