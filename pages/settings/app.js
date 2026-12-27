const bridge = window.AstrBotPluginPage;

// Fallback region list used only when the backend has not sent a region tree.
const FALLBACK_REGIONS = [
  ["北京", "北京"],
  ["上海", "上海"],
  ["广州", "广州"],
  ["深圳", "深圳"],
  ["天津", "天津"],
  ["重庆", "重庆"],
  ["成都", "成都"],
  ["杭州", "杭州"],
  ["武汉", "武汉"],
  ["西安", "西安"],
  ["南京", "南京"],
  ["郑州", "郑州"],
  ["长沙", "长沙"],
  ["沈阳", "沈阳"],
  ["青岛", "青岛"],
  ["昆明", "昆明"],
];

const ALERT_OPTIONS = [
  ["typhoon", "台风"],
  ["rainstorm", "暴雨"],
  ["snowstorm", "暴雪"],
  ["cold", "寒潮／低温"],
  ["wind", "大风"],
  ["dust", "沙尘暴"],
  ["heat", "高温"],
  ["drought", "干旱"],
  ["thunder", "雷电"],
  ["hail", "冰雹"],
  ["frost", "霜冻"],
  ["fog", "大雾"],
  ["road_ice", "道路结冰"],
  ["other", "其他气象灾害"],
];

const SOURCE_LABELS = {
  auto: "自动",
  api: "中央气象台接口",
  rss: "备用接口",
  current: "当前设置",
  unavailable: "不可用",
  unknown: "未知",
};

const dom = {
  connectionState: document.getElementById("connection-state"),
  refreshButton: document.getElementById("refresh-button"),
  saveButton: document.getElementById("save-button"),
  pageError: document.getElementById("page-error"),
  serviceState: document.getElementById("service-state"),
  activeSource: document.getElementById("active-source"),
  targetCount: document.getElementById("target-count"),
  subscriptionCount: document.getElementById("subscription-count"),
  sourceSummary: document.getElementById("source-summary"),
  revisionLabel: document.getElementById("revision-label"),
  enabledInput: document.getElementById("enabled-input"),
  sourceModeInput: document.getElementById("source-mode-input"),
  pollIntervalInput: document.getElementById("poll-interval-input"),
  taiwanEnabledInput: document.getElementById("taiwan-enabled-input"),
  taiwanPollIntervalInput: document.getElementById("taiwan-poll-interval-input"),
  taiwanTestButton: document.getElementById("taiwan-test-button"),
  taiwanTestResult: document.getElementById("taiwan-test-result"),
  manualTargetsInput: document.getElementById("manual-targets-input"),
  requestTimeoutInput: document.getElementById("request-timeout-input"),
  requestAttemptsInput: document.getElementById("request-attempts-input"),
  maxMessageLengthInput: document.getElementById("max-message-length-input"),
  forecastGraceMinutesInput: document.getElementById("forecast-grace-minutes-input"),
  fallbackRecentHoursInput: document.getElementById("fallback-recent-hours-input"),
  stateRetentionDaysInput: document.getElementById("state-retention-days-input"),
  stateMaxEntriesInput: document.getElementById("state-max-entries-input"),
  alertTitlePrefixInput: document.getElementById("alert-title-prefix-input"),
  weatherTitlePrefixInput: document.getElementById("weather-title-prefix-input"),
  sendSourceFooterInput: document.getElementById("send-source-footer-input"),
  verboseLoggingInput: document.getElementById("verbose-logging-input"),
  defaultForecastTimesInput: document.getElementById("default-forecast-times-input"),
  defaultAlertTypesInput: document.getElementById("default-alert-types-input"),
  defaultCitiesInput: document.getElementById("default-cities-input"),
  weatherTargetWhitelistInput: document.getElementById(
    "weather-target-whitelist-input",
  ),
  weatherTargetBlacklistInput: document.getElementById(
    "weather-target-blacklist-input",
  ),
  weatherCityWhitelistInput: document.getElementById(
    "weather-city-whitelist-input",
  ),
  weatherCityBlacklistInput: document.getElementById(
    "weather-city-blacklist-input",
  ),
  alertTargetWhitelistInput: document.getElementById(
    "alert-target-whitelist-input",
  ),
  alertTargetBlacklistInput: document.getElementById(
    "alert-target-blacklist-input",
  ),
  alertCityWhitelistInput: document.getElementById(
    "alert-city-whitelist-input",
  ),
  alertCityBlacklistInput: document.getElementById(
    "alert-city-blacklist-input",
  ),
  alertTypeWhitelistInput: document.getElementById("alert-type-whitelist-input"),
  alertTypeBlacklistInput: document.getElementById("alert-type-blacklist-input"),
  commandRegisterEnabledInput: document.getElementById("command-register-enabled-input"),
  commandUnregisterEnabledInput: document.getElementById("command-unregister-enabled-input"),
  commandWeatherEnabledInput: document.getElementById("command-weather-enabled-input"),
  commandStatusEnabledInput: document.getElementById("command-status-enabled-input"),
  commandTestEnabledInput: document.getElementById("command-test-enabled-input"),
  commandTestWeatherEnabledInput: document.getElementById(
    "command-test-weather-enabled-input",
  ),
  commandTestAlertEnabledInput: document.getElementById(
    "command-test-alert-enabled-input",
  ),
  apiKeyInput: document.getElementById("api-key-input"),
  clearApiKeyInput: document.getElementById("clear-api-key-input"),
  apiKeyState: document.getElementById("api-key-state"),
  addRuleButton: document.getElementById("add-rule-button"),
  rulesContainer: document.getElementById("rules-container"),
  rulesSummary: document.getElementById("rules-summary"),
  sourceTestInput: document.getElementById("source-test-input"),
  sourceTestButton: document.getElementById("source-test-button"),
  sourceDetail: document.getElementById("source-detail"),
  sourceTestResult: document.getElementById("source-test-result"),
  targetsContainer: document.getElementById("targets-container"),
  targetsSummary: document.getElementById("targets-summary"),
  deliveryBody: document.getElementById("delivery-body"),
  deliverySummary: document.getElementById("delivery-summary"),
  confirmDialog: document.getElementById("confirm-dialog"),
  confirmTitle: document.getElementById("confirm-title"),
  confirmMessage: document.getElementById("confirm-message"),
  confirmAccept: document.getElementById("confirm-accept"),
  previewDialog: document.getElementById("preview-dialog"),
  previewTitle: document.getElementById("preview-title"),
  previewMeta: document.getElementById("preview-meta"),
  previewContent: document.getElementById("preview-content"),
  previewClose: document.getElementById("preview-close"),
  toast: document.getElementById("toast"),
};

const state = {
  revision: 0,
  settings: null,
  targets: [],
  sourceState: {},
  deliveryStatus: [],
  regionTree: [],
  regionIndex: new Map(),
  regionSearchEntries: [],
  alertOptions: ALERT_OPTIONS,
  apiKeyFromEnvironment: false,
  dirty: false,
  busy: false,
  toastTimer: null,
};

function createElement(tagName, className = "", text = "") {
  const node = document.createElement(tagName);
  if (className) node.className = className;
  if (text !== "") node.textContent = String(text);
  return node;
}

