# Inert recipe. Both base images must be supplied as reviewed immutable digests.
ARG NODE_IMAGE
ARG PYTHON_RUNTIME_IMAGE
FROM ${NODE_IMAGE} AS node
WORKDIR /build/worker
COPY worker/package.json worker/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund

FROM ${PYTHON_RUNTIME_IMAGE}
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /build/worker/node_modules/ /opt/healthlab/worker/node_modules/
COPY python/healthlab/ /opt/healthlab/python/healthlab/
COPY pipeline/pyproject.toml pipeline/uv.lock /opt/healthlab/
COPY pipeline/config/signal_sources.json /opt/healthlab/config/signal_sources.json
COPY pipeline/config/signal_sources_cloud.json /opt/healthlab/config/signal_sources_cloud.json
COPY worker/ /opt/healthlab/worker/
ENV PYTHONPATH=/opt/healthlab/python PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /opt/healthlab
ENTRYPOINT ["python", "-m", "healthlab.data.orchestration_runtime"]
