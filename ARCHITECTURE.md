# Architecture

One Python process, one port (`4000`). It serves two things:

- **`/mcp`**: the MCP endpoint (streamable HTTP) that LLM clients connect to.
- **`/admin`**: a web admin (Alpine.js page + REST API) where humans define the tools.

A tool is not code. It is a stored definition of an HTTP call. When a model calls the tool, the server fills in the templates and calls the target API.

## Diagram

```mermaid
flowchart TB
    Admin["Admin (browser)"]
    Model["MCP client (LLM)"]

    subgraph Server["mcp-server-adm - one process, port 4000"]
        ADM["admin_api.py<br/>/admin/api"]
        MCP["FastMCP<br/>/mcp"]
        REL["reloader.py + notifier.py"]
        TF["tool_factory.py"]
        DB[("store.py<br/>SQLite tools.db")]
    end

    EXT["Target HTTP APIs"]

    Admin -->|"1. save tool"| ADM
    ADM -->|"2. write"| DB
    ADM -->|"3. reload"| REL
    REL -->|"4. read"| DB
    REL -->|"5. register tools"| MCP
    REL -.->|"tools/list_changed"| Model

    Model ==>|"A. tools/call"| MCP
    MCP ==>|"B. run"| TF
    TF ==>|"C. HTTP request"| EXT
```

## Components

| File | Role |
|---|---|
| `server.py` | Entry point. Builds the FastAPI app, mounts `/mcp` and `/admin`, runs the first load. |
| `admin_api.py` | Admin REST API, password/cookie/bearer-token auth, test endpoint, import/export. |
| `store.py` | SQLite persistence (`tools`, `variables`, custom `views` and their `view_versions` history). Seeds an empty DB from `tools.json`. |
| `reloader.py` | Diffs stored config against registered tools and custom views and applies add/update/remove: new view pages first, then tools, then old pages are retired. If any definition is invalid, nothing changes. |
| `tool_factory.py` | Validates a definition, resolves `{{param}}` / `{{VARIABLE}}`, makes the HTTP call, wraps the result. |
| `notifier.py` | Tells connected clients the tool list changed after a reload: `subscriptions/listen` streams (2026-07-28 protocol) and per-session notifications (older protocols). |
| `view_factory.py` + `views/` | Result views (MCP Apps): checks a tool's optional `ui` block, checks custom views written in the admin, serves built-in and custom views as `ui://` resources (address includes a hash of the HTML and allowed domains), builds the admin preview. |
| `codegen.py` | Generates a standalone FastMCP server file from the stored tools (`/admin/api/export.py`). |
| `static/index.html` | The admin UI. |

## Flows

**Defining a tool (admin -> live):**
Admin saves in the UI -> `admin_api` validates and writes to SQLite -> `reloader` rebuilds the tool set and updates FastMCP -> `notifier` tells connected clients the list changed. No restart.

**Calling a tool (model -> API):**
Model sends `tools/call` to `/mcp` -> FastMCP runs the generated function -> `tool_factory` renders URL, headers, query and body from the arguments and variables (optional params the model left out are dropped) -> `requests` calls the target API -> the response goes back to the model. If the tool has a view (`ui`), the result also carries `structuredContent` for the page: the part of the response chosen by `data_path`, the view options rendered with the arguments (never with variables), and the arguments. If the tool has a *source message* or custom *instruction*, the result is `{"data", "phrase", "instruction"}` so the model knows what to append to its answer.

## Where state lives

- **SQLite `tools.db`** in `DATA_DIR` (`/data` in Docker): all tools and variables. Mount it as a volume.
- **`api_calls.log`** in `DATA_DIR`: every outgoing request.
- **In memory**: the registered-tools fingerprints in `reloader`, and the connected sessions in `notifier`. Both are rebuilt on restart from the database.

## Security boundaries

- `/admin` is protected by `ADMIN_PASSWORD` (cookie) or `ADMIN_TOKEN` (bearer). With neither set, it only accepts localhost.
- `/mcp` has no authentication. Restrict it at the network level.
- Admin users can make the server call any URL it can reach, so treat admin access as privileged.

See [README.md](README.md) for setup, configuration and the admin guide.