function makeId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return `subscription-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function unwrapPayload(value) {
  if (value && value.status === "ok" && Object.hasOwn(value, "data")) {
    return value.data;
  }
  return value ?? {};
}

function sourceLabel(value) {
  return SOURCE_LABELS[value] || String(value || SOURCE_LABELS.unknown);
}

function targetLabel(target) {
  return String(
    target?.display_name ||
      target?.group_name ||
      target?.group_id ||
      target?.target_umo ||
      "未命名群组",
  );
}

function targetId(target) {
  return String(target?.id || target?.target_id || "");
}

function findTargetByUmo(umo) {
  return state.targets.find((target) => target.target_umo === umo) || null;
}

function formatTime(value) {
  if (!value) return "--";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("zh-TW", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function setStatusPill(node, text, kind = "neutral") {
  node.textContent = text;
  node.className = `status-pill status-${kind}`;
}

function setDirty(value = true) {
  state.dirty = value;
  dom.saveButton.textContent = value ? "保存设置 *" : "保存设置";
}

function setBusy(value) {
  state.busy = value;
  dom.refreshButton.disabled = value;
  dom.saveButton.disabled = value;
  dom.addRuleButton.disabled = value || state.targets.length === 0;
}

function showError(message) {
  dom.pageError.textContent = String(message || "发生未知错误");
  dom.pageError.hidden = false;
  setStatusPill(dom.connectionState, "加载失败", "danger");
}

function clearError() {
  dom.pageError.textContent = "";
  dom.pageError.hidden = true;
}

function showToast(message) {
  if (state.toastTimer) window.clearTimeout(state.toastTimer);
  dom.toast.textContent = String(message || "完成");
  dom.toast.hidden = false;
  state.toastTimer = window.setTimeout(() => {
    dom.toast.hidden = true;
  }, 3800);
}

function requestConfirmation(title, message, confirmLabel = "确认") {
  dom.confirmTitle.textContent = title;
  dom.confirmMessage.textContent = message;
  dom.confirmAccept.textContent = confirmLabel;
  dom.confirmDialog.returnValue = "";
  dom.confirmDialog.showModal();
  return new Promise((resolve) => {
    dom.confirmDialog.addEventListener(
      "close",
      () => resolve(dom.confirmDialog.returnValue === "confirm"),
      { once: true },
    );
  });
}

function emptyState(text) {
  return createElement("div", "empty-state", text);
}

function clampNumber(value, fallback, minimum, maximum) {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.min(maximum, Math.max(minimum, Math.trunc(number)));
}

function stringValue(value, fallback = "") {
  const text = String(value ?? "").trim();
  return text || fallback;
}

function csvList(value, fallback = []) {
  if (Array.isArray(value)) {
    return value.map((item) => String(item).trim()).filter(Boolean);
  }
  const text = String(value ?? "").trim();
  if (!text) return [...fallback];
  return text
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function normalizeSettings(raw) {
  const settings = raw && typeof raw === "object" ? raw : {};
  return {
    revision: Number(settings.revision || state.revision || 0),
    enabled: settings.enabled === true,
    source_mode: ["auto", "api", "rss"].includes(settings.source_mode)
      ? settings.source_mode
      : "auto",
    poll_interval_seconds: clampNumber(settings.poll_interval_seconds, 120, 60, 600),
    request_timeout_seconds: clampNumber(settings.request_timeout_seconds, 15, 5, 120),
    request_attempts: clampNumber(settings.request_attempts, 3, 1, 5),
    max_message_length: clampNumber(settings.max_message_length, 1800, 200, 5000),
    forecast_grace_minutes: clampNumber(
      settings.forecast_grace_minutes,
      30,
      0,
      180,
    ),
    fallback_recent_hours: clampNumber(settings.fallback_recent_hours, 6, 1, 72),
    state_retention_days: clampNumber(settings.state_retention_days, 30, 1, 365),
    state_max_entries: clampNumber(settings.state_max_entries, 2000, 100, 20000),
    alert_title_prefix: stringValue(settings.alert_title_prefix, "【中国气象预警】"),
    weather_title_prefix: stringValue(settings.weather_title_prefix, "【天气预报】"),
    send_source_footer: settings.send_source_footer !== false,
    verbose_logging: settings.verbose_logging === true,
    taiwan_enabled: settings.taiwan_enabled === true,
    taiwan_poll_interval_seconds: clampNumber(
      settings.taiwan_poll_interval_seconds,
      600,
      120,
      3600,
    ),
    manual_targets: csvList(settings.manual_targets, []),
    target_whitelist: csvList(settings.target_whitelist, []),
    target_blacklist: csvList(settings.target_blacklist, []),
    city_whitelist: csvList(settings.city_whitelist, []),
    city_blacklist: csvList(settings.city_blacklist, []),
    alert_type_whitelist: csvList(settings.alert_type_whitelist, []),
    alert_type_blacklist: csvList(settings.alert_type_blacklist, []),
    weather_target_whitelist: csvList(
      settings.weather_target_whitelist ?? settings.target_whitelist,
      [],
    ),
    weather_target_blacklist: csvList(
      settings.weather_target_blacklist ?? settings.target_blacklist,
      [],
    ),
    weather_city_whitelist: csvList(
      settings.weather_city_whitelist ?? settings.city_whitelist,
      [],
    ),
    weather_city_blacklist: csvList(
      settings.weather_city_blacklist ?? settings.city_blacklist,
      [],
    ),
    alert_target_whitelist: csvList(
      settings.alert_target_whitelist ?? settings.target_whitelist,
      [],
    ),
    alert_target_blacklist: csvList(
      settings.alert_target_blacklist ?? settings.target_blacklist,
      [],
    ),
    alert_city_whitelist: csvList(
      settings.alert_city_whitelist ?? settings.city_whitelist,
      [],
    ),
    alert_city_blacklist: csvList(
      settings.alert_city_blacklist ?? settings.city_blacklist,
      [],
    ),
    default_forecast_times: csvList(settings.default_forecast_times, [
      "07:30",
      "18:30",
    ]).slice(0, 4),
    default_alert_types: csvList(
      settings.default_alert_types,
      state.alertOptions.map(([value]) => value),
    ),
    default_cities: csvList(settings.default_cities, ["北京"]),
    command_register_enabled: settings.command_register_enabled !== false,
    command_unregister_enabled: settings.command_unregister_enabled !== false,
    command_weather_enabled: settings.command_weather_enabled !== false,
    command_status_enabled: settings.command_status_enabled !== false,
    command_test_enabled: settings.command_test_enabled !== false,
    command_test_weather_enabled:
      settings.command_test_weather_enabled !== false,
    command_test_alert_enabled:
      settings.command_test_alert_enabled !== false,
    subscriptions: asArray(settings.subscriptions).map((subscription) => ({
      id: String(subscription?.id || makeId()),
      target_umo: String(subscription?.target_umo || ""),
      enabled: subscription?.enabled !== false,
      forecast_enabled: subscription?.forecast_enabled !== false,
      forecast_cities: asArray(
        subscription?.forecast_cities ?? subscription?.cities,
      ).map(String),
      forecast_times: asArray(subscription?.forecast_times)
        .map(String)
        .slice(0, 4),
      alert_enabled: subscription?.alert_enabled !== false,
      alert_cities: asArray(
        subscription?.alert_cities ?? subscription?.cities,
      ).map(String),
      alert_types: asArray(subscription?.alert_types).map(String),
    })),
  };
}

function defaultSubscription(target = null) {
  const defaults = state.settings || {};
  const defaultCities = asArray(defaults.default_cities).length
    ? [...defaults.default_cities]
    : ["北京"];
  return {
    id: makeId(),
    target_umo: String(target?.target_umo || ""),
    enabled: true,
    forecast_enabled: true,
    forecast_cities: [...defaultCities],
    forecast_times: asArray(defaults.default_forecast_times).length
      ? [...defaults.default_forecast_times]
      : ["07:30", "18:30"],
    alert_enabled: true,
    alert_cities: [...defaultCities],
    alert_types: asArray(defaults.default_alert_types).length
      ? [...defaults.default_alert_types]
      : state.alertOptions.map(([value]) => value),
  };
}

async function apiGet(endpoint, params = undefined) {
  return unwrapPayload(await bridge.apiGet(endpoint, params));
}

async function apiPost(endpoint, body = {}) {
  return unwrapPayload(await bridge.apiPost(endpoint, body));
}

function applyState(payload) {
  state.revision = Number(payload?.revision || payload?.settings?.revision || 0);
  state.settings = normalizeSettings(payload?.settings);
  state.settings.revision = state.revision;
  state.targets = asArray(payload?.targets).map((target) => ({ ...target }));
  state.sourceState = payload?.source_state || {};
  state.deliveryStatus = asArray(payload?.delivery_status);
  state.regionTree = asArray(payload?.region_tree);
  buildRegionIndex(state.regionTree);
  state.alertOptions =
    payload?.alert_types && typeof payload.alert_types === "object"
      ? Object.entries(payload.alert_types).map(([value, label]) => [
          String(value),
          String(label),
        ])
      : ALERT_OPTIONS;

  dom.enabledInput.checked = state.settings.enabled;
  dom.sourceModeInput.value = state.settings.source_mode;
  dom.pollIntervalInput.value = String(state.settings.poll_interval_seconds);
  dom.requestTimeoutInput.value = String(state.settings.request_timeout_seconds);
  dom.requestAttemptsInput.value = String(state.settings.request_attempts);
  dom.maxMessageLengthInput.value = String(state.settings.max_message_length);
  dom.forecastGraceMinutesInput.value = String(
    state.settings.forecast_grace_minutes,
  );
  dom.fallbackRecentHoursInput.value = String(
    state.settings.fallback_recent_hours,
  );
  dom.stateRetentionDaysInput.value = String(
    state.settings.state_retention_days,
  );
  dom.stateMaxEntriesInput.value = String(state.settings.state_max_entries);
  dom.alertTitlePrefixInput.value = state.settings.alert_title_prefix;
  dom.weatherTitlePrefixInput.value = state.settings.weather_title_prefix;
  dom.sendSourceFooterInput.checked = state.settings.send_source_footer;
  dom.verboseLoggingInput.checked = state.settings.verbose_logging;
  dom.taiwanEnabledInput.checked = state.settings.taiwan_enabled;
  dom.taiwanPollIntervalInput.value = String(
    state.settings.taiwan_poll_interval_seconds,
  );
  dom.manualTargetsInput.value = state.settings.manual_targets.join(
    String.fromCharCode(10),
  );
  dom.defaultForecastTimesInput.value =
    state.settings.default_forecast_times.join(",");
  dom.defaultAlertTypesInput.value =
    state.settings.default_alert_types.join(",");
  dom.defaultCitiesInput.value = state.settings.default_cities.join(",");
  dom.weatherTargetWhitelistInput.value =
    state.settings.weather_target_whitelist.join(String.fromCharCode(10));
  dom.weatherTargetBlacklistInput.value =
    state.settings.weather_target_blacklist.join(String.fromCharCode(10));
  dom.weatherCityWhitelistInput.value =
    state.settings.weather_city_whitelist.join(",");
  dom.weatherCityBlacklistInput.value =
    state.settings.weather_city_blacklist.join(",");
  dom.alertTargetWhitelistInput.value =
    state.settings.alert_target_whitelist.join(String.fromCharCode(10));
  dom.alertTargetBlacklistInput.value =
    state.settings.alert_target_blacklist.join(String.fromCharCode(10));
  dom.alertCityWhitelistInput.value =
    state.settings.alert_city_whitelist.join(",");
  dom.alertCityBlacklistInput.value =
    state.settings.alert_city_blacklist.join(",");
  dom.alertTypeWhitelistInput.value =
    state.settings.alert_type_whitelist.join(",");
  dom.alertTypeBlacklistInput.value =
    state.settings.alert_type_blacklist.join(",");
  dom.commandRegisterEnabledInput.checked =
    state.settings.command_register_enabled;
  dom.commandUnregisterEnabledInput.checked =
    state.settings.command_unregister_enabled;
  dom.commandWeatherEnabledInput.checked =
    state.settings.command_weather_enabled;
  dom.commandStatusEnabledInput.checked =
    state.settings.command_status_enabled;
  dom.commandTestEnabledInput.checked = state.settings.command_test_enabled;
  dom.commandTestWeatherEnabledInput.checked =
    state.settings.command_test_weather_enabled;
  dom.commandTestAlertEnabledInput.checked =
    state.settings.command_test_alert_enabled;
  dom.apiKeyInput.value = "";
  dom.clearApiKeyInput.checked = false;
  const keyConfigured =
    payload?.api_key_configured ?? payload?.settings?.api_key_configured ?? false;
  const keySuffix = payload?.api_key_suffix || payload?.settings?.api_key_suffix || "****";
  const keyFromEnvironment =
    payload?.api_key_from_environment ??
    payload?.settings?.api_key_from_environment ??
    false;
  state.apiKeyFromEnvironment = Boolean(keyFromEnvironment);
  dom.clearApiKeyInput.disabled = state.apiKeyFromEnvironment;
  dom.apiKeyState.textContent = keyConfigured
    ? `已保存（后缀 ${keySuffix}${keyFromEnvironment ? "，来自环境变量" : ""}）；用于台湾预警接入`
    : "未保存；只有台湾预警接入需要授权码";

  renderStatus();
  renderSourceDetail();
  renderTargets();
  renderRules();
  renderDelivery();
  setDirty(false);
}

function renderStatus() {
  const enabledRules = state.settings.subscriptions.filter(
    (subscription) => subscription.enabled,
  ).length;
  const activeSource = state.sourceState.active_source || "unknown";
  const activeSourceLabel =
    state.sourceState.status_label ||
    (activeSource === "rss"
      ? state.sourceState.is_fallback
        ? "备用接口降级中"
        : "备用接口模式"
      : sourceLabel(activeSource));

  dom.serviceState.textContent = state.settings.enabled ? "运行中" : "已停用";
  dom.activeSource.textContent = activeSourceLabel;
  dom.targetCount.textContent = String(state.targets.length);
  dom.subscriptionCount.textContent = String(enabledRules);
  dom.revisionLabel.textContent = `版本 ${state.revision}`;

  const apiError = state.sourceState.last_api_error;
  const rssError = state.sourceState.last_rss_error;
  if (apiError && rssError) {
    dom.sourceSummary.textContent = "中央气象台接口与备用接口最近均有错误";
  } else if (state.sourceState.is_fallback) {
    dom.sourceSummary.textContent = "中央气象台接口异常，已切换备用接口";
  } else {
    dom.sourceSummary.textContent = `使用 ${sourceLabel(activeSource)}`;
  }

  setStatusPill(
    dom.connectionState,
    state.dirty ? "尚未保存" : "已同步",
    state.dirty ? "warning" : "success",
  );
}

function appendDetail(label, value) {
  dom.sourceDetail.append(
    createElement("dt", "", label),
    createElement("dd", "", value),
  );
}

function renderSourceDetail() {
  const source = state.sourceState;
  dom.sourceDetail.replaceChildren();
  appendDetail("请求模式", sourceLabel(source.requested_mode || state.settings.source_mode));
  appendDetail(
    "主接口可用",
    source.api_available == null ? "--" : source.api_available ? "是" : "否",
  );
  appendDetail(
    "备用接口可用",
    source.rss_available == null ? "--" : source.rss_available ? "是" : "否",
  );
  appendDetail("主接口连续失败", String(source.api_consecutive_failures || 0));
  appendDetail("主接口最近成功", formatTime(source.last_api_success_at));
  appendDetail("备用接口最近成功", formatTime(source.last_rss_success_at));
  appendDetail("最近切换", formatTime(source.last_switch_at));
  if (source.last_api_error) appendDetail("主接口错误", String(source.last_api_error));
  if (source.last_rss_error) appendDetail("备用接口错误", String(source.last_rss_error));
}

function createTargetOption(target, selectedUmo) {
  const option = document.createElement("option");
  option.value = String(target.target_umo || "");
  const availability = target.available === false ? " · 目前不可用" : "";
  option.textContent = `${targetLabel(target)} · ${target.platform_type || target.platform_id || "平台未知"}${availability}`;
  option.selected = option.value === selectedUmo;
  option.disabled = target.available === false && !option.selected;
  return option;
}

function renderTargets() {
  dom.targetsContainer.replaceChildren();
  dom.targetsSummary.textContent = `${state.targets.length} 个`;
  dom.addRuleButton.disabled = state.busy || state.targets.length === 0;

  if (state.targets.length === 0) {
    dom.targetsContainer.append(emptyState("暂无已登记群组"));
    return;
  }

  for (const target of state.targets) {
    const item = createElement("div", "target-item");
    const info = createElement("div");
    info.append(createElement("div", "target-name", targetLabel(target)));
    const meta = createElement("div", "target-meta");
    meta.append(
      createElement("span", "tag", target.platform_type || target.platform_id || "未知平台"),
      createElement("span", "tag", target.group_id || "群组 ID 未知"),
    );
    const availability = createElement(
      "span",
      `status-pill ${target.available === false ? "status-danger" : "status-success"}`,
      target.available === false ? "目前不可用" : "可主动发送",
    );
    availability.title = String(target.availability_message || "");
    meta.append(availability);
    if (target.registered_at) {
      meta.append(createElement("span", "tag", `登记 ${formatTime(target.registered_at)}`));
    }
    info.append(meta);

    const remove = createElement("button", "button button-quiet-danger button-small", "移除");
    remove.type = "button";
    remove.disabled = !targetId(target);
    remove.addEventListener("click", () => deleteTarget(target));
    item.append(info, remove);
    dom.targetsContainer.append(item);
  }
}

function buildRegionIndex(tree) {
  const index = new Map();
  const entries = [];
  for (const province of asArray(tree)) {
    const provinceKey = String(province?.key || province?.name || "");
    if (!provinceKey) continue;
    index.set(provinceKey, {
      key: provinceKey,
      level: "province",
      label: provinceKey,
      path: provinceKey,
    });
    entries.push({
      key: provinceKey,
      level: "province",
      label: provinceKey,
      path: provinceKey,
      haystack: provinceKey,
    });
    for (const city of asArray(province?.cities)) {
      const cityKey = String(city?.key || city?.name || "");
      if (!cityKey) continue;
      const cityPath = `${provinceKey} · ${cityKey}`;
      index.set(cityKey, {
        key: cityKey,
        level: "city",
        label: cityKey,
        path: cityPath,
      });
      entries.push({
        key: cityKey,
        level: "city",
        label: cityKey,
        path: cityPath,
        haystack: `${provinceKey}${cityKey}`,
      });
      for (const district of asArray(city?.districts)) {
        const districtName = String(district || "").trim();
        if (!districtName) continue;
        const districtKey = `${cityKey}${districtName}`;
        const districtPath = `${cityPath} · ${districtName}`;
        index.set(districtKey, {
          key: districtKey,
          level: "district",
          label: districtName,
          path: districtPath,
        });
        entries.push({
          key: districtKey,
          level: "district",
          label: districtName,
          path: districtPath,
          haystack: `${provinceKey}${cityKey}${districtName}`,
        });
      }
    }
  }
  if (!index.size) {
    for (const [key] of FALLBACK_REGIONS) {
      index.set(key, { key, level: "city", label: key, path: key });
      entries.push({
        key,
        level: "city",
        label: key,
        path: key,
        haystack: key,
      });
    }
  }
  state.regionIndex = index;
  state.regionSearchEntries = entries;
}

function regionLabel(key) {
  const entry = state.regionIndex.get(String(key));
  return entry ? entry.path : String(key);
}

function parseRegionInput(text) {
  return String(text || "")
    .split(/[,，\n;；]+/)
    .map((item) => item.replace(/[·・•∙\s]+/g, "").trim())
    .filter(Boolean);
}

function createRegionPicker(selectedValues, onChange) {
  const selected = [];
  const addSelected = (value) => {
    const text = String(value || "").trim();
    if (text && !selected.includes(text)) selected.push(text);
  };
  asArray(selectedValues).forEach(addSelected);

  const wrapper = createElement("div", "region-picker");

  const searchRow = createElement("div", "region-search-row");
  const searchInput = document.createElement("input");
  searchInput.type = "search";
  searchInput.className = "region-search";
  searchInput.placeholder = "搜索省 / 市 / 区县，例如：南山、深圳、广东";
  const suggestionBox = createElement("div", "region-suggestions");
  suggestionBox.hidden = true;
  searchRow.append(searchInput, suggestionBox);

  const cascade = createElement("div", "region-cascade");
  const provinceSelect = document.createElement("select");
  const citySelect = document.createElement("select");
  const districtSelect = document.createElement("select");
  provinceSelect.className = "region-select";
  citySelect.className = "region-select";
  districtSelect.className = "region-select";
  provinceSelect.append(new Option("选择省级", ""));
  citySelect.append(new Option("选择城市", ""));
  districtSelect.append(new Option("选择区县", ""));
  citySelect.disabled = true;
  districtSelect.disabled = true;
  for (const province of asArray(state.regionTree)) {
    const key = String(province?.key || "");
    if (key) provinceSelect.append(new Option(String(province?.name || key), key));
  }
  if (!provinceSelect.options.length || provinceSelect.options.length === 1) {
    provinceSelect.disabled = true;
  }
  const addButton = createElement(
    "button",
    "button button-secondary button-small",
    "添加选中",
  );
  addButton.type = "button";
  cascade.append(provinceSelect, citySelect, districtSelect, addButton);

  const chips = createElement("div", "region-chips");

  const manualInput = document.createElement("input");
  manualInput.type = "text";
  manualInput.className = "region-manual";
  manualInput.placeholder = "也可手动输入，逗号分隔，例如：深圳南山,广州天河,北京";
  manualInput.value = selected.join(",");

  const renderChips = () => {
    chips.textContent = "";
    if (!selected.length) {
      chips.append(createElement("span", "metadata-text", "尚未选择地区"));
      return;
    }
    for (const key of selected) {
      const chip = createElement("span", "region-chip");
      chip.append(createElement("span", "region-chip-label", regionLabel(key)));
      const remove = createElement("button", "region-chip-remove", "×");
      remove.type = "button";
      remove.title = "移除";
      remove.addEventListener("click", () => {
        const index = selected.indexOf(key);
        if (index >= 0) selected.splice(index, 1);
        manualInput.value = selected.join(",");
        renderChips();
        onChange([...selected]);
        markChanged();
      });
      chip.append(remove);
      chips.append(chip);
    }
  };

  const commit = () => {
    manualInput.value = selected.join(",");
    renderChips();
    onChange([...selected]);
    markChanged();
  };

  const addRegion = (key) => {
    if (!key || selected.includes(key)) return;
    selected.push(key);
    commit();
    searchInput.value = "";
    suggestionBox.hidden = true;
  };

  const renderSuggestions = () => {
    const query = searchInput.value.replace(/[·・•∙\s]+/g, "").trim();
    suggestionBox.textContent = "";
    if (!query) {
      suggestionBox.hidden = true;
      return;
    }
    const matches = state.regionSearchEntries
      .filter((entry) => entry.haystack.includes(query))
      .slice(0, 40);
    if (!matches.length) {
      suggestionBox.append(
        createElement("span", "metadata-text", "未找到匹配的地区"),
      );
      suggestionBox.hidden = false;
      return;
    }
    for (const entry of matches) {
      const option = createElement("button", "region-suggestion");
      option.type = "button";
      option.append(
        createElement("span", "region-suggestion-path", entry.path),
        createElement(
          "span",
          "region-suggestion-level",
          entry.level === "district"
            ? "区县"
            : entry.level === "city"
              ? "城市"
              : "省级",
        ),
      );
      option.addEventListener("click", () => addRegion(entry.key));
      suggestionBox.append(option);
    }
    suggestionBox.hidden = false;
  };

  searchInput.addEventListener("input", renderSuggestions);
  searchInput.addEventListener("blur", () => {
    setTimeout(() => {
      suggestionBox.hidden = true;
    }, 150);
  });

  provinceSelect.addEventListener("change", () => {
    citySelect.textContent = "";
    citySelect.append(new Option("选择城市", ""));
    districtSelect.textContent = "";
    districtSelect.append(new Option("选择区县", ""));
    districtSelect.disabled = true;
    const province = asArray(state.regionTree).find(
      (item) => String(item?.key || "") === provinceSelect.value,
    );
    if (!province) {
      citySelect.disabled = true;
      return;
    }
    const cities = asArray(province.cities);
    for (const city of cities) {
      const key = String(city?.key || "");
      if (key) citySelect.append(new Option(String(city?.name || key), key));
    }
    citySelect.disabled = cities.length === 0;
  });

  citySelect.addEventListener("change", () => {
    districtSelect.textContent = "";
    districtSelect.append(new Option("选择区县", ""));
    const province = asArray(state.regionTree).find(
      (item) => String(item?.key || "") === provinceSelect.value,
    );
    const city = asArray(province?.cities).find(
      (item) => String(item?.key || "") === citySelect.value,
    );
    const districts = asArray(city?.districts);
    for (const district of districts) {
      const name = String(district || "");
      if (name) districtSelect.append(new Option(name, `${citySelect.value}${name}`));
    }
    districtSelect.disabled = districts.length === 0;
  });

  addButton.addEventListener("click", () => {
    const key =
      districtSelect.value || citySelect.value || provinceSelect.value || "";
    if (!key) {
      searchInput.focus();
      return;
    }
    addRegion(key);
  });

  manualInput.addEventListener("input", () => {
    const parsed = parseRegionInput(manualInput.value);
    selected.length = 0;
    parsed.forEach(addSelected);
    renderChips();
    onChange([...selected]);
    markChanged();
  });

  renderChips();
  wrapper.append(searchRow, cascade, chips, manualInput);
  return wrapper;
}

function createCheckboxGrid(options, selectedValues, onChange) {
  const selected = new Set(selectedValues);
  const grid = createElement("div", "checkbox-grid");
  for (const [value, label] of options) {
    const wrapper = createElement("label", "checkbox-option");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = value;
    checkbox.checked = selected.has(value);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selected.add(value);
      else selected.delete(value);
      onChange(Array.from(selected));
      markChanged();
    });
    wrapper.append(checkbox, createElement("span", "", label));
    grid.append(wrapper);
  }
  return grid;
}

function createTimeList(subscription) {
  const container = createElement("div", "time-list");

  subscription.forecast_times.forEach((time, timeIndex) => {
    const item = createElement("div", "time-item");
    const input = document.createElement("input");
    input.type = "time";
    input.value = time;
    input.disabled = !subscription.forecast_enabled;
    input.addEventListener("input", () => {
      subscription.forecast_times[timeIndex] = input.value;
      markChanged();
    });
    const remove = createElement("button", "time-remove", "×");
    remove.type = "button";
    remove.title = "移除时刻";
    remove.disabled = !subscription.forecast_enabled;
    remove.addEventListener("click", () => {
      subscription.forecast_times.splice(timeIndex, 1);
      markChanged(true);
    });
    item.append(input, remove);
    container.append(item);
  });

  if (subscription.forecast_times.length === 0) {
    container.append(createElement("span", "metadata-text", "未设置播报时间"));
  }
  return container;
}

function renderRule(subscription, index) {
  const item = createElement("article", "rule-item collapsed");
  item.dataset.subscriptionId = subscription.id;

  const header = createElement("div", "rule-header");
  const toggle = createElement("button", "rule-toggle", "▾");
  toggle.type = "button";
  toggle.setAttribute("aria-expanded", "false");
  toggle.title = "展开/折叠规则";
  toggle.addEventListener("click", () => {
    item.classList.toggle("collapsed");
    const expanded = !item.classList.contains("collapsed");
    toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
  });
  header.append(toggle, createElement("span", "rule-index", `#${index + 1}`));

  const targetField = createElement("label", "field");
  targetField.append(createElement("span", "", "发送群组"));
  const targetSelect = document.createElement("select");
  const emptyOption = document.createElement("option");
  emptyOption.value = "";
  emptyOption.textContent = "选擇已登记群组";
  targetSelect.append(emptyOption);
  if (subscription.target_umo && !findTargetByUmo(subscription.target_umo)) {
    const retainedOption = document.createElement("option");
    retainedOption.value = subscription.target_umo;
    retainedOption.textContent = "已取消登记（规则保留）";
    targetSelect.append(retainedOption);
  }
  state.targets.forEach((target) => {
    targetSelect.append(createTargetOption(target, subscription.target_umo));
  });
  targetSelect.value = subscription.target_umo;
  targetSelect.addEventListener("change", () => {
    subscription.target_umo = targetSelect.value;
    markChanged();
  });
  targetField.append(targetSelect);
  header.append(targetField);

  const enabledField = createElement("label", "field field-inline");
  enabledField.append(createElement("span", "", "启用"));
  const enabledInput = document.createElement("input");
  enabledInput.type = "checkbox";
  enabledInput.checked = subscription.enabled;
  enabledInput.role = "switch";
  enabledInput.addEventListener("change", () => {
    subscription.enabled = enabledInput.checked;
    markChanged();
  });
  enabledField.append(enabledInput);
  header.append(enabledField);

  const removeButton = createElement("button", "button button-quiet-danger button-small", "删除规则");
  removeButton.type = "button";
  removeButton.addEventListener("click", async () => {
    const accepted = await requestConfirmation(
      "删除播报规则",
      `确定删除「${targetLabel(findTargetByUmo(subscription.target_umo))}」的播报规则？`,
      "删除",
    );
    if (!accepted) return;
    state.settings.subscriptions.splice(index, 1);
    markChanged(true);
  });
  header.append(removeButton);

  const body = createElement("div", "rule-body");

  const forecastSection = createElement("section", "rule-section");
  const forecastHeading = createElement("div", "rule-section-heading");
  const forecastToggle = createElement("label", "checkbox-option");
  const forecastInput = document.createElement("input");
  forecastInput.type = "checkbox";
  forecastInput.checked = subscription.forecast_enabled;
  forecastToggle.append(forecastInput, createElement("span", "", "日常天气"));
  const addTimeButton = createElement(
    "button",
    "button button-secondary button-small",
    "新增时间",
  );
  addTimeButton.type = "button";
  addTimeButton.disabled =
    !subscription.forecast_enabled || subscription.forecast_times.length >= 4;
  addTimeButton.addEventListener("click", () => {
    if (subscription.forecast_times.length >= 4) return;
    subscription.forecast_times.push("07:30");
    markChanged(true);
  });
  forecastHeading.append(forecastToggle, addTimeButton);
  const forecastCities = createRegionPicker(
    subscription.forecast_cities,
    (values) => {
      subscription.forecast_cities = values;
    },
  );
  forecastSection.append(
    forecastHeading,
    createElement("span", "metadata-text", "日常天气地区（可精确到区县）"),
    forecastCities,
    createElement("span", "metadata-text", "播报时间"),
    createTimeList(subscription),
  );
  forecastInput.addEventListener("change", () => {
    subscription.forecast_enabled = forecastInput.checked;
    if (subscription.forecast_enabled && subscription.forecast_times.length === 0) {
      subscription.forecast_times.push("07:30");
    }
    markChanged(true);
  });
  body.append(forecastSection);

  const alertSection = createElement("section", "rule-section");
  const alertHeading = createElement("div", "rule-section-heading");
  const alertToggle = createElement("label", "checkbox-option");
  const alertInput = document.createElement("input");
  alertInput.type = "checkbox";
  alertInput.checked = subscription.alert_enabled;
  alertToggle.append(alertInput, createElement("span", "", "天气预警"));
  alertHeading.append(alertToggle);
  alertSection.append(
    alertHeading,
    createElement("span", "metadata-text", "预警地区（可精确到区县）"),
    createRegionPicker(subscription.alert_cities, (values) => {
      subscription.alert_cities = values;
    }),
    createElement("span", "metadata-text", "预警类型"),
    createCheckboxGrid(state.alertOptions, subscription.alert_types, (values) => {
      subscription.alert_types = values;
    }),
  );
  alertInput.addEventListener("change", () => {
    subscription.alert_enabled = alertInput.checked;
    markChanged(true);
  });
  body.append(alertSection);

  const actions = createElement("div", "rule-actions");
  const weatherPreview = createElement("button", "button button-secondary button-small", "预览天气");
  weatherPreview.type = "button";
  weatherPreview.addEventListener("click", () => previewSubscription(subscription, "weather"));
  const alertsPreview = createElement("button", "button button-secondary button-small", "预览预警");
  alertsPreview.type = "button";
  alertsPreview.addEventListener("click", () => previewSubscription(subscription, "alerts"));
  const testSend = createElement("button", "button button-primary button-small", "测试发送");
  testSend.type = "button";
  const selectedTarget = findTargetByUmo(subscription.target_umo);
  testSend.disabled =
    !selectedTarget || !targetId(selectedTarget) || selectedTarget.available === false;
  testSend.addEventListener("click", () => sendTest(subscription));
  actions.append(weatherPreview, alertsPreview, testSend);
  body.append(actions);

  item.append(header, body);
  return item;
}

