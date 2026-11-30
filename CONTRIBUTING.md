# Contributing

Use Python 3.12 and uv. The root Python package lives in `src/app`. The tool service and optional UI have their own directories.

## Verify a change

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
docker compose config --quiet
MONGO_URI=mongodb://127.0.0.1:27017 docker compose -f docker-compose.atlas.yml config --quiet
```

For Compose configuration checks, set a local development signing key as described in the README. The Atlas configuration check substitutes a local URI for syntax validation. Use a dedicated Atlas address and credentials when running that deployment.

Start from a topic branch and open a pull request. Describe the API or runtime behavior changed, how you exercised it, and what configuration users may need to update. Use synthetic fixtures, keep test files small, and treat model-backed checks as explicit integration runs with a local key.

Keep real credentials, tokens, connection strings, and uploaded user documents out of commits, examples, issues, and PR logs. For a user-data or credential exposure, contact the maintainer privately.

## Releases

Update the changelog with user-visible changes. Verify the locked environment and Compose path before tagging a release. Include any new environment settings and migration steps in the release notes.
