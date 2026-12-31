/* Read-only display refresh. Bridge requests are made by the RAMS scheduler only. */
(function () {
  "use strict";
  const root = document.getElementById("rdj-monitor");
  if (!root) return;
  const button = document.getElementById("rdj-refresh");
  const message = document.getElementById("rdj-refresh-message");
  const rows = document.getElementById("rdj-queue-rows");
  const alert = document.getElementById("rdj-queue-warning");
  const fields = [...root.querySelectorAll("[data-field]")];
  let timer, pending = false, stopped = false;

  function cells(values) {
    const row = document.createElement("tr");
    values.forEach(value => {
      const cell = document.createElement("td");
      cell.textContent = String(value ?? "");
      row.append(cell);
    });
    return row;
  }

  function render(view) {
    fields.forEach(el => {
      const value = view.display[el.dataset.field];
      el.textContent = typeof value === "string" ? value : "";
    });
    const queue = view.sources.queue.data;
    rows.replaceChildren();
    if (queue && queue.rows.length) {
      queue.rows.forEach(item => rows.append(cells([
        item.index, item.title || "Not reported", item.artist || "", item.id,
        item.song_type === -1 ? "Unknown (-1)" : "Type " + item.song_type
      ])));
    } else {
      const row = cells([queue ? "No entries in returned queue" : "Queue unknown"]);
      row.firstChild.colSpan = 5;
      row.firstChild.classList.add("text-body-secondary");
      rows.append(row);
    }
    alert.classList.remove("alert-warning", "alert-success", "alert-secondary");
    alert.classList.add(view.queue_warning.state === "warning" ? "alert-warning" :
      view.queue_warning.state === "clear" ? "alert-success" : "alert-secondary");
  }

  function invalidate() {
    // A failed browser fetch must not leave old operational values looking live.
    fields.forEach(el => { el.textContent = "Unknown / refresh failed"; });
    rows.replaceChildren(cells(["Queue unknown; refresh failed"]));
    rows.firstChild.firstChild.colSpan = 5;
    alert.classList.remove("alert-warning", "alert-success");
    alert.classList.add("alert-secondary");
  }

  function schedule(delay) {
    clearTimeout(timer);
    if (!stopped && !document.hidden) timer = setTimeout(refresh, delay);
  }

  async function refresh() {
    if (pending || stopped || document.hidden) return;
    clearTimeout(timer);
    pending = true;
    button.disabled = true;
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), 8000);
    let nextDelay = Number(root.dataset.refreshMs) || 10000;
    try {
      const response = await fetch(root.dataset.snapshotUrl, {
        credentials: "same-origin", cache: "no-store", signal: controller.signal,
        headers: { Accept: "application/json" }
      });
      if (response.status === 401 || response.status === 403) {
        stopped = true;
        throw new Error("Access no longer authorized");
      }
      if (!response.ok || !response.headers.get("Content-Type")?.includes("application/json")) {
        throw new Error("Snapshot unavailable");
      }
      render(await response.json());
      message.textContent = "Display updated from server cache";
    } catch (_) {
      invalidate();
      message.textContent = stopped ? "Session or permission changed; reload after signing in" :
        "Display refresh failed; values are unknown. Retrying shortly.";
      nextDelay = 30000;
    } finally {
      clearTimeout(deadline);
      pending = false;
      button.disabled = stopped;
      schedule(nextDelay);
    }
  }

  button.addEventListener("click", refresh);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) clearTimeout(timer); else refresh();
  });
  schedule(Number(root.dataset.refreshMs) || 10000);
})();
