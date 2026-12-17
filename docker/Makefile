DOCKER_REPO = oaklight/bashtool
VERSION := $(shell grep '^__version__' ../src/bashtool/__init__.py | head -1 | cut -d'"' -f2)

# Optional variables
PYPI_MIRROR ?=

.PHONY: build push help

build:
	@echo "Building Docker image $(DOCKER_REPO):$(VERSION)..."
	@if [ -n "$(PYPI_MIRROR)" ]; then \
		echo "Using PyPI mirror: $(PYPI_MIRROR)"; \
		docker build -f Dockerfile -t $(DOCKER_REPO):$(VERSION) -t $(DOCKER_REPO):latest ..; \
	else \
		docker build -f Dockerfile -t $(DOCKER_REPO):$(VERSION) -t $(DOCKER_REPO):latest ..; \
	fi
	@echo "Docker image built successfully."

push:
	@echo "Pushing Docker images $(DOCKER_REPO):$(VERSION) and $(DOCKER_REPO):latest..."
	docker push $(DOCKER_REPO):$(VERSION)
	docker push $(DOCKER_REPO):latest
	@echo "Docker images pushed successfully."

help:
	@echo "Available targets:"
	@echo ""
	@echo "  build  - Build Docker image"
	@echo "  push   - Push Docker image to Docker Hub"
	@echo "  help   - Show this help message"