function renderRules() {
  dom.rulesContainer.replaceChildren();
  const subscriptions = state.settings?.subscriptions || [];
  dom.rulesSummary.textContent = `${subscriptions.length} 条`;
  dom.subscriptionCount.textContent = String(
    subscriptions.filter((subscription) => subscription.enabled).length,
  );

  if (subscriptions.length === 0) {
    dom.rulesContainer.append(emptyState("暂无播报规则"));
    return;
  }

  subscriptions.forEach((subscription, index) => {
    dom.rulesContainer.append(renderRule(subscription, index));
  });
}

function renderDelivery() {
  dom.deliveryBody.replaceChildren();
  const records = state.deliveryStatus.slice(0, 50);
  dom.deliverySummary.textContent = records.length ? `${records.length} 条` : "暂无记录";

  if (records.length === 0) {
    const row = document.createElement("tr");
    const cell = createElement("td", "empty-state", "暂无发送记录");
    cell.colSpan = 6;
    row.append(cell);
    dom.deliveryBody.append(row);
    return;
  }

  records.forEach((record) => {
    const row = document.createElement("tr");
    const target = findTargetByUmo(record.target_umo);
    const status = record.status === "success" ? "成功" : "失败";
    const statusClass = record.status === "success" ? "status-success" : "status-danger";
    const statusCell = document.createElement("td");
    statusCell.append(createElement("span", `status-pill ${statusClass}`, status));
    row.append(
      createElement("td", "", formatTime(record.delivered_at || record.last_attempt_at)),
      createElement("td", "", target ? targetLabel(target) : record.target_umo || "--"),
      createElement("td", "", record.part === "image" ? "图片" : "文本"),
      statusCell,
      createElement("td", "", String(record.attempts || 0)),
      createElement("td", "cell-error", record.error || ""),
    );
    dom.deliveryBody.append(row);
  });
}

