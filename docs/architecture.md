# Architecture and operations

## Boundaries

| Component | Responsibilities | State |
|---|---|---|
| FastAPI | Authentication, conversation API, WebSocket messages, and upload coordination | In-flight requests and background tasks |
| MongoDB | User-scoped accounts, conversations, messages, file metadata, PDF chunks, and usage events | Database volume or configured Atlas database |
| Redis | Usage counters, job progress, and expiring share-link tokens | Time-limited keys |
| Attachment volume | Source PDF files and generated images | Local deployment volume |
| Model provider | Chat responses, embeddings, and image generation | Remote service accessed for model-backed requests |
| Bundled tool service | Example `ping` and `echo` tools over an internal HTTP API | Stateless |

## HTTP and WebSocket identity

HTTP handlers receive an access token in the `Authorization` header. A WebSocket connection authenticates with a message after the server sends its greeting. The API derives the user identity from the token and checks ownership when reading workspace data. The request carries file and conversation IDs for selection. Ownership comes from the authenticated account.

## PDF indexing and retrieval

1. The API receives a PDF and associates it with the authenticated workspace.
2. The indexing path extracts text by page, splits long passages into overlapping chunks, and requests embeddings.
3. The file index stores chunks and page mappings in MongoDB. The local storage volume holds the PDF.
4. A WebSocket question retrieves the user's file chunks. The API embeds the question and ranks eligible chunks by cosine similarity.
5. The model receives selected snippets. The final stream result carries page references that the client can display.

The background upload endpoint records progress in Redis while a task runs in the API process. A completed job record can expire. An interrupted task can leave an older progress record. Handle retries at the client or operator level. A persistent queue with explicit idempotency would be needed for automatic recovery after process restart.

## Deployment trade-offs

The default Compose deployment publishes the API on loopback and keeps storage and the tool service within the private service network. The separate Atlas configuration points the API to the operator's external database. The API still uses local attachment storage and Redis for the documented workflow.

The development stack depends on a single API process for background tasks and the local attachment volume. Before scaling replicas, design shared storage, durable job processing, distributed request limits, and a data retention policy. For internet access, put the API behind TLS with appropriate WebSocket proxy configuration and review access to data shared with external providers.
