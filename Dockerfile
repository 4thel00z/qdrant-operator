FROM python:3.14-slim

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Helm 3 (multi-arch support, verified against upstream sha256sum)
ARG HELM_VERSION=v3.16.4
ARG TARGETARCH
RUN ARCH=${TARGETARCH:-amd64} && \
    TARBALL="helm-${HELM_VERSION}-linux-${ARCH}.tar.gz" && \
    curl -fsSL "https://get.helm.sh/${TARBALL}" -o "${TARBALL}" && \
    curl -fsSL "https://get.helm.sh/${TARBALL}.sha256sum" -o "${TARBALL}.sha256sum" && \
    sha256sum -c "${TARBALL}.sha256sum" && \
    tar xzf "${TARBALL}" && \
    mv "linux-${ARCH}/helm" /usr/local/bin/helm && \
    rm -rf "linux-${ARCH}" "${TARBALL}" "${TARBALL}.sha256sum" && \
    helm version

# Install uv for fast dependency management
COPY --from=ghcr.io/astral-sh/uv:0.12.6 /uv /usr/local/bin/uv

# Set working directory
WORKDIR /app

# Copy project files
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/

# Install dependencies
RUN uv sync --frozen --no-dev

# Create non-root user
RUN groupadd -g 1000 qdrant && useradd -m -u 1000 -g qdrant qdrant
USER qdrant

EXPOSE 8080
ENTRYPOINT ["/app/.venv/bin/qdrant-operator"]
