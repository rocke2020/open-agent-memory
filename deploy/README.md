# Deploy Open Agent Memory

[Documentation](../docs/README.md) · [简体中文](README_CN.md)

## Overview

Choose one deployment method. Each guide explains how to prepare PostgreSQL, start OAM and verify the first request.

| Deployment | When to use it | Database migration |
| --- | --- | --- |
| [Kubernetes manifests](k8s/README.md) | Import YAML in a cluster console or use kubectl. | The API migrates on startup. Wait for readiness before starting the worker. |
| [Kubernetes with Helm](helm/README.md) | Run migrations in a separate Job. Keep the default split Secrets if only the Job may receive the migration login. Choose [multiple nodes](k8s/kubernetes.md) or a [single node](k8s/kubernetes-single-node.md). | Helm runs a Job before install and upgrade when enabled. The default uses a manual Job. |
| [Docker Compose](docker/README.md#1-prepare-configuration) | Run PostgreSQL, API and worker as separate services on one host. | Run the Compose migration service. |
| [Standalone Docker image](docker/README.md#5-run-the-standalone-image) | Run one container with bundled PostgreSQL and embeddings. | The container migrates on startup. |

Run the commands in these guides from the repository root. Keep credentials out of Git.
