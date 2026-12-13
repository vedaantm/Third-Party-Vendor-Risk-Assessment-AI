/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Backend base URL, e.g. http://localhost:8000. Defaults to that when unset. */
  readonly VITE_API_BASE_URL?: string;
  /** Keycloak realm URL (the token issuer). Defaults to the local vendoriq realm. */
  readonly VITE_OIDC_AUTHORITY?: string;
  /** Keycloak client id of this app. Defaults to vendoriq-web. */
  readonly VITE_OIDC_CLIENT_ID?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