function markChanged(rerender = false) {
  setDirty(true);
  renderStatus();
  if (rerender) renderRules();
}

function buildSettingsPayload() {
  const pollInterval = Number(dom.pollIntervalInput.value);
  const subscriptions = state.settings.subscriptions.map((subscription) => ({
    id: String(subscription.id),
    target_umo: String(subscription.target_umo).trim(),
    enabled: Boolean(subscription.enabled),
    forecast_enabled: Boolean(subscription.forecast_enabled),
    forecast_cities: Array.from(new Set(subscription.forecast_cities)),
    forecast_times: Array.from(
      new Set(subscription.forecast_times.filter((value) => /^\d{2}:\d{2}$/.test(value))),
    ).slice(0, 4),
    alert_enabled: Boolean(subscription.alert_enabled),
    alert_cities: Array.from(new Set(subscription.alert_cities)),
    alert_types: Array.from(new Set(subscription.alert_types)),
  }));

  const payload = {
    revision: state.revision,
    enabled: dom.enabledInput.checked,
    source_mode: dom.sourceModeInput.value,
    poll_interval_seconds: pollInterval,
    request_timeout_seconds: Number(dom.requestTimeoutInput.value),
    request_attempts: Number(dom.requestAttemptsInput.value),
    max_message_length: Number(dom.maxMessageLengthInput.value),
    forecast_grace_minutes: Number(dom.forecastGraceMinutesInput.value),
    fallback_recent_hours: Number(dom.fallbackRecentHoursInput.value),
    state_retention_days: Number(dom.stateRetentionDaysInput.value),
    state_max_entries: Number(dom.stateMaxEntriesInput.value),
    alert_title_prefix: dom.alertTitlePrefixInput.value.trim(),
    weather_title_prefix: dom.weatherTitlePrefixInput.value.trim(),
    send_source_footer: dom.sendSourceFooterInput.checked,
    verbose_logging: dom.verboseLoggingInput.checked,
    taiwan_enabled: dom.taiwanEnabledInput.checked,
    taiwan_poll_interval_seconds: Number(dom.taiwanPollIntervalInput.value),
    manual_targets: dom.manualTargetsInput.value
      .split(String.fromCharCode(10))
      .map((item) => item.trim())
      .filter(Boolean),
    default_forecast_times: csvList(dom.defaultForecastTimesInput.value),
    default_alert_types: csvList(dom.defaultAlertTypesInput.value),
    default_cities: parseRegionInput(dom.defaultCitiesInput.value),
    target_whitelist: [],
    target_blacklist: [],
    city_whitelist: [],
    city_blacklist: [],
    weather_target_whitelist: dom.weatherTargetWhitelistInput.value
      .split(String.fromCharCode(10))
      .map((item) => item.trim())
      .filter(Boolean),
    weather_target_blacklist: dom.weatherTargetBlacklistInput.value
      .split(String.fromCharCode(10))
      .map((item) => item.trim())
      .filter(Boolean),
    weather_city_whitelist: parseRegionInput(dom.weatherCityWhitelistInput.value),
    weather_city_blacklist: parseRegionInput(dom.weatherCityBlacklistInput.value),
    alert_target_whitelist: dom.alertTargetWhitelistInput.value
      .split(String.fromCharCode(10))
      .map((item) => item.trim())
      .filter(Boolean),
    alert_target_blacklist: dom.alertTargetBlacklistInput.value
      .split(String.fromCharCode(10))
      .map((item) => item.trim())
      .filter(Boolean),
    alert_city_whitelist: parseRegionInput(dom.alertCityWhitelistInput.value),
    alert_city_blacklist: parseRegionInput(dom.alertCityBlacklistInput.value),
    alert_type_whitelist: csvList(dom.alertTypeWhitelistInput.value),
    alert_type_blacklist: csvList(dom.alertTypeBlacklistInput.value),
    command_register_enabled: dom.commandRegisterEnabledInput.checked,
    command_unregister_enabled: dom.commandUnregisterEnabledInput.checked,
    command_weather_enabled: dom.commandWeatherEnabledInput.checked,
    command_status_enabled: dom.commandStatusEnabledInput.checked,
    command_test_enabled: dom.commandTestEnabledInput.checked,
    command_test_weather_enabled: dom.commandTestWeatherEnabledInput.checked,
    command_test_alert_enabled: dom.commandTestAlertEnabledInput.checked,
    subscriptions,
  };

  const apiKey = dom.apiKeyInput.value.trim();
  if (apiKey) payload.api_key = apiKey;
  else if (dom.clearApiKeyInput.checked) payload.api_key = "";
  return payload;
}

