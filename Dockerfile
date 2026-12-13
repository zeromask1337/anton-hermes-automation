# Upstream Hermes image plus the himalaya CLI (himalaya-gmail skill) and the mcp-b24 Bitrix24 MCP server.
FROM nousresearch/hermes-agent:latest AS runtime

ARG TARGETARCH
ARG MCP_B24_VERSION=0.4.0
ENV BX24_TOKEN_FILE=/opt/data/bitrix24-token.json
ARG HIMALAYA_VERSION=v3.0.0
ARG HIMALAYA_X86_64_SHA256=508514408465f03578b36d2c57e7ad5bbcfd023193931d7524a3a36664a2128b
ARG HIMALAYA_AARCH64_SHA256=2045bb610f8c6829866a5f89f5e0e91606c3612c66533ff93c7eebbf36c1815f

RUN set -eux; \
    case "${TARGETARCH}" in \
        amd64) arch=x86_64; sha="${HIMALAYA_X86_64_SHA256}" ;; \
        arm64) arch=aarch64; sha="${HIMALAYA_AARCH64_SHA256}" ;; \
        *) echo "unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL --retry 3 -o /tmp/himalaya.tgz \
        "https://github.com/pimalaya/himalaya/releases/download/${HIMALAYA_VERSION}/himalaya.${arch}-linux.tgz"; \
    echo "${sha}  /tmp/himalaya.tgz" | sha256sum -c -; \
    tar -xzf /tmp/himalaya.tgz -C /usr/local/bin himalaya; \
    rm /tmp/himalaya.tgz; \
    himalaya --version; \
    npm install --prefix /opt/mcp-b24 --omit=dev "mcp-b24@${MCP_B24_VERSION}"; \
    ln -s /opt/mcp-b24/node_modules/.bin/mcp-b24 /usr/local/bin/mcp-b24; \
    test -x "$(command -v mcp-b24)"

# Fix wrong REST mappings in mcp-b24 0.4.0.
COPY scripts/patch-mcp-b24.mjs /tmp/patch-mcp-b24.mjs
RUN node /tmp/patch-mcp-b24.mjs && rm /tmp/patch-mcp-b24.mjs

# Test the same patched binaries as the gateway. Keep dev dependencies out of the shipped image.
FROM runtime AS checks
WORKDIR /checks
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY . .
ENV PYTHONPATH=/opt/hermes PYTHONDONTWRITEBYTECODE=1 HOME=/opt/data HERMES_HOME=/opt/data
ENTRYPOINT ["bash", "tests/run.sh"]

FROM runtime
