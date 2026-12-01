# Optional Workspace UI

The Next.js development client calls the Workspace HTTP API and opens a WebSocket for streaming. Start the backend before opening the UI. [Backend setup](../README.md)

Use a Node.js version supported by Next.js 16, then install the locked dependencies.

```bash
npm ci
npm run dev
```

Open [the development UI](http://localhost:3000). It defaults to `http://localhost:8000` for the HTTP API and derives the WebSocket endpoint from it. Set `NEXT_PUBLIC_API_BASE` or `NEXT_PUBLIC_WS_URL` if your local API uses another port. Keep Redis, database, signing, and model credentials on the backend.