function validateSettings(payload) {
  if (!Number.isInteger(payload.poll_interval_seconds)) {
    return "轮询间隔必须是整数。";
  }
  if (payload.poll_interval_seconds < 60 || payload.poll_interval_seconds > 600) {
    return "轮询间隔必须介于 60 至 600 秒。";
  }

  const integerRanges = [
    ["请求超时（秒）", payload.request_timeout_seconds, 5, 120],
    ["请求重试次数", payload.request_attempts, 1, 5],
    ["单条消息最大长度", payload.max_message_length, 200, 5000],
    ["天气补发时间窗（分钟）", payload.forecast_grace_minutes, 0, 180],
    ["备用接口最近小时", payload.fallback_recent_hours, 1, 72],
    ["运行状态保留天数", payload.state_retention_days, 1, 365],
    ["运行状态最大条数", payload.state_max_entries, 100, 20000],
    ["台湾轮询间隔（秒）", payload.taiwan_poll_interval_seconds, 120, 3600],
  ];
  for (const [label, value, minimum, maximum] of integerRanges) {
    if (!Number.isInteger(value) || value < minimum || value > maximum) {
      return `${label}必须是 ${minimum} 至 ${maximum} 的整数。`;
    }
  }
  const targetPattern = new RegExp(
    "^[^:]+:(group|groupmessage|private|friend|friendmessage):.+$",
    "i",
  );
  for (const [label, list] of [
    ["手动推送目标", payload.manual_targets],
    ["日常天气目标白名单", payload.weather_target_whitelist],
    ["日常天气目标黑名单", payload.weather_target_blacklist],
    ["预警目标白名单", payload.alert_target_whitelist],
    ["预警目标黑名单", payload.alert_target_blacklist],
  ]) {
    for (const target of list) {
      if (!targetPattern.test(target)) {
        return `${label} UMO 格式无效：${target}`;
      }
    }
  }
  if (!payload.alert_title_prefix) return "预警标题前缀不能为空。";
  if (!payload.weather_title_prefix) return "天气标题前缀不能为空。";
  if (
    !payload.default_forecast_times.length ||
    payload.default_forecast_times.some((value) => !/^\d{2}:\d{2}$/.test(value))
  ) {
    return "默认天气时间格式必须为 HH:MM。";
  }
  if (!payload.default_alert_types.length) return "默认灾害类型至少选择一个。";
  if (!payload.default_cities.length) return "默认城市至少选择一个。";

  const registeredUmos = new Set(state.targets.map((target) => target.target_umo));
  const selectedUmos = new Set();
  for (const [index, subscription] of payload.subscriptions.entries()) {
    if (!subscription.target_umo || !registeredUmos.has(subscription.target_umo)) {
      return `第 ${index + 1} 条规则尚未选择有效的推送目标。`;
    }
    if (selectedUmos.has(subscription.target_umo)) {
      return `「${targetLabel(findTargetByUmo(subscription.target_umo))}」有重复规则。`;
    }
    selectedUmos.add(subscription.target_umo);
    if (!subscription.forecast_enabled && !subscription.alert_enabled) {
      return `第 ${index + 1} 条规则的日常天气和天气预警不能同时关闭。`;
    }
    if (subscription.forecast_enabled && subscription.forecast_cities.length === 0) {
      return `第 ${index + 1} 条规则已启用日常天气，但未选择城市。`;
    }
    if (subscription.forecast_enabled && subscription.forecast_times.length === 0) {
      return `第 ${index + 1} 条规则已启用日常天气，但未设置播报时间。`;
    }
    if (subscription.alert_enabled && subscription.alert_types.length === 0) {
      return `第 ${index + 1} 条规则已启用天气预警，但未选择预警类型。`;
    }
  }
  return "";
}

