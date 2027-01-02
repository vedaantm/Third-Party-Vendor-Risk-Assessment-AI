"""
An offline stand-in for OpenFGA, for tests that don't run the server.

It answers org-level checks only, from the organization type in the real
model.json: a permission is granted when the caller's token holds one of
the roles that permission unions. Anything else (another type, a nested
rewrite) raises, so a test can't pass by the stand-in guessing.

tests/test_authz.py runs the same route matrix against a real OpenFGA when
TEST_OPENFGA_URL is set (make test-openfga, and CI), which keeps the two in
step.
"""

from collections.abc import Sequence
from typing import Any

from app.auth import Principal
from app.authz import KEY_GRANTS, ORG_ROLES, AuthorizationUnavailable, load_model


def _org_permissions(model: dict[str, Any]) -> dict[str, frozenset[str]]:
    org = next(t for t in model["type_definitions"] if t["type"] == "organization")
    out = {}
    for name, rewrite in org["relations"].items():
        if "this" in rewrite:
            continue  # a role, assigned directly
        children = rewrite["union"]["child"] if "union" in rewrite else [rewrite]
        roles = set()
        for child in children:
            if set(child) != {"computedUserset"}:
                raise NotImplementedError(f"organization#{name}: {child}")
            roles.add(child["computedUserset"]["relation"])
        out[name] = frozenset(roles)
    return out


class LocalAuthorizer:
    def __init__(self) -> None:
        self.permissions = _org_permissions(load_model())
        self.calls: list[tuple[str, str, str]] = []
        self.unavailable = False

    async def ensure_ready(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def check(
        self,
        principal: Principal,
        permission: str,
        obj: str,
        extra: Sequence[dict[str, str]] = (),
    ) -> bool:
        self.calls.append((principal.user_id, permission, obj))
        if self.unavailable:
            raise AuthorizationUnavailable("stand-in told to be down")
        kind, _, object_id = obj.partition(":")
        if (kind, permission) == ("vendor_relationship", "can_answer_questionnaire"):
            # The model: can_answer_questionnaire = vendor_contact, direct only
            wanted = {
                "user": f"user:{principal.user_id}",
                "relation": "vendor_contact",
                "object": obj,
            }
            return wanted in list(extra)
        if kind != "organization":
            raise NotImplementedError(
                f"the stand-in answers org checks only, not {obj}"
            )
        if object_id != principal.org_id:
            return False  # token roles hold only in the token's org
        if principal.api_key_id is not None:
            granted = {KEY_GRANTS[p] for p in principal.key_grants if p in KEY_GRANTS}
        else:
            granted = set(principal.roles & ORG_ROLES)
        return bool(self.permissions[permission] & granted)
