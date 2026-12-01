# API walkthrough

The examples assume the local API is running at `http://localhost:8000`. The HTTP commands use curl, jq, and OpenSSL. The WebSocket frames can be sent from a local client.

## Health and readiness

```bash
BASE_URL=http://localhost:8000
curl --fail-with-body "$BASE_URL/health"
curl --fail-with-body "$BASE_URL/ready"
```

Use `/health` for process liveness. Use `/ready` before starting a test that depends on MongoDB and Redis. Open `/docs` for the HTTP schema.

## Create a local account

Run this against a disposable local stack. Keep the resulting access token in your shell and use a fresh local account per walkthrough.

```bash
DEMO_EMAIL="workspace-demo-$(openssl rand -hex 4)@example.com"
DEMO_PASSWORD="$(openssl rand -hex 16)"
ACCESS_TOKEN="$(
  jq -nc --arg email "$DEMO_EMAIL" --arg password "$DEMO_PASSWORD" \
    '{email: $email, password: $password}' |
    curl --fail-with-body -sS "$BASE_URL/auth/register" \
      -H 'Content-Type: application/json' --data-binary @- |
    jq -er '.access_token'
)"

curl --fail-with-body "$BASE_URL/auth/me" \
  -H "Authorization: Bearer $ACCESS_TOKEN"
```

Use `POST /auth/login` with the same JSON fields for a returning account. An access token authorizes HTTP requests and a WebSocket session. Use `POST /auth/refresh` with the refresh token to request new tokens.

## Open a WebSocket

1. Connect to `ws://localhost:8000/ws` and read the initial `hello` event.
2. Send the access token in an `auth` frame and wait for `authed`.
3. Send an action after authentication. Match streamed events to their request using `job_id`.

Send each block as an individual WebSocket message.

```json
{"action":"auth","token":"<ACCESS_TOKEN>"}
```

```json
{"action":"ping"}
```

```json
{"action":"list_conversations","limit":20}
```

For model-backed chat, configure a local `OPENAI_API_KEY` first.

```json
{"action":"chat","job_id":"chat-1","message":"Suggest a title for a fictional greenhouse manual."}
```

A chat request can emit `started`, `conversation`, and `delta` events before its terminal `result`, `error`, or `cancelled` event. Use the returned conversation ID to continue the same thread.

## Index a PDF and ask a question

Make a text PDF named `greenhouse.pdf` containing a fictional sentence such as “The demo greenhouse opens at 09:00.” Configure a local OpenAI key before indexing. Both embedding the document and embedding the question use the model provider.

```bash
JOB_ID="$(
  curl --fail-with-body -sS "$BASE_URL/files/upload-async" \
    -H "Authorization: Bearer $ACCESS_TOKEN" \
    -F 'file=@greenhouse.pdf;type=application/pdf' |
    jq -er '.job_id'
)"

curl --fail-with-body "$BASE_URL/files/jobs/$JOB_ID" \
  -H "Authorization: Bearer $ACCESS_TOKEN"
```

Poll that job until its status becomes `done`. If the job reports `error`, use its error and stage fields to identify the next action. If the API was restarted during the job, the last stored progress may be stale. Submit a fresh upload to retry.

Use the file ID from the upload response or find it through `GET /files`. Then send the following frame on an authenticated connection. Replace the file ID with your own result.

```json
{"action":"ask_pdf","job_id":"pdf-1","file_id":"<FILE_ID>","question":"When does the demo greenhouse open?"}
```

The final response can include an answer and page citations. Check citations against the original PDF. Provider output can vary. For a synchronous request, use `POST /files/upload` with the same multipart input.

## HTTP routes used in the walkthrough

| Request | Purpose |
|---|---|
| `GET /health` | Process liveness |
| `GET /ready` | MongoDB and Redis readiness |
| `POST /auth/register` or `POST /auth/login` | Create an account or sign in |
| `POST /auth/refresh` | Obtain a new access and refresh token |
| `GET /auth/me` | Inspect the authenticated account |
| `GET /conversations` | List the current user's conversations |
| `GET /conversations/{conversation_id}/messages` | Inspect messages in a conversation |
| `POST /files/upload` | Index a multipart upload and return its result |
| `POST /files/upload-async` | Start indexing and return a job ID |
| `GET /files/jobs/{job_id}` | Read job status |
| `GET /files` | List the current user's files |
| `GET /usage/today` | Inspect current usage counters |
