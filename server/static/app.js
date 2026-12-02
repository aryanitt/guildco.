(() => {
  const SEEDED_TEST_ADMIN_TOKEN = "admin-test-token";
  const SEEDED_DEVICE_TOKENS = {
    "dev-alpha-1": "dev-alpha-1-test-token",
    "dev-alpha-2": "dev-alpha-2-test-token",
    "dev-beta-1": "dev-beta-1-test-token",
  };

  const state = {
    dashboard: null,
    tenantFilter: "all",
    eventFilter: "all",
    adminToken: sessionStorage.getItem("ota_admin_token") || "",
    adminAuthorized: false,
    rememberedDeviceTokens: JSON.parse(sessionStorage.getItem("ota_device_tokens") || "{}"),
    pendingAdminAction: null,
    autoRefreshTimer: null,
    previewBlobUrl: null,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function shortHash(hex) {
    return hex ? `${hex.slice(0, 12)}…` : "—";
  }

  function formatTime(iso) {
    if (!iso) return "—";
    try {
      const d = new Date(iso);
      return Number.isNaN(d.getTime()) ? iso : d.toISOString().replace("T", " ").slice(0, 19);
    } catch {
      return iso;
    }
  }

  function suggestNextVersion(currentVersion) {
    const parts = String(currentVersion || "1.0.0").split(".").map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) return "1.1.0";
    return `${parts[0]}.${parts[1] + 1}.0`;
  }

  function showBanner(kind, message, showUnlockBtn = false) {
    const el = $("banner");
    const textEl = $("banner-text");
    const btnEl = $("banner-unlock-btn");
    if (!message) {
      el.className = "banner hidden";
      textEl.textContent = "";
      btnEl.classList.add("hidden");
      return;
    }
    el.className = `banner ${kind}`;
    textEl.textContent = message;
    btnEl.classList.toggle("hidden", !showUnlockBtn);
  }

  function setAuthUI(authorized, message) {
    state.adminAuthorized = authorized;
    const pill = $("admin-status-pill");
    if (authorized) {
      pill.className = "pill pill-ok";
      pill.textContent = "Admin Unlocked";
      $("auth-box").classList.remove("highlight");
      if (message) showBanner("ok", message, false);
    } else {
      pill.className = "pill pill-warn";
      pill.textContent = "Read-only";
      if (message) showBanner("warn", message, true);
    }
  }

  async function verifyAdminToken(token, quiet = false) {
    const clean = (token || "").trim();
    if (!clean) {
      state.adminToken = "";
      sessionStorage.removeItem("ota_admin_token");
      setAuthUI(false, quiet ? "" : "Read-only mode active. Unlock with your Admin token to make changes.");
      return false;
    }
    try {
      const resp = await fetch("/api/admin/check", {
        headers: { Authorization: `Bearer ${clean}` },
      });
      if (resp.ok) {
        state.adminToken = clean;
        sessionStorage.setItem("ota_admin_token", clean);
        $("admin-token-input").value = clean;
        setAuthUI(true, quiet ? "" : "Admin token verified.");
        return true;
      }
      const err = await resp.json().catch(() => ({}));
      setAuthUI(false, err.error || "Invalid admin token.", true);
      return false;
    } catch (err) {
      setAuthUI(false, `Could not verify admin token: ${err.message}`);
      return false;
    }
  }

  function requireAdminTokenOrHighlight(pendingAction = null) {
    if (state.adminToken && state.adminAuthorized) return state.adminToken;
    state.pendingAdminAction = pendingAction;
    $("auth-box").classList.add("highlight");
    showBanner("warn", "Admin Bearer token required for this action.", true);
    return null;
  }

  function getKnownDeviceToken(deviceId) {
    return state.rememberedDeviceTokens[deviceId] || SEEDED_DEVICE_TOKENS[deviceId] || "";
  }

  function rememberDeviceToken(deviceId, token) {
    if (!deviceId || !token) return;
    state.rememberedDeviceTokens[deviceId] = token;
    sessionStorage.setItem("ota_device_tokens", JSON.stringify(state.rememberedDeviceTokens));
  }

  function findDevice(deviceId) {
    return (state.dashboard?.devices || []).find((d) => d.device_id === deviceId) || null;
  }

  function syncQuickUpdateDeviceFields(deviceId, overwriteVersion = false) {
    const dev = findDevice(deviceId);
    if (!dev) return;
    $("upd-tenant").value = dev.tenant;
    $("upd-model").value = dev.model;
    const known = getKnownDeviceToken(deviceId);
    if (known) $("upd-credential").value = known;

    if (overwriteVersion || !$("upd-version").value.trim()) {
      const baseVer = dev.next_release ? dev.next_release.version : dev.current_version;
      const suggested = suggestNextVersion(baseVer);
      $("upd-version").value = suggested;
      $("upd-artifact-text").value = `FIRMWARE_IMAGE ${dev.tenant}/${dev.model} v${suggested}`;
    }
  }

  function populateDeviceSelect(selectEl, devices, credEl) {
    const prev = selectEl.value;
    selectEl.innerHTML = devices
      .map(
        (dev) =>
          `<option value="${escapeHtml(dev.device_id)}">${escapeHtml(dev.device_id)} (${escapeHtml(dev.tenant)} / ${escapeHtml(dev.model)} · v${escapeHtml(dev.current_version)})</option>`
      )
      .join("");

    if (prev && devices.some((d) => d.device_id === prev)) {
      selectEl.value = prev;
    } else if (devices.length) {
      selectEl.value = devices[0].device_id;
    }

    if (credEl && !credEl.value.trim()) {
      credEl.value = getKnownDeviceToken(selectEl.value);
    }
  }

  function renderSummary(data) {
    const { server, summary, test_results: tests } = data;
    $("server-addr").textContent = `http://${server.host}:${server.port}`;
    $("health-pill").className = server.status === "ok" ? "pill pill-ok" : "pill pill-err";
    $("health-pill").textContent = server.status === "ok" ? "Healthy" : "Degraded";
    $("connected-count-pill").textContent = `${summary.devices_total} device${summary.devices_total === 1 ? "" : "s"}`;
    $("last-updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;

    $("kpi-health").textContent = server.status === "ok" ? "OK" : "Error";
    $("kpi-db-path").textContent = server.db_path;

    $("kpi-devices").textContent = String(summary.devices_total);
    $("kpi-devices-meta").textContent = `${summary.devices_with_update} update ready · ${summary.devices_up_to_date} up to date`;

    $("kpi-releases").textContent = String(summary.releases_total);
    $("kpi-releases-meta").textContent = `${summary.tenants.length} tenants · ${summary.models.length} models`;

    $("kpi-events").textContent = String(summary.events_total);

    if (tests) {
      $("kpi-tests").textContent = `${tests.passed_count} / ${tests.total}`;
      const label = tests.source === "live_run" ? `Live run (${tests.duration_seconds}s)` : "Baseline (TEST_RESULTS.md)";
      $("kpi-tests-meta").textContent = `${tests.passed ? "PASSED" : "FAILED"} · ${label}`;
    } else {
      $("kpi-tests").textContent = "—";
      $("kpi-tests-meta").textContent = "No test results loaded";
    }
  }

  function renderTenantFilters(devices) {
    const container = $("tenant-filters");
    const counts = {};
    devices.forEach((d) => {
      counts[d.tenant] = (counts[d.tenant] || 0) + 1;
    });
    const tenants = Object.keys(counts).sort();
    const chips = [
      { key: "all", label: `All (${devices.length})` },
      ...tenants.map((t) => ({ key: t, label: `${t} (${counts[t]})` })),
    ];
    if (state.tenantFilter !== "all" && !tenants.includes(state.tenantFilter)) {
      state.tenantFilter = "all";
    }

    container.innerHTML = chips
      .map(
        (c) =>
          `<button type="button" class="chip ${state.tenantFilter === c.key ? "active" : ""}" data-tenant="${escapeHtml(c.key)}">${escapeHtml(c.label)}</button>`
      )
      .join("");

    container.querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.tenantFilter = chip.dataset.tenant;
        if (state.dashboard) renderDevices(state.dashboard.devices || []);
      });
    });
  }

  function renderDevices(devices) {
    renderTenantFilters(devices);
    const tbody = $("devices-tbody");
    const visibleDevices =
      state.tenantFilter === "all"
        ? devices
        : devices.filter((d) => d.tenant === state.tenantFilter);

    populateDeviceSelect($("upd-device-select"), devices, $("upd-credential"));
    populateDeviceSelect($("sim-device-select"), devices, $("sim-credential"));
    syncQuickUpdateDeviceFields($("upd-device-select").value, false);

    if (!visibleDevices.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty">No devices match this filter.</td></tr>';
      return;
    }

    tbody.innerHTML = visibleDevices
      .map((dev) => {
        const wd = dev.local_workdir || {};
        const report = dev.last_report;
        const reportPill = report
          ? `<span class="pill ${report.result === "status_installed" ? "pill-ok" : "pill-err"}">${escapeHtml(report.result)}</span>`
          : '<span class="pill pill-neutral">No status report</span>';

        const wdInstalled = wd.installed_version ? `<code>${escapeHtml(wd.installed_version)}</code>` : "<em>none</em>";
        const wdReported = wd.reported_version ? `<code>${escapeHtml(wd.reported_version)}</code>` : "<em>none</em>";
        const pendingBadge = wd.pending_report ? ' <span class="pill pill-warn">Pending</span>' : "";
        const activeInfo = wd.active_exists
          ? `<div class="small-note mono">active.dat: ${escapeHtml(wd.active_size_bytes)}B · ${escapeHtml(shortHash(wd.active_sha256))}</div>`
          : '<div class="small-note">active.dat not created</div>';

        let nextHtml = '<span class="pill pill-neutral">Up to date (204)</span>';
        let quickActionBtn = "";
        if (dev.next_release) {
          const r = dev.next_release;
          nextHtml = `<span class="pill pill-info">Offer v${escapeHtml(r.version)} (${escapeHtml(r.rollout_percentage)}%)</span>
            <div class="small-note mono">${escapeHtml(r.size_bytes)}B · ${escapeHtml(shortHash(r.sha256))}</div>`;
          quickActionBtn = `<button type="button" class="btn btn-primary btn-sm row-update-now-btn" data-device-id="${escapeHtml(dev.device_id)}">Update to v${escapeHtml(r.version)}</button>`;
        }
        if (dev.blocked_newer_releases && dev.blocked_newer_releases.length) {
          const blocked = dev.blocked_newer_releases
            .map((b) => `v${escapeHtml(b.version)} (${escapeHtml(b.reason)})`)
            .join(", ");
          nextHtml += `<div class="small-note">Filtered: ${blocked}</div>`;
        }

        return `<tr>
          <td>
            <strong class="mono nowrap">${escapeHtml(dev.device_id)}</strong>
            <div class="small-note">Bucket: <span class="pill pill-neutral">${escapeHtml(dev.rollout_bucket)} / 99</span></div>
          </td>
          <td>
            <div class="mono nowrap">${escapeHtml(dev.tenant)}</div>
            <div class="small-note mono nowrap">${escapeHtml(dev.model)}</div>
          </td>
          <td>
            <div><span class="version-badge mono">v${escapeHtml(dev.current_version)}</span></div>
            <div class="small-note">${reportPill}</div>
          </td>
          <td>
            <div>Installed: ${wdInstalled} · Reported: ${wdReported}${pendingBadge}</div>
            ${activeInfo}
          </td>
          <td>${nextHtml}</td>
          <td>
            <div class="action-stack">
              ${quickActionBtn}
              <button type="button" class="btn btn-secondary btn-sm row-new-version-btn" data-device-id="${escapeHtml(dev.device_id)}">
                New Version
              </button>
              <button type="button" class="btn btn-ghost btn-sm select-sim-btn" data-device-id="${escapeHtml(dev.device_id)}">
                Hooks
              </button>
            </div>
          </td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll(".row-update-now-btn").forEach((btn) => {
      btn.addEventListener("click", () => runDirectUpdateForDevice(btn.dataset.deviceId, btn));
    });

    tbody.querySelectorAll(".row-new-version-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const deviceId = btn.dataset.deviceId;
        $("upd-device-select").value = deviceId;
        document.querySelector('input[name="update_mode"][value="new_version"]').checked = true;
        toggleUpdateModeUI("new_version");
        syncQuickUpdateDeviceFields(deviceId, true);
        $("section-update").scrollIntoView({ behavior: "smooth" });
        $("upd-version").focus();
      });
    });

    tbody.querySelectorAll(".select-sim-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const deviceId = btn.dataset.deviceId;
        $("sim-device-select").value = deviceId;
        const known = getKnownDeviceToken(deviceId);
        if (known) $("sim-credential").value = known;
        $("section-simulator").scrollIntoView({ behavior: "smooth" });
      });
    });
  }

  function renderReleases(releases) {
    const tbody = $("releases-tbody");
    if (!releases.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty">No releases published yet.</td></tr>';
      return;
    }

    tbody.innerHTML = releases
      .map(
        (rel) => `<tr>
          <td>
            <div class="mono nowrap">${escapeHtml(rel.tenant)}</div>
            <div class="small-note mono nowrap">${escapeHtml(rel.model)}</div>
          </td>
          <td><strong class="mono nowrap">v${escapeHtml(rel.version)}</strong></td>
          <td class="nowrap">
            <div class="progress-track"><div class="progress-fill" style="width:${Number(rel.rollout_percentage)}%"></div></div>
            <strong>${escapeHtml(rel.rollout_percentage)}%</strong>
          </td>
          <td>
            <div class="mono">${escapeHtml(shortHash(rel.sha256))}</div>
            <div class="small-note">${escapeHtml(rel.size_bytes)} bytes · ${escapeHtml(formatTime(rel.created_at))}</div>
          </td>
          <td>
            <div>${escapeHtml(rel.eligible_devices)} / ${escapeHtml(rel.matching_devices)} eligible</div>
            <div class="small-note">${escapeHtml(rel.installed_devices)} installed</div>
          </td>
          <td>
            <button
              type="button"
              class="btn btn-secondary btn-sm inspect-artifact-btn"
              data-url="${escapeHtml(rel.download_url)}"
              data-label="${escapeHtml(rel.tenant)}/${escapeHtml(rel.model)}/${escapeHtml(rel.version)}"
            >
              Inspect
            </button>
          </td>
        </tr>`
      )
      .join("");

    tbody.querySelectorAll(".inspect-artifact-btn").forEach((btn) => {
      btn.addEventListener("click", () => inspectArtifact(btn.dataset.url, btn.dataset.label));
    });
  }

  function renderEvents(events) {
    const tbody = $("events-tbody");
    const filtered = events.filter((ev) => {
      if (state.eventFilter === "errors") return ev.status >= 400;
      if (state.eventFilter === "updates") {
        return ev.path.startsWith("/device/") || ev.path === "/api/simulate-client";
      }
      if (state.eventFilter === "releases") {
        return ev.path === "/releases" || ev.path.startsWith("/artifacts/");
      }
      return true;
    });

    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty">No matching events yet.</td></tr>';
      return;
    }

    tbody.innerHTML = filtered
      .map((ev) => {
        const statusClass =
          ev.status >= 500 ? "pill-err" : ev.status >= 400 ? "pill-warn" : "pill-ok";
        return `<tr>
          <td class="mono">${escapeHtml(formatTime(ev.created_at))}</td>
          <td class="mono"><strong>${escapeHtml(ev.method)}</strong> ${escapeHtml(ev.path)}</td>
          <td><span class="pill ${statusClass}">${escapeHtml(ev.status)}</span></td>
          <td class="mono">${escapeHtml(ev.result)}</td>
          <td class="mono">${escapeHtml(ev.device_id || "—")}</td>
          <td class="mono">${escapeHtml(ev.release_id || "—")}</td>
          <td class="small-note">${escapeHtml(ev.error || "—")}</td>
        </tr>`;
      })
      .join("");
  }

  function renderTests(tests) {
    const tbody = $("tests-tbody");
    const sourcePill = $("tests-source-pill");
    const subtitle = $("tests-subtitle");
    const rawDetails = $("raw-test-details");

    if (!tests) {
      sourcePill.className = "pill pill-neutral";
      sourcePill.textContent = "Unavailable";
      tbody.innerHTML = '<tr><td colspan="5" class="empty">No test results found. Click "Run Live Test Suite".</td></tr>';
      rawDetails.classList.add("hidden");
      return;
    }

    const isLive = tests.source === "live_run";
    sourcePill.className = tests.passed ? "pill pill-ok" : "pill pill-err";
    sourcePill.textContent = isLive
      ? `Live: ${tests.passed_count}/${tests.total} PASSED (${tests.duration_seconds}s)`
      : `Baseline: ${tests.passed_count}/${tests.total} PASSED`;
    subtitle.textContent = isLive
      ? `Last live run executed at ${formatTime(tests.ran_at)} UTC (exit code ${tests.exit_code}).`
      : "Showing recorded baseline matrix from TEST_RESULTS.md. Click 'Run Live Test Suite' to execute python3 -m unittest live.";

    tbody.innerHTML = tests.cases
      .map((tc) => {
        const pass = tc.status.toUpperCase() === "PASS";
        return `<tr>
          <td class="mono"><strong>${escapeHtml(tc.name)}</strong></td>
          <td class="mono">${escapeHtml(tc.scenario)}</td>
          <td>${escapeHtml(tc.expected)}</td>
          <td>${escapeHtml(tc.actual)}</td>
          <td><span class="pill ${pass ? "pill-ok" : "pill-err"}">${escapeHtml(tc.status)}</span></td>
        </tr>`;
      })
      .join("");

    if (tests.raw_output) {
      $("raw-test-output").textContent = tests.raw_output;
      rawDetails.classList.remove("hidden");
    } else {
      rawDetails.classList.add("hidden");
    }
  }

  function renderSimulationResult(res, publishedRelease = null) {
    const pill = $("sim-outcome-pill");
    const body = $("sim-result-body");
    const ok = Boolean(res.ok);
    pill.className = ok ? "pill pill-ok" : res.exit_code === 2 ? "pill pill-warn" : "pill pill-err";
    pill.textContent = res.error_type ? `${res.error_type}` : res.outcome;

    const wd = res.local_workdir || {};
    const publishSummary = publishedRelease
      ? `<div class="small-note" style="margin-bottom:8px;">
           Published release <code class="mono">${escapeHtml(publishedRelease.tenant)}/${escapeHtml(publishedRelease.model)}/v${escapeHtml(publishedRelease.version)}</code>
           (${escapeHtml(publishedRelease.size_bytes)}B, rollout ${escapeHtml(publishedRelease.rollout_percentage)}%)
         </div>`
      : "";

    body.innerHTML = `
      ${publishSummary}
      <div><strong>${escapeHtml(res.device_id)}</strong> — ${escapeHtml(res.message)}</div>
      <div class="kv-grid">
        <div class="kv-item"><div class="k">Outcome</div><div class="v mono">${escapeHtml(res.outcome)}</div></div>
        <div class="kv-item"><div class="k">Exit Code</div><div class="v mono">${escapeHtml(res.exit_code)}</div></div>
        <div class="kv-item"><div class="k">Version</div><div class="v mono">${escapeHtml(res.version || "—")}</div></div>
        <div class="kv-item"><div class="k">Downloaded</div><div class="v">${res.downloaded ? "Yes" : "No"}</div></div>
        <div class="kv-item"><div class="k">Activated</div><div class="v">${res.activated ? "Yes" : "No"}</div></div>
        <div class="kv-item"><div class="k">Reported</div><div class="v">${res.reported ? "Yes" : "No"}</div></div>
      </div>
      <div class="kv-grid">
        <div class="kv-item"><div class="k">state.json Installed</div><div class="v mono">${escapeHtml(wd.installed_version || "none")}</div></div>
        <div class="kv-item"><div class="k">state.json Reported</div><div class="v mono">${escapeHtml(wd.reported_version || "none")}</div></div>
        <div class="kv-item"><div class="k">active.dat</div><div class="v mono">${wd.active_exists ? `${escapeHtml(wd.active_size_bytes)}B (${escapeHtml(shortHash(wd.active_sha256))})` : "absent"}</div></div>
        <div class="kv-item"><div class="k">staging/ files</div><div class="v mono">${wd.staging_files && wd.staging_files.length ? escapeHtml(wd.staging_files.join(", ")) : "clean (0)"}</div></div>
      </div>
      ${wd.active_preview ? `<div class="small-note mono" style="margin-top:8px;">active.dat preview: ${escapeHtml(wd.active_preview)}</div>` : ""}
    `;
  }

  async function executeSimulation(payload, token, feedbackEl = null, btnEl = null, publishedRelease = null) {
    const prevLabel = btnEl ? btnEl.textContent : "";
    if (btnEl) btnEl.disabled = true;
    if (feedbackEl) {
      feedbackEl.className = "form-feedback";
      feedbackEl.textContent = "Running HTTP update cycle...";
    }

    try {
      const resp = await fetch("/api/simulate-client", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify(payload),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        if (feedbackEl) {
          feedbackEl.className = "form-feedback err";
          feedbackEl.textContent = data.error || `HTTP ${resp.status}`;
        }
        showBanner("err", data.error || `Update failed (HTTP ${resp.status})`);
        return null;
      }
      rememberDeviceToken(payload.device_id, payload.credential);
      if (feedbackEl) {
        feedbackEl.className = data.ok ? "form-feedback ok" : "form-feedback err";
        feedbackEl.textContent = `${data.error_type || data.outcome} (exit ${data.exit_code})`;
      }
      renderSimulationResult(data, publishedRelease);
      await refreshDashboard();
      return data;
    } catch (err) {
      if (feedbackEl) {
        feedbackEl.className = "form-feedback err";
        feedbackEl.textContent = err.message;
      }
      showBanner("err", `Update error: ${err.message}`);
      return null;
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        if (prevLabel) btnEl.textContent = prevLabel;
      }
    }
  }

  async function runDirectUpdateForDevice(deviceId, btnEl) {
    const token = requireAdminTokenOrHighlight(() => runDirectUpdateForDevice(deviceId, btnEl));
    if (!token) return;
    const deviceCredential = getKnownDeviceToken(deviceId);
    if (!deviceCredential) {
      $("upd-device-select").value = deviceId;
      document.querySelector('input[name="update_mode"][value="existing_release"]').checked = true;
      toggleUpdateModeUI("existing_release");
      syncQuickUpdateDeviceFields(deviceId, false);
      $("section-update").scrollIntoView({ behavior: "smooth" });
      $("upd-credential").focus();
      showBanner("info", `Enter the credential for ${deviceId} below to run its update.`);
      return;
    }
    btnEl.textContent = "Updating...";
    const res = await executeSimulation(
      { device_id: deviceId, credential: deviceCredential },
      token,
      null,
      btnEl
    );
    if (res && res.ok) {
      showBanner("ok", `${deviceId}: ${res.message}`);
    } else if (res) {
      showBanner("warn", `${deviceId}: ${res.message}`);
    }
  }

  async function inspectArtifact(downloadUrl, label) {
    const token = requireAdminTokenOrHighlight(() => inspectArtifact(downloadUrl, label));
    if (!token) return;
    try {
      const resp = await fetch(downloadUrl, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        showBanner("err", `Artifact inspect failed (${resp.status}): ${err.error || resp.statusText}`);
        return;
      }
      const buf = await resp.arrayBuffer();
      const bytes = new Uint8Array(buf);
      let text = "";
      try {
        text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
      } catch {
        const hex = Array.from(bytes.slice(0, 256))
          .map((b) => b.toString(16).padStart(2, "0"))
          .join(" ");
        text = `[Binary artifact: ${bytes.length} bytes]\nHex preview (first 256B):\n${hex}`;
      }
      $("artifact-preview-title").textContent = `${label} (${bytes.length} bytes)`;
      $("artifact-preview-content").textContent = text;
      if (state.previewBlobUrl) URL.revokeObjectURL(state.previewBlobUrl);
      state.previewBlobUrl = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
      const dlLink = $("artifact-download-link");
      dlLink.href = state.previewBlobUrl;
      dlLink.download = `${label.replaceAll("/", "_")}.bin`;
      dlLink.classList.remove("hidden");
      $("artifact-preview-box").classList.remove("hidden");
      $("artifact-preview-box").scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      showBanner("err", `Artifact inspect error: ${err.message}`);
    }
  }

  async function refreshDashboard() {
    try {
      const resp = await fetch("/api/dashboard");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      state.dashboard = data;
      renderSummary(data);
      renderDevices(data.devices || []);
      renderReleases(data.releases || []);
      renderEvents(data.events || []);
      renderTests(data.test_results);
    } catch (err) {
      $("health-pill").className = "pill pill-err";
      $("health-pill").textContent = "Unreachable";
      showBanner("err", `Failed to load dashboard data: ${err.message}`);
    }
  }

  function arrayBufferToBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    const chunkSize = 0x8000;
    for (let i = 0; i < bytes.length; i += chunkSize) {
      binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
    }
    return btoa(binary);
  }

  function toggleUpdateModeUI(mode) {
    const isNew = mode === "new_version";
    $("upd-new-fields").classList.toggle("hidden", !isNew);
    $("upd-existing-note").classList.toggle("hidden", isNew);
    $("upd-version").required = isNew;
    $("upd-submit-btn").textContent = isNew
      ? "Publish & Update Device"
      : "Pull & Apply Eligible Release";
  }

  function wireEvents() {
    $("refresh-btn").addEventListener("click", refreshDashboard);

    $("connect-admin-btn").addEventListener("click", async () => {
      const ok = await verifyAdminToken($("admin-token-input").value);
      if (ok && state.pendingAdminAction) {
        const fn = state.pendingAdminAction;
        state.pendingAdminAction = null;
        await fn();
      }
    });

    const unlockWithTestToken = async () => {
      $("admin-token-input").value = SEEDED_TEST_ADMIN_TOKEN;
      const ok = await verifyAdminToken(SEEDED_TEST_ADMIN_TOKEN);
      if (ok && state.pendingAdminAction) {
        const fn = state.pendingAdminAction;
        state.pendingAdminAction = null;
        await fn();
      }
    };

    $("fill-admin-token-btn").addEventListener("click", unlockWithTestToken);
    $("banner-unlock-btn").addEventListener("click", unlockWithTestToken);

    $("auto-refresh-toggle").addEventListener("change", (e) => {
      if (e.target.checked) {
        state.autoRefreshTimer = setInterval(refreshDashboard, 5000);
      } else if (state.autoRefreshTimer) {
        clearInterval(state.autoRefreshTimer);
        state.autoRefreshTimer = null;
      }
    });

    $("toggle-register-btn").addEventListener("click", () => {
      $("register-device-form").classList.toggle("hidden");
    });

    $("upd-device-select").addEventListener("change", (e) => {
      syncQuickUpdateDeviceFields(e.target.value, true);
    });

    $("upd-fill-token-btn").addEventListener("click", () => {
      const deviceId = $("upd-device-select").value;
      const known = getKnownDeviceToken(deviceId);
      if (known) {
        $("upd-credential").value = known;
      } else {
        showBanner("info", `No preset token stored for ${deviceId}. Enter the device's token manually.`);
      }
    });

    document.querySelectorAll('input[name="update_mode"]').forEach((radio) => {
      radio.addEventListener("change", () => {
        if (radio.checked) toggleUpdateModeUI(radio.value);
      });
    });

    $("upd-payload-mode").addEventListener("change", (e) => {
      const isFile = e.target.value === "file";
      $("upd-text-wrap").classList.toggle("hidden", isFile);
      $("upd-file-wrap").classList.toggle("hidden", !isFile);
    });

    const rolloutRange = $("upd-rollout-range");
    const rolloutNumber = $("upd-rollout-number");
    const syncRollout = (val) => {
      const clamped = Math.max(0, Math.min(100, Number(val) || 0));
      rolloutRange.value = String(clamped);
      rolloutNumber.value = String(clamped);
      $("upd-rollout-label").textContent = `${clamped}%`;
    };
    rolloutRange.addEventListener("input", () => syncRollout(rolloutRange.value));
    rolloutNumber.addEventListener("input", () => syncRollout(rolloutNumber.value));

    $("sim-device-select").addEventListener("change", (e) => {
      $("sim-credential").value = getKnownDeviceToken(e.target.value);
    });

    $("fill-device-token-btn").addEventListener("click", () => {
      const deviceId = $("sim-device-select").value;
      const known = getKnownDeviceToken(deviceId);
      if (known) {
        $("sim-credential").value = known;
      } else {
        showBanner("info", `No preset token stored for ${deviceId}. Enter the credential used when registering it.`);
      }
    });

    $("close-preview-btn").addEventListener("click", () => {
      $("artifact-preview-box").classList.add("hidden");
      if (state.previewBlobUrl) {
        URL.revokeObjectURL(state.previewBlobUrl);
        state.previewBlobUrl = null;
      }
      $("artifact-download-link").classList.add("hidden");
    });

    $("event-filters").querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        $("event-filters").querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        state.eventFilter = chip.dataset.filter;
        if (state.dashboard) renderEvents(state.dashboard.events || []);
      });
    });

    const submitRegisterDevice = async () => {
      const token = requireAdminTokenOrHighlight(submitRegisterDevice);
      if (!token) return;
      const form = $("register-device-form");
      const fb = $("register-feedback");
      fb.className = "form-feedback";
      fb.textContent = "Registering...";
      const payload = {
        device_id: form.device_id.value.trim(),
        tenant: form.tenant.value.trim(),
        model: form.model.value.trim(),
        current_version: form.current_version.value.trim(),
        credential: form.credential.value.trim(),
      };
      try {
        const resp = await fetch("/api/devices", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${token}`,
          },
          body: JSON.stringify(payload),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          fb.className = "form-feedback err";
          fb.textContent = data.error || `HTTP ${resp.status}`;
          return;
        }
        rememberDeviceToken(payload.device_id, payload.credential);
        fb.className = "form-feedback ok";
        fb.textContent = `Registered ${data.device_id} (bucket ${data.rollout_bucket}/99)`;
        form.device_id.value = "";
        form.credential.value = "";
        await refreshDashboard();
      } catch (err) {
        fb.className = "form-feedback err";
        fb.textContent = err.message;
      }
    };

    $("register-device-form").addEventListener("submit", (e) => {
      e.preventDefault();
      submitRegisterDevice();
    });

    const submitQuickUpdate = async () => {
      const token = requireAdminTokenOrHighlight(submitQuickUpdate);
      if (!token) return;
      const form = $("quick-update-form");
      const btn = $("upd-submit-btn");
      const fb = $("upd-feedback");
      const deviceId = form.device_id.value;
      const deviceCredential = form.credential.value.trim();
      const mode = form.querySelector('input[name="update_mode"]:checked').value;

      if (mode === "existing_release") {
        const res = await executeSimulation(
          { device_id: deviceId, credential: deviceCredential },
          token,
          fb,
          btn
        );
        if (res && res.ok) showBanner("ok", `${deviceId}: ${res.message}`);
        return;
      }

      btn.disabled = true;
      fb.className = "form-feedback";
      fb.textContent = "Publishing release...";

      const releasePayload = {
        tenant: form.tenant.value.trim(),
        model: form.model.value.trim(),
        version: form.version.value.trim(),
        rollout_percentage: Number(form.rollout_percentage.value),
      };

      if ($("upd-payload-mode").value === "file") {
        const file = $("upd-file-input").files[0];
        if (!file) {
          fb.className = "form-feedback err";
          fb.textContent = "Choose a binary artifact file.";
          btn.disabled = false;
          return;
        }
        releasePayload.artifact_b64 = arrayBufferToBase64(await file.arrayBuffer());
      } else {
        releasePayload.artifact_text = form.artifact_text.value;
      }

      try {
        const relResp = await fetch("/releases", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${token}`,
          },
          body: JSON.stringify(releasePayload),
        });
        const relData = await relResp.json().catch(() => ({}));
        if (!relResp.ok) {
          fb.className = "form-feedback err";
          fb.textContent = relData.error || `Publish failed (HTTP ${relResp.status})`;
          btn.disabled = false;
          return;
        }

        const simRes = await executeSimulation(
          { device_id: deviceId, credential: deviceCredential },
          token,
          fb,
          btn,
          relData
        );
        if (simRes && simRes.ok) {
          showBanner("ok", `Published v${relData.version} and updated ${deviceId} -> ${simRes.message}`);
          const nextSuggested = suggestNextVersion(relData.version);
          $("upd-version").value = nextSuggested;
          $("upd-artifact-text").value = `FIRMWARE_IMAGE ${relData.tenant}/${relData.model} v${nextSuggested}`;
        } else if (simRes) {
          showBanner("warn", `Published v${relData.version}, update result: ${simRes.message}`);
        }
      } catch (err) {
        fb.className = "form-feedback err";
        fb.textContent = err.message;
        btn.disabled = false;
      }
    };

    $("quick-update-form").addEventListener("submit", (e) => {
      e.preventDefault();
      submitQuickUpdate();
    });

    const submitSimulator = async () => {
      const token = requireAdminTokenOrHighlight(submitSimulator);
      if (!token) return;
      const form = $("simulate-form");
      const payload = {
        device_id: form.device_id.value,
        credential: form.credential.value.trim(),
        simulate_corrupt: form.simulate_corrupt.checked,
        simulate_truncate: form.simulate_truncate.checked,
        simulate_health_fail: form.simulate_health_fail.checked,
        simulate_interrupt_before_activate: form.simulate_interrupt_before_activate.checked,
        simulate_report_fail: form.simulate_report_fail.checked,
      };
      await executeSimulation(payload, token, $("sim-feedback"), $("run-sim-btn"));
    };

    $("simulate-form").addEventListener("submit", (e) => {
      e.preventDefault();
      submitSimulator();
    });

    const runTestsAction = async () => {
      const token = requireAdminTokenOrHighlight(runTestsAction);
      if (!token) return;
      const btn = $("run-tests-btn");
      btn.disabled = true;
      btn.textContent = "Running tests...";
      showBanner("info", "Executing python3 -m unittest discover -s tests -v on the server...");
      try {
        const resp = await fetch("/api/tests/run", {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          showBanner("err", `Test run failed (${resp.status}): ${data.error || resp.statusText}`);
          return;
        }
        showBanner(
          data.passed ? "ok" : "err",
          `Live test suite finished: ${data.passed_count}/${data.total} passed in ${data.duration_seconds}s.`
        );
        await refreshDashboard();
      } catch (err) {
        showBanner("err", `Test execution error: ${err.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = "Run Live Test Suite";
      }
    };

    $("run-tests-btn").addEventListener("click", runTestsAction);
  }

  async function init() {
    wireEvents();
    if (state.adminToken) {
      $("admin-token-input").value = state.adminToken;
      await verifyAdminToken(state.adminToken, true);
    } else {
      setAuthUI(false, "Read-only mode active. Click 'Use Test Token' in the top bar to publish updates, simulate clients, or run live tests.");
    }
    await refreshDashboard();
    if ($("auto-refresh-toggle").checked) {
      state.autoRefreshTimer = setInterval(refreshDashboard, 5000);
    }
  }

  init();
})();
