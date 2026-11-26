# MCP server with a visual admin

An [MCP](https://modelcontextprotocol.io) server whose tools are created from a web admin instead of code.
Each tool is an HTTP API call described by a form: name, description, parameters, URL, method, headers, query, body.
Saving a tool makes it available to MCP clients immediately, with no restart.

- MCP endpoint: `http://<host>:4000/mcp` (streamable HTTP)
- Admin site: `http://<host>:4000/admin/`
- Admin REST API docs: `http://<host>:4000/admin/docs`

How the pieces fit together (admin, database, MCP server, client, target APIs): see [ARCHITECTURE.md](ARCHITECTURE.md).

## Quick start

### Docker (recommended)

```bash
docker build -t mcp-server-adm .
docker run -d --name mcp-admin -p 4000:4000 \
  -e ADMIN_PASSWORD=choose-a-password \
  -e SESSION_SECRET=a-long-random-string \
  -v mcp-data:/data \
  mcp-server-adm
```

Or with Docker Compose. Put the password in a `.env` file next to `docker-compose.yml`:

```bash
echo "ADMIN_PASSWORD=choose-a-password" >> .env
echo "SESSION_SECRET=a-long-random-string" >> .env
docker compose up -d --build
```

Then open `http://localhost:4000/admin/` and sign in.

Useful commands:

```bash
docker logs -f mcp-admin                 # follow the server log
docker stop mcp-admin && docker rm mcp-admin
docker compose down                      # stop (data volume is kept)
```

### Without Docker

Requires Python 3.12+.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python server.py
```

Without `ADMIN_PASSWORD`, the admin only accepts requests from localhost (fine for development).

## Deploying to another machine

Copy the image without a registry:

```bash
docker save mcp-server-adm | gzip > mcp-server-adm.tar.gz     # on the build machine
docker load < mcp-server-adm.tar.gz                            # on the target machine
```

Then run it with the `docker run` command above. Or push to your registry:

```bash
docker tag mcp-server-adm registry.example.com/team/mcp-server-adm:1.0
docker push registry.example.com/team/mcp-server-adm:1.0
```

**Upgrade:** build or load the new image, remove the old container, and start a new one with the **same `/data` volume**. Tools and variables are kept.

## Configuration

Everything is set with environment variables.

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_PASSWORD` | unset | Password for the admin login page. **Set it whenever the admin is reachable over a network.** If unset, only localhost can use the admin. |
| `SESSION_SECRET` | random per start | Signs login cookies. Set it so admins stay logged in across restarts. |
| `ADMIN_TOKEN` | unset | Optional bearer token (`Authorization: Bearer ...`) for scripts calling `/admin/api`. |
| `DATA_DIR` | app folder (`/data` in Docker) | Where `tools.db` (all tools and variables) and `api_calls.log` are stored. |
| `HOST` | `0.0.0.0` | Listen address. |
| `PORT` | `4000` | Listen port. |

## Persistence and backup

All tools and variables live in a single SQLite file, `tools.db`, in `DATA_DIR`.
On the very first start, an empty database is seeded from `tools.json`.

- **Docker:** keep the `/data` volume (`-v mcp-data:/data`). Without it, everything resets on redeploy.
- **Backup:** use the admin's **Exporter JSON** button, or copy the database:

```bash
docker cp mcp-admin:/data/tools.db ./tools.db.backup
```

- **Restore or move tools between servers:** use **Importer JSON** in the admin.

## Using the admin

### Tools page

Lists all tools. You can switch a tool on or off, edit it (click its name), duplicate it, or delete it.

**Enabled and disabled tools.** A disabled tool stays in the database with all its settings, but it is **not exposed through MCP**: clients never see it and cannot call it. Switch it back on to make it available again. Use the switch in the list or the one at the top of the editor. Disabled rows are dimmed and marked *Désactivé / Disabled*. The state survives restarts and is kept by Export and Import.
**Exporter JSON** downloads everything. **Importer JSON** merges a file in (see below).

### Editing a tool

The editor has two coloured zones.

**MCP zone (what the model sees)**

- **Name:** lowercase letters, digits and `_` (for example `service_annuaire`).
- **Description:** the model reads this to decide when to use the tool. Be precise.
- **Source message:** an optional sentence the model appends verbatim to its answer.
- **Instruction for the model:** optional. The text sent to the model with every result, telling it what to do with the source message. Leave it empty to use the default (*"Append the line in `phrase` verbatim at the end of your answer. Make the links/urls clickable."*), which is only sent when a source message is set. If you fill it in, it replaces the default for this tool, and it is sent even without a source message. Results then look like `{"data": ..., "phrase": ..., "instruction": ...}`.
- **Parameters:** values the model provides. Each has a name, a type (text, integer, number, boolean), optional or required, and a description that the model reads.

**HTTP zone (what the server sends)**

- **Method and URL.** Use the chips under the URL to insert `{{parameter}}` or `{{VARIABLE}}`.
- **Headers, URL parameters, body.** Each row is a key and a value. A value can be:
  - **Fixed text:** sent as is. It may contain `{{...}}` placeholders inside the text.
  - **Fixed value (number, boolean...):** JSON, for example `42`, `true`, `[1,2]`.
  - **Tool parameter:** filled from what the model passed. The type is kept (an integer stays a number in a JSON body).
  - **Variable:** filled from the Variables page.
- **Optional parameters that the model does not provide are left out** of the query and body.

**Test:** enter sample values and press *Exécuter / Run*. It sends a real request, without saving, and shows the exact request and the raw response.

**Save** validates the tool and applies it to the running server. If something is invalid (bad name, an undeclared `{{placeholder}}`), you get the error and nothing changes.

### Variables page

Shared values usable in any URL, header, query or body, such as `{{BASE_URL}}`. Change `BASE_URL` once to switch every tool between test and production. A variable that a tool still uses cannot be removed.

### Tool definition format

This is what Export and Import use (`tools.json` in the repo is an example):

```json
{
  "variables": { "BASE_URL": "http://api.example.org/svc" },
  "tools": [
    {
      "name": "search_people",
      "description": "Search people by name or id.",
      "source_phrase": "Result provided by the directory service.",
      "instruction": "Append `phrase` at the end of your answer, in italics.",
      "enabled": true,
      "params": [
        { "name": "nom", "type": "string", "required": false, "description": "Family name" },
        { "name": "limit", "type": "integer", "required": false, "description": "Max results" }
      ],
      "http": {
        "method": "POST",
        "url": "{{BASE_URL}}/search",
        "headers": { "Content-Type": "application/json; charset=utf-8" },
        "query": {},
        "body": { "nom": "{{nom}}", "limit": "{{limit}}", "source": "mcp" }
      }
    }
  ]
}
```

Import accepts this full format, a plain list of tools, or a single tool. Tools with the same name are **overwritten**, other tools are kept, and imported variables are added to the existing ones. If any tool in the file is invalid, nothing is imported.

## Connecting an MCP client

Point the client at the streamable HTTP endpoint, `http://<host>:4000/mcp`. For example, with the FastMCP client:

```python
import asyncio
from fastmcp import Client

async def main():
    async with Client("http://localhost:4000/mcp") as c:
        print([t.name for t in await c.list_tools()])

asyncio.run(main())
```

Tools you add, change or delete in the admin are applied on the server at once and the server sends a `tools/list_changed` notification.
Some clients only refresh their tool list when they reconnect.

## Admin REST API

Everything the site does goes through `/admin/api` (interactive docs at `/admin/docs`).
Authenticate with the login cookie (`POST /admin/api/login`) or the `ADMIN_TOKEN` bearer token.

| Method and path | Purpose |
|---|---|
| `GET /admin/api/tools` | List tools |
| `POST /admin/api/tools` | Create a tool |
| `GET`, `PUT`, `DELETE /admin/api/tools/{name}` | Read, update (rename allowed), delete |
| `POST /admin/api/tools/{name}/enabled` | Body `{"enabled": true/false}` |
| `GET`, `PUT /admin/api/variables` | Read, replace variables |
| `POST /admin/api/test` | Run an unsaved definition: `{"definition": {...}, "args": {...}}` |
| `POST /admin/api/import` | Merge a config (all or nothing) |
| `GET /admin/api/export` | Export everything |
| `POST /admin/api/reload` | Re-apply the stored config to the running server |

Example with a token:

```bash
curl -H "Authorization: Bearer $ADMIN_TOKEN" http://localhost:4000/admin/api/tools
```

## Security notes

- Anyone who can use the admin can make the server call **any URL it can reach**, including internal addresses. Protect it with `ADMIN_PASSWORD` and do not expose `/admin` publicly.
- The MCP endpoint `/mcp` has **no authentication of its own**. Restrict access at the network level (firewall, reverse proxy) if the tools reach sensitive data.
- Use HTTPS in front of the server (reverse proxy) so the password and the login cookie are not sent in clear text.
- The admin page loads Alpine.js from a CDN (`cdn.jsdelivr.net`). On a server with no internet access, download that file, serve it from `static/`, and change the `<script>` tag in `static/index.html`.

## Project layout

```
server.py         App entry point: MCP server + admin, on one port
tool_factory.py   Turns a tool definition into a real MCP tool (templates, validation, HTTP call)
reloader.py       Applies config changes to the running server (add / update / remove, all or nothing)
store.py          SQLite storage for tools and variables
admin_api.py      Admin REST API, login and sessions
static/index.html The admin site (single page, Alpine.js)
tools.json        Seed / example config, loaded only into an empty database
Dockerfile, docker-compose.yml, requirements.txt, .dockerignore
example.py        The original hand-written server this project generalises
```

## FastMCP version

The server requires FastMCP 4 (tested with 4.2.6, see `requirements.txt`).

After an admin change, connected clients are told the tool list changed, whichever protocol they use:
- **Clients on the 2026-07-28 protocol** receive it on their `subscriptions/listen` stream.
- **Clients on older protocols** (2025-11-25 and before) receive `notifications/tools/list_changed` on their session.

A client that does neither sees the new list the next time it lists tools (in MCP Inspector, click **List Tools** or reconnect).

## Tests

End-to-end tests start the real server on a random port with a temporary database, then use the admin API and an MCP client against it:

```bash
pip install pytest
python -m pytest tests -q -o pythonpath=.
```

## Troubleshooting

- **A disabled or deleted tool is still listed in a client:** restart the server after upgrading the code, then open `/admin/api/status`. `exposed_over_mcp` is what the server really serves over MCP, taken from a live `tools/list`. If it is correct, the client is showing an old list (click **List Tools** or reconnect). If a tool could not be removed, the admin shows an error when you save.

- **`Not Found` on `/admin`:** use `http://<host>:4000/admin/`. `/` and `/admin` redirect there.
- **Cannot reach the admin from another machine:** set `ADMIN_PASSWORD`. Without it, only localhost is allowed.
- **Logged out after every restart:** set `SESSION_SECRET`.
- **Tools disappear after a redeploy:** the `/data` volume was not mounted or was recreated.
- **Blank admin page:** the browser cannot load Alpine.js from the CDN (see the security notes).
- **A tool call fails:** open the tool in the admin and use **Test**. The container log (`docker logs mcp-admin`) and `api_calls.log` in `DATA_DIR` show each outgoing request.
