# AI Workspace Backend

[![CI](https://github.com/Hebask/ai-workspace-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/Hebask/ai-workspace-backend/actions/workflows/ci.yml) [![Verified coverage baseline 67%](https://img.shields.io/badge/coverage_baseline-67%25-forestgreen)](https://github.com/Hebask/ai-workspace-backend/actions/workflows/ci.yml)

A FastAPI backend for a multi-user workspace that keeps conversations, file indexing, and usage accounting behind one API. Clients can stream chat over WebSockets, upload PDFs, and ask questions with page references.

## What it does

- Registers users and authenticates HTTP and WebSocket requests with access tokens.
- Stores conversations, messages, file metadata, and PDF chunks in MongoDB.
- Uses Redis for usage quotas, background job status, and expiring image share links.
- Streams responses and retrieves relevant PDF passages using embeddings.
- Calls a bundled tool service that exposes example tools over HTTP.

## Architecture

```mermaid
flowchart LR
    Client["HTTP or WebSocket client"] --> API["FastAPI workspace"]
    API --> Mongo[("MongoDB: accounts, conversations, and index")]
    API --> Redis[("Redis: quotas, jobs, and share links")]
    API --> Storage[("Local volume: PDFs and images")]
    API --> Worker["PDF indexing task in the API process"]
    Worker --> Storage
    Worker --> Mongo
    Worker --> Redis
    Worker --> Models["OpenAI embeddings"]
    API --> Models
    API --> Tools["Bundled HTTP tool service"]
```

**Stack** · Python 3.12, FastAPI, Pydantic, MongoDB, Redis, pypdf, OpenAI SDK, and Docker Compose. [System design](docs/architecture.md)

## Run locally with Docker Compose

Install Docker with the Compose plugin and OpenSSL. Create local configuration once, with a random signing key.

```bash
if [ ! -e .env ]; then
  umask 077
  {
    sed '/^JWT_SECRET=/d' .env.example
    printf '\nJWT_SECRET=%s\n' "$(openssl rand -hex 32)"
  } > .env
fi

docker compose up --build -d --wait
curl --fail-with-body http://localhost:8000/health
curl --fail-with-body http://localhost:8000/ready
```

The local stack runs the API, MongoDB, Redis, and the bundled tool service. The API is published on loopback. MongoDB, Redis, and the tool service communicate inside the Compose network. An OpenAI key is needed for model-backed features. Local health checks, account creation, and a WebSocket ping work without one.

- [Interactive OpenAPI docs](http://localhost:8000/docs)
- [HTTP and WebSocket examples](docs/api.md)
- [Optional Next.js UI](ui/README.md)

For **MongoDB Atlas**, put a dedicated connection URI in the local `.env` file as `MONGO_URI`. Select the separate Atlas Compose file and give the database user access to the intended workspace database. Keep database credentials and signing keys in local or managed secret storage.

```bash
docker compose -f docker-compose.atlas.yml up --build -d --wait
```

## Run the Python API directly

Use this option when MongoDB and Redis are already available on your development machine. Create `.env` with the same signing-key steps, then run the API from the repository root.

```bash
uv sync --locked
MONGO_URI=mongodb://127.0.0.1:27017 \
  REDIS_URL=redis://127.0.0.1:6379/0 \
  STORAGE_DIR=./storage \
  uv run uvicorn app.main:app --host 127.0.0.1 --ws-max-size 41943040 --port 8000
```

Set `MCP_BASE_URL` to a reachable instance of the bundled tool service if you want to try tool calls in direct mode. If you supply an `OPENAI_API_KEY`, use synthetic documents for the example flow.

## API example

The local `GET /ready` endpoint checks MongoDB and Redis independently.

![Readiness response from the local API connected to MongoDB and Redis](docs/images/local-readiness.png)

Verify the process and its storage dependencies, then try the account and WebSocket flow. The OpenAPI docs cover HTTP. WebSocket clients connect to `ws://localhost:8000/ws`, receive a `hello` event, and send these as separate messages.

```json
{"action":"auth","token":"<ACCESS_TOKEN>"}
```

```json
{"action":"ping"}
```

After authentication, a ping returns a `pong` event. [Registration, PDF upload, and retrieval walkthrough](docs/api.md)

## Limits and roadmap

- Background PDF processing runs inside the API process. Redis stores job progress. Restarting the API can interrupt active work. Check the job and retry an interrupted upload with a new request.
- PDF extraction expects an extractable text layer. The retrieval path ranks a bounded set of stored chunks in the API process. OCR, retrieval evaluations, and indexing for larger collections are future work.
- Model-backed requests can send chat text, extracted PDF passages, or image prompts to the provider. The stack is designed for local development with synthetic inputs. Public deployment also needs transport security, a retention policy, and shared attachment storage.
- Stripe routes require separate test-mode configuration. The local walkthrough focuses on account, WebSocket, indexing, and retrieval flows.

## Development

Source lives in `src/app`. The Python environment is locked with uv. Run the Ruff, mypy, and pytest checks before opening a pull request. [Contribution guide](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [Apache 2.0 license](LICENSE)

The release baseline measured 67% combined coverage with the Redis integration tests enabled. Current HTML and XML coverage reports are available from the CI workflow. The generated [OpenAPI specification](openapi.json) is also checked in.
