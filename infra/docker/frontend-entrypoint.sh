#!/bin/sh
set -eu

escape_js() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

API_BASE_URL_VAL="$(escape_js "${VITE_API_BASE_URL:-}")"
AUTH_PROVIDER_VAL="$(escape_js "${VITE_AUTH_PROVIDER:-}")"
CLERK_KEY_VAL="$(escape_js "${VITE_CLERK_PUBLISHABLE_KEY:-}")"
BYPASS_AUTH_VAL="$(escape_js "${VITE_BYPASS_AUTH:-false}")"

cat > /usr/share/nginx/html/config.js <<EOF
window.__SELF_RAG_CONFIG__ = {
  API_BASE_URL: "${API_BASE_URL_VAL}",
  AUTH_PROVIDER: "${AUTH_PROVIDER_VAL}",
  CLERK_PUBLISHABLE_KEY: "${CLERK_KEY_VAL}",
  BYPASS_AUTH: "${BYPASS_AUTH_VAL}"
};
EOF

exec "$@"
