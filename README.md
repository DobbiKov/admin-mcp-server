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
| `APPS_SDK_URL` | `https://unpkg.com/@modelcontextprotocol/ext-apps@2.0.4/app-with-deps` | Where result views load the MCP Apps SDK from (see [Result views](#result-views-mcp-apps)). Point it to a self-hosted copy on a network without internet access. |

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

The editor has three coloured zones.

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

**Display zone (optional, what the user sees):** a view that shows the result in clients that support MCP Apps. See [Result views](#result-views-mcp-apps).

**Test:** enter sample values and press *Exécuter / Run*. It sends a real request, without saving, and shows the exact request and the raw response. If the tool has a view, a preview of the page is shown below, with a light/dark switch.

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
      },
      "ui": {
        "view": "table",
        "data_path": "results",
        "options": { "title": "People named {{nom}}", "columns": ["nom:Name", "service.libelle:Department"] }
      }
    }
  ]
}
```

`ui` is optional (see [Result views](#result-views-mcp-apps)). Exports also contain a `views` list with the custom views (same shape as the API). Import accepts this full format, a plain list of tools, or a single tool. Tools with the same name are **overwritten**, other tools are kept, and imported variables are added to the existing ones. If any tool in the file is invalid, nothing is imported.

## Result views (MCP Apps)

A tool can show its result as a page (a table, a detail card, or a page written by an admin) inside clients that support [MCP Apps](https://github.com/modelcontextprotocol/ext-apps), such as Claude, ChatGPT or VS Code. Other clients are not affected.

- **The model gets exactly the same text as without a view** (with the source message and instruction).
- **The page gets only the data:** the part of the API response chosen by *Data path*, the view's options, and the model's arguments.

Choose a view in the editor's **Affichage / Display** zone:

| View | Shows | Options |
|---|---|---|
| **Tableau / Table** | A list of objects as a sortable table (with a filter box above 8 rows) | Title, columns (one per line: `path` or `path:Label`, e.g. `venue.city:City`; empty = automatic), text when empty |
| **Fiche / Detail card** | One object, or each object of a list, as label / value pairs | Title, fields (same format; empty = all fields), text when empty |

- **Options can use the tool's parameters** (`Events in {{city}}`) **but not variables**: variables may hold secrets, and anything sent to the page can be read by the user.
- Pages follow the client's light or dark theme.

### Choosing the data

Two settings decide what the page shows. Both are dotted paths into the API's JSON response:

1. **Data path / Chemin des données:** which part of the response the page gets.
2. **Columns / Colonnes** (table) or **Fields / Champs** (detail card): which values to show from each item, one per line, as `path` or `path:Label`.

For example, if the API returns:

```json
{
  "total": 2,
  "resultats": [
    { "matricule": "A123", "nom": "Martin", "prenom": "Léa",
      "service": { "libelle": "Prévision", "site": "Melun" },
      "telephones": ["01 60 00 00 01", "06 00 00 00 01"],
      "date_entree": "2019-03-01" },
    { "matricule": "B456", "nom": "Durand", "prenom": "Hugo",
      "service": { "libelle": "Formation", "site": "Meaux" },
      "telephones": ["01 60 00 00 02"],
      "date_entree": "2021-09-15" }
  ]
}
```

then data path `resultats` and these columns:

```
nom:Nom
prenom:Prénom
service.libelle:Service
service.site:Site
telephones.0:Téléphone
date_entree:Entrée
```

give this table (dates formatted for a French user):

| Nom | Prénom | Service | Site | Téléphone | Entrée |
|---|---|---|---|---|---|
| Martin | Léa | Prévision | Melun | 01 60 00 00 01 | 1 mars 2019 |
| Durand | Hugo | Formation | Meaux | 01 60 00 00 02 | 15 sept. 2021 |

**Paths**

- `service.libelle` goes into nested objects.
- A number picks a position in a list, counted from 0: `telephones.0` is the first phone number. As a data path, `resultats.0` gives only the first item, which suits the detail card.
- Without a label, the path is used as the heading.
- An empty data path gives the page the whole response.
- If the data path is not in a response, the page shows *data_path '…' not found in the API response*.
- A value that is missing in an item leaves its cell empty.

**What each view does with the data**

| The data is… | Table | Detail card |
|---|---|---|
| A list of objects | One row per object | One card per object |
| One object | A single row | One card |
| Plain text or a number | One cell | One card with the value |

With no columns, the table shows the first 8 field names found in the rows. With no fields, the detail card shows every top-level field.

**How values are shown**

- ISO dates (`2019-03-01`, `2019-03-01T08:30:00`) and numbers are formatted in the user's language.
- `true` and `false` show as ✓ and ✗.
- An object or a list shown as is appears as raw JSON. Point to its fields instead (`service.libelle`, `telephones.0`).

**Finding the paths:** in the tool editor, press *Exécuter / Run* in the Test card. The raw response appears with the preview under it. Read the paths from the response, adjust, and run again until the preview looks right. Nothing is saved until you press *Enregistrer / Save*.

**Limits:** each column shows exactly one value from the response. You cannot combine fields (for example `prenom` + `nom`), calculate, filter rows on the server, or style values conditionally. Users can still sort and filter the table themselves.

### Custom views (written in the admin)

The **Vues / Views** tab lists every view: the built-in ones (read-only) and the custom ones admins write. A custom view can be chosen in any tool's Display zone, like a built-in view.

**Creating one:** press *+ Nouvelle vue / New view*, or open a built-in view and press *Dupliquer en vue personnalisée / Duplicate as custom view* to start from its code. The editor has:

- **Name:** lowercase letters, digits and `_`. It cannot change after creation; duplicate the view to rename it.
- **Label and description:** shown in the tool editor's view menu.
- **HTML:** only the page's own markup, styles and script. The server adds the shared styles, the `adm` helper and the connection to the client. The *Help* box under the editor lists what the page can use (`adm.onData`, `adm.get`, `adm.format`, `adm.el`, `adm.call`…). Add text with `adm.el` or `textContent`, never `innerHTML` with API data.
- **Options:** the settings each tool fills in its Display zone (key, type *text* or *list*, label). The page reads them in `options`. As with built-in views, options can use the tool's parameters but not variables.
- **Allowed domains:** by default the page can load nothing from outside except the MCP Apps SDK. List the origins it needs, one per line (`https://cdn.jsdelivr.net`), separately for scripts, styles, images and fonts, and for network requests (`fetch`). Only `https://` origins (and `http://localhost` for development) are accepted.
- **Sample data and preview:** the preview updates as you type, using the sample JSON `{"data": …, "options": …, "args": …}`. Paste a tool test's response to try real data. It has a light/dark switch.
- **History:** every save is a new version. *Restaurer / Restore* makes an old version current again, as a new version, so a restore can be undone too. The last 50 versions are kept.

