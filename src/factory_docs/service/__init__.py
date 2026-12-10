"""The stage 4 service (S4-05): a FastAPI app over the stage 3 agent.

- app: `create_app` (uvicorn starts it with `--factory`, `make serve`), the lifespan that opens
  the async model client and the retriever once, the routes and the trace ID middleware;
- auth: API keys from `API_KEYS` in .env, mapped to `[api.keys.<name>]` (decision 38);
- schemas: the request, response, error and health bodies;
- errors: one error envelope for every failure, so no raw 500 reaches a client.
"""
