/* adm: small helper every view gets (inlined in <head> by view_factory.py).
 *
 *   adm.onData(fn)      fn({data, options, args, error}) on each tool result
 *   adm.onInput(fn)     fn(args) as soon as the model's arguments are known
 *   adm.onContext(fn)   fn({theme, locale, ...}) now and on every change
 *   adm.call(name, args)  call a server tool; resolves to {data, options, args, error}
 *   adm.say(text)       send a message to the conversation (if the client allows it)
 *   adm.openLink(url)   ask the client to open a link
 *   adm.get(obj, "a.b.0")  read a dotted path
 *   adm.format(value)   locale-aware display of dates, numbers, booleans, objects
 *   adm.el(tag, attrs, ...children)  build DOM nodes (text is always escaped)
 *
 * The connection to the client is made by the bridge module at the end of <body>.
 */
(function () {
  "use strict";
  const handlers = { data: [], input: [], context: [] };
  let last = null;
  let ctx = { theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light", locale: navigator.language };

  function run(list, value) {
    for (const fn of list) {
      try { fn(value); } catch (e) { console.error("[adm] handler failed", e); }
    }
  }

  function notConnected() { return Promise.reject(new Error("Not connected to an MCP client")); }

  const ISO_DATE = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/;

  const adm = {
    data: null, options: {}, args: {}, error: null,
    get theme() { return ctx.theme; },
    get locale() { return ctx.locale; },
    get context() { return ctx; },

    onData(fn) { handlers.data.push(fn); if (last) run([fn], last); },
    onInput(fn) { handlers.input.push(fn); },
    onContext(fn) { handlers.context.push(fn); run([fn], ctx); },

    call: notConnected,
    say: notConnected,
    openLink: notConnected,

    get(obj, path) {
      if (path === undefined || path === null || path === "") return obj;
      let cur = obj;
      for (const part of String(path).split(".")) {
        if (cur === null || cur === undefined) return undefined;
        cur = cur[part];
      }
      return cur;
    },

    format(value) {
      if (value === null || value === undefined || value === "") return "";
      if (typeof value === "boolean") return value ? "✓" : "✗";
      if (typeof value === "number") return value.toLocaleString(ctx.locale);
      if (typeof value === "string" && ISO_DATE.test(value)) {
        const d = new Date(value);
        if (!isNaN(d)) {
          // "2019-03-01" is parsed as midnight UTC: format it in UTC, or users west of UTC see the day before.
          const dateOnly = value.length <= 10;
          return d.toLocaleString(ctx.locale, dateOnly ? { dateStyle: "medium", timeZone: "UTC" } : { dateStyle: "medium", timeStyle: "short" });
        }
      }
      if (typeof value === "object") return JSON.stringify(value);
      return String(value);
    },

    el(tag, attrs, ...children) {
      const node = document.createElement(tag);
      for (const [k, v] of Object.entries(attrs || {})) {
        if (v === undefined || v === null || v === false) continue;
        if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
        else if (k === "class") node.className = v;
        else node.setAttribute(k, v === true ? "" : v);
      }
      for (const c of children.flat()) {
        if (c === null || c === undefined || c === false) continue;
        node.append(c instanceof Node ? c : document.createTextNode(String(c)));
      }
      return node;
    },

    /* --- used by the bridge (or the admin preview) --- */
    _emitData(payload) {
      last = { data: null, options: {}, args: {}, error: null, ...(payload || {}) };
      adm.data = last.data; adm.options = last.options || {}; adm.args = last.args || {}; adm.error = last.error || null;
      run(handlers.data, last);
    },
    _emitInput(args) { run(handlers.input, args || {}); },
    _emitContext(change) {
      ctx = { ...ctx, ...(change || {}) };
      document.documentElement.dataset.theme = ctx.theme === "dark" ? "dark" : "light";
      if (ctx.locale) document.documentElement.lang = ctx.locale;
      run(handlers.context, ctx);
    },
    /* A CallToolResult -> {data, options, args, error} */
    _fromResult(result) {
      if (!result) return { data: null, error: "Empty result" };
      if (result.structuredContent && typeof result.structuredContent === "object") {
        const p = { ...result.structuredContent };
        if (result.isError && !p.error) p.error = "The tool reported an error";
        return p;
      }
      const text = (result.content || []).filter(c => c.type === "text").map(c => c.text).join("\n");
      let data = text;
      try { data = JSON.parse(text); } catch (e) { /* plain text */ }
      return { data, options: {}, args: {}, error: result.isError ? (text || "The tool reported an error") : null };
    },
  };

  window.adm = adm;
  document.documentElement.dataset.theme = ctx.theme;
})();
