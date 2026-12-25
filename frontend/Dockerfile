FROM node:22-alpine AS source
WORKDIR /app
COPY package.json package-lock.json ./
# npm cache survives rebuilds (BuildKit cache mount, ADR-055).
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund --prefer-offline
COPY . .

# `npm run build` in two stages that BuildKit runs side by side (ADR-260). The last stage takes a file from both,
# so a type error still stops the image.
FROM source AS typecheck
RUN npm run typecheck && touch /typecheck-passed

FROM source AS build
RUN npx vite build

FROM nginx:1.27-alpine
COPY --from=typecheck /typecheck-passed /tmp/typecheck-passed
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
