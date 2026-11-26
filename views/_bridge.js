/* Connects window.adm to the MCP client (inlined as a module at the end of <body>).
 * __SDK_URL__ is replaced by view_factory.py (APPS_SDK_URL).
 * In the admin preview, window.__ADM_PREVIEW__ is set instead and no SDK is loaded.
 */
const adm = window.adm;
const preview = window.__ADM_PREVIEW__;

function showFatal(message) {
  const box = document.getElementById("adm-status") || document.body.appendChild(document.createElement("div"));
  box.className = "adm-error";
  box.textContent = message;
}

if (preview) {
  adm._emitContext(preview.context || {});
  if (preview.input) adm._emitInput(preview.input);
  adm._emitData(preview.payload || {});
  const unavailable = () => Promise.reject(new Error("Not available in the admin preview"));
  adm.call = adm.say = adm.openLink = unavailable;
} else {
  try {
    const { App } = await import("__SDK_URL__");
    const app = new App({ name: "mcp-server-adm-view", version: "1.0.0" }, {}, { autoResize: true });

    // Handlers first: the client may send the result right after connecting.
    app.ontoolinput = (p) => adm._emitInput((p && p.arguments) || {});
    app.ontoolresult = (result) => adm._emitData(adm._fromResult(result));
    app.ontoolcancelled = () => adm._emitData({ data: null, error: "Cancelled" });
    app.onhostcontextchanged = (change) => adm._emitContext(change);

    adm.call = async (name, args) => adm._fromResult(await app.callServerTool({ name, arguments: args || {} }));
    adm.say = (text) => app.sendMessage({ role: "user", content: [{ type: "text", text: String(text) }] });
    adm.openLink = (url) => app.openLink({ url: String(url) });

    await app.connect();
    adm._emitContext(app.getHostContext() || {});
  } catch (e) {
    console.error("[adm] could not connect to the MCP client", e);
    showFatal("This view could not connect to the MCP client: " + (e && e.message ? e.message : e));
  }
}
