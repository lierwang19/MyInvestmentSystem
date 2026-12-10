# Build stage
FROM node:24-alpine AS build-stage

# Build proxies are optional build arguments, never persisted in the image.
# Pass e.g. --build-arg HTTP_PROXY=http://host.docker.internal:7890 to use a proxy;
# the production stage starts from nginx and inherits none of these.
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ENV http_proxy=${HTTP_PROXY} https_proxy=${HTTPS_PROXY}

WORKDIR /app
COPY web/frontend/package*.json ./
RUN npm ci
COPY web/frontend/ .
RUN npm run build

# Production stage
FROM nginx:stable-alpine AS production-stage
COPY --from=build-stage /app/dist /usr/share/nginx/html
COPY web/frontend/nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