async function loadState(force = false) {
  if (state.busy) return;
  if (state.dirty && !force) {
    const accepted = await requestConfirmation(
      "放弃未保存变更",
      "重新整理将捨棄目前尚未保存的设定。",
      "捨棄並重新整理",
    );
    if (!accepted) return;
  }

  setBusy(true);
  clearError();
  setStatusPill(dom.connectionState, "同步中", "neutral");
  try {
    applyState(await apiGet("state"));
    setStatusPill(dom.connectionState, "已同步", "success");
  } catch (error) {
    showError(error?.message || error);
  } finally {
    setBusy(false);
  }
}

async function saveSettings() {
  if (state.busy) return;
  const payload = buildSettingsPayload();
  const validationError = validateSettings(payload);
  if (validationError) {
    showToast(validationError);
    return;
  }

  setBusy(true);
  clearError();
  setStatusPill(dom.connectionState, "保存中", "neutral");
  try {
    const result = await apiPost("settings", payload);
    if (result?.ok === false) throw new Error(result.message || "保存失败");
    state.revision = Number(result?.revision || state.revision + 1);
    setDirty(false);
    showToast(result?.message || "设置已保存");
    setBusy(false);
    await loadState(true);
  } catch (error) {
    showError(error?.message || error);
  } finally {
    setBusy(false);
  }
}

