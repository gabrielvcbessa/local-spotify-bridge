"""The HTML of the local debug dashboard."""




def debug_dashboard_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Local Spotify Bridge Debug</title>
  <style>
    :root {
      color-scheme: dark;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: #101418;
      color: #e7ecef;
    }
    body {
      margin: 0;
      background: #101418;
    }
    main {
      max-width: 1180px;
      margin: 0 auto;
      padding: 24px;
    }
    header {
      display: flex;
      align-items: end;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 18px;
    }
    h1 {
      font-size: 24px;
      margin: 0 0 4px;
      letter-spacing: 0;
    }
    .muted {
      color: #9da8af;
      font-size: 13px;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }
    .panel {
      border: 1px solid #29333b;
      background: #161d23;
      border-radius: 8px;
      padding: 14px;
    }
    .panel h2 {
      margin: 0 0 10px;
      font-size: 15px;
      letter-spacing: 0;
    }
    .metric {
      font-size: 26px;
      line-height: 1.2;
      font-weight: 650;
    }
    .toolbar {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 12px;
    }
    .tabs {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin: 8px 0 14px;
    }
    .tab {
      border: 1px solid #354652;
      border-radius: 999px;
      padding: 7px 10px;
      color: #b9c5cc;
      background: #111820;
      font-size: 13px;
      font-weight: 650;
      cursor: pointer;
    }
    .tab.active {
      color: #e7ecef;
      border-color: #3f9f8d;
      background: #1f4c45;
    }
    .setup-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
    }
    .setup-pane {
      border: 1px solid #29333b;
      border-radius: 8px;
      padding: 12px;
      background: #111820;
    }
    .setup-pane h3 {
      margin: 0 0 8px;
      font-size: 14px;
    }
    .setup-pane[hidden] {
      display: none;
    }
    button {
      background: #22303a;
      color: #e7ecef;
      border: 1px solid #354652;
      border-radius: 6px;
      padding: 8px 10px;
      cursor: pointer;
    }
    button.active {
      background: #2b6f61;
      border-color: #3f9f8d;
    }
    button.danger {
      background: #4a2630;
      border-color: #7a3d4a;
    }
    button:disabled {
      cursor: not-allowed;
      opacity: 0.5;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      table-layout: fixed;
    }
    th, td {
      border-bottom: 1px solid #29333b;
      padding: 8px;
      text-align: left;
      vertical-align: top;
    }
    th {
      color: #b9c5cc;
      font-weight: 600;
    }
    code {
      color: #d7ecff;
      overflow-wrap: anywhere;
    }
    .table-scroll {
      overflow-x: auto;
    }
    .col-time {
      width: 120px;
    }
    .col-status {
      width: 92px;
    }
    .col-code {
      width: 70px;
    }
    .col-latency {
      width: 90px;
    }
    .col-action {
      width: 94px;
    }
    .ok {
      color: #7fd4a8;
    }
    .warn {
      color: #f3c969;
    }
    .error {
      color: #ff8b8b;
    }
    .clickable {
      cursor: pointer;
    }
    .clickable:hover {
      background: #1d2830;
    }
    .pager {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-top: 10px;
    }
    pre {
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      margin: 0;
      max-height: 260px;
      overflow: auto;
      color: #d7ecff;
      font-size: 12px;
      line-height: 1.45;
    }
    .payload-row {
      display: none;
    }
    .payload-row.open {
      display: table-row;
    }
    .payload-box {
      background: #111820;
      border: 1px solid #29333b;
      border-radius: 6px;
      padding: 10px;
      max-width: 100%;
    }
    .payload-toggle {
      width: 100%;
      padding: 6px 8px;
      font-size: 12px;
    }
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1>Local Spotify Bridge Setup Console</h1>
        <div class="muted" id="updated">Loading...</div>
      </div>
      <button id="refresh">Refresh</button>
    </header>

    <section class="panel" style="margin-bottom: 16px;">
      <h2>Backend Setup</h2>
      <div class="tabs" aria-label="Backend setup tabs">
        <button class="tab active" type="button" data-setup-tab="spotify">Spotify Bridge</button>
        <button class="tab" type="button" data-setup-tab="mqtt">MQTT Knob</button>
        <button class="tab" type="button" data-setup-tab="diagnostics">Diagnostics</button>
      </div>
      <div class="setup-grid">
        <div class="setup-pane" data-setup-pane="spotify">
          <h3>Spotify Web API</h3>
          <div class="metric" id="spotifyConnection">-</div>
          <div class="muted" id="spotifyConnectionDetail"></div>
          <div class="toolbar" style="margin: 10px 0 0;">
            <button id="spotifyPair">Pair</button>
            <button class="danger" id="spotifyDisconnect">Disconnect</button>
          </div>
          <div class="muted" id="spotifyActionStatus"></div>
        </div>
        <div class="setup-pane" data-setup-pane="mqtt" hidden>
          <h3>Target Readiness</h3>
          <div class="metric" id="targetReadiness">-</div>
          <div class="muted" id="targetReadinessDetail"></div>
          <div class="muted" id="targetReadinessMeta"></div>
        </div>
        <div class="setup-pane" data-setup-pane="diagnostics" hidden>
          <h3>Backend Contract</h3>
          <div class="metric" id="backendContract">-</div>
          <div class="muted" id="backendContractDetail"></div>
          <div class="muted" id="backendContractMeta"></div>
          <div class="muted" id="setupDiagnosticsDetail"></div>
        </div>
      </div>
    </section>

    <section class="grid">
      <div class="panel">
        <h2>Polling Mode</h2>
        <div class="metric" id="pollingMode">-</div>
        <div class="muted" id="pollingDetail"></div>
      </div>
      <div class="panel">
        <h2>Consumers</h2>
        <div class="metric" id="consumersActive">-</div>
        <div class="muted" id="consumersDetail"></div>
      </div>
      <div class="panel">
        <h2>Stored Events</h2>
        <div class="metric" id="storedEvents">-</div>
        <div class="muted" id="retention"></div>
      </div>
      <div class="panel">
        <h2>Last MQTT Command</h2>
        <div class="metric" id="lastCommand">-</div>
        <div class="muted" id="lastCommandDetail"></div>
      </div>
    </section>

    <section class="panel" style="margin-top: 16px;">
      <h2>Consumer Decision</h2>
      <div class="metric" id="consumerReason">-</div>
      <div class="muted" id="consumerReasonDetail"></div>
    </section>

    <section class="panel" style="margin-top: 16px;">
      <h2>MQTT Command / Request History</h2>
      <div class="table-scroll">
        <table>
          <thead>
            <tr>
              <th>Kind</th>
              <th>Type</th>
              <th>Request ID</th>
              <th>Status</th>
              <th>Latency</th>
              <th>Result</th>
            </tr>
          </thead>
          <tbody id="mqttHistoryRows"></tbody>
        </table>
      </div>
    </section>

    <section class="panel" style="margin-top: 16px;">
      <h2>Retained MQTT Payloads</h2>
      <div class="table-scroll">
        <table>
          <thead>
            <tr>
              <th>Topic</th>
              <th>Kind</th>
              <th>Bytes</th>
              <th>Status</th>
              <th>Updated</th>
              <th>Preview</th>
            </tr>
          </thead>
          <tbody id="mqttRetainedRows"></tbody>
        </table>
      </div>
    </section>

    <section class="panel">
      <div class="toolbar" id="periods"></div>
      <div class="grid">
        <div>
          <h2>Spotify API Requests</h2>
          <table>
            <thead><tr><th>Type</th><th>Count</th><th>OK</th><th>Errors</th><th>Avg / p50 / p95 ms</th><th>Last</th></tr></thead>
            <tbody id="spotifyRows"></tbody>
          </table>
        </div>
        <div>
          <h2>MQTT Postings</h2>
          <table>
            <thead><tr><th>Topic</th><th>Count</th><th>Published</th><th>Skipped</th><th>Last</th></tr></thead>
            <tbody id="mqttRows"></tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="panel" id="detailPanel" style="display: none; margin-top: 16px;">
      <h2 id="detailTitle">Details</h2>
      <div class="table-scroll">
        <table>
          <thead>
            <tr>
              <th class="col-time">Time</th>
              <th class="col-status">Status</th>
              <th class="col-code">Code</th>
              <th class="col-latency">Latency</th>
              <th>Details</th>
              <th class="col-action">Payload</th>
            </tr>
          </thead>
          <tbody id="detailRows"></tbody>
        </table>
      </div>
      <div class="pager">
        <button id="detailPrev">Previous</button>
        <div class="muted" id="detailPage"></div>
        <button id="detailNext">Next</button>
      </div>
    </section>

    <section class="panel" style="margin-top: 16px;">
      <h2 id="recentTitle">Recent Events</h2>
      <div class="table-scroll">
        <table>
          <thead>
            <tr>
              <th class="col-time">Time</th>
              <th>Kind</th>
              <th>Type</th>
              <th class="col-status">Status</th>
              <th>Details</th>
              <th class="col-action">Payload</th>
            </tr>
          </thead>
          <tbody id="recentRows"></tbody>
        </table>
      </div>
      <div class="pager">
        <button id="recentPrev">Previous</button>
        <div class="muted" id="recentPage"></div>
        <button id="recentNext">Next</button>
      </div>
    </section>
  </main>
  <script>
    let selectedPeriod = "1h";
    let latestPayload = null;
    let recentOffset = 0;
    const recentLimit = 25;
    let detailFilter = null;
    let detailOffset = 0;
    const detailLimit = 25;

    function cell(text, className) {
      const td = document.createElement("td");
      if (className) td.className = className;
      td.textContent = text == null ? "-" : String(text);
      return td;
    }

    function codeCell(text) {
      const td = document.createElement("td");
      const code = document.createElement("code");
      code.textContent = text == null ? "-" : String(text);
      td.appendChild(code);
      return td;
    }

    function yesNo(value) {
      if (value === true) return "yes";
      if (value === false) return "no";
      return "-";
    }

    function commandResultBits(result) {
      const bits = [];
      if (!result) return bits;
      if (result.ignored === true) bits.push("ignored");
      if (result.reason) bits.push("reason " + result.reason);
      if (result.playback_affecting != null) bits.push("playback " + yesNo(result.playback_affecting));
      if (result.state_refresh_ok != null) bits.push("state refresh " + yesNo(result.state_refresh_ok));
      if (result.state_publish_forced === true) bits.push("state forced");
      if (result.queue_status_published != null) bits.push("queue status " + yesNo(result.queue_status_published));
      if (result.device_refresh_ok != null) bits.push("device refresh " + yesNo(result.device_refresh_ok));
      if (result.published_devices === true) bits.push("devices published");
      if (result.idempotent_replay) bits.push("replay");
      if (result.error) bits.push(result.error);
      if (result.state_version != null) bits.push("state " + result.state_version);
      if (result.published_topic) bits.push(result.published_topic);
      if (result.published_version != null) bits.push("v" + result.published_version);
      return bits;
    }

    function renderRows(target, data, kind) {
      target.replaceChildren();
      const entries = Object.entries(data.by_type || {});
      if (!entries.length) {
        const tr = document.createElement("tr");
        const td = cell("No events in this period");
        td.colSpan = kind === "spotify" ? 6 : 5;
        tr.appendChild(td);
        target.appendChild(tr);
        return;
      }
      for (const [name, row] of entries) {
        const tr = document.createElement("tr");
        tr.className = "clickable";
        tr.title = "Open latest events for this type";
        tr.onclick = () => openDetails(kind === "spotify" ? "spotify_api_request" : "mqtt_posting", name);
        tr.appendChild(codeCell(name));
        tr.appendChild(cell(row.count));
        tr.appendChild(cell(row.ok, row.ok ? "ok" : ""));
        if (kind === "spotify") {
          tr.appendChild(cell(row.errors, row.errors ? "error" : ""));
          tr.appendChild(cell([row.avg_latency_ms, row.p50_latency_ms, row.p95_latency_ms].map((ms) => ms == null ? "-" : Math.round(ms)).join(" / ")));
          tr.appendChild(cell(row.last_status_code || row.last_status || "-"));
        } else {
          tr.appendChild(cell(row.skipped, row.skipped ? "warn" : ""));
          tr.appendChild(cell(row.last_status || "-"));
        }
        target.appendChild(tr);
      }
    }

    function render(payload) {
      latestPayload = payload;
      document.getElementById("updated").textContent = "Updated " + new Date(payload.requests.generated_at).toLocaleString();
      const health = payload.health;
      document.getElementById("pollingMode").textContent = health.polling.mode;
      document.getElementById("pollingDetail").textContent =
        "Playback " + health.polling.playback_effective_interval_seconds + "s, background " +
        health.polling.background_effective_interval_seconds + "s, playlists " +
        health.polling.playlist_effective_interval_seconds + "s";
      document.getElementById("consumersActive").textContent = health.polling.active_consumers_detected ? "active" : "idle";
      document.getElementById("consumersDetail").textContent =
        "WS " + health.consumers.websocket_count + ", MQTT " + (health.consumers.mqtt_active ? "active" : "inactive");
      const directSpotify = health.direct_spotify || {};
      const tokenSource = directSpotify.token_source || health.spotify_refresh_token_source || "none";
      const spotifyPaired = directSpotify.paired === true || health.spotify_configured === true;
      document.getElementById("spotifyConnection").textContent = spotifyPaired ? "paired" : "not paired";
      document.getElementById("spotifyConnection").className = "metric " + (spotifyPaired ? "ok" : "warn");
      document.getElementById("spotifyConnectionDetail").textContent =
        "pairing " + (directSpotify.pairing_supported ? "available" : "missing") +
        ", token source " + tokenSource +
        ", credential owner " + (directSpotify.credential_owner || "local_bridge") +
        ", token secret exposed " + yesNo(directSpotify.token_secret_exposed);
      document.getElementById("spotifyDisconnect").disabled = directSpotify.token_present === false || tokenSource === "none";
      const readiness = health.target_readiness || {};
      const risks = Array.isArray(readiness.risks) ? readiness.risks : [];
      const readinessReady = readiness.ready_for_live_control === true;
      const readinessSafe = readiness.safe_for_live_control === true;
      const readinessLabel = readinessReady ? "ready" : (readinessSafe ? "attention" : "blocked");
      document.getElementById("targetReadiness").textContent = readinessLabel;
      document.getElementById("targetReadiness").className =
        "metric " + (readinessReady ? "ok" : (readinessSafe ? "warn" : "error"));
      document.getElementById("targetReadinessDetail").textContent =
        (readiness.resolved_device_id || "no target") + ", risks " + (risks.length ? risks.join(", ") : "none");
      document.getElementById("targetReadinessMeta").textContent =
        "active " + yesNo(readiness.active) + ", volume " + yesNo(readiness.volume_control_supported) +
        ", checked " + (readiness.checked_at || "-");
      const capabilities = health.backend_capabilities || {};
      const protocol = health.mqtt_protocol || {};
      const protocolFeatures = Array.isArray(protocol.features) ? protocol.features : [];
      const library = capabilities.library || {};
      const devices = capabilities.devices || {};
      const art = capabilities.art || {};
      const architecture = capabilities.architecture || {};
      document.getElementById("backendContract").textContent = capabilities.backend || "-";
      document.getElementById("backendContract").className = "metric " + (capabilities.backend ? "ok" : "warn");
      document.getElementById("backendContractDetail").textContent =
        "transport " + (capabilities.transport || "-") + ", schema " + (protocol.schema_version || "-") +
        ", role " + (architecture.role || "-");
      document.getElementById("backendContractMeta").textContent =
        "library recent " + yesNo(library.recent_tracks) + ", devices readiness " + yesNo(devices.readiness) +
        ", RGB565 art " + yesNo(art.rgb565) + ", command device refresh " +
        yesNo(protocolFeatures.includes("command_device_refresh_result")) +
        ", on-device direct Spotify " + yesNo(architecture.direct_spotify_on_device);
      const setupLastCommand = ((health.mqtt_commands || {}).last_command || {}).type || "-";
      document.getElementById("setupDiagnosticsDetail").textContent =
        "polling " + health.polling.mode + ", consumers " +
        (health.polling.active_consumers_detected ? "active" : "idle") +
        ", last MQTT command " + setupLastCommand;
      const idle = health.consumer_idle_explanation || {};
      const idleAge = idle.mqtt_last_activity_age_seconds == null ? "no MQTT activity" : Math.round(idle.mqtt_last_activity_age_seconds) + "s ago";
      document.getElementById("consumerReason").textContent = idle.reason || "-";
      document.getElementById("consumerReasonDetail").textContent =
        "WS " + (idle.websocket_count || 0) + ", MQTT " + (idle.mqtt_active ? "active" : "inactive") +
        ", source " + (idle.mqtt_last_activity_source || "-") + ", " + idleAge +
        ", TTL " + (idle.mqtt_ttl_seconds == null ? "-" : Math.round(idle.mqtt_ttl_seconds) + "s");
      document.getElementById("storedEvents").textContent = payload.requests.stored_events;
      document.getElementById("retention").textContent = "Retention " + Math.round(payload.requests.retention_seconds / 3600) + "h";
      const commandStatus = health.mqtt_commands || {};
      const lastCommand = commandStatus.last_command || {};
      const lastResult = commandStatus.last_result || {};
      document.getElementById("lastCommand").textContent = lastCommand.type || "-";
      const resultText = lastResult.ok === true ? "ok" : (lastResult.ok === false ? "failed" : "pending");
      const latency = lastResult.latency_ms == null ? "" : ", " + Math.round(lastResult.latency_ms) + "ms";
      const lastResultBits = commandResultBits(lastResult);
      const lastResultMeta = lastResultBits.length ? ", " + lastResultBits.join(", ") : "";
      document.getElementById("lastCommandDetail").textContent =
        (lastCommand.request_id || "no request id") + " - " + resultText + latency + lastResultMeta;
      const historyRows = document.getElementById("mqttHistoryRows");
      historyRows.replaceChildren();
      const recentRpc = commandStatus.recent || [];
      if (!recentRpc.length) {
        const tr = document.createElement("tr");
        const td = cell("No MQTT commands or requests yet");
        td.colSpan = 6;
        tr.appendChild(td);
        historyRows.appendChild(tr);
      } else {
        for (const item of recentRpc) {
          const tr = document.createElement("tr");
          const status = item.ok === true ? "ok" : (item.ok === false ? "failed" : "pending");
          const resultBits = commandResultBits(item);
          tr.appendChild(cell(item.label || "-"));
          tr.appendChild(cell(item.type || "-"));
          tr.appendChild(codeCell(item.request_id || "-"));
          tr.appendChild(cell(status, item.ok === false ? "error" : (item.idempotent_replay ? "warn" : "ok")));
          tr.appendChild(cell(item.latency_ms == null ? "-" : Math.round(item.latency_ms) + "ms"));
          tr.appendChild(cell(resultBits.join(", ") || "-"));
          historyRows.appendChild(tr);
        }
      }
      const retainedRows = document.getElementById("mqttRetainedRows");
      retainedRows.replaceChildren();
      const retained = health.mqtt_retained || [];
      if (!retained.length) {
        const tr = document.createElement("tr");
        const td = cell("No retained MQTT payloads published in this process yet");
        td.colSpan = 6;
        tr.appendChild(td);
        retainedRows.appendChild(tr);
      } else {
        for (const item of retained) {
          const tr = document.createElement("tr");
          const status = item.published ? "published" : "duplicate";
          tr.appendChild(codeCell(item.topic_key || item.topic || "-"));
          tr.appendChild(cell(item.payload_kind || "-"));
          tr.appendChild(cell(item.payload_bytes == null ? "-" : item.payload_bytes));
          tr.appendChild(cell(status, item.published ? "ok" : "warn"));
          tr.appendChild(cell(item.updated_at ? new Date(item.updated_at).toLocaleTimeString() : "-"));
          tr.appendChild(codeCell(item.preview || item.fingerprint || "-"));
          retainedRows.appendChild(tr);
        }
      }

      const periods = document.getElementById("periods");
      periods.replaceChildren();
      for (const label of Object.keys(payload.requests.periods)) {
        const button = document.createElement("button");
        button.textContent = label;
        button.className = label === selectedPeriod ? "active" : "";
        button.onclick = () => {
          selectedPeriod = label;
          recentOffset = 0;
          detailOffset = 0;
          render(latestPayload);
          loadRecent();
          if (detailFilter) loadDetails();
        };
        periods.appendChild(button);
      }

      const period = payload.requests.periods[selectedPeriod] || payload.requests.periods["1h"];
      renderRows(document.getElementById("spotifyRows"), period.spotify_api_requests, "spotify");
      renderRows(document.getElementById("mqttRows"), period.mqtt_postings, "mqtt");

      loadRecent();
    }

    function eventDetails(event) {
      const details = [];
      if (event.status_code) details.push("status " + event.status_code);
      if (event.latency_ms) details.push(Math.round(event.latency_ms) + "ms");
      if (event.payload_bytes) details.push(event.payload_bytes + " bytes");
      if (event.wait_seconds) details.push("wait " + event.wait_seconds + "s");
      if (event.retry_after) details.push("retry-after " + event.retry_after);
      if (event.error) details.push(event.error);
      return details.join(", ");
    }

    function payloadButtonCell(event, payloadRow) {
      const td = document.createElement("td");
      const button = document.createElement("button");
      button.className = "payload-toggle";
      button.textContent = event.detail ? "View" : "Empty";
      button.disabled = !event.detail;
      button.onclick = () => {
        payloadRow.classList.toggle("open");
        button.textContent = payloadRow.classList.contains("open") ? "Hide" : "View";
      };
      td.appendChild(button);
      return td;
    }

    function appendPayloadRows(target, event, metadataCells, columnCount) {
      const row = document.createElement("tr");
      const payloadRow = document.createElement("tr");
      payloadRow.className = "payload-row";
      for (const node of metadataCells) row.appendChild(node);
      row.appendChild(payloadButtonCell(event, payloadRow));

      const payloadCell = document.createElement("td");
      payloadCell.colSpan = columnCount;
      const box = document.createElement("div");
      box.className = "payload-box";
      const pre = document.createElement("pre");
      pre.textContent = event.detail || "";
      box.appendChild(pre);
      payloadCell.appendChild(box);
      payloadRow.appendChild(payloadCell);
      target.appendChild(row);
      target.appendChild(payloadRow);
    }

    async function fetchEvents({kind = null, requestType = null, offset = 0, limit = 25} = {}) {
      const params = new URLSearchParams({period: selectedPeriod, offset, limit});
      if (kind) params.set("kind", kind);
      if (requestType) params.set("request_type", requestType);
      const response = await fetch("/v1/debug/events?" + params.toString());
      return await response.json();
    }

    async function loadRecent() {
      const payload = await fetchEvents({offset: recentOffset, limit: recentLimit});
      document.getElementById("recentTitle").textContent = "Recent Events (" + selectedPeriod + ")";
      const recent = document.getElementById("recentRows");
      recent.replaceChildren();
      for (const event of payload.items) {
        appendPayloadRows(recent, event, [
          cell(new Date(event.at).toLocaleTimeString()),
          cell(event.kind),
          codeCell(event.request_type),
          cell(event.status, event.status === "error" ? "error" : event.status === "skipped" ? "warn" : "ok"),
          cell(eventDetails(event))
        ], 6);
      }
      document.getElementById("recentPage").textContent = payload.total
        ? (recentOffset + 1) + "-" + Math.min(recentOffset + recentLimit, payload.total) + " of " + payload.total
        : "0 of 0";
      document.getElementById("recentPrev").disabled = recentOffset === 0;
      document.getElementById("recentNext").disabled = payload.next_offset == null;
    }

    async function openDetails(kind, requestType) {
      detailFilter = {kind, requestType};
      detailOffset = 0;
      await loadDetails();
    }

    async function loadDetails() {
      if (!detailFilter) return;
      const payload = await fetchEvents({
        kind: detailFilter.kind,
        requestType: detailFilter.requestType,
        offset: detailOffset,
        limit: detailLimit
      });
      document.getElementById("detailPanel").style.display = "block";
      document.getElementById("detailTitle").textContent =
        detailFilter.kind + " / " + detailFilter.requestType + " (" + selectedPeriod + ")";
      const rows = document.getElementById("detailRows");
      rows.replaceChildren();
      for (const event of payload.items) {
        appendPayloadRows(rows, event, [
          cell(new Date(event.at).toLocaleString()),
          cell(event.status, event.status === "error" ? "error" : event.status === "skipped" ? "warn" : "ok"),
          cell(event.status_code || "-"),
          cell(event.latency_ms ? Math.round(event.latency_ms) + "ms" : "-"),
          cell(eventDetails(event))
        ], 6);
      }
      document.getElementById("detailPage").textContent = payload.total
        ? (detailOffset + 1) + "-" + Math.min(detailOffset + detailLimit, payload.total) + " of " + payload.total
        : "0 of 0";
      document.getElementById("detailPrev").disabled = detailOffset === 0;
      document.getElementById("detailNext").disabled = payload.next_offset == null;
    }

    async function refresh() {
      const response = await fetch("/v1/debug/status?limit=100");
      if (response.status === 401) {
        location.reload();
        return;
      }
      render(await response.json());
    }

    async function startSpotifyPairing() {
      const status = document.getElementById("spotifyActionStatus");
      status.textContent = "Requesting Spotify authorization URL...";
      const response = await fetch("/v1/auth/login");
      const payload = await response.json();
      if (!response.ok) {
        status.textContent = payload.detail || "Spotify pairing is not configured.";
        return;
      }
      status.textContent = "Opening Spotify authorization...";
      window.open(payload.authorize_url, "_blank", "noopener");
    }

    async function disconnectSpotify() {
      const status = document.getElementById("spotifyActionStatus");
      status.textContent = "Disconnecting Spotify...";
      const response = await fetch("/v1/auth/token", {method: "DELETE"});
      const payload = await response.json();
      status.textContent = payload.message || (response.ok ? "Spotify disconnected." : "Disconnect failed.");
      await refresh();
    }

    function setSetupTab(tabName) {
      for (const tab of document.querySelectorAll("[data-setup-tab]")) {
        tab.classList.toggle("active", tab.dataset.setupTab === tabName);
      }
      for (const pane of document.querySelectorAll("[data-setup-pane]")) {
        pane.hidden = pane.dataset.setupPane !== tabName;
      }
    }

    document.getElementById("refresh").onclick = refresh;
    document.getElementById("spotifyPair").onclick = startSpotifyPairing;
    document.getElementById("spotifyDisconnect").onclick = disconnectSpotify;
    for (const tab of document.querySelectorAll("[data-setup-tab]")) {
      tab.onclick = () => setSetupTab(tab.dataset.setupTab);
    }
    document.getElementById("recentPrev").onclick = () => {
      recentOffset = Math.max(0, recentOffset - recentLimit);
      loadRecent();
    };
    document.getElementById("recentNext").onclick = () => {
      recentOffset += recentLimit;
      loadRecent();
    };
    document.getElementById("detailPrev").onclick = () => {
      detailOffset = Math.max(0, detailOffset - detailLimit);
      loadDetails();
    };
    document.getElementById("detailNext").onclick = () => {
      detailOffset += detailLimit;
      loadDetails();
    };
    refresh();
    setInterval(refresh, 10000);
  </script>
</body>
</html>"""
