# The web image (Step 9.3a, D-050): the store page and the staff dashboard, as Next.js's
# standalone server (output: "standalone"). Every setting and secret comes from the
# environment at start; nothing secret is in the image (.dockerignore keeps .env* out).
#
#   docker build -t support-agent/web web

FROM node:22-slim AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

FROM node:22-slim AS build
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ENV NEXT_TELEMETRY_DISABLED=1
# public/ is empty for now, and git doesn't keep empty folders: a fresh checkout (CI) has
# none, and the COPY below would fail.
RUN mkdir -p public && npm run build

FROM node:22-slim
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000

RUN groupadd --gid 10001 app && useradd --uid 10001 --gid app --create-home app
COPY --from=build --chown=app:app /app/public ./public
COPY --from=build --chown=app:app /app/.next/standalone ./
COPY --from=build --chown=app:app /app/.next/static ./.next/static

USER app
EXPOSE 3000
CMD ["node", "server.js"]