async function testSource() {
  if (state.busy) return;
  const requestedSource = dom.sourceTestInput.value;
  const testingApi =
    requestedSource === "api" ||
    (requestedSource === "current" &&
      (state.sourceState.active_source === "api" ||
        state.sourceState.requested_mode === "api"));
  const hasPendingKeyChange =
    dom.apiKeyInput.value.trim() !== "" || dom.clearApiKeyInput.checked;
  if (testingApi && hasPendingKeyChange) {
    showToast("授权码变更尚未保存，请先保存设置。");
    return;
  }
  dom.sourceTestButton.disabled = true;
  dom.sourceTestResult.hidden = false;
  dom.sourceTestResult.textContent = "测试中…";
  try {
    const result = await apiPost("source/test", {
      source: requestedSource,
    });
    const details = [
      result?.ok === false ? "失败" : "成功",
      sourceLabel(result?.source),
      result?.latency_ms != null ? `${result.latency_ms} ms` : "",
      result?.item_count != null ? `${result.item_count} 条` : "",
      result?.message || "",
    ].filter(Boolean);
    dom.sourceTestResult.textContent = details.join(" · ");
  } catch (error) {
    dom.sourceTestResult.textContent = `失败 · ${error?.message || error}`;
  } finally {
    dom.sourceTestButton.disabled = false;
  }
}

