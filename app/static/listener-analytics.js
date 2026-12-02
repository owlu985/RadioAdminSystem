(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const period = byId("period");
  if (period) {
    function syncDates() {
      const range = period.value === "range";
      byId("end-label").hidden = !range;
      byId("end-label").querySelector("input").required = range;
      byId("date-label").textContent = range ? "Start date" : "Report date";
    }
    period.addEventListener("change", syncDates);
    syncDates();
  }

  const panel = byId("live-panel");
  if (panel) {
    let pending;
    const table = byId("live-table");
    const status = byId("live-status");
    const exclude = byId("live-exclude");
    async function update() {
      if (pending) pending.abort();
      const request = new AbortController();
      pending = request;
      try {
        const url = new URL(panel.dataset.url, location.href);
        if (exclude.checked) url.searchParams.set("crawlers", "exclude");
        const response = await fetch(url, {signal: request.signal, cache: "no-store"});
        if (!response.ok) throw Error("Live data unavailable");
        const data = await response.json();
        if (request !== pending) return;
        const checked = new Date(data.checked).toLocaleTimeString("en-US", {timeZone: panel.dataset.zone});
        let message = data.count == null ? "" : data.count + (data.count === 1 ? " connection. " : " connections. ");
        if (!data.available) message += "Icecast is unavailable. ";
        else if (data.rows === null) message += "Icecast supplied a total only. Connection details and crawler filtering are unavailable. ";
        status.textContent = message + "Checked at " + checked + ".";
        table.hidden = !data.rows?.length;
        const body = table.tBodies[0];
        body.replaceChildren();
        for (const row of data.rows || []) {
          const tr = body.insertRow();
          const duration = row.seconds == null ? "Unknown" : Math.floor(row.seconds / 60) + "m " + row.seconds % 60 + "s";
          for (const label of [row.client, row.network, row.country, row.region, duration]) {
            tr.insertCell().textContent = label || "Unknown";
          }
        }
      } catch (error) {
        if (error.name === "AbortError") return;
        table.hidden = true;
        table.tBodies[0].replaceChildren();
        status.textContent = "Live listeners unavailable. Retrying on the next refresh.";
      }
    }
    exclude.addEventListener("change", update);
    update();
    window.setInterval(update, 60000);
  }

  const host = byId("audience-chart");
  if (!host) return;
  const data = JSON.parse(byId("chart-data").textContent);
  const type = byId("chart-type");
  const metric = byId("chart-metric");
  const group = byId("chart-group");
  const readout = byId("chart-readout");
  const colors = ["#176b68", "#a34512"];
  const left = 58, right = 870, top = 14, bottom = 199;
  const width = 900, height = 233;
  const ns = "http://www.w3.org/2000/svg";
  let points, cursor, marker, x, spacing;
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 " + width + " " + height);
  svg.setAttribute("aria-hidden", "true");
  host.append(svg);
  function draw(tag, attributes, label) {
    const node = document.createElementNS(ns, tag);
    for (const [key, val] of Object.entries(attributes)) node.setAttribute(key, val);
    if (label !== undefined) node.textContent = label;
    svg.append(node);
    return node;
  }
  function inspect(i) {
    if (!points.length) return;
    cursor = Math.max(0, Math.min(i, points.length - 1));
    marker.setAttribute("x1", x(cursor));
    marker.setAttribute("x2", x(cursor));
    const labels = points[cursor].map(([label, stats]) => label + " · " + (stats?.[metric.value] ?? "No samples"));
    readout.textContent = labels.join("   /   ");
  }
  function render() {
    if (data.compare.length) {
      points = data.compare.map(([day, now, other, before]) => [[day, now], [other, before]]);
    } else {
      const rows = data.groups[group.value] || [];
      const observed = new Map(rows);
      points = group.value === "Trend" ? data.timeline.map(label => [[label, observed.get(label)]]) : rows.map(row => [row]);
    }
    svg.replaceChildren();
    if (!points.length) {
      readout.textContent = "No samples for this breakdown.";
      return;
    }
    spacing = (right - left) / points.length;
    x = i => left + spacing * (i + 0.5);
    const max = Math.max(1, ...points.map(point => Math.max(...point.map(([, row]) => row?.[metric.value] || 0))));
    const y = v => bottom - (bottom - top) * v / max;
    for (const fraction of [0, 0.5, 1]) {
      const level = max * fraction;
      draw("line", {x1:left, x2:right, y1:y(level), y2:y(level), stroke:"#d5e0e0"});
      draw("text", {x:left - 8, y:y(level) + 4, "text-anchor":"end", "font-size":13}, Number(level.toFixed(2)));
    }
    const series = points[0].length;
    for (let s = 0; s < series; s++) {
      let path = "", continuous = false;
      points.forEach((point, i) => {
        const number = point[s][1]?.[metric.value];
        if (number == null) { continuous = false; return; }
        const cy = y(number), cx = x(i);
        if (type.value === "bar") {
          const w = Math.min(60, spacing * 0.78 / series);
          draw("rect", {x:cx + (s - series / 2) * w, y:cy, width:w, height:Math.max(1, bottom - cy), fill:colors[s]});
        } else {
          path += (continuous ? " L" : " M") + cx + " " + cy;
          continuous = true;
          if (points.length < 70 || (!points[i-1]?.[s][1] && !points[i+1]?.[s][1])) {
            draw("circle", {cx, cy, r:3, fill:colors[s]});
          }
        }
      });
      if (path) draw("path", {d:path, stroke:colors[s], fill:"none", "stroke-width":2.5});
    }
    draw("text", {x:left, y:224, "font-size":13}, points[0][0][0]);
    if (points.length > 1) draw("text", {x:right, y:224, "font-size":13, "text-anchor":"end"}, points.at(-1)[0][0]);
    marker = draw("line", {y1:top, y2:bottom, stroke:"#647a80", "stroke-dasharray":"3 4"});
    inspect(0);
  }
  host.addEventListener("pointermove", event => {
    const rect = svg.getBoundingClientRect();
    inspect(Math.floor(((event.clientX - rect.left) * width / rect.width - left) / spacing));
  });
  host.addEventListener("pointerdown", event => {
    const rect = svg.getBoundingClientRect();
    inspect(Math.floor(((event.clientX - rect.left) * width / rect.width - left) / spacing));
  });
  host.addEventListener("keydown", event => {
    const next = {ArrowLeft:cursor-1, ArrowRight:cursor+1, Home:0, End:points.length-1};
    if (Object.hasOwn(next, event.key)) { event.preventDefault(); inspect(next[event.key]); }
  });
  for (const control of [type, metric, group]) control?.addEventListener("change", render);
  render();
})();
