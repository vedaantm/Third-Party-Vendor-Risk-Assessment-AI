# frontend/Dockerfile — build with Node, serve the static bundle with nginx.

FROM node:26-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
# The browser calls the API directly, so this is the URL as seen from the
# user's browser (not from inside the docker network). Baked in at build.
ARG VITE_API_BASE_URL=http://localhost:8000
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
# Sign-in (ADR 0008): the Keycloak realm as the browser sees it, and this
# app's client id. The defaults are the local stack's.
ARG VITE_OIDC_AUTHORITY=http://localhost:8080/realms/vendoriq
ARG VITE_OIDC_CLIENT_ID=vendoriq-web
ENV VITE_OIDC_AUTHORITY=$VITE_OIDC_AUTHORITY \
    VITE_OIDC_CLIENT_ID=$VITE_OIDC_CLIENT_ID
RUN npm run build

FROM nginx:1.29-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