async function testTaiwanSource() {
  if (state.busy) return;
  const hasPendingKeyChange =
    dom.apiKeyInput.value.trim() !== "" || dom.clearApiKeyInput.checked;
  if (hasPendingKeyChange) {
    showToast("授权码变更尚未保存，请先保存设置。");
    return;
  }
  dom.taiwanTestButton.disabled = true;
  dom.taiwanTestResult.hidden = false;
  dom.taiwanTestResult.textContent = "测试中…";
  try {
    const result = await apiPost("taiwan/test", {});
    const details = [
      result?.ok === false ? "失败" : "成功",
      result?.latency_ms != null ? `${result.latency_ms} ms` : "",
      result?.count != null ? `${result.count} 个县市` : "",
      result?.message || "",
    ].filter(Boolean);
    dom.taiwanTestResult.textContent = details.join(" · ");
  } catch (error) {
    dom.taiwanTestResult.textContent = `失败 · ${error?.message || error}`;
  } finally {
    dom.taiwanTestButton.disabled = false;
  }
}

async function previewSubscription(subscription, kind) {
  const city =
    kind === "weather"
      ? subscription.forecast_cities[0]
      : subscription.alert_cities[0];
  dom.previewTitle.textContent = kind === "weather" ? "天气消息预览" : "气象预警预览";
  dom.previewMeta.textContent = "产生中…";
  dom.previewContent.replaceChildren();
  dom.previewDialog.showModal();
  try {
    const result = await apiPost("preview", {
      kind,
      city,
      source: "current",
    });
    if (result?.ok === false) throw new Error(result.message || "无法产生预覽");
    dom.previewMeta.textContent = `${sourceLabel(result?.source)} · ${formatTime(result?.generated_at)}`;
    const messages = asArray(result?.messages);
    if (messages.length === 0) {
      dom.previewContent.append(emptyState("目前沒有可预覽内容"));
      return;
    }
    messages.forEach((message) => {
      dom.previewContent.append(createElement("pre", "preview-message", message));
    });
  } catch (error) {
    dom.previewMeta.textContent = "预覽失败";
    dom.previewContent.append(emptyState(error?.message || String(error)));
  }
}

async function sendTest(subscription) {
  const target = findTargetByUmo(subscription.target_umo);
  if (!target) {
    showToast("請先选擇有效的已登记群组");
    return;
  }
  const accepted = await requestConfirmation(
    "发送测试消息",
    `测试讯息将立即传送至「${targetLabel(target)}」。`,
    "确认发送",
  );
  if (!accepted) return;

  try {
    const result = await apiPost("test-send", { target_id: targetId(target) });
    if (result?.ok === false) throw new Error(result.message || "发送失败");
    showToast(`${result?.message || "测试消息已发送"} · ${formatTime(result?.sent_at)}`);
    await loadState(true);
  } catch (error) {
    showToast(`测试发送失败：${error?.message || error}`);
  }
}

async function deleteTarget(target) {
  if (state.dirty) {
    showToast("请先保存或刷新未保存的设置，再移除群组。");
    return;
  }
  const subscriptions = state.settings.subscriptions.filter(
    (subscription) => subscription.target_umo === target.target_umo,
  );
  const suffix = subscriptions.length
    ? `\n同时会移除 ${subscriptions.length} 条关聯播报规则。`
    : "";
  const accepted = await requestConfirmation(
    "移除已登记群组",
    `确定移除「${targetLabel(target)}」？${suffix}`,
    "移除",
  );
  if (!accepted) return;

  try {
    const result = await apiPost("targets/delete", {
      target_id: targetId(target),
      revision: state.revision,
    });
    if (result?.ok === false) throw new Error(result.message || "移除失败");
    state.settings.subscriptions = state.settings.subscriptions.filter(
      (subscription) => subscription.target_umo !== target.target_umo,
    );
    showToast(result?.message || "群组已移除");
    await loadState(true);
  } catch (error) {
    showToast(`移除失败：${error?.message || error}`);
  }
}

function addRule() {
  const used = new Set(
    state.settings.subscriptions.map((subscription) => subscription.target_umo),
  );
  const target = state.targets.find((candidate) => !used.has(candidate.target_umo));
  if (!target) {
    showToast("所有已登记群组都已有播报规则");
    return;
  }
  state.settings.subscriptions.push(defaultSubscription(target));
  markChanged(true);
}

function bindEvents() {
  dom.refreshButton.addEventListener("click", () => loadState(false));
  dom.saveButton.addEventListener("click", saveSettings);
  dom.addRuleButton.addEventListener("click", addRule);
  dom.sourceTestButton.addEventListener("click", testSource);
  dom.taiwanTestButton.addEventListener("click", testTaiwanSource);
  dom.previewClose.addEventListener("click", () => dom.previewDialog.close());

  [
    dom.enabledInput,
    dom.sourceModeInput,
    dom.pollIntervalInput,
    dom.manualTargetsInput,
    dom.requestTimeoutInput,
    dom.requestAttemptsInput,
    dom.maxMessageLengthInput,
    dom.forecastGraceMinutesInput,
    dom.fallbackRecentHoursInput,
    dom.stateRetentionDaysInput,
    dom.stateMaxEntriesInput,
    dom.alertTitlePrefixInput,
    dom.weatherTitlePrefixInput,
    dom.sendSourceFooterInput,
    dom.verboseLoggingInput,
    dom.defaultForecastTimesInput,
    dom.defaultAlertTypesInput,
    dom.defaultCitiesInput,
    dom.weatherTargetWhitelistInput,
    dom.weatherTargetBlacklistInput,
    dom.weatherCityWhitelistInput,
    dom.weatherCityBlacklistInput,
    dom.alertTargetWhitelistInput,
    dom.alertTargetBlacklistInput,
    dom.alertCityWhitelistInput,
    dom.alertCityBlacklistInput,
    dom.alertTypeWhitelistInput,
    dom.alertTypeBlacklistInput,
    dom.commandRegisterEnabledInput,
    dom.commandUnregisterEnabledInput,
    dom.commandWeatherEnabledInput,
    dom.commandStatusEnabledInput,
    dom.commandTestEnabledInput,
    dom.commandTestWeatherEnabledInput,
    dom.commandTestAlertEnabledInput,
    dom.apiKeyInput,
    dom.clearApiKeyInput,
  ].forEach((input) => input.addEventListener("input", () => markChanged()));

  window.addEventListener("beforeunload", (event) => {
    if (!state.dirty) return;
    event.preventDefault();
    event.returnValue = "";
  });
}

async function start() {
  bindEvents();
  if (!bridge) {
    showError("无法连接 AstrBot Plugin Page bridge");
    return;
  }
  try {
    await bridge.ready();
    await loadState(true);
  } catch (error) {
    showError(error?.message || error);
  }
}

start();
