# Tool-to-tool operations through #hub

Read when: one tool needs an operation owned by another, or you are adding or changing a capability, a request handler, or a client's routes.

## The rule

**Tools never call each other directly.** When one tool needs an operation another tool owns, it asks #hub for a named capability. #hub validates the request and routes it to the configured target instance, and the target tool's own `request_handler.py` validates it again and does the work. Don't import a sibling tool's modules, add its folder to `sys.path`, build its provider, or run its CLI instead.

Each part keeps its own job:

- The **caller** owns the workflow and its policy: what to ask for, when, and what to do with the answer.
- The **target** owns its domain: the behaviour and the safety checks for its own data.
- **#hub** owns routing: the schema, which caller may ask, and which instance answers.

## One request, end to end

A request is a JSON envelope:

```json
{"protocol": "jems.request.v1", "request_id": "r1", "client": "acme", "caller": "go",
 "capability": "tasks.get_task_buckets_tree", "route": "go_tasks", "input": {"buckets": ["Doing"]}}
```

1. **Manifest.** #hub finds the capability in `requests/manifest.json`: its target tool, its input schema, whether it reads or writes (`effect`), and who may call it (`requires`). Input that doesn't match the schema is refused with `INVALID_INPUT` before any tool runs.
2. **Client routes.** #hub reads the client's `jems.json` `tool_requests` entry for the capability. It must be `enabled`, list the caller in `allowed_callers`, and map the request's `route` alias to one of the client's configured instances (`target_routes`). Otherwise the request is refused (`CALLER_NOT_ALLOWED`, `CAPABILITY_DISABLED`, and similar).
3. **Target.** #hub runs `tools/<target>/request_handler.py` as a subprocess, with the envelope on stdin and the resolved instance in its environment. The handler checks the envelope and input itself and replies with a `jems.response.v1` envelope: `succeeded` with a `result`, or `rejected` or `failed` with an error code.

Try it on the demo, from the repository root with `JEMS_CLIENTS_ROOT` set to `demo/`:

```
echo '{"protocol":"jems.request.v1","request_id":"r1","client":"acme","caller":"go","capability":"tasks.get_task_buckets_tree","route":"go_tasks","input":{"buckets":["Doing"]}}' | python cli.py request
```

The same request with `"caller":"photos"` is refused with `CALLER_NOT_ALLOWED`, because acme's `jems.json` lets only `go` ask #tasks for that.

A caller sends requests with `request_hub_capability(client, capability, route, input)` from `shared/broker/hub_request_client.py`, wrapped in a small caller-owned adapter (#go's is `synthesizers/go/hub_requests.py`). The shared client handles the envelope, the timeout, and error checking; the caller still chooses the capability and the route.

## Adding a cross-tool operation

1. Add the smallest named capability to `requests/manifest.json`, with a strict `input_schema`, its `effect` (`read` if it changes nothing, else `write`), and its `requires`.
2. Serve it in the target tool's `request_handler.py`, and validate the input there too.
3. In each client's `jems.json`, add a `tool_requests` entry: `enabled`, `target_tool`, `target_routes` (alias to instance), and `allowed_callers`.
4. Call it from the caller through its adapter.
5. Decide read or write, preview (dry run) and commit, timeout, and idempotency on purpose. Never assume a write is safe to retry.
6. Test the schema, the caller and target restrictions, the handler, the caller's workflow, and the client config.

Targets come only from configured instances, never from anything the caller supplies: no executables, provider names, credentials, or free-form instance names.

## Also in the broker

- **`<tool>.health`** (`shared/broker/tool_health.py`): every tool answers a cheap check of whether its instance is configured and its required secrets are present, by name, never by value.
- **Permission gate** (`permission_gate.py`) and **audit capture** (`audit_capture.py`): a client can have #hub check the acting person's permission before a write and record committed writes in an audit log. Both need tools that are not in this cut (#iam and #audit), so they stay off here.
- **Attribution**: an envelope may carry `actor`, `on_behalf_of`, and `via` (who is acting, for whom, and through what). They are attribution, not authentication.
- **Warm workers** (`hub_worker.py`, `JEMS_HUB_WORKER=on`): a host can keep a warm process per client instead of starting Python for every request. Handlers must read config when a request runs, not at import.

The broker is coordination, not a security boundary against other code running as the same user.

## When a connector splits

A raw API belongs on its own layer, shared by several tools, only once a second real owner needs it for a different purpose. Until then the tool that uses it owns it whole. Markdown tasks show the split done right: raw file bytes live in #files and the `local_drive` connector, while reading bullets as buckets, tasks, and subtasks stays in #tasks.
