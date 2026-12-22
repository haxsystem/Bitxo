"use strict";

(() => {
  const state = {
    locale: "es-419",
    messages: {},
    ws: null,
    wsConnected: false,
    reconnectAttempt: 0,
    reconnectTimer: null,
    heartbeatTimer: null,
    robotConnected: false,
    cameraEnabled: false,
    safetyState: "uncalibrated",
    irLightMode: "auto",
    surfaceProfile: null,
    telemetry: null,
    map: null,
    oledCurrent: "neutral",
    oledExpressions: [],
    logs: [],
    mapFramePending: false,
    activeDriveDirection: null,
    driveRenewTimer: null,
  };

  const params = new URLSearchParams(window.location.search);
  const accessToken = params.get("token") || "";

  const dom = {
    robotStatusDot: document.getElementById("robotStatusDot"),
    wsBadge: document.getElementById("wsBadge"),
    robotBadge: document.getElementById("robotBadge"),
    btnToggleRobot: document.getElementById("btnToggleRobot"),
    localeSelect: document.getElementById("localeSelect"),
    degradedBanner: document.getElementById("degradedBanner"),
    safetyBanner: document.getElementById("safetyBanner"),
    cameraImage: document.getElementById("cameraImage"),
    cameraPlaceholder: document.getElementById("cameraPlaceholder"),
    camFps: document.getElementById("camFps"),
    camBrightness: document.getElementById("camBrightness"),
    btnToggleCamera: document.getElementById("btnToggleCamera"),
    mapCanvas: document.getElementById("mapCanvas"),
    activeProfileName: document.getElementById("activeProfileName"),
    profileNameInput: document.getElementById("profileNameInput"),
    btnCalibrate: document.getElementById("btnCalibrate"),
    btnClearMap: document.getElementById("btnClearMap"),
    btnClearEmergency: document.getElementById("btnClearEmergency"),
    safetyStateBadge: document.getElementById("safetyStateBadge"),
    telBattery: document.getElementById("telBattery"),
    batteryBar: document.getElementById("batteryBar"),
    telCliff: document.getElementById("telCliff"),
    telThreshold: document.getElementById("telThreshold"),
    telPose: document.getElementById("telPose"),
    telHeading: document.getElementById("telHeading"),
    telHeadLift: document.getElementById("telHeadLift"),
    headRange: document.getElementById("headRange"),
    headRangeVal: document.getElementById("headRangeVal"),
    liftRange: document.getElementById("liftRange"),
    liftRangeVal: document.getElementById("liftRangeVal"),
    maxSpeedInput: document.getElementById("maxSpeedInput"),
    marginInput: document.getElementById("marginInput"),
    btnSaveLimits: document.getElementById("btnSaveLimits"),
    oledGrid: document.getElementById("oledGrid"),
    btnBlink: document.getElementById("btnBlink"),
    logsList: document.getElementById("logsList"),
  };

  function t(key, vars = {}) {
    const raw = Object.prototype.hasOwnProperty.call(state.messages, key)
      ? state.messages[key]
      : key;
    return raw.replace(/\{(\w+)\}/g, (_match, name) =>
      Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : `{${name}}`
    );
  }

  function formatNumber(value, decimals = 1) {
    const num = Number(value);
    if (!Number.isFinite(num)) {
      return "-";
    }
    const fixed = num.toFixed(decimals);
    const parts = fixed.split(".");
    const intPart = parts[0];
    const decPart = parts[1];
    if (state.locale === "es-419") {
      const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
      return decPart !== undefined ? `${grouped},${decPart}` : grouped;
    }
    const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return decPart !== undefined ? `${grouped}.${decPart}` : grouped;
  }

  function applyTranslations() {
    document.documentElement.lang = state.locale;
    document.title = t("web.title");
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.getAttribute("data-i18n");
      if (key) {
        el.textContent = t(key);
      }
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      const key = el.getAttribute("data-i18n-placeholder");
      if (key) {
        el.setAttribute("placeholder", t(key));
      }
    });
    renderConnectionState();
    renderTelemetry();
    renderOledButtons();
    renderLogs();
  }

  async function loadTranslations(locale) {
    const res = await fetch(`/api/i18n/${encodeURIComponent(locale)}`);
    if (!res.ok) {
      return;
    }
    const data = await res.json();
    state.locale = data.locale;
    state.messages = data.messages || {};
    dom.localeSelect.value = state.locale;
    applyTranslations();
  }

  function showSafetyBanner(message, isDanger = true) {
    if (!message) {
      dom.safetyBanner.classList.add("hidden");
      dom.safetyBanner.textContent = "";
      return;
    }
    dom.safetyBanner.textContent = message;
    dom.safetyBanner.classList.toggle("alert-danger", isDanger);
    dom.safetyBanner.classList.remove("hidden");
  }

  function sendCommand(type, payload = {}) {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    state.ws.send(JSON.stringify({ type, payload }));
    return true;
  }

  function renderConnectionState() {
    dom.wsBadge.textContent = state.wsConnected
      ? t("web.ws.connected")
      : t("web.ws.connecting");
    dom.wsBadge.className = `pill ${state.wsConnected ? "pill-ok" : "pill-warn"}`;
    dom.degradedBanner.classList.toggle("hidden", state.wsConnected);

    dom.robotBadge.textContent = state.robotConnected
      ? t("web.robot.connected")
      : t("web.robot.disconnected");
    dom.robotBadge.className = `pill ${state.robotConnected ? "pill-ok" : "pill-danger"}`;
    dom.robotStatusDot.classList.toggle("online", state.robotConnected);

    dom.btnToggleRobot.textContent = state.robotConnected
      ? t("web.robot.btn_disconnect")
      : t("web.robot.btn_connect");
    dom.btnToggleRobot.disabled = !state.wsConnected;

    document.querySelectorAll(".ws-action").forEach((el) => {
      el.disabled = !state.wsConnected;
    });
    document.querySelectorAll(".robot-action").forEach((el) => {
      el.disabled = !(state.wsConnected && state.robotConnected);
    });
    document.querySelectorAll(".ir-btn").forEach((btn) => {
      btn.disabled = !(state.wsConnected && state.robotConnected);
      btn.classList.toggle("active", btn.dataset.irMode === state.irLightMode);
    });

    if (!state.robotConnected || !state.cameraEnabled) {
      dom.cameraImage.classList.add("hidden");
      dom.cameraPlaceholder.classList.remove("hidden");
    }
    dom.btnToggleCamera.textContent = state.cameraEnabled
      ? t("web.camera.btn_disable")
      : t("web.camera.btn_enable");
  }

  function renderTelemetry() {
    const stateMap = {
      ready: { key: "web.telemetry.state_ready", cls: "pill-ok" },
      emergency: { key: "web.telemetry.state_emergency", cls: "pill-danger" },
      picked_up: { key: "web.telemetry.state_picked_up", cls: "pill-warn" },
      uncalibrated: { key: "web.telemetry.state_uncalibrated", cls: "pill-warn" },
      on_charger: { key: "web.telemetry.state_on_charger", cls: "pill-warn" },
    };
    const meta = stateMap[state.safetyState] || stateMap.uncalibrated;
    dom.safetyStateBadge.textContent = t(meta.key);
    dom.safetyStateBadge.className = `pill ${meta.cls}`;

    dom.activeProfileName.textContent = state.surfaceProfile
      ? `${state.surfaceProfile.name} (${formatNumber(state.surfaceProfile.baseline_ir, 0)})`
      : t("web.map.profile_none");
    dom.telThreshold.textContent = state.surfaceProfile
      ? formatNumber(state.surfaceProfile.cliff_threshold, 1)
      : "-";

    const tel = state.telemetry;
    if (!tel) {
      dom.telBattery.textContent = "-";
      dom.batteryBar.style.width = "0%";
      dom.telCliff.textContent = "-";
      dom.telPose.textContent = "-";
      dom.telHeading.textContent = "-";
      dom.telHeadLift.textContent = "-";
      return;
    }

    dom.telBattery.textContent = tel.battery ? tel.battery.label : "-";
    const pct = tel.battery ? Math.max(0, Math.min(100, tel.battery.percent)) : 0;
    dom.batteryBar.style.width = `${pct}%`;
    dom.batteryBar.style.background =
      pct <= 20 ? "var(--danger)" : pct <= 40 ? "var(--warning)" : "var(--success)";

    const chList = Array.isArray(tel.cliff_channels) && tel.cliff_channels.length
      ? ` [${tel.cliff_channels.map((v) => formatNumber(v, 0)).join(", ")}]`
      : "";
    dom.telCliff.textContent = `${formatNumber(tel.cliff_raw, 1)}${chList}`;
    dom.telPose.textContent = `(${formatNumber(tel.pose.x_mm, 1)}, ${formatNumber(tel.pose.y_mm, 1)}) mm`;
    dom.telHeading.textContent = `${formatNumber(tel.pose.angle_deg, 1)}°`;
    dom.telHeadLift.textContent = `${formatNumber(tel.head_angle_deg, 1)}° / ${formatNumber(tel.lift_height_mm, 0)} mm`;
  }

  function renderMap() {
    const canvas = dom.mapCanvas;
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      return;
    }
    // Ajusta el buffer interno al tamaño real CSS (HiDPI 1:1) para evitar círculos ovalados.
    const rect = canvas.getBoundingClientRect();
    const cssW = Math.max(240, Math.round(rect.width || 520));
    const cssH = Math.max(160, Math.round(rect.height || 290));
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const targetW = Math.round(cssW * dpr);
    const targetH = Math.round(cssH * dpr);
    if (canvas.width !== targetW || canvas.height !== targetH) {
      canvas.width = targetW;
      canvas.height = targetH;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const w = cssW;
    const h = cssH;
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#060911";
    ctx.fillRect(0, 0, w, h);

    const mapData = state.map;
    const pose = state.telemetry ? state.telemetry.pose : { x_mm: 0, y_mm: 0, angle_rad: 0 };
    const cellSize = mapData ? Number(mapData.cell_size_mm || 25) : 25;
    const marginMm = mapData ? Number(mapData.cliff_margin_mm || 70) : 70;
    const cells = mapData && Array.isArray(mapData.cells) ? mapData.cells : [];

    // Calcula rango visible centrado alrededor de la trayectoria y del robot.
    let minX = pose.x_mm - 240;
    let maxX = pose.x_mm + 240;
    let minY = pose.y_mm - 160;
    let maxY = pose.y_mm + 160;
    cells.forEach((cell) => {
      const cx = (cell.gx + 0.5) * cellSize;
      const cy = (cell.gy + 0.5) * cellSize;
      minX = Math.min(minX, cx - marginMm - 30);
      maxX = Math.max(maxX, cx + marginMm + 30);
      minY = Math.min(minY, cy - marginMm - 30);
      maxY = Math.max(maxY, cy + marginMm + 30);
    });

    const spanX = Math.max(200, maxX - minX);
    const spanY = Math.max(150, maxY - minY);
    const scale = Math.min((w - 24) / spanX, (h - 24) / spanY);
    const offsetX = w / 2 - ((minX + maxX) / 2) * scale;
    const offsetY = h / 2 + ((minY + maxY) / 2) * scale;

    const toCanvasX = (xMm) => offsetX + xMm * scale;
    const toCanvasY = (yMm) => offsetY - yMm * scale;

    // Ejes de referencia ligeros.
    ctx.strokeStyle = "rgba(147, 166, 200, 0.14)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, toCanvasY(0));
    ctx.lineTo(w, toCanvasY(0));
    ctx.moveTo(toCanvasX(0), 0);
    ctx.lineTo(toCanvasX(0), h);
    ctx.stroke();

    const pxSize = Math.max(4, cellSize * scale);
    cells.forEach((cell) => {
      const x = toCanvasX(cell.gx * cellSize);
      const y = toCanvasY((cell.gy + 1) * cellSize);
      if (cell.state === "safe") {
        ctx.fillStyle = "rgba(34, 197, 94, 0.42)";
      } else if (cell.state === "cliff") {
        ctx.fillStyle = "rgba(239, 68, 68, 0.85)";
      } else {
        ctx.fillStyle = "rgba(245, 158, 11, 0.78)";
      }
      ctx.fillRect(x, y, pxSize, pxSize);

      if (cell.state === "cliff") {
        const cx = toCanvasX((cell.gx + 0.5) * cellSize);
        const cy = toCanvasY((cell.gy + 0.5) * cellSize);
        ctx.save();
        ctx.strokeStyle = "rgba(251, 113, 133, 0.55)";
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.arc(cx, cy, marginMm * scale, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }
    });

    // Dibuja a Cozmo con flecha de orientación.
    const rx = toCanvasX(pose.x_mm);
    const ry = toCanvasY(pose.y_mm);
    const ang = Number(pose.angle_rad || 0);
    ctx.save();
    ctx.translate(rx, ry);
    ctx.rotate(-ang);
    ctx.fillStyle = "#60a5fa";
    ctx.strokeStyle = "#e6eefc";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(11, 0);
    ctx.lineTo(-8, -7);
    ctx.lineTo(-5, 0);
    ctx.lineTo(-8, 7);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();
    ctx.restore();
  }

  function scheduleMapRender() {
    if (state.mapFramePending) {
      return;
    }
    state.mapFramePending = true;
    window.requestAnimationFrame(() => {
      state.mapFramePending = false;
      renderMap();
    });
  }

  function updateActiveOledButton() {
    dom.oledGrid.querySelectorAll(".oled-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.exprName === state.oledCurrent);
    });
  }

  function renderOledButtons() {
    dom.oledGrid.innerHTML = "";
    state.oledExpressions.forEach((expr) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.exprName = expr.name;
      btn.className = `btn oled-btn robot-action${expr.name === state.oledCurrent ? " active" : ""}`;
      btn.disabled = !(state.wsConnected && state.robotConnected);

      const title = document.createElement("span");
      title.className = "oled-btn-name";
      title.textContent = expr.name;

      const desc = document.createElement("span");
      desc.className = "oled-btn-desc";
      desc.textContent = expr.description;

      btn.appendChild(title);
      btn.appendChild(desc);
      btn.addEventListener("click", () => {
        state.oledCurrent = expr.name;
        updateActiveOledButton();
        sendCommand("set_expression", { name: expr.name });
      });
      dom.oledGrid.appendChild(btn);
    });
  }

  function renderLogs() {
    dom.logsList.innerHTML = "";
    if (!state.logs.length) {
      const li = document.createElement("li");
      li.className = "log-item";
      li.textContent = t("web.logs.empty");
      dom.logsList.appendChild(li);
      return;
    }
    state.logs.slice(0, 25).forEach((entry) => {
      const li = document.createElement("li");
      li.className = "log-item";

      const summary = document.createElement("span");
      summary.textContent = entry.summary || entry.event_type;

      const meta = document.createElement("span");
      meta.className = "log-meta";
      meta.textContent = `${entry.event_type} · ${entry.created_at || ""}`;

      li.appendChild(summary);
      li.appendChild(meta);
      dom.logsList.appendChild(li);
    });
  }

  function applySnapshot(snap) {
    if (!snap) {
      return;
    }
    state.robotConnected = Boolean(snap.robot_connected);
    state.cameraEnabled = Boolean(snap.camera_enabled);
    state.safetyState = snap.safety_state || "uncalibrated";
    state.irLightMode = snap.ir_light_mode || "auto";
    state.surfaceProfile = snap.surface_profile || null;
    state.telemetry = snap.telemetry || null;
    state.map = snap.map || null;
    if (snap.oled) {
      state.oledCurrent = snap.oled.current || "neutral";
      state.oledExpressions = Array.isArray(snap.oled.expressions) ? snap.oled.expressions : [];
    }
    if (snap.settings) {
      if (snap.settings["safety.max_drive_speed_mmps"] !== undefined) {
        dom.maxSpeedInput.value = String(snap.settings["safety.max_drive_speed_mmps"]);
      }
      if (snap.settings["safety.cliff_margin_mm"] !== undefined) {
        dom.marginInput.value = String(snap.settings["safety.cliff_margin_mm"]);
      }
    }
    if (Array.isArray(snap.logs)) {
      state.logs = snap.logs;
    }
    if (state.surfaceProfile && state.surfaceProfile.name) {
      dom.profileNameInput.value = state.surfaceProfile.name;
    }
    if (state.safetyState !== "emergency") {
      showSafetyBanner("");
    }
    renderConnectionState();
    renderTelemetry();
    renderMap();
    renderOledButtons();
    renderLogs();
  }

  function handleWsMessage(envelope) {
    if (!envelope || typeof envelope !== "object") {
      return;
    }
    const { type, payload } = envelope;
    if (type === "state_snapshot") {
      applySnapshot(payload);
    } else if (type === "telemetry_update") {
      state.robotConnected = Boolean(payload.robot_connected);
      state.safetyState = payload.safety_state || state.safetyState;
      state.irLightMode = payload.ir_light_mode || state.irLightMode;
      state.telemetry = payload.telemetry || state.telemetry;
      renderConnectionState();
      renderTelemetry();
      scheduleMapRender();
    } else if (type === "camera_frame") {
      if (payload && payload.jpeg_base64) {
        dom.cameraImage.src = `data:image/jpeg;base64,${payload.jpeg_base64}`;
        dom.cameraImage.classList.remove("hidden");
        dom.cameraPlaceholder.classList.add("hidden");
        dom.camFps.textContent = formatNumber(payload.fps || 0, 1);
        dom.camBrightness.textContent = formatNumber(payload.brightness || 0, 0);
      }
    } else if (type === "map_update") {
      state.map = payload;
      scheduleMapRender();
    } else if (type === "oled_update") {
      state.oledCurrent = payload.current || state.oledCurrent;
      updateActiveOledButton();
    } else if (type === "safety_alert") {
      if (payload.safety_state) {
        state.safetyState = payload.safety_state;
      }
      if (payload.oled_current) {
        state.oledCurrent = payload.oled_current;
      }
      showSafetyBanner(payload.message || "", true);
      renderTelemetry();
      updateActiveOledButton();
    } else if (type === "log_entry") {
      state.logs.unshift(payload);
      state.logs = state.logs.slice(0, 25);
      renderLogs();
    } else if (type === "error") {
      showSafetyBanner(payload.message || payload.code || "Error", true);
    }
  }

  function scheduleReconnect() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
    }
    const baseSec = Math.min(15, Math.pow(2, state.reconnectAttempt));
    const jitter = Math.random() * 0.5;
    const waitSec = Number((baseSec + jitter).toFixed(1));
    state.reconnectAttempt += 1;
    dom.wsBadge.textContent = t("web.ws.reconnecting", { seconds: formatNumber(waitSec, 1) });
    dom.wsBadge.className = "pill pill-danger";
    state.reconnectTimer = setTimeout(connectWebSocket, Math.round(waitSec * 1000));
  }

  function startHeartbeat() {
    if (state.heartbeatTimer) {
      clearInterval(state.heartbeatTimer);
    }
    state.heartbeatTimer = setInterval(() => {
      sendCommand("ping", { client_ts: Date.now() });
    }, 10000);
  }

  function connectWebSocket() {
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    const qs = new URLSearchParams({ locale: state.locale });
    if (accessToken) {
      qs.set("token", accessToken);
    }
    const wsUrl = `${proto}://${window.location.host}/ws?${qs.toString()}`;
    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.addEventListener("open", () => {
      state.wsConnected = true;
      state.reconnectAttempt = 0;
      renderConnectionState();
      startHeartbeat();
    });

    ws.addEventListener("message", (event) => {
      try {
        handleWsMessage(JSON.parse(event.data));
      } catch (_err) {
        // Ignora tramas corruptas sin romper la sesión.
      }
    });

    ws.addEventListener("close", () => {
      state.wsConnected = false;
      if (state.heartbeatTimer) {
        clearInterval(state.heartbeatTimer);
      }
      renderConnectionState();
      scheduleReconnect();
    });

    ws.addEventListener("error", () => {
      ws.close();
    });
  }

  function startHoldDrive(direction) {
    if (!direction || direction === "stop") {
      stopHoldDrive();
      return;
    }
    if (state.activeDriveDirection === direction) {
      return;
    }
    showSafetyBanner("");
    state.activeDriveDirection = direction;
    sendCommand("drive_start", { direction });
    if (state.driveRenewTimer) {
      clearInterval(state.driveRenewTimer);
    }
    // Renueva el dead-man lease cada 700 ms (el servidor NO reenvía UDP si la velocidad no cambia).
    state.driveRenewTimer = setInterval(() => {
      if (state.activeDriveDirection) {
        sendCommand("drive_start", { direction: state.activeDriveDirection });
      }
    }, 700);
  }

  function stopHoldDrive() {
    if (state.driveRenewTimer) {
      clearInterval(state.driveRenewTimer);
      state.driveRenewTimer = null;
    }
    const wasDriving = state.activeDriveDirection !== null;
    state.activeDriveDirection = null;
    if (wasDriving) {
      sendCommand("drive_stop");
    }
  }

  function bindEvents() {
    dom.btnToggleRobot.addEventListener("click", () => {
      showSafetyBanner("");
      sendCommand(state.robotConnected ? "robot_disconnect" : "robot_connect");
    });

    dom.localeSelect.addEventListener("change", async () => {
      const nextLocale = dom.localeSelect.value;
      await loadTranslations(nextLocale);
      sendCommand("set_locale", { locale: nextLocale });
    });

    document.querySelectorAll("[data-drive]").forEach((btn) => {
      const dir = btn.dataset.drive;
      if (dir === "stop") {
        btn.addEventListener("click", () => {
          state.activeDriveDirection = "stop";
          stopHoldDrive();
        });
        return;
      }
      btn.addEventListener("pointerdown", (event) => {
        event.preventDefault();
        startHoldDrive(dir);
      });
      btn.addEventListener("pointerup", stopHoldDrive);
      btn.addEventListener("pointerleave", stopHoldDrive);
      btn.addEventListener("pointercancel", stopHoldDrive);
    });

    document.querySelectorAll(".ir-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        sendCommand("set_ir_light", { mode: btn.dataset.irMode });
      });
    });

    dom.btnToggleCamera.addEventListener("click", () => {
      sendCommand("set_camera", { enabled: !state.cameraEnabled });
    });

    dom.headRange.addEventListener("input", () => {
      dom.headRangeVal.textContent = `${dom.headRange.value}°`;
    });
    dom.headRange.addEventListener("change", () => {
      sendCommand("set_head", { angle_deg: Number(dom.headRange.value) });
    });

    dom.liftRange.addEventListener("input", () => {
      dom.liftRangeVal.textContent = `${dom.liftRange.value} mm`;
    });
    dom.liftRange.addEventListener("change", () => {
      sendCommand("set_lift", { height_mm: Number(dom.liftRange.value) });
    });

    dom.btnCalibrate.addEventListener("click", () => {
      showSafetyBanner("");
      sendCommand("calibrate_surface", {
        profile_name: dom.profileNameInput.value.trim() || "mi_escritorio",
        samples: 30,
      });
    });

    dom.btnClearMap.addEventListener("click", () => {
      sendCommand("clear_map");
    });

    dom.btnClearEmergency.addEventListener("click", () => {
      showSafetyBanner("");
      sendCommand("clear_emergency");
    });

    dom.btnBlink.addEventListener("click", () => {
      sendCommand("blink");
    });

    dom.btnSaveLimits.addEventListener("click", () => {
      sendCommand("update_setting", {
        key: "safety.max_drive_speed_mmps",
        value: Number(dom.maxSpeedInput.value),
      });
      sendCommand("update_setting", {
        key: "safety.cliff_margin_mm",
        value: Number(dom.marginInput.value),
      });
    });

    const keyToDir = {
      w: "forward",
      arrowup: "forward",
      s: "backward",
      arrowdown: "backward",
      a: "left",
      arrowleft: "left",
      d: "right",
      arrowright: "right",
    };

    window.addEventListener("keydown", (event) => {
      if (event.repeat) {
        return;
      }
      const tag = event.target && event.target.tagName ? event.target.tagName.toLowerCase() : "";
      if (tag === "input" || tag === "textarea" || tag === "select") {
        return;
      }
      const key = event.key.toLowerCase();
      if (key === " ") {
        event.preventDefault();
        state.activeDriveDirection = "stop";
        stopHoldDrive();
      } else if (Object.prototype.hasOwnProperty.call(keyToDir, key)) {
        event.preventDefault();
        startHoldDrive(keyToDir[key]);
      }
    });

    window.addEventListener("keyup", (event) => {
      const key = event.key.toLowerCase();
      if (Object.prototype.hasOwnProperty.call(keyToDir, key) && state.activeDriveDirection === keyToDir[key]) {
        event.preventDefault();
        stopHoldDrive();
      }
    });

    window.addEventListener("blur", stopHoldDrive);
    window.addEventListener("resize", scheduleMapRender);
  }

  async function init() {
    bindEvents();
    await loadTranslations(state.locale);
    connectWebSocket();
  }

  init();
})();
