FROM python:3.13-slim

# Docker CLI + buildx, so LMT can build and deploy the legacy and modernized systems
# as sibling containers through the host's Docker socket (mounted in docker-compose.yml).
COPY --from=docker:cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx

# The agent's run_command executes as this user. It cannot open the Docker socket
# (root-only), so commands the model writes cannot control Docker on the host.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin lmtsandbox

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY instructions ./instructions
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-m", "app.main", "serve"]
