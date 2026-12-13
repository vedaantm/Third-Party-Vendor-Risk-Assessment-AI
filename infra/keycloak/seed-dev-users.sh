#!/usr/bin/env bash
# Create dev users in the local "vendoriq" realm, in two organisations, so
# sign-in and cross-tenant behaviour can be tried by hand.
#
#   DEV_USER_PASSWORD='<12+ characters>' make keycloak-dev-users
#
# Runs inside the keycloak container (make pipes it to `bash -s`). Safe to
# re-run: existing users are left alone. Every user sets up TOTP at first
# sign-in (the realm's default required action). Local stack only; never
# point this at a shared Keycloak.
set -euo pipefail

: "${DEV_USER_PASSWORD:?set DEV_USER_PASSWORD (12+ characters, not the username)}"
: "${KC_ADMIN_PASSWORD:?missing KC_ADMIN_PASSWORD}"

# Fixed so tests and seed data can refer to them. Organisation rows arrive
# with the Phase 1 data model; until then these are only token claims.
ACME_ORG_ID="0a000000-0000-4000-8000-00000000000a"
GLOBEX_ORG_ID="0b000000-0000-4000-8000-00000000000b"

cfg=/tmp/kcadm.config   # outside the data volume; gone with the container
kc() { /opt/keycloak/bin/kcadm.sh "$@" --config "$cfg"; }

kc config credentials --server http://localhost:8080 --realm master \
  --user admin --password "$KC_ADMIN_PASSWORD" >/dev/null

add_user() {
  local username=$1 org_id=$2 domain=$3 role=$4 first=$5 last=$6
  local existing
  existing=$(kc get users -r vendoriq -q username="$username" -q exact=true \
    --fields id --format csv --noquotes)
  if [ -n "$existing" ]; then
    echo "exists:  $username"
    return
  fi
  kc create users -r vendoriq \
    -s username="$username" -s email="$username@$domain" -s emailVerified=true \
    -s firstName="$first" -s lastName="$last" -s enabled=true \
    -s "attributes.org_id=[\"$org_id\"]" >/dev/null
  kc set-password -r vendoriq --username "$username" --new-password "$DEV_USER_PASSWORD"
  kc add-roles -r vendoriq --uusername "$username" --rolename "$role"
  echo "created: $username ($role, org $org_id)"
}

add_user acme-admin     "$ACME_ORG_ID"   acme.test   org_admin Ada    Admin
add_user acme-analyst   "$ACME_ORG_ID"   acme.test   analyst   Alan   Analyst
add_user acme-approver  "$ACME_ORG_ID"   acme.test   approver  April  Approver
add_user globex-analyst "$GLOBEX_ORG_ID" globex.test analyst   Grace  Analyst

echo "Sign in at http://localhost:5173 (from Phase 1 item 2) or test at"
echo "http://localhost:8080/realms/vendoriq/account"
