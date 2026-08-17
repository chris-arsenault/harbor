FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ARG HARBOR_GIT_SHA=unknown
ARG HARBOR_BUILD_TIME=unknown

LABEL org.opencontainers.image.title="Harbor Backend" \
    org.opencontainers.image.version="0.1.0" \
    org.opencontainers.image.revision="${HARBOR_GIT_SHA}" \
    org.opencontainers.image.created="${HARBOR_BUILD_TIME}"

ENV PATH="/app/.venv/bin:${PATH}" \
    HARBOR_GIT_SHA="${HARBOR_GIT_SHA}" \
    HARBOR_BUILD_TIME="${HARBOR_BUILD_TIME}" \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

ARG AWS_SIGNING_HELPER_VERSION=1.8.4
ARG AWS_SIGNING_HELPER_SHA256=b7568acd6e1517a4e1adaee68d52bfd6284a0e5305677166cd83d43a07c815c9

# The backend reads its database and broker credentials at start with the
# identity the trust appliance issues it, rather than receiving values the
# deploy resolved (ahara-trust ADR-0002). curl and openssl are what the
# enrollment bootstrap speaks with; the AWS CLI is what reads the parameters.
RUN apt-get update && apt-get install -y --no-install-recommends \
    awscli \
    ca-certificates \
    curl \
    openssl \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL \
    "https://rolesanywhere.amazonaws.com/releases/${AWS_SIGNING_HELPER_VERSION}/X86_64/Linux/Amzn2023/aws_signing_helper" \
    -o /usr/local/bin/aws_signing_helper \
    && echo "${AWS_SIGNING_HELPER_SHA256}  /usr/local/bin/aws_signing_helper" | sha256sum -c - \
    && chmod 0755 /usr/local/bin/aws_signing_helper

COPY truenas-roles-anywhere-bootstrap /usr/local/bin/truenas-roles-anywhere-bootstrap
RUN chmod 0755 /usr/local/bin/truenas-roles-anywhere-bootstrap

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY alembic.ini ./
COPY db ./db
COPY src ./src

RUN uv sync --frozen --no-dev
RUN date -u +"%Y-%m-%dT%H:%M:%SZ" > /app/.build_time

EXPOSE 8080

# The migration runs inside the wrapper too: it needs the same database
# credentials the application does.
CMD ["/usr/local/bin/truenas-roles-anywhere-bootstrap", "AWS_RA_BACKEND", "--", \
     "sh", "-c", "alembic upgrade head && exec uvicorn harbor_bot.api:app --host 0.0.0.0 --port 8080"]
