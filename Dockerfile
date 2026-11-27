FROM python:3.12-slim

ENV FLASK_APP=app.py
ENV PYTHONUNBUFFERED=1
ENV PORT=5000

WORKDIR /app

RUN pip install --upgrade pip

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN pip install gunicorn
RUN pip install celery

# Copy the application code
COPY ./llm ./llm
COPY ./migrations ./migrations
COPY ./webhooks ./webhooks
COPY ./tools ./tools
#COPY ./tests ./tests
COPY ./op_migrations.py .
COPY ./surrealdb_migrations.py .
COPY ./settings.py .
#COPY ./logger.py .
COPY ./templates ./templates
COPY ./app.py .
COPY ./dashboard.py .
COPY ./tasks.py .
COPY ./coding_jobs.py .
COPY ./coding_docker.py .

# The local stack (docker-compose.local.yml) runs coding-bot jobs as sibling containers, so its api and
# worker services need the docker CLI (talking to the host's socket). The k8s image doesn't.
ARG INSTALL_DOCKER_CLI=0
ARG TARGETARCH=amd64
RUN if [ "$INSTALL_DOCKER_CLI" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && \
      arch=$([ "$TARGETARCH" = "arm64" ] && echo aarch64 || echo x86_64) && \
      curl -fsSL "https://download.docker.com/linux/static/stable/${arch}/docker-27.3.1.tgz" \
        | tar -xz --strip-components=1 -C /usr/local/bin docker/docker && \
      apt-get purge -y curl && rm -rf /var/lib/apt/lists/*; \
    fi

EXPOSE 5000


CMD ["gunicorn", "-b", "0.0.0.0:5000", "app:app"]
