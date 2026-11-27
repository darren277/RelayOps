include .env

FLASK_DEPLOYMENT=relayops




# Docker
auth:
	aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin $(DOCKER_REGISTRY)

create-repos:
	aws ecr create-repository --repository-name $(FLASK_IMAGE) --region us-east-1 || true
	aws ecr create-repository --repository-name $(MCP_SERVER_IMAGE) --region us-east-1 || true
	aws ecr create-repository --repository-name $(FASTAPI_INGRESS_IMAGE) --region us-east-1 || true

docker-flask:
	docker build --build-arg PORT=$(FLASK_PORT) -t $(DOCKER_REGISTRY)/$(FLASK_IMAGE):$(FLASK_VERSION) -f Dockerfile .
	docker push $(DOCKER_REGISTRY)/$(FLASK_IMAGE):$(FLASK_VERSION)
	kubectl rollout restart deployment $(FLASK_DEPLOYMENT) --namespace=$(NAMESPACE)

docker-mcp:
	docker build --build-arg PORT=$(MCP_SERVER_PORT) -t $(DOCKER_REGISTRY)/$(MCP_SERVER_IMAGE):$(MCP_SERVER_VERSION) -f Dockerfile.mcp .
	docker push $(DOCKER_REGISTRY)/$(MCP_SERVER_IMAGE):$(MCP_SERVER_VERSION)
	kubectl rollout restart deployment $(MCP_SERVER_DEPLOYMENT) --namespace=$(NAMESPACE)

docker-ingress:
	docker build --build-arg PORT=$(FASTAPI_INGRESS_PORT) -t $(DOCKER_REGISTRY)/$(FASTAPI_INGRESS_IMAGE):$(FASTAPI_INGRESS_VERSION) -f Dockerfile.ingress .
	docker push $(DOCKER_REGISTRY)/$(FASTAPI_INGRESS_IMAGE):$(FASTAPI_INGRESS_VERSION)
	kubectl rollout restart deployment $(FASTAPI_INGRESS_DEPLOYMENT) --namespace=$(NAMESPACE)

NAMESPACE=arsmedicatech-synapticl

# Kubernetes and Helm
k8s-init:
	kubectl create namespace $(NAMESPACE)

k8s-auth:
	kubectl create secret docker-registry ecr-secret --docker-server=$(DOCKER_REGISTRY) --docker-username=AWS --docker-password=$(DOCKER_PASSWORD) --namespace=$(NAMESPACE)

glitchtip-secrets:
	kubectl -n $(NAMESPACE) create secret generic glitchtip-secret --from-literal=apiKey=$(GLITCHTIP_API_KEY) --from-literal=webhookToken=$(GLITCHTIP_WEBHOOK_TOKEN)

SECRETS=--set surrealdb.secret.user=$(SURREALDB_USER) --set surrealdb.secret.pass=$(SURREALDB_PASS) --set openai.secret.apiKey=$(OPENAI_API_KEY) --set github.secret.apiKey=$(GITHUB_API_KEY) --set slack.secret.apiKey=$(SLACK_API_KEY)
k8s-deploy:
	helm upgrade --install $(NAMESPACE) ./k8s --namespace $(NAMESPACE) -f ./k8s/values.yaml

k8s-debug:
	kubectl create namespace $(NAMESPACE) --dry-run=client -o yaml | kubectl apply -f -
	helm template $(NAMESPACE) ./k8s -f ./k8s/values.yaml | kubectl apply --namespace $(NAMESPACE) -f - --dry-run=server


# kubectl create secret generic gh-bot --from-literal=pat='github_pat_xxx'

# Rotation. Short-lived App tokens auto-expired; a PAT doesn't. Put a calendar reminder ~1 week before expiry, and treat kubectl create secret ... --dry-run=client -o yaml | kubectl apply -f - as your rotation command so it's a one-liner.
# Branch protection still applies. Since the PR author is now a regular user, make sure your protection rules don't accidentally let the bot's own PRs be merged without the human review you want. Require a review from someone other than the author.

# docker build -t registry.digitalocean.com/yourreg/coding-bot-job:0.1.0 .
# docker push registry.digitalocean.com/yourreg/coding-bot-job:0.1.0

# kubectl create secret generic glitchtip-webhook --from-literal=token='<output of secrets.token_urlsafe(32)>'


# kubectl create ns agents


create-micro-repos:
	aws ecr create-repository --repository-name $(KUBECTL_SERVER_IMAGE) --region us-east-1 || true
	aws ecr create-repository --repository-name $(CODING_BOT_IMAGE) --region us-east-1 || true

docker-kubectl-server:
	docker build --build-arg PORT=$(KUBECTL_SERVER_PORT) -t $(DOCKER_REGISTRY)/$(KUBECTL_SERVER_IMAGE):$(KUBECTL_SERVER_VERSION) -f micro/kubectl/Dockerfile .
	docker push $(DOCKER_REGISTRY)/$(KUBECTL_SERVER_IMAGE):$(KUBECTL_SERVER_VERSION)
	kubectl rollout restart deployment $(KUBECTL_SERVER_DEPLOYMENT) --namespace=$(NAMESPACE)

docker-coding-bot:
	docker build -t $(DOCKER_REGISTRY)/$(CODING_BOT_IMAGE):$(CODING_BOT_VERSION) -f micro/coding/Dockerfile ./micro/coding
	docker push $(DOCKER_REGISTRY)/$(CODING_BOT_IMAGE):$(CODING_BOT_VERSION)

# The bot pod gets only the GitHub PAT and the OpenAI key. GlitchTip details are fetched (and
# scrubbed) by the celery worker, so the pod needs no GlitchTip secret any more.
coding-bot-secrets:
	kubectl -n $(AGENTS_NAMESPACE) create secret generic coding-bot-gh --from-literal=pat=$(CODING_BOT_GH)
	kubectl -n $(AGENTS_NAMESPACE) create secret generic coding-bot-openai --from-literal=api-key=$(CODING_BOT_OPENAI_API_KEY)

# Bearer token for /coding-jobs (the org layer in local_mcp_server). Same value goes in the org's
# RELAYOPS_CODING_TOKEN. Generate: python -c "import secrets; print(secrets.token_urlsafe(32))"
coding-jobs-secret:
	kubectl -n $(NAMESPACE) create secret generic coding-jobs-secret --from-literal=token=$(CODING_JOBS_TOKEN)


# test repo: https://github.com/ArsMedicaTech/testing

# OPENPROJECT_API_KEY
op-secret:
	kubectl -n $(NAMESPACE) create secret generic op-secret --from-literal=apiKey=$(OPENPROJECT_API_KEY)

rabbitmq-secret:
	kubectl -n $(NAMESPACE) create secret generic rabbitmq-secret --from-literal=user=relayops --from-literal=pass=$(RABBITMQ_PASSWORD)

rabbitmq-console:
	kubectl port-forward -n $(NAMESPACE) svc/relayops-rabbitmq 15672:15672

# ---- local stack, no Kubernetes (docs/LOCAL.md)
local-bot:
	docker build -t coding-bot:local micro/coding

local-up:
	docker compose -f docker-compose.local.yml up -d --build

local-tunnel:
	docker compose -f docker-compose.local.yml --profile tunnel up -d

local-down:
	docker compose -f docker-compose.local.yml --profile tunnel down

local-logs:
	docker compose -f docker-compose.local.yml logs -f --tail=100
