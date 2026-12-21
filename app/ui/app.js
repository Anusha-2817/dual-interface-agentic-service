// Minimal client for POST /agent/chat and GET /conversations/{id}/trace.
// The API key lives only in the `apiKey` variable below: never in storage,
// cookies or the URL. All text from the server is inserted with textContent.
"use strict";

(() => {
  const CHAT_TIMEOUT_MS = 180000;  // an agent turn can take a while (LLM retries)
  const TRACE_TIMEOUT_MS = 15000;

  let apiKey = null;
  let conversationId = null;
  let busy = false;

  const $ = (id) => document.getElementById(id);
  const keyDialog = $("key-dialog"), keyForm = $("key-form"), keyInput = $("key-input"), keyError = $("key-error");
  const messages = $("messages"), statusEl = $("status"), chatForm = $("chat-form"), chatInput = $("chat-input");
  const sendBtn = $("send"), steps = $("steps"), traceEmpty = $("trace-empty"), convLabel = $("conv-label");

  // ---- HTTP ---------------------------------------------------------------

  class ApiError extends Error {
    constructor(kind, message, status) { super(message); this.kind = kind; this.status = status; }
  }

  async function api(method, path, body, timeoutMs) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    let resp;
    try {
      resp = await fetch(path, {
        method,
        headers: { "X-API-Key": apiKey, ...(body ? { "Content-Type": "application/json" } : {}) },
        body: body ? JSON.stringify(body) : undefined,
        signal: ctrl.signal,
        cache: "no-store",
        credentials: "omit",
      });
    } catch (e) {
      if (e.name === "AbortError") {
        throw new ApiError("timeout", `No response after ${Math.round(timeoutMs / 1000)} s. The agent may still finish; check the trace or try again.`);
      }
      throw new ApiError("network", "Could not reach the server. Check your connection.");
    } finally {
      clearTimeout(timer);
    }
    let data = null;
    try { data = await resp.json(); } catch { /* non-JSON (e.g. a proxy error page) */ }
    if (resp.ok) return data;

    const err = data && data.error ? data.error : null;
    const detail = err && err.message ? `: ${err.message}` : "";
    if (resp.status === 401) throw new ApiError("auth", "The API key was rejected (401). Enter a valid key.", 401);
    if (resp.status === 429) throw new ApiError("quota", "Rate limit or quota reached (429). Wait a moment and try again.", 429);
    if (resp.status === 504 || resp.status === 408) throw new ApiError("timeout", `The request timed out (${resp.status}). Try again.`, resp.status);
    if (resp.status === 502 || resp.status === 503) throw new ApiError("unavailable", `The service is unavailable (${resp.status})${detail}.`, resp.status);
    if (resp.status === 404 && err && err.code === "not_found") throw new ApiError("not_found", `Not found${detail}.`, 404);
    if (resp.status === 422) throw new ApiError("invalid", `Invalid request${detail}.`, 422);
    throw new ApiError("http", `Request failed (${resp.status})${detail}.`, resp.status);
  }

  // ---- API key -------------------------------------------------------------

  function askForKey(message) {
    keyError.hidden = !message;
    keyError.textContent = message || "";
    keyInput.value = "";
    if (!keyDialog.open) keyDialog.showModal();
    keyInput.focus();
  }

  keyDialog.addEventListener("cancel", (e) => { if (!apiKey) e.preventDefault(); });

  keyForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const candidate = keyInput.value.trim();
    if (!candidate) return;
    // Check the key with a harmless read: a random conversation id gives 404
    // with a valid key and 401 with a wrong one.
    const previous = apiKey;
    apiKey = candidate;
    try {
      await api("GET", `/conversations/${crypto.randomUUID()}/trace`, null, TRACE_TIMEOUT_MS);
    } catch (err) {
      if (err.kind === "auth") { apiKey = previous; askForKey(err.message); return; }
      if (err.kind !== "not_found") { apiKey = previous; askForKey(err.message); return; }
    }
    keyInput.value = "";
    keyDialog.close();
    chatInput.focus();
  });

  // ---- chat ----------------------------------------------------------------

  function addMessage(cls, text) {
    const li = document.createElement("li");
    li.className = cls;
    li.textContent = text;
    messages.appendChild(li);
    messages.scrollTop = messages.scrollHeight;
    return li;
  }

  function showStatus(text) {
    statusEl.hidden = !text;
    statusEl.textContent = text || "";
  }

  function setBusy(b) {
    busy = b;
    sendBtn.disabled = b;
    chatInput.disabled = b;
  }

  function setConversation(id) {
    conversationId = id;
    convLabel.textContent = id ? `Conversation ${id}` : "New conversation";
  }

  function newConversation() {
    if (busy) return;
    setConversation(null);
    messages.replaceChildren();
    steps.replaceChildren();
    traceEmpty.hidden = false;
    showStatus("");
    chatInput.focus();
  }

  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    if (!text || busy) return;
    if (!apiKey) { askForKey(); return; }
    showStatus("");
    addMessage("user", text);
    chatInput.value = "";
    setBusy(true);
    const pending = addMessage("agent pending", "Thinking...");
    try {
      const body = { message: text };
      if (conversationId) body.conversation_id = conversationId;
      const out = await api("POST", "/agent/chat", body, CHAT_TIMEOUT_MS);
      pending.className = "agent";
      pending.textContent = out.answer;
      setConversation(out.conversation_id);
      if (out.status === "step_cap") {
        showStatus("The agent hit its step limit before finishing. Try a simpler or more specific request.");
      }
      const trace = await refreshTrace();
      if (out.status === "llm_error") showStatus(llmErrorMessage(trace, out.run_id));
    } catch (err) {
      pending.remove();
      if (err.kind === "auth") { apiKey = null; askForKey(err.message); }
      if (err.kind === "not_found" && conversationId) {
        showStatus("This conversation no longer exists. Started a new one; send your message again.");
        setConversation(null);
      } else {
        showStatus(err.message);
      }
      chatInput.value = text;
    } finally {
      setBusy(false);
      chatInput.focus();
    }
  });

  chatInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); chatForm.requestSubmit(); }
  });

  function llmErrorMessage(trace, runId) {
    const failed = (trace ? trace.steps : []).filter((s) => s.run_id === runId && s.status === "error" && s.error);
    const last = failed.length ? failed[failed.length - 1].error : "";
    if (last.startsWith("quota_exhausted")) {
      return "The language model's daily quota is used up. Try again later.";
    }
    if (last.startsWith("timeout")) return "The language model timed out. Try again.";
    return "The language model failed to answer. Try again in a moment.";
  }

  // ---- trace ---------------------------------------------------------------

  async function refreshTrace() {
    if (!conversationId) return null;
    try {
      const trace = await api("GET", `/conversations/${conversationId}/trace`, null, TRACE_TIMEOUT_MS);
      renderTrace(trace.steps);
      return trace;
    } catch (err) {
      if (err.kind === "auth") { apiKey = null; askForKey(err.message); }
      showStatus(`Could not load the trace: ${err.message}`);
      return null;
    }
  }

  function pretty(value) {
    if (value === null || value === undefined) return "null";
    try { return JSON.stringify(value, null, 2); } catch { return String(value); }
  }

  function details(label, value) {
    const d = document.createElement("details");
    const s = document.createElement("summary");
    s.textContent = label;
    const pre = document.createElement("pre");
    pre.textContent = pretty(value);
    d.append(s, pre);
    return d;
  }

  function renderTrace(list) {
    steps.replaceChildren();
    traceEmpty.hidden = list.length > 0;
    let lastRun = null, turn = 0;
    for (const step of list) {
      if (step.run_id !== lastRun) {
        lastRun = step.run_id;
        turn += 1;
        const sep = document.createElement("li");
        sep.className = "run-sep";
        sep.textContent = `Turn ${turn}`;
        steps.appendChild(sep);
      }
      const li = document.createElement("li");
      const head = document.createElement("div");
      head.className = "head";
      const name = document.createElement("span");
      name.className = "name";
      name.textContent = step.tool_name || "LLM call";
      const badge = document.createElement("span");
      badge.className = `badge ${step.status}`;
      badge.textContent = step.status;
      const latency = document.createElement("span");
      latency.className = "latency";
      latency.textContent = step.latency_ms == null ? "" : `${step.latency_ms} ms`;
      head.append(name, badge, latency);
      li.appendChild(head);
      if (step.reasoning_summary) {
        const p = document.createElement("div");
        p.className = "muted";
        p.textContent = step.reasoning_summary;
        li.appendChild(p);
      }
      if (step.error) {
        const p = document.createElement("div");
        p.className = "error";
        p.textContent = step.error;
        li.appendChild(p);
      }
      if (step.tool_name) {
        li.appendChild(details("Arguments", step.arguments));
        li.appendChild(details("Result", step.result));
      }
      steps.appendChild(li);
    }
    steps.lastElementChild && steps.lastElementChild.scrollIntoView({ block: "nearest" });
  }

  // ---- wiring --------------------------------------------------------------

  $("new-conv").addEventListener("click", newConversation);
  $("change-key").addEventListener("click", () => askForKey());
  askForKey();
})();