**Saving** applies the view at once to the tools that use it, without a restart. The view gets a new `ui://` address, the tools are re-linked to it, and connected clients are told the tool and resource lists changed. The page is limited to 512 KB.

**Safety rules:**
- A view used by a tool cannot be deleted.
- A change that would break a tool using the view is refused. An example is removing an option the tool fills in.

**Export and import** include custom views. A file whose tools use a view defined in the same file imports in one go.

**Trust:** a custom view is code that runs in users' MCP clients. Anyone who can sign in to the admin can write one, just as they can already make the server call any URL. Keep admin access to trusted people.

### Adding a built-in view (developers)

Admins can write custom views in the admin (see above). A built-in view is shipped with the code instead, read-only and available on every server. To add one:

1. Write `views/<name>.html` with only the page's own markup, styles and script. `view_factory.py` wraps it with the shared styles (`views/_runtime.css`), the `adm` helper (`views/_runtime.js`) and the connection to the client (`views/_bridge.js`). In the script, `adm.onData(({data, options, args, error}) => …)` receives each result. `adm.get`, `adm.format` and `adm.el` read paths, format values and build elements with escaped text. The full list is at the top of `views/_runtime.js`. Use `views/table.html` as a model.
2. Declare it in `BUILTIN_VIEWS` in `view_factory.py`: French and English labels and description, and its options (type `string` or `list`). The admin builds the form from these options, and saving a tool checks them.

The view's address includes a hash of its HTML, so clients get the new page after the next deploy.

**How it works.** Each view is served as an MCP resource `ui://adm/views/<view>@<hash>.html`, and a tool with a view points to it. The hash changes whenever the page's HTML changes, so clients never show a stale cached copy. The page loads the MCP Apps SDK from `APPS_SDK_URL` (only that domain is allowed by the page's content security policy).

**Not included yet:** pages that call other tools (buttons, pagination, forms), and tools callable only by pages. The Python code export does not include views.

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
| `POST /admin/api/test` | Run an unsaved definition: `{"definition": {...}, "args": {...}}`. With a view, also returns `ui`: what the page would receive |
| `GET /admin/api/views` | The available views and their options |
| `GET /admin/api/views/{name}` | A view with its HTML (built-in views are read-only) |
| `POST /admin/api/views`, `PUT`, `DELETE /admin/api/views/{name}` | Create, update (records a version), delete a custom view (refused while a tool uses it) |
| `GET /admin/api/views/{name}/versions`, `GET …/versions/{n}` | A custom view's history, and one old version |
| `POST /admin/api/views/{name}/restore/{n}` | Make version `n` current again (saved as a new version) |
| `POST /admin/api/views/preview` | `{"payload": {"data", "options", "args"}, "context": {"theme", "locale"}}` plus `"view"` (a saved view's name) or `"html"` (an unsaved view's HTML) -> `{"html"}`, the page with the data injected |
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
- Result views load the MCP Apps SDK from `unpkg.com` by default. On a network without internet access, host `@modelcontextprotocol/ext-apps` (file `dist/src/app-with-deps.js`) yourself and set `APPS_SDK_URL`.
- The admin's view preview runs in a sandboxed iframe without access to the admin page or its login cookie.
- The admin page loads Alpine.js from a CDN (`cdn.jsdelivr.net`). On a server with no internet access, download that file, serve it from `static/`, and change the `<script>` tag in `static/index.html`.

## Project layout

```
server.py         App entry point: MCP server + admin, on one port
tool_factory.py   Turns a tool definition into a real MCP tool (templates, validation, HTTP call)
view_factory.py   Result views (MCP Apps): validation of a tool's `ui`, the ui:// pages, the admin preview
views/           The views' HTML: table.html, detail.html, plus the shared runtime (_runtime.*, _bridge.js)
reloader.py       Applies config changes to the running server (add / update / remove, all or nothing)
store.py          SQLite storage for tools and variables
notifier.py       Tells connected clients the tool list changed
codegen.py        Generates a standalone server file (Export Python code)
tests/            End-to-end tests (real server, admin API, MCP client)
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
