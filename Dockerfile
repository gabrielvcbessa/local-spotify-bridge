FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Exact versions with checksums; see "Dependencies" in the README for how to renew them.
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY docker/entrypoint.py /usr/local/bin/bridge-entrypoint.py
COPY app ./app
COPY .git/HEAD ./.git/HEAD
COPY .git/refs ./.git/refs
ARG BRIDGE_BUILD_COMMIT=""
ARG BRIDGE_BUILD_REF=""
ARG BRIDGE_BUILD_SOURCE=""
RUN set -eu; \
    commit="$BRIDGE_BUILD_COMMIT"; \
    ref="$BRIDGE_BUILD_REF"; \
    source="$BRIDGE_BUILD_SOURCE"; \
    if [ -z "$commit" ] && [ -f .git/HEAD ]; then \
      head="$(cat .git/HEAD)"; \
      if [ "${head#ref: }" != "$head" ]; then \
        git_ref="${head#ref: }"; \
        ref="${ref:-${git_ref#refs/heads/}}"; \
        if [ -f ".git/$git_ref" ]; then \
          commit="$(cat ".git/$git_ref")"; \
        fi; \
      else \
        commit="$head"; \
        ref="${ref:-detached}"; \
      fi; \
      source="${source:-git}"; \
    fi; \
    commit="${commit:-unknown}"; \
    ref="${ref:-unknown}"; \
    source="${source:-unknown}"; \
    BRIDGE_COMMIT="$commit" BRIDGE_REF="$ref" BRIDGE_SOURCE="$source" \
      python -c 'import json, os; open("app/_build.json", "w", encoding="utf-8").write(json.dumps({"commit": os.environ["BRIDGE_COMMIT"], "ref": os.environ["BRIDGE_REF"], "source": os.environ["BRIDGE_SOURCE"]}) + "\n")'; \
    rm -rf .git; \
    chmod -R a+rX /app

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-m", "app.healthcheck"]
# Starts as root only to fix the ownership of the data volume, then continues as user 10001.
ENTRYPOINT ["python", "/usr/local/bin/bridge-entrypoint.py"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]
