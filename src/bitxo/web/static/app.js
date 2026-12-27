"use strict";

(() => {
  const state = {
    locale: "es-419",
    messages: {},
    authenticated: false,
    needsSetup: false,
    user: null,
    permissions: new Set(),
    ws: null,
    wsConnected: false,
    reconnectAttempt: 0,
    reconnectTimer: null,
    heartbeatTimer: null,
    robotConnected: false,
    wifiLink: null,
    cameraEnabled: false,
    safetyState: "uncalibrated",
    irLightMode: "auto",
    irLightOn: false,
    surfaceProfile: null,
    telemetry: null,
    map: null,
    oledCurrent: "neutral",
    oledExpressions: [],
    audio: { mode: "all", volume: 65, piper_available: false, sfx: [] },
    lights: { current: "idle_blue", hex: "#2382ff", pulsing: false, presets: [] },
    autonomy: null,
    logs: [],
    mapFramePending: false,
    activeDriveDirection: null,
    driveRenewTimer: null,
  };

  const params = new URLSearchParams(window.location.search);
  const accessToken = params.get("token") || "";

  const dom = {
    authGate: document.getElementById("authGate"),
    authTitle: document.getElementById("authTitle"),
    authSubtitle: document.getElementById("authSubtitle"),
    authLocaleSelect: document.getElementById("authLocaleSelect"),
    authErrorBanner: document.getElementById("authErrorBanner"),
    authUsername: document.getElementById("authUsername"),
    authDisplayNameGroup: document.getElementById("authDisplayNameGroup"),
    authDisplayName: document.getElementById("authDisplayName"),
    authPassword: document.getElementById("authPassword"),
    authConfirmGroup: document.getElementById("authConfirmGroup"),
    authPasswordConfirm: document.getElementById("authPasswordConfirm"),
    btnAuthSubmit: document.getElementById("btnAuthSubmit"),
    mainShell: document.getElementById("mainShell"),
    userBadge: document.getElementById("userBadge"),
    btnOpenUsers: document.getElementById("btnOpenUsers"),
    btnLogout: document.getElementById("btnLogout"),
    robotStatusDot: document.getElementById("robotStatusDot"),
    wsBadge: document.getElementById("wsBadge"),
    wifiBadge: document.getElementById("wifiBadge"),
    robotBadge: document.getElementById("robotBadge"),
    arbLevelBadge: document.getElementById("arbLevelBadge"),
    btnToggleRobot: document.getElementById("btnToggleRobot"),
    localeSelect: document.getElementById("localeSelect"),
    degradedBanner: document.getElementById("degradedBanner"),
    safetyBanner: document.getElementById("safetyBanner"),
    cameraImage: document.getElementById("cameraImage"),
    cameraPlaceholder: document.getElementById("cameraPlaceholder"),
    irActiveBadge: document.getElementById("irActiveBadge"),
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
    ttsStatusBadge: document.getElementById("ttsStatusBadge"),
    audioVolumeRange: document.getElementById("audioVolumeRange"),
    audioVolumeVal: document.getElementById("audioVolumeVal"),
    sfxGrid: document.getElementById("sfxGrid"),
    ttsTextInput: document.getElementById("ttsTextInput"),
    btnSpeakTts: document.getElementById("btnSpeakTts"),
    currentLightDot: document.getElementById("currentLightDot"),
    currentLightLabel: document.getElementById("currentLightLabel"),
    lightsGrid: document.getElementById("lightsGrid"),
    customLightColor: document.getElementById("customLightColor"),
    customLightPulse: document.getElementById("customLightPulse"),
    btnApplyCustomLight: document.getElementById("btnApplyCustomLight"),
    autonomyCard: document.getElementById("autonomyCard"),
    autonomyLifecycleBadge: document.getElementById("autonomyLifecycleBadge"),
    autonomyCardBadge: document.getElementById("autonomyCardBadge"),
    autonomyMoodValue: document.getElementById("autonomyMoodValue"),
    btnToggleAutonomy: document.getElementById("btnToggleAutonomy"),
    btnReleaseManual: document.getElementById("btnReleaseManual"),
    btnTestNudge: document.getElementById("btnTestNudge"),
    autonomyLeaseHint: document.getElementById("autonomyLeaseHint"),
    manualCooldownInput: document.getElementById("manualCooldownInput"),
    fatigueNudgeInput: document.getElementById("fatigueNudgeInput"),
    autoConnectInput: document.getElementById("autoConnectInput"),
    exploreEnabledInput: document.getElementById("exploreEnabledInput"),
    autoTransitionsInput: document.getElementById("autoTransitionsInput"),
    signalsEnabledInput: document.getElementById("signalsEnabledInput"),
    allowSafeMoveInput: document.getElementById("allowSafeMoveInput"),
    btnSaveAutonomyRules: document.getElementById("btnSaveAutonomyRules"),
    homeoEnergyVal: document.getElementById("homeoEnergyVal"),
    homeoEnergyBar: document.getElementById("homeoEnergyBar"),
    homeoCuriosityVal: document.getElementById("homeoCuriosityVal"),
    homeoCuriosityBar: document.getElementById("homeoCuriosityBar"),
    homeoBoredomVal: document.getElementById("homeoBoredomVal"),
    homeoBoredomBar: document.getElementById("homeoBoredomBar"),
    homeoAffinityVal: document.getElementById("homeoAffinityVal"),
    homeoAffinityBar: document.getElementById("homeoAffinityBar"),
    metricEpisodes: document.getElementById("metricEpisodes"),
    metricHelped: document.getElementById("metricHelped"),
    metricSamples: document.getElementById("metricSamples"),
    percDeskSession: document.getElementById("percDeskSession"),
    percMotion: document.getElementById("percMotion"),
    percLighting: document.getElementById("percLighting"),
    percPresenceBadge: document.getElementById("percPresenceBadge"),
    lastSignalValue: document.getElementById("lastSignalValue"),
    latestEpisodeOutcome: document.getElementById("latestEpisodeOutcome"),
    latestEpisodeSummary: document.getElementById("latestEpisodeSummary"),
    episodeFeedbackRow: document.getElementById("episodeFeedbackRow"),
    episodeFeedbackSaved: document.getElementById("episodeFeedbackSaved"),
    logsList: document.getElementById("logsList"),
    usersModal: document.getElementById("usersModal"),
    usersModalBanner: document.getElementById("usersModalBanner"),
    btnCloseUsers: document.getElementById("btnCloseUsers"),
    btnCloseUsersFooter: document.getElementById("btnCloseUsersFooter"),
    newUsername: document.getElementById("newUsername"),
    newDisplayName: document.getElementById("newDisplayName"),
    newUserPassword: document.getElementById("newUserPassword"),
    newUserRole: document.getElementById("newUserRole"),
    btnAddUser: document.getElementById("btnAddUser"),
    usersList: document.getElementById("usersList"),
    auditList: document.getElementById("auditList"),
  };

  function hasPerm(permission) {
    if (!permission) {
      return true;
    }
    return state.permissions.has(permission);
  }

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

  function setAuthUser(userObj) {
    state.user = userObj || null;
    state.permissions = new Set(
      userObj && Array.isArray(userObj.permissions) ? userObj.permissions : []
    );
    if (state.user) {
      const roles = Array.isArray(state.user.roles) ? state.user.roles.join(", ") : "";
      dom.userBadge.textContent = roles
        ? `${state.user.display_name || state.user.username} (${roles})`
        : state.user.username;
      dom.btnOpenUsers.classList.toggle("hidden", !hasPerm("users:manage"));
    } else {
      dom.userBadge.textContent = "-";
      dom.btnOpenUsers.classList.add("hidden");
    }
  }

  function renderAuthGate() {
    dom.authGate.classList.toggle("hidden", state.authenticated);
    dom.mainShell.classList.toggle("hidden", !state.authenticated);
    if (state.authenticated) {
      return;
    }
    dom.authDisplayNameGroup.classList.toggle("hidden", !state.needsSetup);
    dom.authConfirmGroup.classList.toggle("hidden", !state.needsSetup);
    dom.authTitle.textContent = t(
      state.needsSetup ? "web.auth.setup_title" : "web.auth.login_title"
    );
    dom.authSubtitle.textContent = t(
      state.needsSetup ? "web.auth.setup_subtitle" : "web.auth.login_subtitle"
    );
    dom.btnAuthSubmit.textContent = t(
      state.needsSetup ? "web.auth.btn_create_admin" : "web.auth.btn_login"
    );
  }

  function showAuthError(message) {
    if (!message) {
      dom.authErrorBanner.classList.add("hidden");
      dom.authErrorBanner.textContent = "";
      return;
    }
    dom.authErrorBanner.textContent = message;
    dom.authErrorBanner.classList.remove("hidden");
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
    dom.localeSelect.value = state.locale;
    dom.authLocaleSelect.value = state.locale;
    renderAuthGate();
    renderConnectionState();
    renderTelemetry();
    renderOledButtons();
    renderAudioPanel();
    renderLightsPanel();
    renderAutonomyPanel();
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

  function renderIrIndicator() {
    dom.irActiveBadge.textContent = t(
      state.irLightOn ? "web.camera.ir_state_on" : "web.camera.ir_state_off"
    );
    dom.irActiveBadge.className = `pill ${state.irLightOn ? "pill-ok" : "pill-muted"}`;
  }

  function renderWifiBadge() {
    const wifi = state.wifiLink;
    if (!wifi || wifi.status === "unavailable") {
      dom.wifiBadge.classList.add("hidden");
      return;
    }
    dom.wifiBadge.classList.remove("hidden");
    if (wifi.status === "ready") {
      const sig = wifi.signal_pct !== null && wifi.signal_pct !== undefined
        ? ` · ${wifi.signal_pct}%`
        : "";
      dom.wifiBadge.textContent = t("web.wifi.ready", {
        ipv4: wifi.ipv4 || "172.31.1.x",
        signal: sig,
      });
      dom.wifiBadge.className = "pill pill-ok";
    } else if (wifi.status === "associating") {
      dom.wifiBadge.textContent = t("web.wifi.associating");
      dom.wifiBadge.className = "pill pill-warn";
    } else {
      dom.wifiBadge.textContent = t("web.wifi.disconnected");
      dom.wifiBadge.className = "pill pill-danger";
    }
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
    dom.btnToggleRobot.disabled = !(state.wsConnected && hasPerm("robot:control"));

    document.querySelectorAll(".ws-action").forEach((el) => {
      el.disabled = !(state.wsConnected && hasPerm(el.dataset.perm));
    });
    document.querySelectorAll(".robot-action").forEach((el) => {
      el.disabled = !(state.wsConnected && state.robotConnected && hasPerm(el.dataset.perm));
    });
    document.querySelectorAll(".ir-btn").forEach((btn) => {
      btn.disabled = !(state.wsConnected && state.robotConnected && hasPerm("robot:control"));
      btn.classList.toggle("active", btn.dataset.irMode === state.irLightMode);
    });
    document.querySelectorAll("[data-perm]").forEach((el) => {
      if (!hasPerm(el.dataset.perm)) {
        el.disabled = true;
      }
    });

    if (!state.robotConnected || !state.cameraEnabled) {
      dom.cameraImage.classList.add("hidden");
      dom.cameraPlaceholder.classList.remove("hidden");
    }
    dom.btnToggleCamera.textContent = state.cameraEnabled
      ? t("web.camera.btn_disable")
      : t("web.camera.btn_enable");
    renderIrIndicator();
    renderWifiBadge();
    renderAutonomyPanel();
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

  function renderAudioPanel() {
    const audio = state.audio || { mode: "all", volume: 65, piper_available: false, sfx: [] };
    dom.audioVolumeRange.value = String(audio.volume ?? 65);
    dom.audioVolumeVal.textContent = `${audio.volume ?? 65}%`;
    dom.ttsStatusBadge.textContent = t(
      audio.piper_available ? "web.audio.tts_ready" : "web.audio.tts_missing"
    );
    dom.ttsStatusBadge.className = `pill ${audio.piper_available ? "pill-ok" : "pill-warn"}`;

    document.querySelectorAll(".audio-mode-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.audioMode === audio.mode);
      btn.disabled = !(state.wsConnected && hasPerm("audio:manage"));
    });

    dom.sfxGrid.innerHTML = "";
    (audio.sfx || []).forEach((item) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-secondary btn-sm robot-action";
      btn.dataset.perm = "audio:manage";
      btn.textContent = item.label || item.code;
      btn.disabled = !(state.wsConnected && state.robotConnected && hasPerm("audio:manage"));
      btn.addEventListener("click", () => {
        sendCommand("play_sfx", { effect: item.code });
      });
      dom.sfxGrid.appendChild(btn);
    });
  }

  function renderLightsPanel() {
    const lights = state.lights || { current: "idle_blue", hex: "#2382ff", presets: [] };
    dom.currentLightDot.style.background = lights.hex || "#2382ff";
    const activePreset = (lights.presets || []).find((p) => p.code === lights.current);
    dom.currentLightLabel.textContent = activePreset ? activePreset.label : lights.current;

    dom.lightsGrid.innerHTML = "";
    (lights.presets || []).forEach((preset) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `btn btn-sm light-btn ws-action${preset.code === lights.current ? " active" : ""}`;
      btn.dataset.perm = "lights:manage";
      btn.disabled = !(state.wsConnected && hasPerm("lights:manage"));

      const dot = document.createElement("i");
      dot.className = "color-dot";
      dot.style.background = preset.hex;

      const label = document.createElement("span");
      label.textContent = preset.label || preset.code;

      btn.appendChild(dot);
      btn.appendChild(label);
      btn.addEventListener("click", () => {
        sendCommand("set_backpack_preset", { preset: preset.code });
      });
      dom.lightsGrid.appendChild(btn);
    });
  }

  function renderAutonomyPanel() {
    const auto = state.autonomy;
    if (!auto || !auto.arbitrator) {
      dom.arbLevelBadge.textContent = "-";
      dom.arbLevelBadge.className = "pill pill-muted";
      dom.autonomyCardBadge.textContent = "-";
      dom.autonomyCardBadge.className = "pill pill-muted";
      return;
    }

    const arb = auto.arbitrator;
    const lc = auto.lifecycle || {};
    const homeo = auto.homeostasis || {};
    const perc = auto.perception || {};
    const metrics = auto.metrics || {};

    const lcState = lc.state || "offline";
    if (lcState === "awaiting_signal") {
      dom.autonomyLifecycleBadge.textContent = t("web.autonomy.lifecycle_awaiting_signal", {
        seconds: formatNumber(lc.await_signal_remaining_s || 0, 0),
      });
      dom.autonomyLifecycleBadge.className = "pill pill-info";
    } else if (lcState === "charging") {
      dom.autonomyLifecycleBadge.textContent = t("web.autonomy.lifecycle_charging");
      dom.autonomyLifecycleBadge.className = "pill pill-warn";
    } else if (lcState === "active") {
      const surfTxt = t(
        lc.surface_verified ? "web.autonomy.surface_verified_ok" : "web.autonomy.surface_verified_no"
      );
      dom.autonomyLifecycleBadge.textContent = `${t("web.autonomy.lifecycle_active")} · ${surfTxt}`;
      dom.autonomyLifecycleBadge.className = `pill ${lc.surface_verified ? "pill-ok" : "pill-warn"}`;
    } else {
      dom.autonomyLifecycleBadge.textContent = t("web.autonomy.lifecycle_offline");
      dom.autonomyLifecycleBadge.className = "pill pill-muted";
    }

    if (lc.last_signal && lc.last_signal.signal_code) {
      dom.lastSignalValue.textContent = t(`web.autonomy.signal_${lc.last_signal.signal_code}`);
    } else {
      dom.lastSignalValue.textContent = t("web.autonomy.last_signal_none");
    }

    document.querySelectorAll("[data-routine]").forEach((btn) => {
      btn.disabled = !(state.wsConnected && state.robotConnected && hasPerm("autonomy:manage"));
      btn.classList.toggle("active", lc.active_routine === btn.dataset.routine);
    });

    const levelCode = arb.level_code || "L1";
    const levelLabel = t(`web.autonomy.level_${levelCode}`);
    const levelClsMap = {
      L0: "pill-danger",
      L1: "pill-warn",
      L2: "pill-purple",
      L3: "pill-ok",
    };
    const levelCls = levelClsMap[levelCode] || "pill-info";
    dom.arbLevelBadge.textContent = levelLabel;
    dom.arbLevelBadge.className = `pill ${levelCls}`;
    dom.autonomyCardBadge.textContent = levelLabel;
    dom.autonomyCardBadge.className = `pill ${levelCls}`;

    const moodKey = `web.autonomy.mood_${homeo.mood || "neutral"}`;
    dom.autonomyMoodValue.textContent = t(moodKey);

    document.querySelectorAll(".autonomy-mode-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.autonomyMode === arb.mode);
      btn.disabled = !(state.wsConnected && hasPerm("autonomy:manage"));
    });

    dom.btnToggleAutonomy.textContent = t(
      arb.enabled ? "web.autonomy.btn_pause" : "web.autonomy.btn_resume"
    );
    dom.btnToggleAutonomy.disabled = !(state.wsConnected && hasPerm("autonomy:manage"));
    dom.btnReleaseManual.disabled = !(
      state.wsConnected &&
      hasPerm("autonomy:manage") &&
      Number(arb.manual_lease_remaining_s || 0) > 0
    );
    dom.btnTestNudge.disabled = !(
      state.wsConnected &&
      state.robotConnected &&
      hasPerm("autonomy:manage")
    );

    if (Number(arb.safety_hold_remaining_s || 0) > 0 || levelCode === "L0") {
      dom.autonomyLeaseHint.textContent = t("web.autonomy.safety_hold", {
        seconds: formatNumber(arb.safety_hold_remaining_s || 0, 1),
      });
    } else if (!arb.enabled) {
      dom.autonomyLeaseHint.textContent = t("web.autonomy.paused_hint");
    } else if (arb.mode === "manual_only") {
      dom.autonomyLeaseHint.textContent = t("web.autonomy.manual_only_hint");
    } else if (Number(arb.manual_lease_remaining_s || 0) > 0) {
      dom.autonomyLeaseHint.textContent = t("web.autonomy.lease_active", {
        seconds: formatNumber(arb.manual_lease_remaining_s, 1),
      });
    } else {
      dom.autonomyLeaseHint.textContent = t("web.autonomy.lease_idle");
    }

    const setBar = (valEl, barEl, raw) => {
      const pct = Math.max(0, Math.min(100, Math.round(Number(raw || 0) * 100)));
      valEl.textContent = `${pct}%`;
      barEl.style.width = `${pct}%`;
    };
    setBar(dom.homeoEnergyVal, dom.homeoEnergyBar, homeo.energy);
    setBar(dom.homeoCuriosityVal, dom.homeoCuriosityBar, homeo.curiosity);
    setBar(dom.homeoBoredomVal, dom.homeoBoredomBar, homeo.boredom);
    setBar(dom.homeoAffinityVal, dom.homeoAffinityBar, homeo.affinity);

    dom.metricEpisodes.textContent = formatNumber(metrics.total_episodes || 0, 0);
    dom.metricHelped.textContent = formatNumber(metrics.helped_count || 0, 0);
    dom.metricSamples.textContent = formatNumber(metrics.telemetry_samples_count || 0, 0);

    dom.percDeskSession.textContent = `${formatNumber(perc.desk_session_min || 0, 1)} min`;
    const zoneLabel = t(`web.autonomy.zone_${perc.motion_zone || "none"}`);
    dom.percMotion.textContent = `${formatNumber(perc.motion_score || 0, 1)} · ${zoneLabel}`;
    dom.percLighting.textContent = t(`web.autonomy.lighting_${perc.lighting_level || "normal"}`);
    dom.percPresenceBadge.textContent = t(
      perc.presence_detected ? "web.autonomy.presence_on" : "web.autonomy.presence_off"
    );
    dom.percPresenceBadge.className = `pill ${perc.presence_detected ? "pill-ok" : "pill-muted"}`;

    const ep = auto.latest_episode;
    if (!ep) {
      dom.latestEpisodeOutcome.textContent = "-";
      dom.latestEpisodeOutcome.className = "pill pill-muted";
      dom.latestEpisodeSummary.textContent = t("web.autonomy.no_episodes");
      dom.episodeFeedbackRow.classList.add("hidden");
      dom.episodeFeedbackSaved.classList.add("hidden");
      return;
    }

    const outcomeKey = `web.autonomy.outcome_${ep.outcome || "completed"}`;
    const outcomeCls =
      ep.outcome === "completed"
        ? "pill-ok"
        : ep.outcome === "interrupted_safety"
          ? "pill-danger"
          : "pill-warn";
    dom.latestEpisodeOutcome.textContent = t(outcomeKey);
    dom.latestEpisodeOutcome.className = `pill ${outcomeCls}`;
    dom.latestEpisodeSummary.textContent = ep.summary || ep.behavior_code;

    if (ep.user_feedback) {
      const fbLabel = t(`web.autonomy.fb_${ep.user_feedback}`);
      dom.episodeFeedbackRow.classList.add("hidden");
      dom.episodeFeedbackSaved.textContent = t("web.autonomy.fb_recorded", {
        feedback: fbLabel,
      });
      dom.episodeFeedbackSaved.classList.remove("hidden");
    } else {
      dom.episodeFeedbackSaved.classList.add("hidden");
      dom.episodeFeedbackRow.classList.toggle("hidden", !hasPerm("autonomy:manage"));
      dom.episodeFeedbackRow.dataset.episodeId = String(ep.id);
      dom.episodeFeedbackRow.querySelectorAll("[data-ep-fb]").forEach((btn) => {
        btn.disabled = !(state.wsConnected && hasPerm("autonomy:manage"));
      });
    }
  }

  function renderMap() {
    const canvas = dom.mapCanvas;
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      return;
    }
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
    const marginMm = mapData ? Number(mapData.cliff_margin_mm || 45) : 45;
    const cells = mapData && Array.isArray(mapData.cells) ? mapData.cells : [];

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
      btn.dataset.perm = "robot:control";
      btn.className = `btn oled-btn robot-action${expr.name === state.oledCurrent ? " active" : ""}`;
      btn.disabled = !(state.wsConnected && state.robotConnected && hasPerm("robot:control"));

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
    if (snap.auth) {
      setAuthUser(snap.auth);
    }
    state.robotConnected = Boolean(snap.robot_connected);
    state.wifiLink = snap.wifi_link || null;
    state.cameraEnabled = Boolean(snap.camera_enabled);
    state.safetyState = snap.safety_state || "uncalibrated";
    state.irLightMode = snap.ir_light_mode || "auto";
    state.irLightOn = Boolean(snap.ir_light_on);
    state.surfaceProfile = snap.surface_profile || null;
    state.telemetry = snap.telemetry || null;
    state.map = snap.map || null;
    if (snap.oled) {
      state.oledCurrent = snap.oled.current || "neutral";
      state.oledExpressions = Array.isArray(snap.oled.expressions) ? snap.oled.expressions : [];
    }
    if (snap.audio) {
      state.audio = snap.audio;
    }
    if (snap.lights) {
      state.lights = snap.lights;
    }
    if (snap.autonomy) {
      state.autonomy = snap.autonomy;
    }
    if (snap.settings) {
      if (snap.settings["safety.max_drive_speed_mmps"] !== undefined) {
        dom.maxSpeedInput.value = String(snap.settings["safety.max_drive_speed_mmps"]);
      }
      if (snap.settings["safety.cliff_margin_mm"] !== undefined) {
        dom.marginInput.value = String(snap.settings["safety.cliff_margin_mm"]);
      }
      if (snap.settings["autonomy.manual_override_cooldown_s"] !== undefined) {
        dom.manualCooldownInput.value = String(
          snap.settings["autonomy.manual_override_cooldown_s"]
        );
      }
      if (snap.settings["autonomy.desk_fatigue_nudge_min"] !== undefined) {
        dom.fatigueNudgeInput.value = String(snap.settings["autonomy.desk_fatigue_nudge_min"]);
      }
      if (snap.settings["autonomy.allow_safe_movement"] !== undefined) {
        dom.allowSafeMoveInput.checked = Boolean(snap.settings["autonomy.allow_safe_movement"]);
      }
      if (snap.settings["autonomy.auto_connect_enabled"] !== undefined) {
        dom.autoConnectInput.checked = Boolean(snap.settings["autonomy.auto_connect_enabled"]);
      }
      if (snap.settings["autonomy.explore_enabled"] !== undefined) {
        dom.exploreEnabledInput.checked = Boolean(snap.settings["autonomy.explore_enabled"]);
      }
      if (snap.settings["autonomy.auto_transitions_enabled"] !== undefined) {
        dom.autoTransitionsInput.checked = Boolean(
          snap.settings["autonomy.auto_transitions_enabled"]
        );
      }
      if (snap.settings["signals.enabled"] !== undefined) {
        dom.signalsEnabledInput.checked = Boolean(snap.settings["signals.enabled"]);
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
    renderAudioPanel();
    renderLightsPanel();
    renderAutonomyPanel();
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
      state.irLightOn = Boolean(payload.ir_light_on);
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
        if (payload.ir_light_on !== undefined) {
          state.irLightOn = Boolean(payload.ir_light_on);
          renderIrIndicator();
        }
      }
    } else if (type === "map_update") {
      state.map = payload;
      scheduleMapRender();
    } else if (type === "oled_update") {
      state.oledCurrent = payload.current || state.oledCurrent;
      updateActiveOledButton();
    } else if (type === "audio_update") {
      state.audio = payload;
      renderAudioPanel();
    } else if (type === "lights_update") {
      state.lights = payload;
      renderLightsPanel();
    } else if (type === "wifi_update") {
      state.wifiLink = payload;
      renderWifiBadge();
    } else if (type === "autonomy_update") {
      state.autonomy = payload;
      renderAutonomyPanel();
    } else if (type === "episode_recorded") {
      if (state.autonomy && payload) {
        state.autonomy.latest_episode = payload;
        renderAutonomyPanel();
      }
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

  function stopWebSocket() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    if (state.heartbeatTimer) {
      clearInterval(state.heartbeatTimer);
      state.heartbeatTimer = null;
    }
    if (state.ws) {
      try {
        state.ws.close(1000, "logout");
      } catch (_err) {
        // Ignora error al cerrar.
      }
      state.ws = null;
    }
    state.wsConnected = false;
  }

  function scheduleReconnect() {
    if (!state.authenticated) {
      return;
    }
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
    if (!state.authenticated) {
      return;
    }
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

    ws.addEventListener("close", (evt) => {
      state.wsConnected = false;
      if (state.heartbeatTimer) {
        clearInterval(state.heartbeatTimer);
      }
      // Si el servidor revocó la sesión (4401/4403), volver al formulario de acceso.
      if (evt.code === 4401 || evt.code === 4403) {
        state.authenticated = false;
        setAuthUser(null);
        stopWebSocket();
        renderAuthGate();
        showAuthError(t("web.auth.unauthorized"));
        return;
      }
      renderConnectionState();
      scheduleReconnect();
    });

    ws.addEventListener("error", () => {
      ws.close();
    });
  }

  function startHoldDrive(direction) {
    if (!hasPerm("robot:control")) {
      return;
    }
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

  async function checkAuthStatus() {
    const qs = accessToken ? `?token=${encodeURIComponent(accessToken)}` : "";
    const res = await fetch(`/api/auth/status${qs}`);
    if (!res.ok) {
      return;
    }
    const data = await res.json();
    state.authenticated = Boolean(data.authenticated);
    state.needsSetup = Boolean(data.needs_setup);
    setAuthUser(data.user || null);
    renderAuthGate();
    if (state.authenticated) {
      connectWebSocket();
    }
  }

  async function submitAuthForm() {
    showAuthError("");
    const username = dom.authUsername.value.trim();
    const password = dom.authPassword.value;
    if (state.needsSetup) {
      const confirmPw = dom.authPasswordConfirm.value;
      if (password !== confirmPw) {
        showAuthError(t("web.auth.password_mismatch"));
        return;
      }
    }
    const endpoint = state.needsSetup ? "/api/auth/setup" : "/api/auth/login";
    const payload = state.needsSetup
      ? { username, display_name: dom.authDisplayName.value.trim() || username, password }
      : { username, password };

    const res = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = data.detail || {};
      showAuthError(detail.message || t("web.auth.invalid_credentials"));
      return;
    }
    dom.authPassword.value = "";
    dom.authPasswordConfirm.value = "";
    state.authenticated = true;
    state.needsSetup = false;
    setAuthUser(data.user || null);
    renderAuthGate();
    connectWebSocket();
  }

  async function doLogout() {
    stopHoldDrive();
    stopWebSocket();
    await fetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    state.authenticated = false;
    setAuthUser(null);
    await checkAuthStatus();
  }

  function showUsersBanner(msg, isDanger = false) {
    if (!msg) {
      dom.usersModalBanner.classList.add("hidden");
      dom.usersModalBanner.textContent = "";
      return;
    }
    dom.usersModalBanner.textContent = msg;
    dom.usersModalBanner.classList.toggle("alert-danger", isDanger);
    dom.usersModalBanner.classList.remove("hidden");
  }

  async function loadUsersAndAudit() {
    showUsersBanner("");
    const [uRes, aRes] = await Promise.all([
      fetch("/api/users"),
      hasPerm("audit:view") ? fetch("/api/audit?limit=25") : Promise.resolve(null),
    ]);
    if (uRes.ok) {
      const uData = await uRes.json();
      dom.usersList.innerHTML = "";
      (uData.users || []).forEach((user) => {
        const row = document.createElement("div");
        row.className = "user-row";

        const info = document.createElement("div");
        info.className = "user-row-info";
        const title = document.createElement("strong");
        title.textContent = `${user.username} (${user.display_name})`;
        const meta = document.createElement("span");
        meta.className = "user-row-meta";
        const statusTxt = t(user.is_active ? "common.active" : "common.inactive");
        meta.textContent = `${(user.roles || []).join(", ")} · ${statusTxt}`;
        info.appendChild(title);
        info.appendChild(meta);

        const actions = document.createElement("div");
        actions.className = "action-group";

        const btnToggle = document.createElement("button");
        btnToggle.type = "button";
        btnToggle.className = "btn btn-secondary btn-sm";
        btnToggle.textContent = t(user.is_active ? "web.auth.btn_disable" : "web.auth.btn_enable");
        btnToggle.addEventListener("click", async () => {
          const r = await fetch(`/api/users/${user.id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ is_active: !user.is_active }),
          });
          if (!r.ok) {
            const err = await r.json().catch(() => ({}));
            showUsersBanner((err.detail && err.detail.message) || "Error", true);
            return;
          }
          await loadUsersAndAudit();
        });

        const btnRevoke = document.createElement("button");
        btnRevoke.type = "button";
        btnRevoke.className = "btn btn-warning btn-sm";
        btnRevoke.textContent = t("web.auth.btn_revoke");
        btnRevoke.addEventListener("click", async () => {
          await fetch(`/api/users/${user.id}/revoke-sessions`, { method: "POST" });
          await loadUsersAndAudit();
        });

        actions.appendChild(btnToggle);
        actions.appendChild(btnRevoke);
        row.appendChild(info);
        row.appendChild(actions);
        dom.usersList.appendChild(row);
      });
    }

    if (aRes && aRes.ok) {
      const aData = await aRes.json();
      dom.auditList.innerHTML = "";
      (aData.events || []).forEach((ev) => {
        const li = document.createElement("li");
        li.className = "log-item";
        const txt = document.createElement("span");
        txt.textContent = `[${ev.event_type}] ${ev.username || "-"} — ${ev.detail}`;
        const meta = document.createElement("span");
        meta.className = "log-meta";
        meta.textContent = `${ev.ip_address} · ${ev.created_at}`;
        li.appendChild(txt);
        li.appendChild(meta);
        dom.auditList.appendChild(li);
      });
    }
  }

  function bindEvents() {
    dom.btnAuthSubmit.addEventListener("click", submitAuthForm);
    dom.authPassword.addEventListener("keydown", (evt) => {
      if (evt.key === "Enter") {
        submitAuthForm();
      }
    });
    dom.authPasswordConfirm.addEventListener("keydown", (evt) => {
      if (evt.key === "Enter") {
        submitAuthForm();
      }
    });
    dom.authLocaleSelect.addEventListener("change", async () => {
      await loadTranslations(dom.authLocaleSelect.value);
    });
    dom.btnLogout.addEventListener("click", doLogout);

    dom.btnOpenUsers.addEventListener("click", async () => {
      dom.usersModal.classList.remove("hidden");
      await loadUsersAndAudit();
    });
    const closeUsers = () => dom.usersModal.classList.add("hidden");
    dom.btnCloseUsers.addEventListener("click", closeUsers);
    dom.btnCloseUsersFooter.addEventListener("click", closeUsers);

    dom.btnAddUser.addEventListener("click", async () => {
      showUsersBanner("");
      const res = await fetch("/api/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: dom.newUsername.value.trim(),
          display_name: dom.newDisplayName.value.trim(),
          password: dom.newUserPassword.value,
          roles: [dom.newUserRole.value],
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showUsersBanner((data.detail && data.detail.message) || "Error", true);
        return;
      }
      dom.newUsername.value = "";
      dom.newDisplayName.value = "";
      dom.newUserPassword.value = "";
      await loadUsersAndAudit();
      showUsersBanner(t("web.auth.user_created_ok"), false);
    });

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

    document.querySelectorAll(".audio-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        sendCommand("set_audio_mode", { mode: btn.dataset.audioMode });
      });
    });

    dom.audioVolumeRange.addEventListener("input", () => {
      dom.audioVolumeVal.textContent = `${dom.audioVolumeRange.value}%`;
    });
    dom.audioVolumeRange.addEventListener("change", () => {
      sendCommand("set_audio_volume", { volume: Number(dom.audioVolumeRange.value) });
    });

    dom.btnSpeakTts.addEventListener("click", () => {
      const text = dom.ttsTextInput.value.trim();
      if (!text) {
        return;
      }
      sendCommand("speak_tts", { text });
    });

    dom.btnApplyCustomLight.addEventListener("click", () => {
      sendCommand("set_backpack_rgb", {
        hex: dom.customLightColor.value,
        pulse: Boolean(dom.customLightPulse.checked),
      });
    });

    document.querySelectorAll(".autonomy-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        sendCommand("set_autonomy_mode", { mode: btn.dataset.autonomyMode });
      });
    });

    dom.btnToggleAutonomy.addEventListener("click", () => {
      const currentlyEnabled = Boolean(
        state.autonomy && state.autonomy.arbitrator && state.autonomy.arbitrator.enabled
      );
      sendCommand("set_autonomy_enabled", { enabled: !currentlyEnabled });
    });

    dom.btnReleaseManual.addEventListener("click", () => {
      sendCommand("autonomy_release_manual");
    });

    dom.btnTestNudge.addEventListener("click", () => {
      showSafetyBanner("");
      sendCommand("autonomy_trigger_nudge");
    });

    dom.btnSaveAutonomyRules.addEventListener("click", () => {
      sendCommand("update_setting", {
        key: "autonomy.manual_override_cooldown_s",
        value: Number(dom.manualCooldownInput.value),
      });
      sendCommand("update_setting", {
        key: "autonomy.desk_fatigue_nudge_min",
        value: Number(dom.fatigueNudgeInput.value),
      });
    });

    dom.allowSafeMoveInput.addEventListener("change", () => {
      sendCommand("update_setting", {
        key: "autonomy.allow_safe_movement",
        value: Boolean(dom.allowSafeMoveInput.checked),
      });
    });

    const settingToggles = [
      [dom.autoConnectInput, "autonomy.auto_connect_enabled"],
      [dom.exploreEnabledInput, "autonomy.explore_enabled"],
      [dom.autoTransitionsInput, "autonomy.auto_transitions_enabled"],
      [dom.signalsEnabledInput, "signals.enabled"],
    ];
    settingToggles.forEach(([el, key]) => {
      el.addEventListener("change", () => {
        sendCommand("update_setting", { key, value: Boolean(el.checked) });
      });
    });

    document.querySelectorAll("[data-routine]").forEach((btn) => {
      btn.addEventListener("click", () => {
        showSafetyBanner("");
        sendCommand("start_routine", { routine: btn.dataset.routine });
      });
    });

    dom.episodeFeedbackRow.querySelectorAll("[data-ep-fb]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const epId = Number(dom.episodeFeedbackRow.dataset.episodeId || 0);
        if (!epId) {
          return;
        }
        sendCommand("autonomy_feedback", {
          episode_id: epId,
          feedback: btn.dataset.epFb,
        });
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
      if (!state.authenticated || event.repeat) {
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
      if (!state.authenticated) {
        return;
      }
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
    await checkAuthStatus();
  }

  init();
})();
