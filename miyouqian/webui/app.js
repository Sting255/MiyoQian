const gameOptions = [
  ["genshin", "原神"],
  ["starrail", "星穹铁道"],
  ["zzz", "绝区零"],
  ["honkai3rd", "崩坏3"],
  ["tears", "未定事件簿"],
  ["honkai2", "崩坏学园2"],
];

const cloudGameOptions = [
  ["genshin", "云原神", false, ""],
  ["zzz", "云绝区零", false, ""],
  [
    "starrail",
    "云星穹铁道",
    true,
    "云星穹铁道是版本更新赠送 600 分钟，不需要每日签到获取时长",
  ],
];

const pushChannelOptions = [
  ["pushplus", "pushplus"],
  ["telegram", "Telegram"],
  ["dingrobot", "钉钉机器人"],
  ["feishubot", "飞书机器人"],
  ["email", "邮箱"],
  ["qq", "QQ推送"]
];

const captchaChannelOptions = [
  ["local", "本地识别(免费，需本机 Chrome)"],
  ["damagou", "打码狗(成本≈0.01元/次)"],
];
const bbsInteractionDisabledReason =
  "米游社改版，社区互动已无法获取米游币，待新获取方式更新~";

let config = null;
let savedConfig = null;
let toastTimer = null;
let autoSaveTimer = null;
let isSavingConfig = false;
let configSaveQueue = Promise.resolve();
let configEditVersion = 0;
let configSavedVersion = 0;
let pendingConfigSaves = 0;
let configLoadSeq = 0;
let configConflict = false;
let lastLoginStatus = "";
let activeLoginIndex = null;
let localLoginPanel = null;
let loginCountdownTimer = null;
let loginErrorCollapseTimer = null;
let editingAccountIndex = null;
let expandedCloudAccounts = new Set();
let expandedTaskAccounts = new Set();
let editingPushProviders = new Set();
let editingCaptchaProviders = new Set();
let logsPinnedToBottom = true;
let statusPollTimer = null;
let statusRequest = null;
let statusCache = {};
let guideAccountId = "";
let guideDismissed = false;
try { guideDismissed = localStorage.getItem("myq-guide-dismissed") === "1"; } catch {}
let authCheckInFlight = false;
let consoleReady = false;
let consoleLocking = false;
const pendingPreferences = new Map();
const preferenceFields = {
  scheduleEnable: ["每日自动执行", "schedule", "enable"],
  scheduleTime: ["执行时间", "schedule", "time"],
  scheduleJitter: ["随机延后分钟", "schedule", "jitter_minutes"],
  runOnStart: ["启动后执行一次", "schedule", "run_on_start"],
  accountGapEnable: ["账号间等待", "account_gap", "enable"],
  accountGapMin: ["最短等待分钟", "account_gap", "min_minutes"],
  accountGapMax: ["最长等待分钟", "account_gap", "max_minutes"],
  gameCheckin: ["游戏社区签到", "features", "game_checkin"],
  cloudGameCheckin: ["云游戏签到", "features", "cloud_game_checkin"],
  bbsTasks: ["米游币任务", "features", "bbs_tasks"],
  bbsCheckin: ["社区签到", "bbs", "checkin"],
  pushErrorOnly: ["仅失败时推送", "push", "error_only"],
  pushPerAccount: ["逐账号推送", "push", "per_account"],
};
const sessionEvents = typeof BroadcastChannel === "function" ? new BroadcastChannel("myq-session") : null;
let activeView = "dashboard";
let shopGoods = [];
let shopGames = [{ key: "", name: "全部分区" }];
let shopSelectedGame = "";
let shopOpenPlans = new Set();
let shopRequestInFlight = false;
let shopGoodsLoading = false;
let shopGoodsError = false;
let shopGoodsUpdated = "";
let shopGoodsLoadSeq = 0;
let shopAccount = null;
let shopAccountAutoSelect = true;
let shopBalanceState = null;
const shopBalanceRequests = new Map();
const shopLastBalances = new Map();
const SHOP_BALANCE_MAX_AGE = 5 * 60_000;
let shopExchangeNowGoodsId = "";
let shopPlanAddressCache = new Map();
let addressRequests = new Map();
let shopCurrentPage = 1;          // 当前页码，从1开始
const SHOP_PAGE_SIZE = 4;        // 每页显示商品数


const $ = (id) => document.getElementById(id);
let loginClientId = "";

async function api(path, options = {}) {
  if (!loginClientId) {
    const bytes = crypto.getRandomValues(new Uint8Array(24));
    loginClientId = Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("");
  }
  const timedRead = !options.method && (path.startsWith("/api/status") || path === "/api/config" || path === "/api/auth/status");
  const response = await fetch(path, {
    signal: timedRead ? AbortSignal.timeout?.(15000) : undefined,
    ...options,
    headers: { "Content-Type": "application/json", ...options.headers, "X-MyQ-Client": loginClientId },
  });
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401 && !$("authOverlay")) lockConsole(true);
    const error = new Error(data.error || "请求失败");
    error.status = response.status;
    error.code = data.code || "";
    error.aigis = data.aigis;
    error.data = data;
    throw error;
  }
  return data;
}

function showToast(message) {
  const toast = $("toast");
  toast.textContent = message;
  toast.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("show"), 2200);
}

async function loadConfig() {
  if (hasPendingConfigEdits() || config?.accounts.some(account => account._draft)) return;
  const version = configEditVersion;
  const seq = ++configLoadSeq;
  const incoming = await api("/api/config");
  if (seq !== configLoadSeq || version !== configEditVersion || hasPendingConfigEdits()
      || config?.accounts.some(account => account._draft)) return;
  const localEdits = config && (editingAccountIndex !== null || editingPushProviders.size || editingCaptchaProviders.size
    || config.accounts.some(account => account._edit_name !== undefined))
    ? collectConfig() : null;
  const editedAccount = localEdits?.accounts[editingAccountIndex];
  savedConfig = incoming;
  config = JSON.parse(JSON.stringify(incoming));
  if (localEdits) {
    for (const [section, providers] of [["push", editingPushProviders], ["captcha", editingCaptchaProviders]]) {
      const staged = localEdits[section].channels.filter(channel => providers.has(channel.provider));
      config[section].channels = config[section].channels
        .filter(channel => !staged.some(item => item.provider === channel.provider)).concat(staged);
    }
    const index = editedAccount ? config.accounts.findIndex(account => account.account_id === editedAccount.account_id) : -1;
    editingAccountIndex = index < 0 ? null : index;
    for (const account of config.accounts) {
      const local = localEdits.accounts.find(item => item.account_id === account.account_id);
      if (local?._edit_name !== undefined) account._edit_name = local._edit_name;
    }
  }
  statusCache.snapshot = "";
  delete statusCache.shop_exchange;
  shopPlanAddressCache.clear();
  addressRequests = new Map();
  configConflict = false;
  showConfigSaveError("");
  config.accounts = (config.accounts || []).map((account) => ({
    ...account,
    _draft: false,
  }));
  expandedTaskAccounts = new Set(
    config.accounts
      .map((account, index) => (hasAccountTasks(account) ? index : -1))
      .filter((index) => index >= 0),
  );
  renderConfig();
}

function renderConfig() {
  $("scheduleEnable").checked = Boolean(config.schedule?.enable ?? true);
  $("scheduleTime").value = config.schedule?.time || "09:00";
  $("scheduleJitter").value = config.schedule?.jitter_minutes ?? 45;
  $("runOnStart").checked = Boolean(config.schedule?.run_on_start ?? false);
  const gap = config.account_gap || {};
  $("accountGapEnable").checked = Boolean(gap.enable ?? true);
  $("accountGapMin").value = gap.min_minutes ?? 60;
  $("accountGapMax").value = gap.max_minutes ?? 120;
  renderScheduleSummary();

  $("gameCheckin").checked = Boolean(config.features?.game_checkin ?? true);
  $("cloudGameCheckin").checked = Boolean(
    config.features?.cloud_game_checkin ?? false,
  );
  $("bbsTasks").checked = Boolean(config.features?.bbs_tasks ?? false);
  $("bbsCheckin").checked = Boolean(config.bbs?.checkin ?? true);
  $("bbsRead").checked = false;
  $("bbsLike").checked = false;
  $("bbsShare").checked = false;
  setBbsInteractionDisabled();

  $("pushErrorOnly").checked = Boolean(config.push?.error_only ?? false);
  $("pushPerAccount").checked = Boolean(config.push?.per_account ?? false);
  $("captchaMaxRetries").value = config.captcha?.max_retries ?? 3;

  const guard = config.ip_guard || {};
  $("ipGuardEnable").checked = Boolean(guard.enable ?? true);
  $("ipGuardInterval").value = Math.max(
    1,
    Math.round((guard.check_interval ?? 300) / 60),
  );
  $("ipGuardMaxWait").value = Math.max(
    0,
    Math.round((guard.max_wait ?? 7200) / 60),
  );
  $("ipGuardNotify").checked = Boolean(guard.notify ?? true);
  $("ipGuardBlockOnError").checked = String(guard.on_error || "allow") === "block";
  renderIpGuardSummary();
  renderGames();
  renderCloudGames();
  renderPushChannels();
  renderCaptchaChannels();
  updateTaskDependencyState();
  renderAccounts();
  renderDevice();
  renderShopConfig();
}

function renderDevice() {
  const device = config.device || {};
  const nameNode = $("deviceName");
  if (nameNode) {
    nameNode.textContent = device.name
      ? `${device.name}（${device.model || "-"}）`
      : "未设置";
  }
  if ($("deviceId")) $("deviceId").textContent = device.id || "-";
  if ($("deviceFp")) $("deviceFp").textContent = device.fp || "-";
  const source = $("deviceFpSource");
  if (source) {
    if (!device.id || !device.fp) source.textContent = "缺少设备 ID 或 FP，请检查配置";
    else if (!/^[0-9a-f]{13}$/i.test(String(device.fp).trim())) source.textContent = "FP 格式异常，请检查配置";
    else source.textContent = device.fp_source === "server" ? "配置标记为服务器签发" : "未确认服务器签发";
  }
  if ($("deviceSummary")) {
    $("deviceSummary").textContent = device.name
      ? `${device.name} · ${device.model || "-"}`
      : "查看当前机型";
  }
  const select = $("devicePreset");
  if (!select) return;
  const current = device.name || "";
  select.innerHTML = (device.presets || [])
    .map((preset) => {
      const name = preset?.name || "";
      const model = preset?.model || "";
      return `<option value="${escapeAttr(name)}" ${name === current ? "selected" : ""}>${escapeHtml(`${name}（${model}）`)}</option>`;
    })
    .join("");
}

async function rerollDevice(preset) {
  const operation = configSaveQueue.then(async () => {
    if (configConflict) throw new Error("请先处理配置冲突，再更换设备");
    const result = await api("/api/device/reroll", {
      method: "POST",
      body: JSON.stringify({ preset, _revision: config._revision }),
    });
    config.device = { ...config.device, ...result.device, fp_source: "" };
    delete config.device.fp_time;
    config._revision = result._revision;
    config._non_shop_revision = result._non_shop_revision;
    statusCache.snapshot = "";
    delete statusCache.shop_exchange;
    renderDevice();
    return result.device;
  });
  configSaveQueue = operation.catch(() => {});
  return operation;
}

function renderGames() {
  const enabled = new Set(config.games?.enabled || []);
  $("gameChips").innerHTML = gameOptions
    .map(
      ([key, label]) => `
        <label class="chip">
          <input type="checkbox" data-game="${key}" data-autosave ${enabled.has(key) ? "checked" : ""} />
          <span>${label}</span>
        </label>
      `,
    )
    .join("");
  updateTaskDependencyState();
}

function renderCloudGames() {
  const enabled = new Set(config.cloud_games?.enabled || []);
  $("cloudGameChips").innerHTML = cloudGameOptions
    .map(([key, label, disabled, reason]) => {
      const title = reason ? ` title="${escapeAttr(reason)}"` : "";
      return `
        <label class="chip ${disabled ? "disabled" : ""}"${title}>
          <input type="checkbox" data-cloud-game="${key}" data-autosave ${enabled.has(key) ? "checked" : ""} ${disabled ? 'data-cloud-game-disabled="1" disabled' : ""} />
          <span>${label}</span>
        </label>
      `;
    })
    .join("");
  updateTaskDependencyState();
}

function updateTaskDependencyState() {
  const gameEnabled = $("gameCheckin").checked;
  const cloudEnabled = $("cloudGameCheckin").checked;
  const bbsEnabled = $("bbsTasks").checked;
  setTaskGroupDisabled("gameTaskGroup", "[data-game]", !gameEnabled);
  setTaskGroupDisabled(
    "cloudGameTaskGroup",
    "[data-cloud-game]:not([data-cloud-game-disabled])",
    !cloudEnabled,
  );
  updateAccountCloudGameInputs();
  setTaskGroupDisabled(
    "bbsTaskGroup",
    "#bbsCheckin",
    !bbsEnabled,
  );
  setBbsInteractionDisabled();
  updateAccountTaskInputs();
}

function setTaskGroupDisabled(groupId, selector, disabled) {
  const group = $(groupId);
  if (!group) return;
  group.classList.toggle("is-disabled", disabled);
  group.querySelectorAll(selector).forEach((input) => {
    input.disabled = disabled;
  });
}

function setBbsInteractionDisabled() {
  ["bbsRead", "bbsLike", "bbsShare"].forEach((id) => {
    const input = $(id);
    if (!input) return;
    input.checked = false;
    input.disabled = true;
    const row = input.closest(".check-row");
    if (row) {
      row.classList.add("disabled");
      row.title = bbsInteractionDisabledReason;
    }
  });
}

function updateAccountCloudGameInputs() {
  document.querySelectorAll(".account-cloud").forEach((section) => {
    section.classList.remove("is-disabled");
  });
  document.querySelectorAll("[data-account-cloud-token]").forEach((input) => {
    const isStarrail = input.dataset.accountCloudToken === "starrail";
    input.disabled = isStarrail;
  });
}

function renderPushChannels() {
  const channels = config.push?.channels || [];
  const byProvider = new Map(
    channels.map((channel) => [channel.provider, channel]),
  );
  $("pushChannels").innerHTML = pushChannelOptions
    .map(([provider, label]) => {
      const channel = byProvider.get(provider);
      const enabled = Boolean(channel?.enable);
      const editing = editingPushProviders.has(provider);
      const configured = hasPushChannelConfig(channel);
      const testable = !editing && savedConfig?.push?.channels?.some(item => item.provider === provider && item.enable);
      return `
        <div class="push-channel" data-push-provider="${provider}">
          <div class="push-channel-main">
            <label class="check-row push-channel-toggle">
              <input type="checkbox" data-push-toggle="${provider}" ${enabled ? "checked" : ""} />
              <span>${label}</span>
            </label>
            <div class="push-channel-actions">
              ${testable ? `<button class="ghost" type="button" data-test-push="${provider}" title="向此渠道接收端发送测试消息">测试此渠道</button>` : ""}
              ${
                configured && !editing
                  ? `<button class="ghost icon-only" type="button" data-edit-push="${provider}" title="编辑${label}配置">
                      <svg><use href="#i-edit"></use></svg>
                    </button>`
                  : ""
              }
              ${
                editing
                  ? `<button class="primary" type="button" data-save-push="${provider}" title="保存${label}配置">
                      <svg><use href="#i-save"></use></svg>
                      <span>保存</span>
                    </button>`
                  : ""
              }
            </div>
          </div>
          ${editing ? pushChannelFields(provider, channel || emptyPushChannel(provider)) : pushChannelHiddenFields(channel)}
        </div>
      `;
    })
    .join("");
  bindPushChannelEvents();
  renderSaveStatus();
}

function bindPushChannelEvents() {
  document.querySelectorAll("[data-test-push]").forEach(button => {
    button.addEventListener("click", async () => {
      button.disabled = true;
      try { await testPushNow(button.dataset.testPush); }
      catch (error) { showToast(error.message); }
      finally { button.disabled = false; }
    });
  });
  document.querySelectorAll("[data-push-toggle]").forEach((input) => {
    input.addEventListener("change", () => toggleChannel("push", input.dataset.pushToggle, input));
  });
  document.querySelectorAll("[data-edit-push]").forEach((button) => {
    button.addEventListener("click", () => {
      collectConfig();
      editingPushProviders.add(button.dataset.editPush);
      renderPushChannels();
    });
  });
  document.querySelectorAll("[data-save-push]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        collectConfig();
        await saveChannel("push", findPushChannel(button.dataset.savePush), "推送通道已保存");
      } catch (error) {
        showToast(error.message);
      }
    });
  });
}

function pushChannelFields(provider, channel) {
  const common = {
    token: channel.token || "",
    webhook: channel.webhook || "",
    topic: channel.topic || "",
    chat_id: channel.chat_id || "",
    secret: channel.secret || "",
    push_url: channel.push_url || "",
    access_token: channel.access_token || "",
    send_id: channel.send_id || "",
    msg_type: channel.msg_type || "",
    smtp_host: channel.smtp_host || "",
    smtp_port: channel.smtp_port || 465,
    smtp_user: channel.smtp_user || "",
    smtp_password: channel.smtp_password || "",
    mail_from: channel.mail_from || "",
    mail_to: channel.mail_to || "",
    smtp_ssl: channel.smtp_ssl ?? true,
  };
  const field = (name, label, type = "text") => `
    <label>
      <span>${label}</span>
      <input data-push-field="${name}" type="${type}" value="${escapeAttr(common[name] || "")}" autocomplete="off" />
    </label>
  `;
  const selectBox = (name, label, options) => `
  <label>
    <span>${label}</span>
    <div class="select-wrapper">
        <select data-push-field="${name}">
            ${Object.entries(options).map(([value, text]) => `
            <option value="${escapeAttr(value)}" ${String(value) === String(common[name] || "") ? "selected" : ""}>${escapeHtml(text)}</option>
            `).join("")}
        </select>
    <svg class="select-arrow" width="12" height="8" aria-hidden="true">
        <use href="#arrow-down"/>
    </svg>
    </div>
  </label>
`;
  const checkbox = (name, label) => `
    <label class="check-row">
      <input data-push-field="${name}" type="checkbox" ${common[name] ? "checked" : ""} />
      <span>${label}</span>
    </label>
  `;
  const fields = {
    pushplus: [
      field("token", "Token", "password"),
      field("topic", "群组编码")
    ],
    qq: [
      field("push_url", "HTTP API", "text"),
      field("access_token", "Access Token", "text"),
      field("send_id", "Group ID / User ID", "text"),
      selectBox("msg_type", "推送方式", { group: "QQ群", private: "私信" })
    ],
    telegram: [
      field("token", "Bot Token", "password"),
      field("chat_id", "Chat ID"),
    ],
    dingrobot: [
      field("webhook", "Webhook", "password"),
      field("secret", "加签 Secret", "password"),
    ],
    feishubot: [field("webhook", "Webhook", "password")],
    email: [
      field("smtp_host", "SMTP 服务器"),
      field("smtp_port", "SMTP 端口", "number"),
      field("smtp_user", "邮箱账号"),
      field("smtp_password", "邮箱授权码", "password"),
      field("mail_from", "发件人"),
      field("mail_to", "收件人"),
      checkbox("smtp_ssl", "使用 SSL"),
    ],
  };

  return `<div class="push-channel-fields form-grid two compact">${(fields[provider] || []).join("")}</div>`;
}

function pushChannelHiddenFields(channel) {
  if (!channel) return "";
  return Object.entries(cleanPushChannel(channel))
    .filter(([key]) => key !== "provider" && key !== "enable")
    .map(
      ([key, value]) =>
        `<input data-push-field="${key}" type="hidden" value="${escapeAttr(value ?? "")}" />`,
    )
    .join("");
}

function emptyPushChannel(provider) {
  return cleanPushChannel({ provider, enable: true });
}

function upsertPushChannel(channel) {
  config.push = config.push || {};
  config.push.channels = config.push.channels || [];
  const index = config.push.channels.findIndex(
    (item) => item.provider === channel.provider,
  );
  if (index === -1) {
    config.push.channels.push(channel);
  } else {
    config.push.channels[index] = {
      ...config.push.channels[index],
      ...channel,
    };
  }
}

function findPushChannel(provider) {
  return (
    (config.push?.channels || []).find((item) => item.provider === provider) ||
    null
  );
}

function hasPushChannelConfig(channel) {
  if (!channel) return false;
  const configKeys = [
    "token",
    "webhook",
    "topic",
    "chat_id",
    "secret",
    "push_url",
    "access_token",
    "send_id",
    "msg_type",
    "smtp_host",
    "smtp_user",
    "smtp_password",
    "mail_from",
    "mail_to",
  ];
  return configKeys.some((key) => String(channel[key] || "").trim());
}

function pushChannelFieldNames(provider) {
  const fields = {
    pushplus: ["token", "topic"],
    qq: ["push_url", "access_token", "send_id", "msg_type"],
    telegram: ["token", "chat_id"],
    dingrobot: ["webhook", "secret"],
    feishubot: ["webhook"],
    email: [
      "smtp_host",
      "smtp_port",
      "smtp_user",
      "smtp_password",
      "mail_from",
      "mail_to",
      "smtp_ssl",
    ],
  };
  return fields[provider] || [];
}

function cleanPushChannel(channel) {
  const provider = channel.provider;
  const cleaned = {
    provider,
    enable: Boolean(channel.enable),
  };
  pushChannelFieldNames(provider).forEach((key) => {
    if (key === "smtp_port") {
      cleaned[key] = Number(channel[key] || 465);
    } else if (key === "smtp_ssl") {
      cleaned[key] = channel[key] === undefined ? true : Boolean(channel[key]);
    } else {
      cleaned[key] = String(channel[key] || "").trim();
    }
  });
  return cleaned;
}

function shouldSavePushChannel(channel) {
  if (channel.enable) return true;
  return pushChannelFieldNames(channel.provider).some((key) => {
    if (key === "smtp_ssl") return false;
    if (key === "smtp_port") return Number(channel[key] || 465) !== 465;
    return String(channel[key] || "").trim();
  });
}

function renderCaptchaChannels() {
  const channels = config.captcha?.channels || [];
  const mode = $("captchaMode");
  if (mode) {
    mode.textContent = config.ip_guard?.domestic_interface != null
      ? `验证码浏览器经国内专用网卡 ${config.ip_guard.domestic_interface} 出口，与签到请求保持同一 IP`
      : "遇到验证码时请查看任务提示";
  }
  const byProvider = new Map(
    channels.map((channel) => [channel.provider, channel]),
  );
  $("captchaChannels").innerHTML = captchaChannelOptions
    .map(([provider, label]) => {
      const channel = byProvider.get(provider);
      const enabled = Boolean(channel?.enable);
      const editing = editingCaptchaProviders.has(provider);
      const configured = hasCaptchaChannelConfig(channel);
      return `
        <div class="push-channel" data-captcha-provider="${provider}">
          <div class="push-channel-main">
            <label class="check-row push-channel-toggle">
              <input type="checkbox" data-captcha-toggle="${provider}" ${enabled ? "checked" : ""} />
              <span>${label}</span>
            </label>
            <div class="push-channel-actions">
              ${
                configured && !editing
                  ? `<button class="ghost icon-only" type="button" data-edit-captcha="${provider}" title="编辑${label}配置">
                      <svg><use href="#i-edit"></use></svg>
                    </button>`
                  : ""
              }
              ${
                editing
                  ? `<button class="primary" type="button" data-save-captcha="${provider}" title="保存${label}配置">
                      <svg><use href="#i-save"></use></svg>
                      <span>保存</span>
                    </button>`
                  : ""
              }
            </div>
          </div>
          ${editing ? captchaChannelFields(provider, channel || emptyCaptchaChannel(provider)) : captchaChannelHiddenFields(channel)}
        </div>
      `;
    })
    .join("");
  bindCaptchaChannelEvents();
  renderSaveStatus();
}

function bindCaptchaChannelEvents() {
  document.querySelectorAll("[data-captcha-toggle]").forEach((input) => {
    input.addEventListener("change", () => toggleChannel("captcha", input.dataset.captchaToggle, input));
  });
  document.querySelectorAll("[data-edit-captcha]").forEach((button) => {
    button.addEventListener("click", () => {
      collectConfig();
      editingCaptchaProviders.add(button.dataset.editCaptcha);
      renderCaptchaChannels();
    });
  });
  document.querySelectorAll("[data-save-captcha]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        collectConfig();
        await saveChannel("captcha", findCaptchaChannel(button.dataset.saveCaptcha), "验证码识别配置已保存");
      } catch (error) {
        showToast(error.message);
      }
    });
  });
}

async function toggleChannel(section, provider, input) {
  collectConfig();
  const isPush = section === "push";
  const saved = savedConfig?.[section]?.channels?.find(channel => channel.provider === provider);
  const empty = isPush ? emptyPushChannel(provider) : emptyCaptchaChannel(provider);
  const channel = { ...empty, ...saved, enable: input.checked };
  const configured = isPush ? hasPushChannelConfig(saved) : provider === "local" || hasCaptchaChannelConfig(saved);
  if (channel.enable && !configured) {
    if (isPush) {
      editingPushProviders.add(provider);
      upsertPushChannel({ ...channel, ...findPushChannel(provider), enable: true });
      renderPushChannels();
    } else {
      editingCaptchaProviders.add(provider);
      upsertCaptchaChannel({ ...channel, ...findCaptchaChannel(provider), enable: true });
      renderCaptchaChannels();
    }
    return;
  }
  input.disabled = true;
  try {
    const label = isPush ? "推送通道" : "验证码识别";
    await saveChannel(section, channel, `${label}已${channel.enable ? "启用" : "关闭"}`, true);
  } catch (error) {
    input.checked = !channel.enable;
    showToast(error.message);
  } finally {
    input.disabled = false;
  }
}

async function saveChannel(section, channel, message, toggle = false) {
  if (!channel) throw new Error("请填写渠道配置");
  const response = await saveConfig(message, { section, channel });
  collectConfig();
  const current = config[section].channels.find(item => item.provider === channel.provider);
  if (!toggle && JSON.stringify(current) !== JSON.stringify(channel)) return;
  const saved = response.config[section].channels.find(item => item.provider === channel.provider);
  config[section].channels = config[section].channels.filter(item => item.provider !== channel.provider);
  if (saved) config[section].channels.push(saved);
  config[section].enable = config[section].channels.some(item => item.enable);
  if (section === "push") {
    editingPushProviders.delete(channel.provider);
    renderPushChannels();
  } else {
    editingCaptchaProviders.delete(channel.provider);
    renderCaptchaChannels();
  }
  renderSaveStatus();
}

function captchaChannelFields(provider, channel) {
  if (provider !== "damagou") return "";
  return `
    <div class="push-channel-fields form-grid compact">
      <label>
        <span>UserKey</span>
        <input data-captcha-field="userkey" type="password" value="${escapeAttr(channel.userkey || "")}" autocomplete="off" />
      </label>
      <input data-captcha-field="type" type="hidden" value="${escapeAttr(channel.type || "")}" />
      <input data-captcha-field="timeout" type="hidden" value="${escapeAttr(channel.timeout || 60)}" />
    </div>
  `;
}

function captchaChannelHiddenFields(channel) {
  if (!channel) return "";
  return Object.entries(channel)
    .filter(([key]) => key !== "provider" && key !== "enable")
    .map(
      ([key, value]) =>
        `<input data-captcha-field="${key}" type="hidden" value="${escapeAttr(value ?? "")}" />`,
    )
    .join("");
}

function emptyCaptchaChannel(provider) {
  if (provider === "local") {
    return {
      provider,
      enable: true,
      headless: true,
      max_attempts: 5,
      model_path: "",
    };
  }
  return {
    provider,
    enable: true,
    userkey: "",
    type: "",
    timeout: 60,
  };
}

function upsertCaptchaChannel(channel) {
  config.captcha = config.captcha || {};
  config.captcha.channels = config.captcha.channels || [];
  const index = config.captcha.channels.findIndex(
    (item) => item.provider === channel.provider,
  );
  if (index === -1) {
    config.captcha.channels.push(channel);
  } else {
    config.captcha.channels[index] = {
      ...config.captcha.channels[index],
      ...channel,
    };
  }
}

function findCaptchaChannel(provider) {
  return (
    (config.captcha?.channels || []).find(
      (item) => item.provider === provider,
    ) || null
  );
}

function hasCaptchaChannelConfig(channel) {
  if (!channel) return false;
  // 本地识别不需要额外凭证
  if (channel.provider === "local") return true;
  return Boolean(String(channel.userkey || "").trim());
}

function renderAccounts() {
  const accounts = config.accounts || [];
  const exchangeAccounts = shopAccounts();
  if (activeView === "shop" || shopAccount) syncShopAccount();
  renderSetupGuide();
  $("accounts").innerHTML = accounts.length
    ? accounts
        .map(
          (account, index) => `
        <div class="account-row" data-index="${index}" data-draft="${account._draft ? "1" : "0"}" data-draft-id="${escapeAttr(account._draft_id || "")}">
          <div class="account-main">
            <div class="account-title">
              <strong>
                <span class="status-dot ${account.stuid ? "ok" : ""}"></span>
                ${
                  editingAccountIndex === index
                    ? `<input class="inline-name-input" data-account-name-edit type="text" maxlength="10" placeholder="最多 10 字" value="${escapeAttr(account._edit_name ?? account.name ?? "")}" /><input data-field="name" type="hidden" value="${escapeAttr(account.name || "")}" />`
                    : `<span class="account-name-text">${escapeHtml(accountLabel(account))}</span><input data-field="name" type="hidden" value="${escapeAttr(account.name || "")}" />`
                }
              </strong>
              <small>${account.stuid ? `UID ${escapeHtml(account.stuid)}` : hasAccountCloudToken(account) ? "已配置云游戏凭证" : "未登录"}${account.login_ticket ? " · 登录已完成，请在 10 分钟内保存" : ""}</small>
              <small>${!account._draft && account.stuid && account.cookie ? "常规签到凭证已配置" : "常规签到凭证待配置"} · ${exchangeAccounts[index].reason ? "兑换资料待确认" : "兑换资料已配置"}</small>
            </div>
            <div class="account-actions">
              <div class="account-action-group">
                ${exchangeAccounts[index].reason ? "" : `<button class="ghost" type="button" data-view-balance="${index}">查可用余额</button>`}
                <button class="ghost" type="button" data-preview-account="${index}" ${account._draft ? "disabled" : ""}>预览与执行</button>
                <button class="ghost" type="button" data-manage-roles="${index}" ${account._draft ? "disabled" : ""} title="选择每个游戏里要签到的角色">角色签到</button>
              </div>
              <div class="account-action-group">
                ${
                  editingAccountIndex === index
                    ? `
                      <button class="primary" type="button" data-save-account="${index}" title="保存账号名">
                        <svg><use href="#i-save"></use></svg>
                        <span>保存</span>
                      </button>
                      <button class="ghost icon-only" type="button" data-cancel-account="${index}" title="取消编辑">
                        <svg><use href="#i-x"></use></svg>
                      </button>
                    `
                    : `
                      <button class="ghost icon-only" type="button" data-edit-account="${index}" title="编辑账号名">
                        <svg><use href="#i-edit"></use></svg>
                      </button>
                    `
                }
                <button class="ghost" type="button" data-login="${index}" title="登录方式">
                  <svg><use href="#i-phone"></use></svg>
                  <span>${account.stuid ? "刷新" : "登录"}</span>
                </button>
                <button class="ghost icon-only ${hasAccountCloudToken(account) || expandedCloudAccounts.has(index) ? "is-active" : ""}" type="button" data-toggle-cloud="${index}" title="云游戏签到凭证">
                  <svg><use href="#i-cloud"></use></svg>
                </button>
                <button class="ghost icon-only" type="button" data-remove="${index}" title="删除账号">
                  <svg><use href="#i-trash"></use></svg>
                </button>
              </div>
            </div>
          </div>
          <button type="button" class="account-task-bar ${hasAccountTasks(account) ? "is-active" : ""} ${expandedTaskAccounts.has(index) ? "is-open" : ""}" data-toggle-tasks="${index}" aria-expanded="${expandedTaskAccounts.has(index)}" aria-controls="account-tasks-${index}" title="设置该账号单独要跑的任务">
            <svg><use href="#i-sliders"></use></svg>
            <span>任务配置</span>
            <small>${escapeHtml(accountTaskSummary(account))}</small>
            <span class="disclosure" aria-hidden="true"></span>
          </button>
          <input data-field="stuid" type="hidden" value="${escapeAttr(account.stuid || "")}" />
          <input data-field="account_id" type="hidden" value="${escapeAttr(account.account_id || "")}" />
          <input data-field="login_ticket" type="hidden" value="${escapeAttr(account.login_ticket || "")}" />
          <input data-field="stoken" type="hidden" value="${escapeAttr(account.stoken || "")}" />
          <input data-field="mid" type="hidden" value="${escapeAttr(account.mid || "")}" />
          <textarea class="hidden-field" data-field="cookie">${escapeHtml(account.cookie || "")}</textarea>
          ${accountCloudGameFields(account, index)}
          ${accountTaskFields(account, index)}
          <div class="account-login-slot" data-login-slot="${index}"></div>
        </div>
      `,
        )
        .join("")
    : `<div class="empty-state">
        <strong>还没有账号</strong>
        <span>添加后可扫码、短信登录，或单独填写云游戏凭证。</span>
      </div>`;
  document.querySelectorAll("[data-login]").forEach((button) => {
    button.addEventListener("click", () => {
      showLoginMethods(Number(button.dataset.login)).catch((error) =>
        showToast(error.message),
      );
    });
  });
  document.querySelectorAll("[data-edit-account]").forEach((button) => {
    button.addEventListener("click", () => {
      collectConfig();
      editingAccountIndex = Number(button.dataset.editAccount);
      renderAccounts();
      const row = document.querySelector(
        `.account-row[data-index="${editingAccountIndex}"]`,
      );
      row?.querySelector("[data-account-name-edit]")?.focus();
    });
  });
  document.querySelectorAll("[data-toggle-cloud]").forEach((button) => {
    button.addEventListener("click", () => {
      collectConfig();
      const index = Number(button.dataset.toggleCloud);
      if (expandedCloudAccounts.has(index)) {
        expandedCloudAccounts.delete(index);
      } else {
        expandedCloudAccounts.add(index);
      }
      renderAccounts();
    });
  });
  document.querySelectorAll("[data-preview-account]").forEach(button => {
    button.addEventListener("click", () => previewAccount(Number(button.dataset.previewAccount)).catch(error => showToast(error.message)));
  });
  document.querySelectorAll("[data-manage-roles]").forEach(button => {
    button.addEventListener("click", () => manageAccountRoles(Number(button.dataset.manageRoles)).catch(error => showToast(error.message)));
  });
  document.querySelectorAll("[data-copy-tasks]").forEach(button => {
    button.addEventListener("click", () => copyAccountTasks(button.dataset.copyTasks).catch(error => showToast(error.message)));
  });
  document.querySelectorAll("[data-toggle-tasks]").forEach((button) => {
    button.addEventListener("click", () => {
      collectConfig();
      const index = Number(button.dataset.toggleTasks);
      if (expandedTaskAccounts.has(index)) {
        expandedTaskAccounts.delete(index);
      } else {
        expandedTaskAccounts.add(index);
        expandedCloudAccounts.delete(index);
      }
      renderAccounts();
      document.querySelector(`[data-toggle-tasks="${index}"]`)?.focus();
    });
  });
  document.querySelectorAll("[data-cancel-account]").forEach((button) => {
    button.addEventListener("click", async () => {
      const index = Number(button.dataset.cancelAccount);
      if (config.accounts[index]?._draft) {
        await removeAccount(index).catch(error => showToast(error.message));
        return;
      }
      if (activeLoginIndex === index || config.accounts[index]?.login_ticket) {
        await api("/api/login/cancel", { method: "POST", body: JSON.stringify({ account_id: config.accounts[index]?.account_id }) }).catch(() => {});
        clearLoginCountdown();
        localLoginPanel = null;
        activeLoginIndex = null;
        renderLoginSlot({ running: false, status: "idle" });
      }
      collectConfig();
      delete config.accounts[index]?._edit_name;
      editingAccountIndex = null;
      renderAccounts();
    });
  });
  document.querySelectorAll("[data-save-account]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        collectConfig();
        const account = config.accounts[Number(button.dataset.saveAccount)];
        if (!account) return;
        const name = account._edit_name ?? account.name;
        await saveConfig("账号已保存", { account, name });
        collectConfig();
        const current = config.accounts.find(item => item.account_id === account.account_id);
        if (!current) return;
        current.name = name;
        if (current._edit_name === name) {
          delete current._edit_name;
          if (config.accounts[editingAccountIndex] === current) editingAccountIndex = null;
        }
        guideAccountId = current.account_id;
        renderAccounts();
      } catch (error) {
        showToast(error.message);
      }
    });
  });
  document.querySelectorAll("[data-remove]").forEach((button) => {
    button.addEventListener("click", () => {
      removeAccount(Number(button.dataset.remove)).catch(error => showToast(error.message));
    });
  });
  document.querySelectorAll("[data-view-balance]").forEach(button => {
    button.addEventListener("click", () => {
      const account = exchangeAccounts[Number(button.dataset.viewBalance)];
      selectShopAccount(account);
      switchView("shop");
      $("shopAccount").focus();
    });
  });
  updateTaskDependencyState();
  renderSaveStatus();
}

async function removeAccount(index) {
  collectConfig();
  const account = config.accounts[index];
  if (!account) return;
  if (activeLoginIndex !== null && activeLoginIndex !== index) throw new Error("请先结束其他账号的登录");
  const bound = config.shop_exchange.plans.filter(plan => plan.account_id === account.account_id).length;
  const label = `${accountLabel(account)} · ${account.stuid || account.account_id.slice(-6)}`;
  const impact = bound ? `关联的 ${bound} 个兑换计划将暂停，需重新绑定账号。` : "";
  const message = account._draft ? `放弃草稿「${label}」？` : `删除账号「${label}」及其本机凭证？${impact}`;
  if (!window.confirm(message)) return;
  if (isSavingConfig || shopRequestInFlight) throw new Error("正在处理其他操作，请稍后再试");
  if (activeLoginIndex === index || account.login_ticket) {
    await api("/api/login/cancel", { method: "POST", body: JSON.stringify({ account_id: account.account_id }) });
    clearLoginCountdown();
    localLoginPanel = null;
    activeLoginIndex = null;
    renderLoginSlot({ running: false, status: "idle" });
  }
  if (account._draft) {
    collectConfig();
    if (isSavingConfig || config.accounts[index]?.account_id !== account.account_id || !config.accounts[index]._draft) {
      throw new Error("账号状态已变化，请再次核对");
    }
  } else {
    await changeConfigItem("remove_account", account.account_id);
  }
  const position = config.accounts.findIndex(item => item.account_id === account.account_id);
  if (position < 0) return;
  config.accounts.splice(position, 1);
  if (editingAccountIndex === position) editingAccountIndex = null;
  if (editingAccountIndex !== null && editingAccountIndex > position) editingAccountIndex -= 1;
  expandedCloudAccounts = shiftExpandedCloudAccounts(position);
  expandedTaskAccounts = shiftExpandedTaskAccounts(position);
  shopPlanAddressCache.clear();
  addressRequests = new Map();
  renderAccounts();
  renderShopPlans();
  showToast(account._draft ? "已放弃草稿" : "账号已删除");
}

function accountCloudGameFields(account, index) {
  const cloudGames = account.cloud_games || {};
  const tokens = cloudGames.tokens || {};
  if (!expandedCloudAccounts.has(index)) {
    return accountCloudGameHiddenFields(tokens);
  }
  const rows = cloudGameOptions
    .map(([key, label, disabled, reason]) => {
      const title = reason ? ` title="${escapeAttr(reason)}"` : "";
      const placeholder = disabled ? "不可配置" : "x-rpc-combo_token";
      return `
        <label class="cloud-token-row ${disabled ? "disabled" : ""}"${title}>
          <span>${label}</span>
          <input data-account-cloud-token="${key}" type="password" value="${escapeAttr(tokens[key] || "")}" placeholder="${placeholder}" autocomplete="off" data-autosave ${disabled ? "disabled" : ""} />
        </label>
      `;
    })
    .join("");
  return `
    <div class="account-cloud">
      <div class="account-subhead">
        <strong>云游戏签到</strong>
        <small>从云游戏网页请求头复制 X-Rpc-Combo_token</small>
      </div>
      <div class="cloud-token-list">${rows}</div>
    </div>
  `;
}

function accountCloudGameHiddenFields(tokens) {
  return `
    <input data-account-cloud-token="genshin" type="hidden" value="${escapeAttr(tokens.genshin || "")}" />
    <input data-account-cloud-token="zzz" type="hidden" value="${escapeAttr(tokens.zzz || "")}" />
  `;
}

function hasAccountCloudToken(account) {
  const tokens = account.cloud_games?.tokens || {};
  return Boolean(
    String(tokens.genshin || "").trim() || String(tokens.zzz || "").trim(),
  );
}

function shiftExpandedCloudAccounts(removedIndex) {
  const shifted = new Set();
  expandedCloudAccounts.forEach((index) => {
    if (index < removedIndex) shifted.add(index);
    if (index > removedIndex) shifted.add(index - 1);
  });
  return shifted;
}

function shiftExpandedTaskAccounts(removedIndex) {
  const shifted = new Set();
  expandedTaskAccounts.forEach((index) => {
    if (index < removedIndex) shifted.add(index);
    if (index > removedIndex) shifted.add(index - 1);
  });
  return shifted;
}

function hasAccountTasks(account) {
  const tasks = account?.tasks;
  if (!tasks || typeof tasks !== "object") return false;
  return ["features", "games", "cloud_games", "bbs"].some((section) => {
    const value = tasks[section];
    return Boolean(value && typeof value === "object" && Object.keys(value).length);
  });
}

function accountEffectiveTasks(tasks = {}) {
  const features = tasks?.features || {};
  return {
    features: {
      game_checkin:
        features.game_checkin ?? config.features?.game_checkin ?? true,
      cloud_game_checkin:
        features.cloud_game_checkin ??
        config.features?.cloud_game_checkin ??
        false,
      bbs_tasks: features.bbs_tasks ?? config.features?.bbs_tasks ?? false,
    },
    games: tasks?.games?.enabled ?? config.games?.enabled ?? [],
    cloudGames: tasks?.cloud_games?.enabled ?? config.cloud_games?.enabled ?? [],
    bbsCheckin: tasks?.bbs?.checkin ?? config.bbs?.checkin ?? true,
  };
}

function accountTaskSummary(account) {
  if (!hasAccountTasks(account)) return "任务跟随全局";
  const eff = accountEffectiveTasks(account.tasks || {});
  const parts = [];
  if (eff.features.game_checkin) {
    const names = eff.games.map(
      (key) => gameOptions.find(([code]) => code === key)?.[1] || key,
    );
    parts.push(names.length ? names.join("、") : "无游戏");
  }
  if (eff.features.cloud_game_checkin) parts.push("云游戏");
  if (eff.features.bbs_tasks) parts.push("米游币");
  const excluded = Object.values(account.tasks?.games?.black_list || {})
    .reduce((total, ids) => total + (Array.isArray(ids) ? ids.length : 0), 0);
  if (excluded) parts.push(`排除 ${excluded} 个角色`);
  return parts.length ? `独立任务：${parts.join(" + ")}` : "独立任务：不执行";
}

function accountTaskFields(account, index) {
  const enabled = hasAccountTasks(account);
  const eff = accountEffectiveTasks(account.tasks || {});
  const games = new Set(eff.games);
  const cloudGames = new Set(eff.cloudGames);
  const gameChips = gameOptions
    .map(
      ([key, label]) => `
        <label class="chip">
          <input type="checkbox" data-account-game="${key}" data-autosave ${games.has(key) ? "checked" : ""} />
          <span>${label}</span>
        </label>`,
    )
    .join("");
  const cloudChips = cloudGameOptions
    .map(([key, label, disabled, reason]) => {
      const title = reason ? ` title="${escapeAttr(reason)}"` : "";
      return `
        <label class="chip ${disabled ? "disabled" : ""}"${title}>
          <input type="checkbox" data-account-cloud-game="${key}" data-autosave ${cloudGames.has(key) ? "checked" : ""} ${disabled ? 'data-account-cloud-game-disabled="1" disabled' : ""} />
          <span>${label}</span>
        </label>`;
    })
    .join("");
  const expanded = expandedTaskAccounts.has(index);
  return `
    <div id="account-tasks-${index}" class="account-tasks ${expanded ? "" : "is-collapsed"}" data-account-tasks-panel="${index}">
      <div class="account-subhead">
        <strong>任务配置</strong>
        <small>${enabled ? "该账号使用独立配置" : "跟随全局配置"}</small>
      </div>
      ${!account._draft && config.accounts.some(other => !other._draft && other.account_id !== account.account_id)
        ? `<button type="button" class="ghost" data-copy-tasks="${escapeAttr(account.account_id)}">复制任务设置到其他账号</button>` : ""}
      <label class="check-row task-switch">
        <input type="checkbox" data-account-tasks-enabled data-autosave ${enabled ? "checked" : ""} />
        <span>为该账号单独设置任务</span>
      </label>
      <div class="account-task-options">
        <label class="check-row task-switch">
          <input type="checkbox" data-account-feature="game_checkin" data-autosave ${eff.features.game_checkin ? "checked" : ""} />
          <span>游戏社区签到</span>
        </label>
        <div class="chips">${gameChips}</div>
        <label class="check-row task-switch">
          <input type="checkbox" data-account-feature="cloud_game_checkin" data-autosave ${eff.features.cloud_game_checkin ? "checked" : ""} />
          <span>云游戏签到</span>
        </label>
        <div class="chips">${cloudChips}</div>
        <label class="check-row task-switch">
          <input type="checkbox" data-account-feature="bbs_tasks" data-autosave ${eff.features.bbs_tasks ? "checked" : ""} />
          <span>米游币任务</span>
        </label>
        <div class="chips">
          <label class="chip">
            <input type="checkbox" data-account-bbs-checkin data-autosave ${eff.bbsCheckin ? "checked" : ""} />
            <span>社区签到</span>
          </label>
        </div>
      </div>
    </div>
  `;
}

function updateAccountTaskInputs() {
  const inherited = accountEffectiveTasks();
  inherited.features.game_checkin = $("gameCheckin").checked;
  inherited.features.cloud_game_checkin = $("cloudGameCheckin").checked;
  inherited.features.bbs_tasks = $("bbsTasks").checked;
  inherited.bbsCheckin = $("bbsCheckin").checked;
  inherited.games = collectChipSelection([...document.querySelectorAll("[data-game]")],
    input => input.dataset.game, inherited.games);
  inherited.cloudGames = collectChipSelection([...document.querySelectorAll("[data-cloud-game]")],
    input => input.dataset.cloudGame, inherited.cloudGames);
  document.querySelectorAll("[data-account-tasks-panel]").forEach((panel) => {
    const master = panel.querySelector("[data-account-tasks-enabled]");
    const on = Boolean(master?.checked);
    const tasks = on ? config.accounts[Number(panel.dataset.accountTasksPanel)]?.tasks || {} : {};
    const edited = input => on && input.dataset.edited === "1";
    for (const input of panel.querySelectorAll("[data-account-feature]")) {
      const feature = input.dataset.accountFeature;
      if (!edited(input) && !Object.hasOwn(tasks.features || {}, feature)) input.checked = inherited.features[feature];
    }
    for (const [selector, key, saved, selected] of [
      ["[data-account-game]", "accountGame", tasks.games, inherited.games],
      ["[data-account-cloud-game]", "accountCloudGame", tasks.cloud_games, inherited.cloudGames],
    ]) {
      const chips = [...panel.querySelectorAll(selector)];
      if (!Object.hasOwn(saved || {}, "enabled") && !chips.some(edited)) {
        for (const chip of chips) chip.checked = selected.includes(chip.dataset[key]);
      }
    }
    const checkin = panel.querySelector("[data-account-bbs-checkin]");
    if (checkin && !edited(checkin) && !Object.hasOwn(tasks.bbs || {}, "checkin")) checkin.checked = inherited.bbsCheckin;
    panel.classList.toggle("is-off", !on);
    const subhead = panel.querySelector(".account-subhead small");
    if (subhead) {
      subhead.textContent = on ? "该账号使用独立配置" : "跟随全局配置";
    }
    const subInputs = panel.querySelectorAll(
      "[data-account-feature], [data-account-game], [data-account-cloud-game], [data-account-bbs-checkin]",
    );
    if (!on) {
      subInputs.forEach((input) => {
        delete input.dataset.edited;
        input.disabled = true;
      });
      return;
    }
    panel.querySelectorAll("[data-account-feature]").forEach((input) => {
      input.disabled = false;
    });
    const groupOn = (name) =>
      Boolean(panel.querySelector(`[data-account-feature="${name}"]`)?.checked);
    panel
      .querySelectorAll("[data-account-game]")
      .forEach((input) => {
        input.disabled = !groupOn("game_checkin");
      });
    panel
      .querySelectorAll(
        "[data-account-cloud-game]:not([data-account-cloud-game-disabled])",
      )
      .forEach((input) => {
        input.disabled = !groupOn("cloud_game_checkin");
      });
    panel.querySelectorAll("[data-account-bbs-checkin]").forEach((input) => {
      input.disabled = !groupOn("bbs_tasks");
    });
  });
}

function collectAccountTasks(row, previous = {}) {
  const master = row.querySelector("[data-account-tasks-enabled]");
  if (!master?.checked) return null;
  const tasks = { ...previous };
  const newOverride = !Object.keys(previous).length;
  // 旧账号只采集用户碰过的字段；隐藏规则和没有覆盖的继承项原样保留。
  const edited = (input) => input.dataset.edited === "1";
  for (const input of row.querySelectorAll("[data-account-feature]")) {
    if (newOverride || edited(input)) {
      tasks.features = { ...tasks.features, [input.dataset.accountFeature]: input.checked };
    }
  }
  for (const [section, selector, key] of [
    ["games", "[data-account-game]", "accountGame"],
    ["cloud_games", "[data-account-cloud-game]", "accountCloudGame"],
  ]) {
    const chips = Array.from(row.querySelectorAll(selector));
    const changed = chips.some(edited);
    if (newOverride || changed) {
      const enabled = changed
        ? chips.filter(input => input.checked).map(input => input.dataset[key])
        : collectChipSelection(chips, input => input.dataset[key], config[section]?.enabled);
      tasks[section] = { ...tasks[section], enabled };
    }
  }
  const checkin = row.querySelector("[data-account-bbs-checkin]");
  if (checkin && (newOverride || edited(checkin))) {
    tasks.bbs = { ...tasks.bbs, checkin: checkin.checked };
  }
  return tasks;
}

// 收集 chip 选择。
//
// 有两种情况 DOM 里的 checked **不代表用户意图**，此时必须保持原值：
//   1) 面板还没渲染出来（一个 chip 都没有）；
//   2) 所有 chip 都被禁用 —— 例如「云游戏签到」总开关关着时，
//      updateTaskDependencyState() 会把 chips 全部 disabled。
// 不加这层保护的话，一次 autosave 就会把已保存的选择静默清空成 []。
// 09-23 真实事故：全局和账号级的 cloud_games.enabled 就是这样被清掉的。
function collectChipSelection(chips, keyOf, fallback) {
  const previous = Array.isArray(fallback) ? [...fallback] : [];
  if (!chips.length) return previous;
  const selected = chips.filter((input) => input.checked).map(keyOf);
  if (selected.length) return selected;
  // 一个都没勾：只有面板可交互时才认为用户真的全部取消了
  const interactive = chips.some((input) => !input.disabled);
  return interactive ? [] : previous;
}

function collectConfig() {
  config.schedule = {
    ...(config.schedule || {}),
    enable: $("scheduleEnable").checked,
    time: $("scheduleTime").value || "09:00",
    jitter_minutes: Number($("scheduleJitter").value || 0),
    run_on_start: $("runOnStart").checked,
  };
  // 账号间隔：新增字段必须在这里显式采集，否则保存即丢失（本项目的经典坑）
  config.account_gap = {
    enable: $("accountGapEnable").checked,
    min_minutes: Number($("accountGapMin").value || 0),
    max_minutes: Number($("accountGapMax").value || 0),
  };
  renderScheduleSummary();
  config.features = {
    game_checkin: $("gameCheckin").checked,
    cloud_game_checkin: $("cloudGameCheckin").checked,
    bbs_tasks: $("bbsTasks").checked,
  };
  config.games = config.games || {};
  config.games.enabled = collectChipSelection(
    Array.from(document.querySelectorAll("[data-game]")),
    (input) => input.dataset.game,
    config.games.enabled,
  );
  config.cloud_games = config.cloud_games || {};
  config.cloud_games.enabled = collectChipSelection(
    Array.from(document.querySelectorAll("[data-cloud-game]")),
    (input) => input.dataset.cloudGame,
    config.cloud_games.enabled,
  );
  config.bbs = {
    ...(config.bbs || {}),
    checkin: $("bbsCheckin").checked,
    read: false,
    like: false,
    share: false,
  };
  config.push = {
    ...(config.push || {}),
    error_only: $("pushErrorOnly").checked,
    per_account: $("pushPerAccount").checked,
  };
  config.push.channels = Array.from(
    document.querySelectorAll("[data-push-provider]"),
  )
    .map((row) => collectPushChannel(row))
    .map((channel) => cleanPushChannel(channel))
    .filter((channel) => shouldSavePushChannel(channel));
  config.push.enable = config.push.channels.some((channel) => channel.enable);
  config.captcha = {
    ...(config.captcha || {}),
    max_retries: Number($("captchaMaxRetries").value || 3),
  };
  config.captcha.channels = Array.from(
    document.querySelectorAll("[data-captcha-provider]"),
  )
    .map((row) => collectCaptchaChannel(row))
    .filter(Boolean);
  config.captcha.enable = config.captcha.channels.some(
    (channel) => channel.enable,
  );
  config.ip_guard = {
    ...(config.ip_guard || {}),
    enable: $("ipGuardEnable").checked,
    check_interval: Math.max(30, Number($("ipGuardInterval").value || 5) * 60),
    max_wait: Math.max(0, Number($("ipGuardMaxWait").value || 0) * 60),
    notify: $("ipGuardNotify").checked,
    on_error: $("ipGuardBlockOnError").checked ? "block" : "allow",
  };
  config.shop_exchange = collectShopExchange();
  config.accounts = Array.from(document.querySelectorAll(".account-row")).map(
    (row, index) => {
      const item = {};
      row.querySelectorAll("[data-field]").forEach((field) => {
        item[field.dataset.field] = field.value.trim();
      });
      const nameInput = row.querySelector("[data-account-name-edit]");
      if (nameInput) item._edit_name = nameInput.value.trim().slice(0, 10);
      else if (config.accounts?.[index]?._edit_name !== undefined) item._edit_name = config.accounts[index]._edit_name;
      item.cloud_games = collectAccountCloudGames(row);
      const accountTasks = collectAccountTasks(row, config.accounts?.[index]?.tasks);
      if (accountTasks) item.tasks = accountTasks;
      item.name = (item.name || "").slice(0, 10);
      item._draft = row.dataset.draft === "1";
      if (item._draft) item._draft_id = row.dataset.draftId || "";
      return item;
    },
  );
  return config;
}

function collectPushChannel(row) {
  const toggle = row.querySelector("[data-push-toggle]");
  const provider = row.dataset.pushProvider;
  const channel = emptyPushChannel(provider);
  channel.enable = Boolean(toggle ?.checked);
  row.querySelectorAll("[data-push-field]").forEach((field) => {
    if (field.dataset.pushField === "smtp_ssl") {
    channel.smtp_ssl = field.type === "checkbox" ? field.checked: field.value === "true";
  } else if (field.type === "checkbox") {
    channel[field.dataset.pushField] = field.checked;
  } else if (field.tagName === "SELECT") {
    channel[field.dataset.pushField] = field.value;
  } else if (field.dataset.pushField === "smtp_port") {
    channel.smtp_port = Number(field.value || 465);
  } else {
    channel[field.dataset.pushField] = field.value.trim();
  }
});
  return channel;
}

function collectCaptchaChannel(row) {
  const toggle = row.querySelector("[data-captcha-toggle]");
  const provider = row.dataset.captchaProvider;
  const channel = emptyCaptchaChannel(provider);
  channel.enable = Boolean(toggle?.checked);
  row.querySelectorAll("[data-captcha-field]").forEach((field) => {
    const key = field.dataset.captchaField;
    if (key === "timeout" || key === "max_attempts") {
      channel[key] = Number(field.value || channel[key] || 0);
    } else if (key === "headless") {
      channel[key] = field.value !== "false";
    } else {
      channel[key] = field.value.trim();
    }
  });
  return channel;
}

function collectAccountCloudGames(row) {
  const tokens = {};
  row.querySelectorAll("[data-account-cloud-token]").forEach((field) => {
    tokens[field.dataset.accountCloudToken] = field.value.trim();
  });
  return {
    tokens: {
      genshin: tokens.genshin || "",
      zzz: tokens.zzz || "",
    },
  };
}

// 把「最多抢几秒 / 最多隔几秒发一次」翻译成人话。
// 语义：间隔是在 0 ~ 填的那个数 之间随机取（填的数就是上限），所以平均间隔 ≈ 上限/2；
// 每次尝试还要叠加一次网络往返（约 0.2s）。
function shopRetryAttemptRange(seconds, interval) {
  const window = Number(seconds);
  if (!Number.isFinite(window) || window <= 0) return null;
  const gap = Number(interval);
  const maxGap = Number.isFinite(gap) && gap > 0 ? gap : 0.4;
  const rtt = 0.2;
  return {
    maxGap: Math.round(maxGap * 1000) / 1000,
    typical: Math.max(1, Math.round(window / (maxGap / 2 + rtt))),
    fewest: Math.max(1, Math.floor(window / (maxGap + rtt))),
    most: Math.max(1, Math.floor(window / rtt)),
  };
}

function renderShopRetryHint() {
  const node = $("shopRetryHint");
  if (!node) return;
  const durationInput = $("shopRetrySeconds");
  const intervalInput = $("shopRetryInterval");
  const seconds = durationInput.value;
  const interval = intervalInput.value;
  if (!seconds || !interval || !durationInput.validity.valid || !intervalInput.validity.valid) {
    node.textContent = "重试时长须为 0 至 30 秒，间隔须为 0.05 至 5 秒。";
    return;
  }
  const range = shopRetryAttemptRange(seconds, interval);
  if (!range) {
    node.textContent = "当前：到点后只发一次请求，不重试。";
    return;
  }
  node.textContent =
    `当前：开抢后最多坚持 ${Number(seconds)} 秒，每两次之间在 0~${range.maxGap} 秒之间随机，` +
    `平均大约发 ${range.typical} 次请求（最少 ${range.fewest} 次，最多 ${range.most} 次）。`;
}

function renderShopConfig() {
  if (!$("shopEnable")) return;
  const shop = config.shop_exchange || {};
  $("shopEnable").checked = Boolean(shop.enable ?? false);
  $("shopRetrySeconds").value = shop.retry_seconds ?? 20;
  $("shopRetryInterval").value = shop.retry_interval ?? 0.4;
  $("shopPush").checked = Boolean(shop.push ?? false);
  $("shopBalanceReminder").value = shop.balance_reminder ?? 0;
  renderShopRetryHint();
  if (!$("shopGameFilter").options.length) {
    renderShopGameFilter();
    renderShopGoods();
  }
  renderShopPlans();
}

function renderShopGameFilter() {
  const select = $("shopGameFilter");
  if (!select) return;
  select.innerHTML = shopGames
    .map(
      (game) =>
        `<option value="${escapeAttr(game.key)}" ${game.key === shopSelectedGame ? "selected" : ""}>${escapeHtml(game.name)}</option>`,
    )
    .join("");
}

function renderShopGoodsLoadingState() {
  const select = $("shopGameFilter");
  const button = $("shopRefreshBtn");
  if (select) select.disabled = shopGoodsLoading;
  for (const id of ["shopStatusFilter", "shopSearch", "shopAccountFilter", "shopSort"]) {
    $(id).disabled = shopGoodsLoading || shopGoodsError;
  }
  if (!button) return;
  const label = button.querySelector("span");
  button.disabled = shopGoodsLoading;
  button.classList.toggle("is-loading", shopGoodsLoading);
  if (label) label.textContent = shopGoodsLoading ? "加载中" : "刷新商品";
}

function nextShopStart(good, now) {
  const restock = good.next_exchange_timestamp;
  const opening = good.sold_out ? 0 : good.sale_start_timestamp;
  const times = [opening, restock || (!opening ? good.exchange_timestamp : 0)]
    .filter(timestamp => Number.isSafeInteger(timestamp) && timestamp > now);
  return times.length ? Math.min(...times) : null;
}

function filterShopGoods(goods, options) {
  const { query, status, personal, sort, planned, balanceDelta, now } = options;
  let unknownBalanceCount = 0;
  const filtered = goods.filter(good => {
    if (query && !good.goods_name.toLocaleLowerCase().includes(query)) return false;
    if (status === "sold_out" && !isShopGoodSoldOut(good)) return false;
    if (status === "available" && !canShopGoodExchangeNow(good)) return false;
    if (status === "restock" && (!(good.next_exchange_timestamp > now) || !(Number(good.next_stock) > 0))) return false;
    if (personal === "planned") return planned.has(good.goods_id);
    if (personal === "affordable") {
      const delta = balanceDelta(good);
      if (delta === null) unknownBalanceCount += 1;
      return delta !== null && delta >= 0;
    }
    return true;
  });
  if (sort) {
    const sortValue = sort === "next" ? good => nextShopStart(good, now)
      : good => good.price_known !== false && Number.isSafeInteger(good.price) && good.price >= 0 ? good.price : null;
    filtered.sort((first, second) => {
      const left = sortValue(first);
      const right = sortValue(second);
      if (left === null || right === null) return Number(left === null) - Number(right === null);
      return sort === "price-desc" ? right - left : left - right;
    });
  }
  return { goods: filtered, unknownBalanceCount };
}

function renderShopGoods() {
  const list = $("shopGoods");
  if (!list) return;
  const section = $("shopGameFilter").selectedOptions[0]?.textContent || "全部分区";
  const summary = $("shopGoodsSummary");
  const metric = $("shopGoodsMetric");
  list.setAttribute("aria-busy", String(shopGoodsLoading));
  renderShopGoodsLoadingState();

  if (shopGoodsLoading) {
    metric.textContent = "加载中";
    summary.textContent = `正在读取${section}的商品`;
    list.innerHTML = `<div class="empty-state shop-empty shop-loading">
        <span class="qr-loading" aria-hidden="true"></span>
        <strong>商品加载中</strong>
        <span>正在获取商品图片、兑换时间、库存和限购信息。</span>
      </div>`;
    renderShopPagination(0);
    return;
  }

  if (shopGoodsError) {
    metric.textContent = "读取失败";
    summary.textContent = `${section} · 读取失败`;
    list.innerHTML = `<div class="empty-state shop-empty">
      <strong>暂时无法读取商品</strong>
      <span>请检查网络连接，再点击「刷新商品」重试当前分区。</span>
    </div>`;
    renderShopPagination(0);
    return;
  }

  const personal = $("shopAccountFilter").value;
  const accountIndex = shopPlanAccountIndex(shopAccount);
  const planned = new Set(personal === "planned" && accountIndex >= 0
    ? (config?.shop_exchange?.plans || []).filter(plan => !plan.needs_account_confirmation
      && shopPlanAccountIndex(plan) === accountIndex).map(plan => plan.goods_id)
    : []);
  const { goods: filtered, unknownBalanceCount } = filterShopGoods(shopGoods, {
    query: $("shopSearch").value.trim().toLocaleLowerCase(),
    status: $("shopStatusFilter").value,
    personal,
    sort: $("shopSort").value,
    planned,
    balanceDelta: good => shopBalanceDelta(shopAccount, good),
    now: Math.floor(Date.now() / 1000),
  });
  const total = filtered.length;
  metric.textContent = shopGoodsUpdated ? `${shopGoods.length} 件` : "刷新后显示";
  const unknown = unknownBalanceCount ? ` · ${unknownBalanceCount} 件余额或价格待确认` : "";
  const accountHint = personal && accountIndex < 0 ? " · 请先选择兑换账号" : "";
  summary.textContent = shopGoodsUpdated
    ? `${section} · 显示 ${total} 件${unknown}${accountHint} · 更新于 ${shopGoodsUpdated}`
    : "请选择分区或刷新商品";
  const totalPages = Math.max(1, Math.ceil(total / SHOP_PAGE_SIZE));
  if (shopCurrentPage > totalPages) shopCurrentPage = totalPages;
  const start = (shopCurrentPage - 1) * SHOP_PAGE_SIZE;
  const end = Math.min(start + SHOP_PAGE_SIZE, total);
  const pageGoods = filtered.slice(start, end);

  if (pageGoods.length) {
    list.innerHTML = pageGoods
        .map((good) => shopGoodCard(good, shopGoodCardIndex(good)))
        .join("");
  } else {
    const noMatch = shopGoods.length > 0;
    const title = noMatch ? "没有符合筛选条件的商品" : shopGoodsUpdated ? "当前分区暂无商品" : "尚未读取商品";
    const hint = noMatch
      ? personal && accountIndex < 0 ? "请选择兑换账号，或清除账号筛选。" : "可以更改搜索词或筛选条件。"
      : "可切换分区或点击「刷新商品」。";
    list.innerHTML = `<div class="empty-state shop-empty">
        <strong>${title}</strong>
        <span>${hint}</span>
      </div>`;
  }

  bindShopGoodsEvents();
  renderShopPagination(total);
}

function renderShopPagination(count) {
  const container = $("shopPagination");
  const list = $("shopGoods");

  if (!container && list) {
    const newContainer = document.createElement("div");
    newContainer.id = "shopPagination";
    newContainer.className = "shop-pagination";
    list.parentNode.insertBefore(newContainer, list.nextSibling);
  }

  const pagination = $("shopPagination");
  if (!pagination) return;

  const total = Math.max(1, Math.ceil(count / SHOP_PAGE_SIZE));
  if (count <= SHOP_PAGE_SIZE) {
    pagination.innerHTML = "";
    pagination.style.display = "none";
    if (shopCurrentPage !== 1) shopCurrentPage = 1;
    return;
  }
  pagination.style.display = "flex";

  // 确保当前页合法
  if (shopCurrentPage > total) shopCurrentPage = total;
  const effectiveCurrent = shopCurrentPage;

  // ----- 构建页码按钮（与之前相同）-----
  let html = `
    <button class="ghost page-btn" data-page="prev" ${effectiveCurrent <= 1 ? 'disabled' : ''}>
      <svg width="10" height="10" viewBox="0 0 10 10"><path d="M7 1L3 5l4 4" stroke="currentColor" stroke-width="1.5" fill="none" stroke-linecap="round"/></svg>
    </button>
  `;

  const pages = getVisiblePages(effectiveCurrent, total);
  for (const p of pages) {
    if (p === "...") {
      html += `<span class="page-ellipsis">…</span>`;
    } else {
      html += `<button class="ghost page-btn ${p === effectiveCurrent ? 'is-active' : ''}" data-page="${p}">${p}</button>`;
    }
  }

  html += `
    <button class="ghost page-btn" data-page="next" ${effectiveCurrent >= total ? 'disabled' : ''}>
      <svg width="10" height="10" viewBox="0 0 10 10"><path d="M3 1l4 4-4 4" stroke="currentColor" stroke-width="1.5" fill="none" stroke-linecap="round"/></svg>
    </button>
    <span class="page-info">${effectiveCurrent} / ${total}</span>
  `;

  pagination.innerHTML = html;


  // ----- 绑定事件 -----
  pagination.querySelectorAll("[data-page]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const page = btn.dataset.page;
      let newPage = effectiveCurrent;
      if (page === "prev" && effectiveCurrent > 1) newPage = effectiveCurrent - 1;
      else if (page === "next" && effectiveCurrent < total) newPage = effectiveCurrent + 1;
      else if (page !== "prev" && page !== "next") newPage = Number(page);
      else return;
      if (newPage !== effectiveCurrent) {
        shopCurrentPage = newPage;
        renderShopGoods();
        scrollToGoodsList();
      }
    });
  });
  function scrollToGoodsList() {
    const listEl = $("shopGoods");
    if (listEl) listEl.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}
// 辅助函数：计算可见页码列表
function getVisiblePages(current, total) {
  const maxVisible = 7;  // 最多显示7个页码
  const pages = [];

  if (total <= maxVisible) {
    for (let i = 1; i <= total; i++) pages.push(i);
    return pages;
  }

  pages.push(1);
  let left = Math.max(2, current - 2);
  let right = Math.min(total - 1, current + 2);

  if (left > 2) pages.push("...");
  for (let i = left; i <= right; i++) pages.push(i);
  if (right < total - 1) pages.push("...");
  pages.push(total);

  return pages;
}

// 卡片上带的下标必须是这件商品在 shopGoods（未过滤、未分页）里的真实位置。
// 之前用的是过滤后的小标（start + index），而点击时回查的是 shopGoods[...]：
// 默认「全部」筛选下两者恰好相等，所以一直没暴露；一旦切到「已售罄 / 可兑换」，
// 点 A 卡片会拿 B 商品的 goods_id 去加计划或兑换（可能兑掉已售罄/错误的商品）。
function shopGoodCardIndex(good) {
  return shopGoods.indexOf(good);
}

function shopGoodCard(good, index) {
  const soldOut = isShopGoodSoldOut(good);
  const canAddPlan = canShopGoodAddPlan(good);
  const exchangeNow = canShopGoodExchangeNow(good);
  const exchanging = shopExchangeNowGoodsId === String(good.goods_id || "");
  const balanceDelta = shopBalanceDelta(shopAccount, good);
  const unavailable = balanceDelta !== null && balanceDelta < 0;
  const availability = good.stock_status === "unknown" ? "库存待确认" : "尚未开放";
  const exchangeButtonText = exchanging ? "兑换中" : soldOut || exchangeNow ? "兑换" : availability;
  const exchangeButtonTitle = exchanging
    ? "正在发送兑换请求"
    : soldOut
      ? "商品已售罄"
      : exchangeNow
        ? unavailable ? "当前兑换账号余额不足" : "核对商品和账号"
        : availability;
  const image = good.icon
    ? `<img src="${escapeAttr(good.icon)}" alt="${escapeAttr(good.goods_name)}" loading="lazy" />`
    : `<div class="shop-image-fallback">无图</div>`;
  return `
    <article class="shop-good ${soldOut ? "is-sold-out" : ""}" data-shop-good="${index}">
      <div class="shop-good-image">${image}</div>
      <div class="shop-good-main">
        <div class="shop-good-title">
          <button class="good-detail-link" data-shop-detail="${index}" type="button" title="查看商品详情">${escapeHtml(good.goods_name)}</button>
        </div>
        <div class="shop-good-meta">
          ${shopGoodInfo(good).map((line, i) => `<span class="${i === 0 && soldOut ? "sold-out" : ""}">${escapeHtml(line)}</span>`).join("")}
          ${balanceDelta === null ? "" : `<span>${shopBalanceEstimate(balanceDelta)}</span>`}
        </div>
      </div>
      <div class="shop-good-actions">
        <button class="ghost" type="button" data-shop-add="${index}" title="${canAddPlan ? "加入兑换计划" : "暂无可安排的场次"}" ${canAddPlan ? "" : "disabled"}>
          <svg><use href="#i-plus"></use></svg>
          <span>${good.display_status === "sold_out_with_next" ? "下场计划" : "计划"}</span>
        </button>
        <button class="primary ${exchanging ? "is-loading" : ""}" type="button" data-shop-now="${index}" title="${exchangeButtonTitle}" ${exchangeNow && !unavailable && !exchanging ? "" : "disabled"}>
          <svg><use href="#i-play"></use></svg>
          <span>${exchangeButtonText}</span>
        </button>
      </div>
    </article>
  `;
}

function shopGoodInfo(good) {
  const stock = good.sold_out ? "本场已售罄"
    : good.stock_status === "unlimited" ? "库存不限"
    : good.stock_status === "limited" ? `本场剩余 ${good.stock} 件`
    : "本场库存待确认";
  const opening = good.sale_start_time;
  const restock = good.next_exchange_time;
  const rules = good.limit || "限购规则待确认";
  return [
    stock,
    opening ? `开售 ${opening}` : "",
    restock ? `补货 ${restock}` : "",
    (!opening && !restock) || ["online", "always"].includes(good.display_status) ? good.exchange_time : "",
    good.next_stock != null && good.next_stock !== "未知" ? `下次投放 ${good.next_stock} 件` : "下次投放待确认",
    good.price_known === false ? "价格待确认" : `${good.price} 米游币`,
    rules === "不限购" ? rules : `${rules} · 个人次数待确认`,
  ].filter(Boolean);
}

function renderShopPlans() {
  const list = $("shopPlans");
  if (!list) return;
  document
    .querySelectorAll("details.shop-plan[open]")
    .forEach((plan) => shopOpenPlans.add(plan.dataset.planId));
  const plans = config.shop_exchange?.plans || [];
  renderShopPlansMetric();
  list.innerHTML = plans.length
    ? plans.map((plan, index) => shopPlanRow(plan, index)).join("")
    : `<div class="empty-state">
        <strong>暂无兑换计划</strong>
        <span>从商品列表加入计划后，可设置账号、时间和可选的收货地址或游戏角色。</span>
      </div>`;
  bindShopPlanEvents();
  if (activeView === "shop" && $("shopAccountFilter")?.value === "planned") renderShopGoods();
}

function shopPlanAccountIndex(plan) {
  const uid = String(plan?.account_uid || "");
  if (!uid) return -1;
  const matches = (config?.accounts || []).map((account, index) => ({ account, index }))
    .filter(({ account }) => String(account.stuid || "").trim() === uid &&
      (!plan.account_id || account.account_id === plan.account_id));
  return matches.length === 1 && !matches[0].account._draft && String(matches[0].account.cookie || "").trim()
    ? matches[0].index : -1;
}

function shopPlanRow(plan, index) {
  const accounts = config.accounts || [];
  const boundIndex = shopPlanAccountIndex(plan);
  const needsConfirmation = boundIndex < 0;
  const paused = plan.enable === false;
  const open = shopOpenPlans.has(plan.plan_id) ? "open" : "";
  const roleDisplay = shopRoleDisplay(plan);
  const serverDisplay = shopServerDisplay(plan);
  const accountOptions = `<option value="" ${needsConfirmation ? "selected" : ""}>请重新选择并确认账号</option>` + accounts
        .map((account, accountIndex) => {
          if (!account.account_id || shopPlanAccountIndex({
            account_id: account.account_id, account_uid: String(account.stuid || ""),
          }) < 0) return "";
          const selected = boundIndex === accountIndex ? "selected" : "";
          return `<option value="${escapeAttr(account.account_id)}" ${selected}>${escapeHtml(accountLabel(account))}</option>`;
        })
        .join("");
  return `
    <details class="shop-plan ${paused ? "is-paused" : ""}" data-shop-plan="${index}" data-plan-id="${escapeAttr(plan.plan_id)}" ${open}>
      <summary class="shop-plan-summary">
        <span class="shop-plan-title">
          <strong>${escapeHtml(plan.goods_name || plan.goods_id)}</strong>
          <small data-shop-plan-status="${index}">${escapeHtml(shopPlanStatus(plan))}</small>
          <small data-shop-plan-result="${index}" ${plan.last_result ? "" : "hidden"}>${escapeHtml(plan.last_result ? `最近结果：${plan.last_result}` : "")}</small>
        </span>
        <span class="disclosure" aria-hidden="true"></span>
      </summary>
      <div class="shop-plan-body">
        <div class="shop-plan-head">
          <label class="check-row">
            <input data-shop-plan-field="enable" type="checkbox" ${!needsConfirmation && plan.enable !== false ? "checked" : ""} ${needsConfirmation ? "disabled" : ""} data-autosave />
            <span>启用该计划</span>
          </label>
          <button class="ghost icon-only" type="button" data-shop-remove="${index}" title="删除计划">
            <svg><use href="#i-trash"></use></svg>
          </button>
        </div>
      <div class="form-grid two compact">
        <label>
          <span>执行账号</span>
          <div class="select-wrapper">
             <select data-shop-rebind>${accountOptions}</select>
             <svg class="select-arrow" width="12" height="8" aria-hidden="true">
                 <use href="#arrow-down"/>
             </svg>
          </div>
        </label>
        <label>
          <span>兑换时间（北京时间）</span>
          <input data-shop-plan-field="exchange_at" type="datetime-local" step="1" value="${escapeAttr(timestampToLocalInput(plan.exchange_at))}" data-autosave />
        </label>
        ${Number(plan.type) === 1 ? `
        <label>
          <span>收货地址</span>
          <div class="select-wrapper">
            <select data-shop-plan-field="address_id" data-autosave data-address-select>
                ${shopPlanAddressSelectHtml(plan)}
            </select>
             <svg class="select-arrow" width="12" height="8" aria-hidden="true">
                 <use href="#arrow-down"/>
             </svg>
          </div>
        </label>` : ""}
        ${Number(plan.type) === 2 ? `<div class="readonly-field">
          <span>游戏角色</span>
          <strong>${escapeHtml(roleDisplay)}</strong>
        </div>
        <div class="readonly-field">
          <span>服务器</span>
          <strong>${escapeHtml(serverDisplay)}</strong>
        </div>` : ""}
      </div>
      <input data-shop-plan-field="plan_id" type="hidden" value="${escapeAttr(plan.plan_id || "")}" />
      <input data-shop-plan-field="plan_version" type="hidden" value="${escapeAttr(plan.plan_version || "")}" />
      <input data-shop-plan-field="auto" type="hidden" value="${plan.auto === false ? "false" : "true"}" />
      <input data-shop-plan-field="goods_id" type="hidden" value="${escapeAttr(plan.goods_id || "")}" />
      <input data-shop-plan-field="goods_name" type="hidden" value="${escapeAttr(plan.goods_name || "")}" />
      <input data-shop-plan-field="icon" type="hidden" value="${escapeAttr(plan.icon || "")}" />
      <input data-shop-plan-field="price" type="hidden" value="${escapeAttr(plan.price ?? 0)}" />
      <input data-shop-plan-field="stock" type="hidden" value="${escapeAttr(plan.stock || "")}" />
      <input data-shop-plan-field="type" type="hidden" value="${escapeAttr(plan.type ?? 0)}" />
      <input data-shop-plan-field="game" type="hidden" value="${escapeAttr(plan.game || "")}" />
      <input data-shop-plan-field="device_fp" type="hidden" value="${escapeAttr(plan.device_fp || "")}" />
      <input data-shop-plan-field="uid" type="hidden" value="${escapeAttr(plan.uid || "")}" />
      <input data-shop-plan-field="region" type="hidden" value="${escapeAttr(plan.region || "")}" />
      <input data-shop-plan-field="game_biz" type="hidden" value="${escapeAttr(plan.game_biz || "")}" />
      <input data-shop-plan-field="role_name" type="hidden" value="${escapeAttr(plan.role_name || "")}" />
      <input data-shop-plan-field="region_name" type="hidden" value="${escapeAttr(plan.region_name || "")}" />
      <input data-shop-plan-field="last_result" type="hidden" value="${escapeAttr(plan.last_result || "")}" />
      <input data-shop-plan-field="last_attempt_key" type="hidden" value="${escapeAttr(plan.last_attempt_key || "")}" />
      <input data-shop-plan-field="last_run" type="hidden" value="${escapeAttr(plan.last_run || "")}" />
      <div class="shop-plan-foot">
        <button class="ghost" type="button" data-shop-plan-now="${index}" title="立即执行该兑换计划" ${needsConfirmation ? "disabled" : ""}>
          <svg><use href="#i-play"></use></svg>
          <span>立即兑换</span>
        </button>
      </div>
      </div>
    </details>
  `;
}

function shopGoodByCardIndex(rawIndex) {
  const index = Number(rawIndex);
  if (!Number.isInteger(index) || index < 0 || index >= shopGoods.length) return null;
  return shopGoods[index] || null;
}

function bindShopGoodsEvents() {
  document.querySelectorAll("[data-shop-detail]").forEach(button => {
    button.addEventListener("click", () => {
      const good = shopGoodByCardIndex(button.dataset.shopDetail);
      if (good) showGoodDetail(good).catch(error => showToast(error.message));
    });
  });
  document.querySelectorAll("[data-shop-add]").forEach((button) => {
    button.addEventListener("click", () => {
      const good = shopGoodByCardIndex(button.dataset.shopAdd);
      if (!good) {
        showToast("商品数据已更新，请重新刷新商品列表");
        return;
      }
      withButtonLoading(button, "添加中", () => addShopPlan(good));
    });
  });
  document.querySelectorAll("[data-shop-now]").forEach((button) => {
    button.addEventListener("click", () => {
      const good = shopGoodByCardIndex(button.dataset.shopNow);
      if (!good) {
        showToast("商品数据已更新，请重新刷新商品列表");
        return;
      }
      exchangeGoodNow(good).catch((error) => showToast(error.message));
    });
  });
}

function bindShopPlanEvents() {
  document.querySelectorAll("details.shop-plan").forEach((details) => {
    details.addEventListener("toggle", () => {
      if (!details.isConnected) return;
      if (details.open) {
        shopOpenPlans.add(details.dataset.planId);
        if (activeView === "shop") refreshShopPlanAddresses(Number(details.dataset.shopPlan));
      } else {
        shopOpenPlans.delete(details.dataset.planId);
      }
    });
  });
  document.querySelectorAll("[data-shop-remove]").forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      collectConfig();
      const plan = config.shop_exchange.plans[Number(button.dataset.shopRemove)];
      if (!plan || !window.confirm(`删除「${plan.goods_name || plan.goods_id}」的兑换计划？\n账号 ${plan.account_uid || "待绑定"} · ${timestampToBeijingText(plan.exchange_at)}`)) return;
      try {
        await changeConfigItem("remove_plan", plan.plan_id);
        renderShopPlans();
        shopOpenPlans.delete(plan.plan_id);
        showToast("兑换计划已删除");
      } catch (error) {
        showToast(error.message);
      }
    });
  });
  document.querySelectorAll("[data-shop-plan-now]").forEach((button) => {
    button.addEventListener("click", () => {
      collectConfig();
      withButtonLoading(button, "兑换中", () =>
        exchangePlanNow(Number(button.dataset.shopPlanNow)),
      );
    });
  });
  document
    .querySelectorAll("[data-shop-rebind]")
    .forEach((select) => {
      select.addEventListener("change", () => {
        const index = Number(select.closest("[data-shop-plan]")?.dataset.shopPlan);
        const plan = config.shop_exchange?.plans?.[index];
        const account = shopAccounts().find(item => item.account_id === select.value && !item.reason);
        select.value = config.accounts[shopPlanAccountIndex(plan)]?.account_id || "";
        if (!plan || !account || sameShopAccount(plan, account) || shopRequestInFlight) return;
        withButtonLoading(null, "", () => rebindShopPlan(plan.plan_id, account)).catch(error => showToast(error.message));
      });
    });
}

async function rebindShopPlan(planId, account) {
  collectConfig();
  const plan = config.shop_exchange?.plans?.find(item => item.plan_id === planId);
  if (!plan || shopPlanAccountIndex(account) < 0) throw new Error("计划或兑换账号已变更，请重新选择");
  const snapshot = JSON.stringify(plan);
  const replacement = {
    ...plan, account_id: account.account_id, account_uid: account.account_uid,
    uid: "", region: "", role_name: "", region_name: "", address_id: "",
  };
  if (!await chooseShopTarget(replacement, true)) return;
  collectConfig();
  const current = config.shop_exchange?.plans?.find(item => item.plan_id === planId);
  const accountIndex = shopPlanAccountIndex(replacement);
  if (!current || JSON.stringify(current) !== snapshot || accountIndex < 0) {
    throw new Error("计划或兑换账号已变更，请重新选择");
  }
  Object.assign(current, replacement, { account_index: accountIndex, needs_account_confirmation: false, enable: false });
  renderShopPlans();
  await autoSaveConfig();
}

function collectShopExchange() {
  const existing = config?.shop_exchange || {};
  const shop = {
    ...(existing || {}),
    enable: Boolean($("shopEnable")?.checked ?? existing.enable ?? false),
    retry_seconds: Number(
      $("shopRetrySeconds")?.value || existing.retry_seconds || 20,
    ),
    retry_interval: Number(
      $("shopRetryInterval")?.value || existing.retry_interval || 0.4,
    ),
    push: Boolean($("shopPush")?.checked ?? existing.push ?? false),
    balance_reminder: Number(
      $("shopBalanceReminder")?.value || existing.balance_reminder || 0,
    ),
    plans: [],
  };
  document.querySelectorAll("[data-shop-plan]").forEach((row) => {
    const previous = existing.plans?.[Number(row.dataset.shopPlan)] || {};
    const plan = { ...previous };
    row.querySelectorAll("[data-shop-plan-field]").forEach((field) => {
      const key = field.dataset.shopPlanField;
      if (key === "enable") plan[key] = field.checked;
      else if (key === "account_index" || key === "price")
        plan[key] = Number(field.value || 0);
      else if (key === "exchange_at") {
        if (field.value !== timestampToLocalInput(plan[key])) {
          plan[key] = localInputToTimestamp(field.value);
        }
      } else if (key === "auto") plan[key] = field.value !== "false";
      else plan[key] = field.value.trim();
    });
    plan.account_index = shopPlanAccountIndex(plan);
    plan.needs_account_confirmation = plan.account_index < 0;
    if (plan.needs_account_confirmation) plan.enable = false;
    if (plan.goods_id) shop.plans.push(plan);
  });
  return shop;
}

async function addShopPlan(good) {
  if (!good) return;
  if (!canShopGoodAddPlan(good))
    throw new Error("当前商品暂无可安排的场次");

  const account = await chooseShopPlanAccount(good);
  if (!account) return;

  collectConfig();
  config.shop_exchange = config.shop_exchange || {
    enable: true,
    retry_seconds: 20,
    retry_interval: 0.4,
    plans: [],
  };

  const accountIndex = shopPlanAccountIndex(account);
  if (accountIndex < 0) {
    throw new Error("请先添加并登录账号");
  }

  const existingIndex = config.shop_exchange.plans.findIndex(
    (p) => p.goods_id === good.goods_id && shopPlanAccountIndex(p) === accountIndex,
  );

  if (existingIndex >= 0) {
    showToast("同账号已有相同计划");
    return;
  }

  const plan = await buildShopPlan(good, account, true);
  if (!plan) return;
  if (!await confirmShopTarget(plan, "加入计划", good.price)) return;
  // 等待接口期间表单和计划列表可能已改变，先收集最新编辑再去重、重绘。
  collectConfig();
  plan.account_index = shopPlanAccountIndex(plan);
  if (plan.account_index < 0) throw new Error("兑换账号已删除或退出登录，请重新选择");
  if (config.shop_exchange.plans.some((p) => p.goods_id === plan.goods_id && shopPlanAccountIndex(p) === plan.account_index)) {
    showToast("同账号已有相同计划");
    return;
  }
  await changeConfigItem("add_plan", plan.plan_id, plan);
  renderShopPlans();
  renderShopGoods();
  showToast(!plan.enable ? "已保存为暂停计划" : config.shop_exchange.enable ? "已加入兑换计划" : "计划已保存，兑换调度已关闭");
}

async function loadShopGoods() {
  const game = $("shopGameFilter")?.value ?? shopSelectedGame;
  const loadSeq = ++shopGoodsLoadSeq;
  shopSelectedGame = game;
  shopGoodsLoading = true;
  shopGoodsError = false;
  shopGoodsUpdated = "";
  shopGoods = [];
  shopCurrentPage = 1;
  renderShopGoods();
  try {
    const data = await api(`/api/shop/goods?game=${encodeURIComponent(game)}`);
    if (loadSeq !== shopGoodsLoadSeq) return;
    if (!Array.isArray(data.goods)) throw new Error("商品列表格式异常");
    if (Array.isArray(data.games) && data.games.some(item => item.key === game)) {
      shopGames = data.games;
      renderShopGameFilter();
    }
    shopGoods = data.goods;
    shopGoodsUpdated = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  } catch (error) {
    if (loadSeq !== shopGoodsLoadSeq) return;
    shopGoodsError = true;
    throw error;
  } finally {
    if (loadSeq === shopGoodsLoadSeq) {
      shopGoodsLoading = false;
      renderShopGoods();
    }
  }
}

async function exchangeGoodNow(good) {
  if (!good || shopRequestInFlight) return;
  if (isShopGoodSoldOut(good)) throw new Error("商品已售罄，不能兑换");
  if (!canShopGoodExchangeNow(good)) throw new Error("商品还未开启兑换");
  shopRequestInFlight = true;
  try {
    collectConfig();
    const account = await chooseShopExchangeAccount(good);
    if (!account) return;
    if (shopPlanAccountIndex(account) < 0) throw new Error("请先添加并登录账号");
    shopExchangeNowGoodsId = String(good.goods_id || "");
    const plan = await buildShopPlan(good, account);
    if (!plan) return;
    await exchangePlanNow(plan, good.price);
  } finally {
    shopExchangeNowGoodsId = "";
    shopRequestInFlight = false;
    renderShopGoods();
  }
}

async function exchangePlanNow(planOrIndex, listPrice) {
  let body;
  let executionAccount;
  if (typeof planOrIndex === "number") {
    collectConfig();
    const plan = config.shop_exchange?.plans?.[planOrIndex];
    if (!plan?.plan_id) throw new Error("兑换计划不存在");
    if (shopPlanAccountIndex(plan) < 0) throw new Error("请重新选择并确认兑换账号");
    const planId = plan.plan_id;
    const version = configEditVersion;
    const detail = await readShopDetail(plan.goods_id);
    if (detail.type_known === false || detail.price_known === false || Number(detail.type) !== Number(plan.type)
        || (Number(plan.type) === 2 && detail.game_biz !== plan.game_biz)) {
      throw new Error("商品类型或收取要求已变化，请重新添加计划");
    }
    if (!canShopGoodExchangeNow(detail)) throw new Error("商品已售罄或未开放兑换");
    const activeTime = detail.active_exchange_timestamp || 0;
    if (!await confirmShopTarget({ ...plan, goods_name: detail.goods_name, price: detail.price,
      active_exchange_timestamp: activeTime }, "立即兑换", plan.price)) return;
    collectConfig();
    const current = config.shop_exchange?.plans?.find(item => item.plan_id === planId);
    if (version !== configEditVersion || !current || JSON.stringify(current) !== JSON.stringify(plan)) {
      throw new Error("计划已变更，请重新核对");
    }
    current.price = detail.price;
    current.goods_name = detail.goods_name;
    renderShopPlans();
    const saved = await autoSaveConfig();
    if (hasPendingConfigEdits()) throw new Error("配置已修改，请保存后再次兑换");
    const confirmed = saved.config?.shop_exchange?.plans?.find((p) => p.plan_id === planId);
    if (!confirmed) throw new Error("兑换计划已删除，请刷新页面");
    body = { plan_id: planId, plan_version: confirmed.plan_version, expected_active_time: activeTime };
    executionAccount = confirmed;
  } else {
    if (!planOrIndex || shopPlanAccountIndex(planOrIndex) < 0) throw new Error("请先选择已登录账号");
    if (!await confirmShopTarget(planOrIndex, "立即兑换", listPrice)) return;
    if (shopPlanAccountIndex(planOrIndex) < 0) throw new Error("兑换账号已变更，请重新选择");
    body = { plan: planOrIndex, expected_active_time: planOrIndex.active_exchange_timestamp || 0 };
    executionAccount = planOrIndex;
  }
  let refreshGoods = false;
  try {
    const submit = () => api("/api/shop/exchange", { method: "POST", body: JSON.stringify(body) });
    const response = await submit().catch(async error => {
      const previous = error.data?.previous;
      if (error.code !== "shop_repeat_confirmation" || !previous?.operation_id) throw error;
      const summary = [
        error.message,
        `${previous.goods_name} · 上次成功 ${formatTime(previous.finished_at || previous.started_at)}`,
        "再次兑换会提交一笔新订单，可能扣除米游币。",
      ];
      const decision = await chooseShopOption("确认再次兑换", summary.join("\n"), "操作",
        [{ value: "repeat", label: "再次兑换一件" }], "再次兑换");
      if (decision !== "repeat") return null;
      if (shopPlanAccountIndex(executionAccount) < 0) throw new Error("兑换账号已变更，请重新选择");
      body.repeat_operation_id = previous.operation_id;
      return submit();
    });
    if (!response) return;
    const result = response.result || {};
    refreshGoods = Boolean(result.ok);
    showToast(`兑换请求完成：${result.message || "未知结果"}`);
  } finally {
    shopLastBalances.delete(shopAccountMetaUrl(executionAccount, "points"));
    if (sameShopAccount(executionAccount, shopAccount)) {
      shopBalanceState = null;
      refreshShopBalance();
    }
    if (refreshGoods && activeView === "shop" && !shopGoodsLoading) {
      loadShopGoods().catch(error => showToast(error.message));
    }
    await refreshStatus({ exchangeFinished: true }).catch(() => showToast("状态刷新失败，请先核对兑换记录"));
  }
}

async function readShopDetail(goodsId) {
  const detail = await api(`/api/shop/good-detail?goods_id=${encodeURIComponent(goodsId)}`);
  if (!goodsId || String(detail.goods_id) !== String(goodsId)) throw new Error("商品信息已变化，请刷新商品列表");
  return detail;
}

async function showGoodDetail(good) {
  const detail = await readShopDetail(good.goods_id);
  const target = detail.type_known === false ? "类型待确认" : ["通用商品", "收货地址", "游戏角色和区服"][detail.type];
  const message = [
    ...shopGoodInfo(detail),
    `收取要求 · ${target || "未知"}`, `更新于 ${new Date().toLocaleString("zh-CN")}`,
  ];
  const actions = [];
  const delta = shopBalanceDelta(shopAccount, detail);
  if (detail.price_known && detail.type_known) {
    if (canShopGoodAddPlan(detail)) actions.push({ value: "plan", label: "加入计划" });
    if (canShopGoodExchangeNow(detail) && (delta === null || delta >= 0)) {
      actions.push({ value: "exchange", label: "立即兑换" });
    }
  }
  if (delta !== null) message.push(shopBalanceEstimate(delta));
  const action = await chooseShopOption(detail.goods_name, message.join("\n"), "下一步", actions, actions.length ? "选择账号" : "关闭");
  if (action === "plan" && !shopRequestInFlight) await withButtonLoading(null, "", () => addShopPlan(detail));
  if (action === "exchange") await exchangeGoodNow(detail);
}

async function confirmShopTarget(plan, action, previousPrice) {
  const account = config.accounts[shopPlanAccountIndex(plan)];
  if (!account) throw new Error("兑换账号已变更，请重新选择");
  const summary = [`${plan.goods_name} × 1`, `执行账号 ${account.name || "未命名账号"} · UID ••••${plan.account_uid.slice(-4)}`];
  if (previousPrice != null && Number(previousPrice) !== Number(plan.price)) {
    summary.push(`价格已变化 · ${previousPrice} → ${plan.price} 米游币`);
  } else {
    summary.push(`合计 ${plan.price} 米游币`);
  }
  if (Number(plan.type) === 1) {
    if (!plan.address_id) throw new Error("请先确认收货地址");
    const meta = await api(shopAccountMetaUrl(plan, "addresses"));
    const address = meta.addresses?.find(item => String(item.id) === String(plan.address_id));
    if (!address || meta.addresses_error) throw new Error("收货地址已失效或暂时无法核对，请重新选择");
    summary.push(`收货人 ${String(address.name || "").slice(0, 1)}*** · 手机尾号 ${String(address.phone || "").slice(-4)} · 地址尾号 ${String(address.id).slice(-4)}`);
  } else if (Number(plan.type) === 2) {
    if (!plan.uid || !plan.region || !plan.game_biz) throw new Error("请先确认游戏角色和区服");
    summary.push(`${plan.role_name || "角色"} · ${plan.region_name || plan.region} · ${plan.uid}`);
  }
  const balance = await readShopBalance(plan);
  if (balance.status === "login") throw new Error("该兑换账号登录已失效，请重新登录");
  if (balance.status === "ready") {
    const delta = balance.balance - Number(plan.price);
    if (delta < 0 && action === "立即兑换") throw new Error(shopBalanceEstimate(delta));
    summary.push(delta < 0 ? `${shopBalanceEstimate(delta)}，请在计划执行前补足` : shopBalanceEstimate(delta));
  } else {
    summary.push("可用余额待确认，可取消后刷新余额再核对");
  }
  summary.push("个人限购以米游社实际校验为准");
  if (action === "加入计划") {
    summary.push(plan.enable ? `计划时间 ${timestampToBeijingText(plan.exchange_at)}（北京时间）` : "保存为暂停计划");
    if (plan.enable && !config.shop_exchange?.enable) summary.push("兑换调度已关闭，开启后才会自动执行");
  }
  const decision = await chooseShopOption(`确认${action}`, summary.join("\n"), "操作", [{ value: "confirm", label: action }], `确认${action}`);
  if (decision !== "confirm") return false;
  const latest = await readShopDetail(plan.goods_id);
  if (!latest.type_known || !latest.price_known || Number(plan.type) !== latest.type || Number(plan.price) !== latest.price
      || latest.goods_name !== plan.goods_name || (latest.type === 2 && latest.game_biz !== plan.game_biz)) {
    throw new Error("商品信息再次发生变化，请重新核对详情");
  }
  if (action === "立即兑换") {
    if (!canShopGoodExchangeNow(latest)) throw new Error("商品已售罄或未开放兑换");
    if ((latest.active_exchange_timestamp || 0) !== (plan.active_exchange_timestamp || 0)) {
      throw new Error("当前兑换场次已变化，请重新核对");
    }
  }
  if (action === "加入计划") {
    const now = Math.floor(Date.now() / 1000);
    if (!canShopGoodAddPlan(latest) || nextShopStart(latest, now) !== plan.offered_exchange_at) {
      throw new Error("商品场次已变化或过期，请重新选择");
    }
    if (plan.enable && plan.exchange_at <= now) throw new Error("计划时间已过期，请重新安排");
  }
  if (shopPlanAccountIndex(plan) < 0) throw new Error("兑换账号已变更，请重新选择");
  if (action === "立即兑换" && shopBalanceState?.checkedAt > (balance.checkedAt || 0)) {
    const delta = shopBalanceDelta(plan, latest);
    if (delta !== null && delta < 0) throw new Error(shopBalanceEstimate(delta));
  }
  return true;
}

async function buildShopPlan(good, account, schedule = false) {
  const accountIndex = shopPlanAccountIndex(account);
  if (accountIndex < 0) throw new Error("请先选择已登录账号");
  const accountUid = account.account_uid;
  const accountId = account.account_id || config.accounts[accountIndex].account_id || "";
  const detail = await readShopDetail(good.goods_id);
  if (detail.type_known === false || detail.price_known === false || ![0, 1, 2].includes(Number(detail.type))) {
    throw new Error("商品类型或价格暂时无法确认，请刷新商品列表");
  }
  const fpData = await api("/api/shop/device-fp");
  const base = { ...good, ...detail };
  const plan = {
    plan_id: crypto.randomUUID ? crypto.randomUUID() :
      Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, "0")).join(""),
    account_uid: accountUid,
    account_id: accountId,
    enable: true,
    auto: true,
    account_index: accountIndex,
    goods_id: base.goods_id,
    goods_name: base.goods_name,
    icon: base.icon,
    price: base.price,
    stock: base.stock,
    type: Number(base.type || 0),
    exchange_at: 0,
    active_exchange_timestamp: detail.active_exchange_timestamp || 0,
    game: base.game || "",
    game_biz: base.game_biz || "",
    device_fp: fpData.device_fp || "",
    uid: "",
    region: "",
    role_name: "",
    region_name: "",
    address_id: "",
    last_result: "",
    last_attempt_key: "",
    last_run: "",
  };
  if (!await chooseShopTarget(plan)) return null;
  if (schedule) {
    plan.offered_exchange_at = nextShopStart(detail, Math.floor(Date.now() / 1000));
    if (plan.offered_exchange_at !== null) {
      plan.exchange_at = plan.offered_exchange_at;
    } else {
      const selection = await chooseShopOption("安排兑换时间", "商品暂无已公布的未来场次。", "安排方式",
        [{ value: "manual", label: "手动设置时间" }, { value: "paused", label: "保存为暂停计划" }], "继续",
        { datetime: true });
      if (!selection) return null;
      plan.enable = selection.value === "manual";
      plan.exchange_at = selection.timestamp;
    }
  }
  plan.account_index = shopPlanAccountIndex(plan);
  if (plan.account_index < 0) throw new Error("兑换账号已删除或退出登录，请重新选择");
  return plan;
}

async function chooseShopTarget(plan, confirmSingleRole = false) {
  if (Number(plan.type) === 2) {
    if (!plan.game_biz) {
      throw new Error("商品详情缺少 game_biz，无法自动匹配游戏角色");
    }
    const meta = await api(
      shopAccountMetaUrl(plan, "roles", plan.game_biz),
    );
    const roles = (meta.roles || []).filter(role => role.uid && role.region);
    if (!roles.length) throw new Error("未找到该商品对应的绑定游戏角色");
    const role = await chooseShopRole(roles, plan.goods_name, confirmSingleRole);
    if (!role) return false;
    plan.uid = role.uid || "";
    plan.region = role.region || "";
    plan.role_name = role.nickname || "";
    plan.region_name = role.region_name || "";
  } else if (Number(plan.type) === 1) {
    const meta = await api(shopAccountMetaUrl(plan, "addresses"));
    if (meta.addresses_error) throw new Error(meta.addresses_error);
    const addresses = (meta.addresses || []).filter(address => address.id);
    if (!addresses.length) throw new Error("请先在米游社配置收货地址，再重新添加商品");
    const addressId = await chooseShopOption("确认收货地址", plan.goods_name, "收货地址", addresses.map(address => ({
      value: String(address.id), label: `${address.name} · ${String(address.phone || "").replace(/(\d{3})\d+(\d{4})$/, "$1****$2")} · ${address.address}`,
    })), "使用此地址");
    if (addressId === null) return false;
    plan.address_id = addressId;
  }
  return true;
}

async function refreshShopPlanAddresses(index) {
  const plan = config.shop_exchange?.plans?.[index];
  if (!plan || Number(plan.type) !== 1 || shopPlanAccountIndex(plan) < 0) return;
  const planId = plan.plan_id;
  const accountUid = plan.account_uid;
  const accountId = plan.account_id || "";
  const cacheKey = accountId ? JSON.stringify([accountId, accountUid]) : accountUid;
  const requests = addressRequests;
  const select = document.querySelector(
    `[data-shop-plan="${index}"] [data-address-select]`,
  );
  if (!select || select.disabled) return;
  const currentValue = plan.address_id || "";
  // 禁用加载中的控件也会被 collectConfig 读取，必须保留其原值。
  select.innerHTML = `<option value="${escapeAttr(currentValue)}">加载中...</option>`;
  select.disabled = true;
  let request = requests.get(cacheKey);
  if (!request) {
    request = api(`/api/shop/account-meta?account_uid=${encodeURIComponent(accountUid)}&account_id=${encodeURIComponent(accountId)}&section=addresses`);
    requests.set(cacheKey, request);
  }
  try {
    const meta = await request;
    if (requests !== addressRequests) return;
    collectConfig();
    const currentIndex = config.shop_exchange?.plans?.findIndex((item) => item.plan_id === planId) ?? -1;
    const current = config.shop_exchange?.plans?.[currentIndex];
    if (!planId || !current || current.account_uid !== accountUid || (current.account_id || "") !== accountId) return;
    if (meta.addresses_error || !Array.isArray(meta.addresses)) throw new Error("获取地址失败");
    const addresses = meta.addresses;
    shopPlanAddressCache.set(cacheKey, addresses);
    const currentSelect = document.querySelector(`[data-shop-plan="${currentIndex}"] [data-address-select]`);
    if (!currentSelect?.isConnected) return;
    const selectedId = current.address_id || "";
    currentSelect.innerHTML = buildAddressOptions(addresses, selectedId);
    currentSelect.disabled = false;
  } catch {
    if (requests !== addressRequests) return;
    collectConfig();
    const currentIndex = config.shop_exchange?.plans?.findIndex((item) => item.plan_id === planId) ?? -1;
    const current = config.shop_exchange?.plans?.[currentIndex];
    if (!planId || !current || current.account_uid !== accountUid || (current.account_id || "") !== accountId) return;
    const currentSelect = document.querySelector(`[data-shop-plan="${currentIndex}"] [data-address-select]`);
    if (!currentSelect?.isConnected) return;
    const selectedId = current.address_id || "";
    currentSelect.innerHTML = `<option value="${escapeAttr(selectedId)}" selected>${selectedId ? escapeHtml(selectedId) + "（获取地址失败）" : "获取地址失败"}</option>`;
    currentSelect.disabled = false;
  } finally {
    if (requests.get(cacheKey) === request) requests.delete(cacheKey);
    select.disabled = false;
  }
}

function shopPlanAddressSelectHtml(plan) {
  if (shopPlanAccountIndex(plan) < 0) return `<option value="">请先确认账号</option>`;
  const cached = shopPlanAddressCache.get(plan.account_id ? JSON.stringify([plan.account_id, plan.account_uid]) : plan.account_uid);
  if (!cached) return `<option value="${escapeAttr(plan.address_id || "")}">加载中...</option>`;
  return buildAddressOptions(cached, plan.address_id || "");
}

function buildAddressOptions(addresses, selectedId) {
  selectedId = String(selectedId || "");
  const options = [`<option value="" ${selectedId ? "" : "selected"}>请选择收货地址</option>`];
  if (selectedId && !addresses.some((addr) => String(addr.id) === selectedId)) {
    options.push(`<option value="${escapeAttr(selectedId)}" selected>${escapeHtml(selectedId)}（已失效）</option>`);
  }
  for (const addr of addresses) {
    const id = String(addr.id || "");
    const label = [addr.name, addr.address].filter(Boolean).join(" - ");
    const sel = id === selectedId ? "selected" : "";
    options.push(
      `<option value="${escapeAttr(id)}" ${sel}>${escapeHtml(label || id)}</option>`,
    );
  }
  return options.join("");
}

function shopRoleDisplay(plan) {
  if (!plan.uid) return "不需要";
  return [plan.role_name, plan.uid].filter(Boolean).join(" / ") || plan.uid;
}

function shopServerDisplay(plan) {
  if (!plan.region && !plan.game_biz) return "不需要";
  const readable = plan.region_name
    ? `${plan.region_name}${plan.region ? ` (${plan.region})` : ""}`
    : plan.region;
  return [readable, plan.game_biz].filter(Boolean).join(" / ");
}

function isShopGoodSoldOut(good) {
  return Boolean(good?.sold_out);
}

function canShopGoodAddPlan(good) {
  if (!good || good.price_known === false || good.type_known === false) return false;
  if (good?.stock_status === "unknown") return good.display_status === "scheduled";
  if (!isShopGoodSoldOut(good)) return true;
  return good?.display_status === "sold_out_with_next";
}

function canShopGoodExchangeNow(good) {
  if (!good || good.price_known === false || good.type_known === false
      || isShopGoodSoldOut(good) || good.stock_status === "unknown") return false;
  return good.display_status === "online" || good.display_status === "always";
}

function shopAccounts() {
  return (config?.accounts || []).map(account => {
    const identity = { account_id: account.account_id || "", account_uid: String(account.stuid || "").trim() };
    const suffix = identity.account_uid ? ` · UID ••••${identity.account_uid.slice(-4)}` : "";
    const label = `${account.name || "未命名账号"}${suffix}`;
    const reason = !identity.account_id || !identity.account_uid || !String(account.cookie || "").trim() || account._draft
      ? "兑换资料不完整" : shopPlanAccountIndex(identity) < 0 ? "账号身份待确认" : "";
    return { ...identity, label, reason };
  });
}

function sameShopAccount(first, second) {
  return Boolean(first && second && (first.account_id || "") === (second.account_id || "")
    && first.account_uid === second.account_uid);
}

function syncShopAccount() {
  if (!$("shopAccount") || !config) return;
  const accounts = shopAccounts();
  const available = accounts.filter(account => !account.reason);
  if (shopAccount && !available.some(account => sameShopAccount(account, shopAccount))) {
    selectShopAccount(null);
  } else if (!shopAccount && activeView === "shop" && shopAccountAutoSelect && available.length === 1) {
    selectShopAccount(available[0]);
  }
  renderShopAccount(accounts);
}

function selectShopAccount(account) {
  shopAccountAutoSelect = false;
  shopAccount = account;
  shopBalanceState = null;
  if ($("shopAccountFilter")?.value) shopCurrentPage = 1;
  renderShopAccount();
  renderShopPlansMetric();
  if (account) refreshShopBalance();
  else renderShopGoods();
}

function renderShopAccount(accounts = shopAccounts()) {
  const select = $("shopAccount");
  if (!select) return;
  const options = `<option value="">请选择兑换账号</option>${accounts.map(account =>
    `<option value="${escapeAttr(account.account_id)}" ${account.reason ? "disabled" : ""}>${escapeHtml(account.label + (account.reason ? ` · ${account.reason}` : ""))}</option>`
  ).join("")}`;
  if (select.dataset.options !== options) {
    select.innerHTML = options;
    select.dataset.options = options;
  }
  select.value = shopAccount?.account_id || "";
  select.disabled = !accounts.length;
  const state = shopBalanceState;
  const status = state?.status;
  const lastKnown = status === "stale" ? state : state?.lastKnown;
  const manage = !accounts.length || accounts.some(account => account.reason) || status === "login";
  $("shopBalanceRefresh").disabled = !shopAccount || status === "loading";
  $("shopAccountManage").hidden = !manage;
  $("shopBalance").textContent = !shopAccount
    ? accounts.length ? "请选择可用的兑换账号" : "暂无兑换账号"
    : ({
      loading: "正在查询可用余额…",
      ready: `可用余额 ${state?.balance?.toLocaleString("zh-CN")} 米游币`,
      stale: "余额已过期",
      unknown: "余额字段缺失或无法识别",
      error: "暂时无法查询余额",
      timeout: "余额查询超时",
      login: "登录已失效",
    }[status] || "余额待查询");
  const lastBalance = lastKnown ? `上次余额 ${lastKnown.balance.toLocaleString("zh-CN")} 米游币` : "";
  $("shopAccountHint").textContent = status === "ready" ? `更新于 ${new Date(state.checkedAt).toLocaleString("zh-CN")}` : ({
    error: lastBalance ? `${lastBalance}，刷新失败` : "连接未能返回余额，可刷新重试",
    timeout: lastBalance ? `${lastBalance}，可刷新重试` : "可点击「刷新余额」重试",
    stale: `${lastBalance}，请刷新确认`,
    unknown: "米游社未返回可用余额，可刷新重试",
    login: "请前往账号管理重新登录",
  }[status] || "");
}

function renderShopPlansMetric() {
  const metric = $("shopPlansMetric");
  if (!metric) return;
  const plans = config?.shop_exchange?.plans || [];
  const index = shopPlanAccountIndex(shopAccount);
  const own = index < 0 ? "" : `本账号 ${plans.filter(plan =>
    !plan.needs_account_confirmation && shopPlanAccountIndex(plan) === index).length} · `;
  metric.textContent = `${own}全部 ${plans.length}`;
}

function shopAccountMetaUrl(account, section, gameBiz = "") {
  const params = new URLSearchParams({
    account_uid: account.account_uid, account_id: account.account_id || "", section,
  });
  if (gameBiz) params.set("game_biz", gameBiz);
  return `/api/shop/account-meta?${params}`;
}

async function readShopBalance(account, { fresh = false } = {}) {
  const url = shopAccountMetaUrl(account, "points");
  const existing = shopBalanceRequests.get(url);
  if (!fresh && existing) return existing;
  const signal = AbortSignal.timeout?.(45_000);
  const request = (async () => {
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const meta = await api(url, { signal });
        if (!meta.points_error) {
          if (!Number.isSafeInteger(meta.balance) || meta.balance < 0) return { status: "unknown" };
          return { status: "ready", balance: meta.balance, checkedAt: Date.now() };
        }
        if (shopLoginError(meta.points_error)) return { status: "login" };
        if (attempt || meta.points_retryable !== true || signal?.aborted) break;
      } catch (error) {
        if (shopLoginError(error.message)) return { status: "login" };
        if (attempt || signal?.aborted || !(error.name === "TypeError" || [502, 503, 504].includes(error.status))) break;
      }
    }
    return { status: signal?.aborted ? "timeout" : "error" };
  })();
  shopBalanceRequests.set(url, request);
  try {
    return await request;
  } finally {
    if (shopBalanceRequests.get(url) === request) shopBalanceRequests.delete(url);
  }
}

function shopLoginError(message) {
  return /未登录|登录失效|cookie.*过期|expired/i.test(message);
}

async function refreshShopBalance() {
  const account = shopAccount;
  if (!account || shopBalanceState?.status === "loading") return;
  const pending = { status: "loading" };
  shopBalanceState = pending;
  renderShopAccount();
  renderShopGoods();
  const state = await readShopBalance(account, { fresh: true });
  if (shopBalanceState !== pending || !sameShopAccount(account, shopAccount) || shopPlanAccountIndex(account) < 0) return;
  const url = shopAccountMetaUrl(account, "points");
  if (state.status === "ready") shopLastBalances.set(url, state);
  if (state.status === "login") shopLastBalances.delete(url);
  if (state.status === "error" || state.status === "timeout") state.lastKnown = shopLastBalances.get(url);
  shopBalanceState = state;
  renderShopAccount();
  renderShopGoods();
  if (state.status === "ready") {
    setTimeout(() => {
      if (shopBalanceState !== state) return;
      shopBalanceState = { ...state, status: "stale" };
      renderShopAccount();
      renderShopGoods();
    }, SHOP_BALANCE_MAX_AGE);
  }
}

function shopBalanceDelta(account, good) {
  if (!sameShopAccount(account, shopAccount) || shopBalanceState?.status !== "ready"
      || Date.now() - shopBalanceState.checkedAt >= SHOP_BALANCE_MAX_AGE
      || good.price_known === false || !Number.isSafeInteger(good.price) || good.price < 0) return null;
  return shopBalanceState.balance - good.price;
}

function shopBalanceEstimate(delta) {
  return delta < 0 ? `还差 ${(-delta).toLocaleString("zh-CN")} 米游币`
    : `预计兑换后剩余 ${delta.toLocaleString("zh-CN")} 米游币`;
}

function chooseShopExchangeAccount(good) {
  return chooseShopAccount(good, "选择兑换账号", "下一步");
}

function chooseShopPlanAccount(good) {
  return chooseShopAccount(good, "选择计划账号", "下一步");
}

async function chooseShopRole(roles, goodsName, confirmSingleRole = false) {
  if (roles.length === 1 && !confirmSingleRole) return roles[0];
  const choices = roles.map((role, index) => ({
    value: String(index),
    label: `${role.nickname || role.uid} · ${role.region_name || role.region}（${role.uid}）`,
  }));
  const index = await chooseShopOption("选择收取商品的角色", goodsName, "角色与区服", choices, "使用此角色");
  return index === null ? null : roles[Number(index)];
}

async function chooseShopAccount(good, title, action) {
  const accounts = shopAccounts().filter(account => !account.reason);
  if (!accounts.length) throw new Error("请前往账号管理补全兑换账号资料");
  const choices = accounts.map(account => ({
    value: account.account_id, label: account.label, selected: sameShopAccount(account, shopAccount),
  }));
  const selectedId = await chooseShopOption(title, good.goods_name || "商品兑换", "执行账号", choices, action);
  return accounts.find(account => account.account_id === selectedId) || null;
}

function chooseShopOption(title, description, label, choices, action, options = {}) {
  const opener = document.activeElement;
  const dialog = document.createElement("dialog");
  dialog.className = "modal-card shop-account-dialog";
  dialog.setAttribute("aria-label", title);
  dialog.innerHTML = `
    <div class="modal-head">
      <div><h2>${escapeHtml(title)}</h2><p>${escapeHtml(description)}</p></div>
      <button class="ghost icon-only" type="button" data-modal-cancel title="关闭">
        <svg><use href="#i-x"></use></svg>
      </button>
    </div>
    <label ${choices.length ? "" : "hidden"}><span>${escapeHtml(label)}</span><select autofocus>
      ${choices.map(({ value, label, selected }) => `<option value="${escapeAttr(value)}" ${selected ? "selected" : ""}>${escapeHtml(label)}</option>`).join("")}
    </select></label>
    ${options.datetime ? `<label data-modal-datetime><span>兑换时间（北京时间）</span>
      <input type="datetime-local" step="1" /></label>` : ""}
    <div class="modal-actions">
      <button class="ghost" type="button" data-modal-cancel>取消</button>
      <button class="primary" type="button" data-modal-confirm>${escapeHtml(action)}</button>
    </div>`;
  return new Promise((resolve) => {
    const select = dialog.querySelector("select");
    const dateLabel = options.datetime ? dialog.querySelector("[data-modal-datetime]") : null;
    const dateInput = dateLabel?.querySelector("input");
    let selection = null;
    if (dateInput) {
      select.addEventListener("change", () => { dateLabel.hidden = select.value !== "manual"; });
      dateInput.addEventListener("input", () => dateInput.setCustomValidity(""));
    }
    dialog.addEventListener("close", () => {
      dialog.remove();
      if (opener?.isConnected) opener.focus();
      resolve(selection);
    }, { once: true });
    dialog.querySelectorAll("[data-modal-cancel]").forEach(button => {
      button.addEventListener("click", () => dialog.close());
    });
    dialog.querySelector("[data-modal-confirm]").addEventListener("click", () => {
      if (dateInput && select.value === "manual") {
        const timestamp = localInputToTimestamp(dateInput.value);
        if (!Number.isSafeInteger(timestamp) || timestamp <= Date.now() / 1000) {
          dateInput.setCustomValidity("请选择未来的北京时间");
          dateInput.reportValidity();
          return;
        }
        selection = { value: select.value, timestamp };
      } else {
        selection = dateInput ? { value: select.value, timestamp: 0 } : select.value;
      }
      dialog.close();
    });
    dialog.addEventListener("click", event => {
      if (event.target !== dialog) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
    document.body.append(dialog);
    dialog.showModal();
  });
}

async function withButtonLoading(button, loadingText, task) {
  if (shopRequestInFlight) return;
  if (!button) {
    shopRequestInFlight = true;
    try {
      await task();
    } finally {
      shopRequestInFlight = false;
    }
    return;
  }
  if (button.disabled) return;
  const restoreFocus = document.activeElement === button;
  const label = button.querySelector("span");
  const originalText = label?.textContent || "";
  shopRequestInFlight = true;
  button.disabled = true;
  button.classList.add("is-loading");
  if (label) label.textContent = loadingText;
  try {
    await task();
  } catch (error) {
    showToast(error.message);
  } finally {
    button.classList.remove("is-loading");
    button.disabled = false;
    if (label) label.textContent = originalText;
    shopRequestInFlight = false;
    if (restoreFocus && button.isConnected && document.activeElement === document.body) button.focus();
  }
}

function shopPlanStatus(plan) {
  const scheduler = statusCache.exchange_scheduler;
  const progress = scheduler?.progress_by_id?.[plan.plan_id];
  if (progress) {
    const attempt = progress.attempt > 0 ? ` · 第 ${progress.attempt} 次请求` : "";
    return `正在兑换${attempt} · ${progress.message}`;
  }
  if (shopPlanAccountIndex(plan) < 0) return "请重新选择并确认账号";
  if (plan.enable === false) return "已暂停";
  if (plan.auto === false) return "手动执行";
  const skipped = scheduler?.skipped?.[`${plan.plan_id}:${plan.plan_version || ""}`];
  if (skipped) return `${skipped}，请重新安排`;
  if (!plan.exchange_at) return "请设置未来的兑换时间";
  if (plan.exchange_at <= Date.now() / 1000) return "已过期，需重新安排";
  if (config.shop_exchange?.enable === false) return "兑换调度已关闭";
  return `等待 ${formatTime(timestampToIso(plan.exchange_at))}`;
}

function timestampToLocalInput(value) {
  const timestamp = Number(value || 0);
  if (!timestamp) return "";
  const date = new Date((timestamp + 8 * 60 * 60) * 1000);
  const pad = (item) => String(item).padStart(2, "0");
  const minute = `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}T${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}`;
  return date.getUTCSeconds() ? `${minute}:${pad(date.getUTCSeconds())}` : minute;
}

function localInputToTimestamp(value) {
  if (!value) return 0;
  const match = String(value).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/);
  if (!match) return 0;
  const [, year, month, day, hour, minute, second = "0"] = match;
  const timestamp = Date.UTC(
    Number(year),
    Number(month) - 1,
    Number(day),
    Number(hour) - 8,
    Number(minute),
    Number(second),
  );
  return Number.isFinite(timestamp) ? Math.floor(timestamp / 1000) : 0;
}

function timestampToIso(value) {
  const timestamp = Number(value || 0);
  return timestamp ? timestampToBeijingText(timestamp) : "";
}

function timestampToBeijingText(value) {
  const timestamp = Number(value || 0);
  if (!timestamp) return "";
  const date = new Date((timestamp + 8 * 60 * 60) * 1000);
  const pad = (item) => String(item).padStart(2, "0");
  return `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())} ${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}:${pad(date.getUTCSeconds())}`;
}

function serverConfig({ includeDrafts = true } = {}) {
  for (const [id, label] of [["shopRetrySeconds", "兑换重试时长"], ["shopRetryInterval", "兑换重试间隔"]]) {
    const control = $(id);
    if (control?.validity && (!control.validity.valid || control.value === "")) {
      throw new Error(`请填写有效的${label}（${control.min} 至 ${control.max} 秒）`);
    }
  }
  const balanceReminder = $("shopBalanceReminder");
  if (balanceReminder?.validity && (!balanceReminder.validity.valid || balanceReminder.value === "")) {
    throw new Error("请填写有效的米游币余额提醒阈值（0 或更大的整数）");
  }
  collectConfig();
  const payload = JSON.parse(JSON.stringify(config));
  payload.accounts = (payload.accounts || [])
    .filter((account) => includeDrafts || !account._draft)
    .map(({ _draft, _draft_id, _edit_name, ...account }) => account);
  return payload;
}

function scopedConfig(scope) {
  const payload = JSON.parse(JSON.stringify(savedConfig));
  if (scope.account) {
    const { _draft, _draft_id, _edit_name, ...account } = scope.account;
    const current = payload.accounts.find(item => item.account_id === account.account_id);
    if (current) current.name = scope.name;
    else if (_draft) payload.accounts.push({ ...account, name: scope.name });
    else throw new Error("账号已删除，请重新载入配置");
    return payload;
  }
  const { section, channel } = scope;
  if (section === "push" && channel.provider === "qq" && channel.enable && channel.push_url) {
    let target;
    try { target = new URL(channel.push_url); } catch {}
    if (!target?.hostname || !["http:", "https:"].includes(target.protocol)) {
      throw new Error("QQ 推送地址必须是完整的 HTTP 或 HTTPS URL");
    }
  }
  const settings = payload[section];
  const index = settings.channels.findIndex(item => item.provider === channel.provider);
  if (section === "push" && !shouldSavePushChannel(channel)) {
    if (index >= 0) settings.channels.splice(index, 1);
  } else if (index < 0) {
    settings.channels.push(channel);
  } else {
    settings.channels[index] = channel;
  }
  settings.enable = settings.channels.some(item => item.enable);
  return payload;
}

function validateUniqueAccountUids(accounts) {
  const seen = new Map();
  accounts.forEach((account, index) => {
    const uid = String(account.stuid || "").trim();
    if (!uid) return;
    if (seen.has(uid)) {
      throw new Error(`UID ${uid} 已存在，不能重复添加同一账号`);
    }
    seen.set(uid, index);
  });
}

function hasPendingConfigEdits() {
  return isSavingConfig || configEditVersion !== configSavedVersion;
}

async function changeConfigItem(action, id, plan) {
  if (configConflict || hasPendingConfigEdits()) throw new Error("请先完成当前设置的保存，再操作账号或计划");
  const shell = document.querySelector(".shell");
  shell.inert = true;
  isSavingConfig = true;
  configLoadSeq += 1;
  renderSaveStatus();
  try {
    const response = await api("/api/config/item", {
      method: "POST",
      signal: AbortSignal.timeout?.(20000),
      body: JSON.stringify({ action, id, plan, _revision: config._revision }),
    });
    config._revision = response._revision;
    config._non_shop_revision = response._non_shop_revision;
    config.shop_exchange = response.shop_exchange;
    if (savedConfig) {
      savedConfig.shop_exchange = response.shop_exchange;
      if (action === "remove_account") savedConfig.accounts = savedConfig.accounts.filter(item => item.account_id !== id);
    }
    statusCache.snapshot = "";
    delete statusCache.shop_exchange;
    showConfigSaveError("");
    return response;
  } catch (error) {
    if (error.code === "config_conflict" || !error.status || error.status >= 500) {
      configConflict = true;
      showConfigSaveError(error.status === 409 ? error.message : "操作结果尚未确认，请重新载入并核对账号和计划。");
    }
    throw error;
  } finally {
    isSavingConfig = false;
    shell.inert = false;
    renderSaveStatus();
  }
}

function enqueueConfigSave(includeDrafts, scope) {
  if (configConflict) throw new Error("存在配置冲突，请先处理页面上的保存提示");
  const snapshot = scope ? null : serverConfig({ includeDrafts });
  const omittedDraftIds = scope || includeDrafts ? [] : (config.accounts || [])
    .filter(account => account._draft).map(account => account.account_id);
  const version = scope ? configEditVersion : ++configEditVersion;
  if (!scope) clearTimeout(autoSaveTimer);
  configLoadSeq += 1;
  pendingConfigSaves += 1;
  isSavingConfig = true;
  renderSaveStatus();
  const operation = configSaveQueue.then(async () => {
    if (configConflict) throw new Error("存在配置冲突，请先处理页面上的保存提示");
    const payload = scope ? scopedConfig(scope) : snapshot;
    for (const account of config.accounts || []) {
      if (!account._draft && omittedDraftIds.includes(account.account_id)
          && !payload.accounts.some(item => item.account_id === account.account_id)) {
        const { _draft, _draft_id, _edit_name, login_ticket, ...savedAccount } = account;
        payload.accounts.push(savedAccount);
      }
      const pending = payload.accounts?.find(item => item.account_id === account.account_id);
      if (pending?.login_ticket && !account._draft && !account.login_ticket) delete pending.login_ticket;
    }
    if (!scope && savedConfig) {
      for (const account of payload.accounts) {
        const saved = savedConfig.accounts.find(item => item.account_id === account.account_id);
        if (saved) account.name = saved.name;
      }
      for (const section of ["push", "captcha"]) {
        if (savedConfig[section] && payload[section]) {
          payload[section].channels = savedConfig[section].channels;
          payload[section].enable = savedConfig[section].enable;
        }
      }
    }
    validateUniqueAccountUids(payload.accounts || []);
    payload._revision = config._revision;
    payload.device = config.device;
    const response = await api("/api/config", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (response.config) savedConfig = response.config;
    config._revision = response.config?._revision ?? config._revision;
    config._non_shop_revision = response.config?._non_shop_revision;
    if (response.config?.device && JSON.stringify(config.device) !== JSON.stringify(response.config.device)) {
      config.device = response.config.device;
      renderDevice();
    }
    statusCache.snapshot = "";
    delete statusCache.shop_exchange;
    for (const saved of response.config?.accounts || []) {
      const local = config.accounts?.find(account => account.account_id === saved.account_id);
      if (!local?._draft || !payload.accounts.some(account => account.account_id === saved.account_id)) continue;
      local._draft = false;
      delete local.login_ticket;
      for (const field of ["cookie", "stoken", "mid", "ltoken", "cookie_token"]) local[field] = saved[field] || "";
      document.querySelectorAll?.(".account-row").forEach(row => {
        if (row.querySelector('[data-field="account_id"]')?.value !== saved.account_id) return;
        row.dataset.draft = "0";
        delete row.dataset.draftId;
        for (const field of ["login_ticket", "cookie", "stoken", "mid"]) {
          const input = row.querySelector(`[data-field="${field}"]`);
          if (input) input.value = local[field] || "";
        }
      });
    }
    if (!scope) {
      configSavedVersion = Math.max(configSavedVersion, version);
      for (const [key, edit] of pendingPreferences) {
        if (edit.version <= version) pendingPreferences.delete(key);
      }
      showConfigSaveError("");
    }
    return response;
  }).catch(error => {
    if (error.code === "config_conflict") configConflict = true;
    if (!scope || configConflict) showConfigSaveError(error.message);
    throw error;
  }).finally(() => {
    pendingConfigSaves -= 1;
    isSavingConfig = pendingConfigSaves > 0;
    renderSaveStatus();
  });
  // 某次失败仍交给调用者显示；不能阻断排在后面的新编辑。
  configSaveQueue = operation.catch(() => {});
  return operation;
}

function showConfigSaveError(message) {
  const banner = $("configSaveError");
  if (!banner) return;
  banner.hidden = !message;
  $("configSaveErrorText").textContent = message;
  $("configSaveRetry").hidden = configConflict;
  $("configSaveCompare").hidden = !configConflict || !pendingPreferences.size;
  renderSaveStatus();
}

function renderSaveStatus() {
  const node = $("configSaveStatus");
  const failed = !$("configSaveError").hidden;
  const accountDraft = config?.accounts.some(account => account._draft);
  const nameInput = document.querySelector("[data-account-name-edit]");
  const savedName = nameInput?.parentElement.querySelector('[data-field="name"]')?.value;
  const editing = Boolean(nameInput && nameInput.value.trim() !== savedName)
    || config?.accounts.some((account, index) => index !== editingAccountIndex &&
      account._edit_name !== undefined && account._edit_name !== account.name)
    || editingPushProviders.size || editingCaptchaProviders.size;
  const dirty = configEditVersion !== configSavedVersion || accountDraft || editing;
  node.dataset.state = failed ? "error" : isSavingConfig ? "saving" : dirty ? "dirty" : "normal";
  if (failed) node.textContent = configConflict ? "需核对配置" : "保存失败";
  else if (isSavingConfig) node.textContent = "保存中…";
  else if (configEditVersion !== configSavedVersion) node.textContent = "待保存";
  else if (accountDraft) node.textContent = "有账号草稿";
  else if (editing) node.textContent = "有未保存的编辑";
  else node.textContent = "配置已保存";
}

function describePreference(value) {
  return typeof value === "boolean" ? (value ? "开启" : "关闭") : String(value);
}

async function comparePreferences() {
  const button = $("configSaveCompare");
  if (isSavingConfig || button.disabled || !configConflict) return;
  const version = configEditVersion;
  button.disabled = true;
  const dialog = document.createElement("dialog");
  dialog.className = "modal-card shop-account-dialog";
  dialog.setAttribute("aria-label", "对比普通设置");
  try {
    const latest = await api("/api/config");
    if (version !== configEditVersion || !configConflict) return;
    const fields = [];
    for (const [id, edit] of pendingPreferences) {
      const [label, section, key] = preferenceFields[id];
      const current = latest[section][key];
      const value = $(id).type === "number" ? Number(edit.value) : edit.value;
      if (current !== value) fields.push({ label, section, key, current, value });
    }
    dialog.innerHTML = `
      <div class="modal-head"><div><h2>对比普通设置</h2>
        <p>${fields.length ? "勾选要保留的本页输入。未勾选的字段沿用服务器值。" : "本页普通设置已与服务器一致。"}</p></div></div>
      ${fields.map(field => `<label class="check-row"><input type="checkbox" data-use-local />
        <span><strong>${escapeHtml(field.label)}</strong><br>服务器 ${escapeHtml(describePreference(field.current))} · 本页 ${escapeHtml(describePreference(field.value))}</span></label>`).join("")}
      <p class="panel-hint">确认后将重新载入配置，并放弃本页其他未保存的修改。账号、凭证和兑换计划需单独核对。</p>
      <div class="modal-actions"><button class="ghost" type="button" data-cancel autofocus>取消</button>
      <button class="primary" type="button" data-apply>使用服务器设置</button></div>`;
    const choices = [...dialog.querySelectorAll("[data-use-local]")];
    const apply = dialog.querySelector("[data-apply]");
    dialog.addEventListener("change", () => {
      apply.textContent = choices.some(input => input.checked) ? "保存所选并重新载入" : "使用服务器设置";
    });
    dialog.querySelector("[data-cancel]").onclick = () => dialog.close();
    const closed = new Promise(resolve => dialog.addEventListener("close", resolve, { once: true }));
    document.body.append(dialog);
    dialog.showModal();
    apply.onclick = () => dialog.close("apply");
    await closed;
    if (dialog.returnValue !== "apply" || !configConflict) return;
    if (version !== configEditVersion || isSavingConfig) throw new Error("本页输入已变化，请重新对比");
    if (activeLoginIndex !== null || config.accounts.some(account => account._draft)) {
      throw new Error("请先结束登录并处理账号草稿，再合并普通设置");
    }
    const selected = fields.filter((field, index) => choices[index].checked);
    for (const field of selected) latest[field.section][field.key] = field.value;
    if (latest.account_gap.min_minutes > latest.account_gap.max_minutes) {
      throw new Error("最短等待时间超过最长等待时间，请调整后重新对比");
    }
    const result = selected.length ? (await api("/api/config", { method: "POST", body: JSON.stringify(latest) })).config
      : await api("/api/config");
    if (version !== configEditVersion || activeLoginIndex !== null || config.accounts.some(account => account._draft)) {
      throw new Error("对比期间又有编辑，请重新核对服务器设置");
    }
    replaceEditedConfig(result);
    showToast(selected.length ? "已保存所选设置" : "已载入服务器设置");
  } catch (error) {
    showConfigSaveError(error.message);
  } finally {
    dialog.remove();
    button.disabled = false;
    if (configConflict) button.focus();
  }
}

function replaceEditedConfig(incoming) {
  clearTimeout(autoSaveTimer);
  configLoadSeq += 1;
  configEditVersion += 1;
  configSavedVersion = configEditVersion;
  pendingPreferences.clear();
  configConflict = false;
  savedConfig = incoming;
  config = JSON.parse(JSON.stringify(incoming));
  statusCache.snapshot = "";
  delete statusCache.shop_exchange;
  editingAccountIndex = null;
  activeLoginIndex = null;
  localLoginPanel = null;
  clearLoginCountdown();
  expandedCloudAccounts.clear();
  expandedTaskAccounts.clear();
  editingPushProviders.clear();
  editingCaptchaProviders.clear();
  shopPlanAddressCache.clear();
  addressRequests = new Map();
  renderConfig();
  showConfigSaveError("");
}

async function saveConfig(message = "配置已保存", scope) {
  const response = await enqueueConfigSave(true, scope);
  showToast(message);
  if (!scope) await loadConfig();
  return response;
}

async function autoSaveConfig() {
  try {
    return enqueueConfigSave(false);
  } catch (error) {
    showConfigSaveError(error.message);
    throw error;
  }
}

function scheduleAutoSave(control) {
  if (!config) return;
  configEditVersion += 1;
  renderSaveStatus();
  if (control && Object.hasOwn(preferenceFields, control.id)) {
    const value = control.type === "checkbox" ? control.checked : control.value;
    if (value === "" || !control.validity.valid) pendingPreferences.delete(control.id);
    else pendingPreferences.set(control.id, { value, version: configEditVersion });
    if (configConflict) $("configSaveCompare").hidden = !pendingPreferences.size;
  }
  clearTimeout(autoSaveTimer);
  autoSaveTimer = setTimeout(() => {
    autoSaveConfig()
      .then(() => showToast("配置已更新"))
      .catch((error) => showToast(error.message));
  }, 450);
}

async function refreshStatus({ background = false, exchangeFinished = false } = {}) {
  if (statusRequest) {
    if (background) return statusRequest;
    await statusRequest.catch(() => {});
    if (statusRequest && !exchangeFinished) return statusRequest;
    if (statusRequest) return refreshStatus({ exchangeFinished });
  }
  statusRequest = readStatus(exchangeFinished).then(() => {
    statusCache.lastUpdated = new Date().toLocaleString("zh-CN", { hour12: false });
    $("connectionNotice").hidden = true;
  }).catch(error => {
    if (error.status !== 401) showConnectionFailure();
    throw error;
  }).finally(() => { statusRequest = null; });
  return statusRequest;
}

function showConnectionFailure() {
  const last = statusCache.lastUpdated ? `上次成功更新于 ${statusCache.lastUpdated}。` : "";
  $("connectionMessage").textContent = `暂时无法更新控制台。${last}正在自动重试。`;
  $("connectionNotice").hidden = false;
}

async function readStatus(exchangeFinished = false) {
  const version = configEditVersion;
  const revision = config?._revision;
  const canApplyConfig = !hasPendingConfigEdits();
  const query = statusCache.log_cursor ? `?cursor=${encodeURIComponent(statusCache.log_cursor)}&snapshot=${encodeURIComponent(statusCache.snapshot || "")}` : "";
  const incoming = await api(`/api/status${query}`);
  if (incoming.logs_delta) incoming.logs = [...(statusCache.logs || []), ...incoming.logs].slice(-300);
  const status = { ...statusCache, ...incoming };
  if (!canApplyConfig || version !== configEditVersion || revision !== config?._revision || hasPendingConfigEdits()) {
    delete status.shop_exchange;
    status.snapshot = "";
  }
  statusCache = status;
  const scheduler = status.scheduler || {};
  const exchangeScheduler = status.exchange_scheduler || {};
  const shopExchange = status.shop_exchange || null;
  const login = status.login || {};
  const logs = status.logs || [];
  const accounts = config?.accounts || [];
  const savedAccounts = accounts.filter(account => !account._draft);
  const loggedIn = savedAccounts.filter(account => account.cookie || account.stoken || hasAccountCloudToken(account)).length;
  $("accountMetric").textContent = `${loggedIn}/${savedAccounts.length}`;
  $("scheduleMetric").textContent = scheduler.running
    ? "执行中"
    : scheduler.enabled
      ? "已启用"
      : "已关闭";
  $("nextRun").textContent = formatTime(scheduler.next_run);
  renderScheduleWindow(scheduler);
  renderSetupGuide();
  $("lastResult").textContent = latestResultText(scheduler, login, logs, status.recent_runs?.[0]);
  $("lastResult").title = scheduler.migration_notice || "";
  renderRunHistory(status.recent_runs || [], status.history_error || "");
  $("viewLatestRun").hidden = !status.recent_runs?.length || Boolean(status.history_error);
  renderExchangeReview(status.exchange_records || [], status.exchange_error || "");

  const runningPlans = new Set(exchangeScheduler.running_plans || []);
  const runningCount = exchangeScheduler.running_count ?? runningPlans.size;

  if ($("shopScheduleMetric")) {
    $("shopScheduleMetric").textContent = runningCount > 0
      ? "兑换中"
      : exchangeScheduler.enabled
        ? "已启用"
        : "已关闭";
  }
  if ($("shopNextRun")) {
    $("shopNextRun").textContent = formatTime(exchangeScheduler.next_run);
  }
  if (
    shopExchange &&
    config &&
    canApplyConfig && version === configEditVersion && !hasPendingConfigEdits() &&
    (!shopRequestInFlight || exchangeFinished) && !isEditingShopConfig() && !configConflict
  ) {
    if (JSON.stringify(config.shop_exchange) !== JSON.stringify(shopExchange)) {
      config.shop_exchange = JSON.parse(JSON.stringify(shopExchange));
      renderShopConfig();
    }
    if (status._revision && status._non_shop_revision && status._non_shop_revision === config._non_shop_revision) {
      config._revision = status._revision;
      if (savedConfig) savedConfig.shop_exchange = shopExchange;
    }
  }
  document.querySelectorAll("[data-shop-plan-status]").forEach(node => {
    const plan = config?.shop_exchange?.plans?.[Number(node.dataset.shopPlanStatus)];
    if (plan) {
      const label = shopPlanStatus(plan);
      if (node.textContent !== label) node.textContent = label;
    }
  });
  const livePlans = new Map((shopExchange?.plans || []).map(plan => [plan.plan_id, plan]));
  document.querySelectorAll("[data-shop-plan-result]").forEach(node => {
    const plan = config?.shop_exchange?.plans?.[Number(node.dataset.shopPlanResult)];
    const live = livePlans.get(plan?.plan_id);
    const sameTarget = live && ["account_id", "account_uid", "goods_id", "exchange_at", "address_id", "uid", "region"]
      .every(field => live[field] === plan[field]);
    const result = sameTarget ? live.last_result : plan?.last_result;
    const label = result ? `最近结果：${result}` : "";
    if (node.textContent !== label) node.textContent = label;
    node.hidden = !result;
  });
  updateLogs(logs);

  if (login.running && login.method !== "sms") {
    clearLoginCountdown();
    localLoginPanel = null;
    activeLoginIndex = loginAccountIndex(login);
  }
  renderLoginSlot(login);
  $("runBtn").disabled = Boolean(scheduler.running) || !savedAccounts.length;
  const stopBtn = $("stopBtn");
  if (stopBtn) {
    const stopping = Boolean(scheduler.stopping);
    stopBtn.disabled = !scheduler.running || stopping;
    const label = stopBtn.querySelector("span");
    if (label) label.textContent = stopping ? "正在停止…" : "停止";
  }
  document.querySelectorAll("[data-login]").forEach((button) => {
    button.disabled = Boolean(login.running);
  });
  if (login.status === "success" && lastLoginStatus !== "success") {
    clearLoginCountdown();
    localLoginPanel = null;
    showToast(login.message || "登录成功");
    if (login.draft) {
      applyDraftLogin(login);
      activeLoginIndex = null;
    } else {
      activeLoginIndex = null;
      await loadConfig();
    }
  }
  lastLoginStatus = login.status || "";
}

function isEditingShopConfig() {
  const active = document.activeElement;
  return Boolean(
    active?.matches?.(
      "[data-shop-plan-field], #shopEnable, #shopRetrySeconds, #shopRetryInterval, #shopBalanceReminder",
    ),
  );
}

function renderLoginSlot(login, options = {}) {
  if (login.method === "sms" && localLoginPanel) login = { running: false, status: "idle" };
  const hasServerPanel = Boolean(login.running || login.qr || login.status === "error");
  if (!hasServerPanel && localLoginPanel && !options.forceLocal) {
    const existingSlot = document.querySelector(
      `[data-login-slot="${localLoginPanel.account_index}"]`,
    );
    if (existingSlot?.dataset.localLoginPanel === "1") {
      return;
    }
  }
  document.querySelectorAll("[data-login-slot]").forEach((slot) => {
    slot.innerHTML = "";
    slot.classList.remove("active");
    delete slot.dataset.localLoginPanel;
    delete slot.dataset.localLoginMode;
  });
  if (!hasServerPanel && localLoginPanel) {
    const slot = document.querySelector(
      `[data-login-slot="${localLoginPanel.account_index}"]`,
    );
    if (slot) renderLocalLoginPanel(slot, localLoginPanel);
    return;
  }
  if (!hasServerPanel) {
    return;
  }
  const index = loginAccountIndex(login);
  const slot = document.querySelector(`[data-login-slot="${index}"]`);
  if (!slot) return;

  // 当登录失败且不在运行状态时，5秒后自动折叠
  if (login.status === "error" && !login.running) {
    if (loginErrorCollapseTimer) clearTimeout(loginErrorCollapseTimer);
    loginErrorCollapseTimer = setTimeout(() => {
      activeLoginIndex = null;
      renderLoginSlot({ running: false, status: "idle" });
      loginErrorCollapseTimer = null;
    }, 5000);
  } else if (loginErrorCollapseTimer) {
    clearTimeout(loginErrorCollapseTimer);
    loginErrorCollapseTimer = null;
  }

  slot.classList.add("active");
  if (login.qr) {
    slot.innerHTML = `
      <div class="inline-login">
        <button type="button" class="qr-refresh-btn" title="点击刷新二维码">
          <img src="${login.qr}" alt="米游社扫码登录二维码" />
          <span class="qr-refresh-hint">点击刷新</span>
        </button>
        <p>${escapeHtml(login.message || "等待扫码确认")}</p>
      </div>
    `;
    slot.querySelector(".qr-refresh-btn")?.addEventListener("click", refreshLoginQr);
  } else {
    slot.innerHTML = `
      <div class="inline-login pending">
        <div class="qr-loading"></div>
        <p>${escapeHtml(login.message || loginStatusText(login.status || "starting"))}</p>
      </div>
    `;
  }
}

function renderLocalLoginPanel(slot, panel) {
  slot.classList.add("active");
  slot.dataset.localLoginPanel = "1";
  slot.dataset.localLoginMode = panel.mode || "";
  if (panel.mode === "methods") {
    slot.innerHTML = `
      <div class="inline-login login-method-panel">
        <div class="login-method-actions">
          <button class="ghost" type="button" data-login-method-captcha>
            <svg><use href="#i-phone"></use></svg>
            <span>验证码登录</span>
          </button>
          <button class="ghost" type="button" data-login-method-scan>
            <svg><use href="#i-qr"></use></svg>
            <span>扫码登录</span>
          </button>
          <button class="ghost" type="button" data-login-panel-close>取消</button>
        </div>
      </div>
    `;
    slot
      .querySelector("[data-login-method-captcha]")
      ?.addEventListener("click", () => showCaptchaLogin(panel.account_index));
    slot
      .querySelector("[data-login-method-scan]")
      ?.addEventListener("click", () =>
        confirmScanLogin(panel.account_index).catch((error) =>
          showToast(error.message),
        ),
      );
    slot
      .querySelector("[data-login-panel-close]")
      ?.addEventListener("click", resetLoginPanel);
    return;
  }

  const busy = Boolean(panel.sending || panel.verifying);
  const countdown = Number(panel.countdown || 0);
  const canVerify = Boolean(panel.attempt_id && !busy);
  const sendDisabled = busy || countdown > 0;
  const message = panel.message
    ? `<p class="login-panel-message ${panel.error ? "error" : ""}" data-login-panel-message>${escapeHtml(panel.message)}</p>`
    : "";
  slot.innerHTML = `
    <div class="inline-login captcha-login-panel">
      <div class="captcha-login-fields">
        <input data-login-phone="${panel.account_index}" type="tel" inputmode="numeric" placeholder="手机号" value="${escapeAttr(panel.phone || "")}" autocomplete="tel" ${busy || panel.attempt_id ? "disabled" : ""} />
        <div class="captcha-code-row">
          <input data-login-captcha="${panel.account_index}" type="text" inputmode="numeric" placeholder="验证码" value="${escapeAttr(panel.captcha || "")}" autocomplete="one-time-code" ${panel.attempt_id && !busy ? "" : "disabled"} />
          <button class="ghost" type="button" data-login-send-captcha="${panel.account_index}" ${sendDisabled ? "disabled" : ""}>
            <svg><use href="#i-phone"></use></svg>
            <span>${loginSendButtonText(panel)}</span>
          </button>
        </div>
      </div>
      <div class="captcha-login-actions">
        <button class="primary" type="button" data-login-submit-captcha="${panel.account_index}" ${canVerify ? "" : "disabled"}>
          <svg><use href="#i-save"></use></svg>
          <span>${panel.verifying ? "登录中" : "登录"}</span>
        </button>
        <button class="ghost" type="button" data-login-panel-close ${busy ? "disabled" : ""}>取消</button>
      </div>
      ${message}
    </div>
  `;
  slot
    .querySelector("[data-login-phone]")
    ?.addEventListener("input", (event) => {
      if (!localLoginPanel) return;
      localLoginPanel.phone = event.target.value;
      if (localLoginPanel.attempt_id) {
        localLoginPanel.attempt_id = "";
        localLoginPanel.message = "";
      }
    });
  slot
    .querySelector("[data-login-captcha]")
    ?.addEventListener("input", (event) => {
      if (localLoginPanel) localLoginPanel.captcha = event.target.value;
    });
  slot
    .querySelector("[data-login-captcha]")
    ?.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        submitCaptchaLogin(panel.account_index).catch((error) =>
          showToast(error.message),
        );
      }
    });
  slot
    .querySelector("[data-login-send-captcha]")
    ?.addEventListener("click", () =>
      sendCaptchaLogin(panel.account_index).catch((error) =>
        showToast(error.message),
      ),
    );
  slot
    .querySelector("[data-login-submit-captcha]")
    ?.addEventListener("click", () =>
      submitCaptchaLogin(panel.account_index).catch((error) =>
        showToast(error.message),
      ),
    );
  slot
    .querySelector("[data-login-panel-close]")
    ?.addEventListener("click", resetLoginPanel);
}

function updateLogs(logs) {
  const logBox = $("logs");
  const wasPinned = logsPinnedToBottom || isScrolledNearBottom(logBox);
  const nextText = logs.join("\n");
  if (logBox.textContent !== nextText) {
    logBox.textContent = nextText;
    if (wasPinned) {
      requestAnimationFrame(() => scrollLogsToBottom());
    }
  }
}

function runStatusLabel(status) {
  return ({ running: "执行中", pending: "未开始", success: "已完成", partial: "部分失败",
    failed: "失败", stopped: "已停止", interrupted: "意外中断", skipped: "已跳过",
    blocked: "未执行", not_run: "未执行", unknown: "回执未知" })[status] || "未知状态";
}

function renderRunHistory(runs, error) {
  const node = $("runHistory");
  if (!node) return;
  const date = $("historyDate")?.value || "";
  const status = $("historyStatus")?.value || "";
  const accountName = ($("historyAccount")?.value || "").trim().toLocaleLowerCase();
  const filtered = Boolean(date || status || accountName);
  runs = runs.filter(run => (!date || run.business_date === date) && (!status || run.status === status)
    && (!accountName || (run.accounts || []).some(account => String(account.name).toLocaleLowerCase().includes(accountName))));
  const signature = JSON.stringify([runs, error, date, status, accountName]);
  if (node.dataset.signature === signature) return;
  const open = new Set(Array.from(node.querySelectorAll("details[open]")).map(item => item.dataset.runId));
  const sources = { cli: "命令行", manual: "手动", scheduled: "定时", resume: "补跑", account: "单账号", retry: "失败角色补跑" };
  const reasons = { ip_guard: "出口 IP 未恢复", retry_budget: "达到当天重试上限", already_done: "本日已完成",
    no_tasks: "没有启用任务", task_failed: "任务失败，请查看日志", verification: "请在米游社 App 完成验证并核对未完成的任务",
    process_exit: "进程退出，结束时间未知" };
  const tasks = { game: "游戏签到", cloud: "云游戏", bbs: "社区" };
  const deliveries = { success: "渠道已接受", failed: "明确失败", unknown: "回执未知" };
  const gameReasons = { role_lookup: "角色查询失败", role_changed: "角色绑定有变化", no_role: "无绑定角色",
    excluded: "已排除", first_bind: "需先手动签到", already_signed: "今日已签到", signed: "签到成功",
    login_expired: "请重新登录", status_query: "状态查询失败", rejected: "签到被拒绝",
    verification: "需完成验证", receipt_unknown: "请先核对签到状态" };
  const accountRows = (run, account) => {
    const names = Object.fromEntries(gameOptions);
    const results = (account.games || []).map(item => {
      const role = item.suffix ? ` · 尾号 ${item.suffix}` : "";
      return `<small>${escapeHtml(names[item.game] || item.game)}${escapeHtml(role)} · ${escapeHtml(gameReasons[item.reason] || runStatusLabel(item.status))}</small>`;
    });
    if (run.can_retry?.includes(account.account_id)) {
      results.push(`<button class="ghost" type="button" data-retry-account="${escapeAttr(account.account_id)}">核对并补跑失败角色</button>`);
    }
    if (account.can_review || account.review) {
      const review = account.review;
      results.push(`<div class="checkin-review">
        ${review ? `<strong>核对结果 · ${escapeHtml(formatTime(review.checked_at))}</strong>
          ${review.results.map(line => `<small>${escapeHtml(line)}</small>`).join("")}` : ""}
        ${account.can_review ? `<small>在米游社 App 完成后查询。只读核对，不会提交签到或点赞。</small>
          <button class="ghost" type="button" data-review-account="${escapeAttr(account.account_id)}">核对今日状态</button>` : ""}
      </div>`);
    }
    return results.join("");
  };
  node.innerHTML = error ? `<p class="panel-hint">${escapeHtml(error)}</p>` : runs.length ? runs.map(run => `
    <details class="run-history-item" data-run-id="${escapeAttr(run.run_id)}" ${open.has(run.run_id) ? "open" : ""}>
      <summary><strong>${escapeHtml(runStatusLabel(run.status))}</strong> · ${escapeHtml(sources[run.source] || run.source)}
        <small>${escapeHtml(formatTime(run.started_at))}</small></summary>
      <p>${run.finished_at ? `结束于 ${escapeHtml(formatTime(run.finished_at))}` : "尚无结束记录"}</p>
      ${run.business_date ? `<p>业务日期 ${escapeHtml(run.business_date)}</p>` : ""}
      ${run.reason ? `<p>${escapeHtml(reasons[run.reason] || run.reason)}</p>` : ""}
      ${(run.accounts || []).map(account => `<div class="run-history-account"><strong>${escapeHtml(account.name)}</strong>
        <span>${escapeHtml(runStatusLabel(account.status))}${account.reason ? ` · ${escapeHtml(reasons[account.reason] || account.reason)}` : ""}</span>
        <small>${Object.entries(account.tasks || {}).map(([task, status]) => `${escapeHtml(tasks[task] || task)} ${escapeHtml(runStatusLabel(status))}`).join(" · ")}</small>${accountRows(run, account)}</div>`).join("")}
      ${(run.deliveries || []).map(delivery => `<p>通知 · ${escapeHtml(delivery.provider)} · ${escapeHtml(deliveries[delivery.status] || "未知")}${delivery.account_id ? ` · ${escapeHtml((run.accounts || []).find(account => account.account_id === delivery.account_id)?.name || "账号通知")}` : " · 整轮通知"}${delivery.reason ? ` · ${escapeHtml(delivery.reason)}` : ""}</p>`).join("")}
    </details>`).join("") : `<p class="panel-hint">${filtered ? "没有符合筛选条件的记录" : "暂无运行记录。旧日志不会自动转换为完成结果。"}</p>`;
  node.dataset.signature = signature;
}

async function reviewCheckin(button) {
  const runId = button.closest("[data-run-id]").dataset.runId;
  const accountId = button.dataset.reviewAccount;
  button.textContent = "正在核对…";
  try {
    await api("/api/runs/review", {
      method: "POST",
      body: JSON.stringify({ run_id: runId, account_id: accountId }),
    });
    await refreshStatus();
    showToast("核对结果已保存，请查看运行历史");
  } finally {
    button.textContent = "核对今日状态";
  }
}

async function retryFailedRoles(button) {
  const runId = button.closest("[data-run-id]").dataset.runId;
  const accountId = button.dataset.retryAccount;
  const payload = { retry_run: runId, account_id: accountId };
  const preview = await api("/api/runs/retry-preview", { method: "POST", body: JSON.stringify(payload) });
  const names = Object.fromEntries(gameOptions);
  const scope = Object.entries(preview.games).map(([game, count]) => `${names[game] || game} · ${count} 个角色`);
  const confirmed = await chooseShopOption("补跑失败角色", `原轮次 ${runId.slice(0, 8)}\n${scope.join("\n")}\n先查询今日签到状态，仅对确认未签到的角色提交。`,
    "执行账号", [{ value: accountId, label: preview.name }], "确认补跑");
  if (confirmed === null) return;
  await api("/api/run", { method: "POST", body: JSON.stringify({ ...payload, _revision: preview._revision }) });
  showToast("失败角色补跑已启动");
  await refreshStatus();
}

function renderExchangeReview(records, error) {
  const panel = $("exchangeReviewPanel"), node = $("exchangeReview");
  if (!panel || !node) return;
  const pending = records.filter(record => record.status === "pending_review" || record.plan_sync_pending);
  panel.hidden = !pending.length && !error;
  const signature = JSON.stringify([pending, error]);
  if (node.dataset.signature === signature) return;
  node.dataset.signature = signature;
  node.innerHTML = error ? `<p>${escapeHtml(error)}</p>` : pending.map(record => `
    <div class="run-history-item"><strong>${escapeHtml(record.goods_name)} · ${escapeHtml(record.account_name)}</strong>
    <p>${escapeHtml(formatTime(record.started_at))} · ${record.plan_sync_pending ? "核对结果已保存，计划状态待同步" : "执行中或结果未确认"}</p>
    ${record.plan_sync_pending ? `<button class="ghost" data-resolve="${escapeAttr(record.operation_id)}" data-outcome="${escapeAttr(record.status)}" type="button">重试同步计划</button>` : `
    <button class="ghost" data-resolve="${escapeAttr(record.operation_id)}" data-outcome="success" type="button">已核对，兑换成功</button>
    <button class="ghost" data-resolve="${escapeAttr(record.operation_id)}" data-outcome="failed" type="button">已核对，未兑换</button>`}</div>`).join("");
  node.querySelectorAll("[data-resolve]").forEach(button => button.addEventListener("click", async () => {
    const outcome = button.dataset.outcome;
    const confirmed = await chooseShopOption("确认核对结果", "请根据米游社订单和扣币记录确认，标记未兑换后才允许再次提交。", "核对结果",
      [{ value: outcome, label: outcome === "success" ? "已兑换成功" : "确认未兑换、未扣币" }], "确认记录");
    if (confirmed === null) return;
    try {
      await api("/api/shop/resolve", { method: "POST", body: JSON.stringify({ operation_id: button.dataset.resolve, outcome }) });
      await refreshStatus();
    } catch (error) { showToast(error.message); }
  }));
}

function scrollLogsToBottom() {
  const logBox = $("logs");
  logBox.scrollTop = logBox.scrollHeight;
  logsPinnedToBottom = true;
}

function isScrolledNearBottom(element) {
  return element.scrollHeight - element.scrollTop - element.clientHeight <= 24;
}

function describeTaskChanges(before, after) {
  const labels = Object.fromEntries(gameOptions);
  const fields = [
    ["features", "game_checkin", "游戏签到"], ["games", "enabled", "游戏列表"],
    ["features", "cloud_game_checkin", "云游戏签到"], ["cloud_games", "enabled", "云游戏列表"],
    ["features", "bbs_tasks", "米游币任务"], ["bbs", "checkin", "社区签到"], ["bbs", "forums", "版块"],
  ];
  const describe = value => {
    if (value === undefined) return "跟随全局";
    if (Array.isArray(value)) return value.map(key => labels[key] || key).join("、") || "空列表";
    return value ? "开启" : "关闭";
  };
  const changes = [];
  for (const [section, field, name] of fields) {
    const previous = before[section]?.[field];
    const next = after[section]?.[field];
    if (JSON.stringify(previous) !== JSON.stringify(next)) changes.push(`${name}  ${describe(previous)} → ${describe(next)}`);
  }
  return changes.join("\n");
}

async function copyAccountTasks(sourceId) {
  const revision = config._revision;
  const version = configEditVersion;
  const checkReady = () => {
    if (revision !== config._revision || version !== configEditVersion || hasPendingConfigEdits() || configConflict
        || editingAccountIndex !== null || config.accounts.some(account => account._draft) || activeLoginIndex !== null) {
      throw new Error("请先保存当前编辑并结束登录，再重新预览复制范围");
    }
  };
  checkReady();
  const name = account => `${accountLabel(account)} · ${account.stuid || account.account_id.slice(-6)}`;
  const source = config.accounts.find(account => account.account_id === sourceId);
  const choices = config.accounts.filter(account => account.account_id !== sourceId)
    .map(account => ({ value: account.account_id, label: name(account) }));
  const targetId = await chooseShopOption("复制任务设置", `来源 ${name(source)}`, "目标账号", choices, "预览变更");
  if (targetId === null) return;
  checkReady();
  const payload = { source_id: sourceId, target_id: targetId, _revision: revision };
  const preview = await api("/api/accounts/copy-tasks", { method: "POST", body: JSON.stringify(payload) });
  const changes = describeTaskChanges(preview.before, preview.after);
  if (!changes) return showToast("两个账号的可复制任务设置已一致");
  const target = choices.find(choice => choice.value === targetId);
  const confirmed = await chooseShopOption("核对任务变更", `${name(source)} → ${target.label}\n${changes}\n保留目标账号的角色排除规则。`,
    "目标账号", [target], "确认复制");
  if (confirmed === null) return;
  checkReady();
  const result = await api("/api/accounts/copy-tasks", { method: "POST", body: JSON.stringify({ ...payload, confirm: true }) });
  if (config._revision !== revision || configEditVersion !== version || hasPendingConfigEdits()) {
    showConfigSaveError("任务已复制，页面同时有新编辑，请核对后重新载入配置");
    return;
  }
  const index = config.accounts.findIndex(account => account.account_id === targetId);
  if (index < 0) return;
  config._revision = result._revision;
  config._non_shop_revision = result._non_shop_revision;
  statusCache.snapshot = "";
  delete statusCache.shop_exchange;
  config.accounts[index].tasks = result.after;
  const savedTarget = savedConfig?.accounts.find(account => account.account_id === targetId);
  if (savedTarget) savedTarget.tasks = result.after;
  expandedTaskAccounts.add(index);
  renderAccounts();
  document.querySelector(`[data-toggle-tasks="${index}"]`)?.focus();
  showToast("已复制任务设置");
}

function roleGameSection(group) {
  const roles = Array.isArray(group.roles) ? group.roles : [];
  const rows = roles
    .map((role) => {
      const meta = [role.uid, role.region_name || role.region].filter(Boolean).join(" · ");
      return `<label class="check-row">
        <input type="checkbox" data-role-uid="${escapeAttr(role.uid)}" ${role.excluded ? "" : "checked"} />
        <span><strong>${escapeHtml(role.nickname || role.uid)}</strong><small>${escapeHtml(meta)}</small></span>
      </label>`;
    })
    .join("");
  const empty = group.error
    ? `<p class="role-empty">查询失败：${escapeHtml(group.error)}</p>`
    : `<p class="role-empty">未找到绑定角色</p>`;
  const count = roles.length ? `${roles.length} 个角色` : group.error ? "查询失败" : "无角色";
  return `<section class="role-game" data-role-group="${escapeAttr(group.game)}">
    <div class="role-game-head"><strong>${escapeHtml(group.name)}</strong><small>${escapeHtml(count)}</small></div>
    ${roles.length ? `<div class="role-list">${rows}</div>` : empty}
  </section>`;
}

function collectRoleBlackList(dialog) {
  const blackList = {};
  dialog.querySelectorAll("[data-role-group]").forEach((group) => {
    const boxes = Array.from(group.querySelectorAll("[data-role-uid]"));
    if (!boxes.length) return;
    blackList[group.dataset.roleGroup] = boxes
      .filter((box) => !box.checked)
      .map((box) => box.dataset.roleUid);
  });
  return blackList;
}

function showRoleManageDialog(accountName, data) {
  const opener = document.activeElement;
  const dialog = document.createElement("dialog");
  dialog.className = "modal-card shop-account-dialog role-dialog";
  dialog.setAttribute("aria-label", "角色签到");
  dialog.innerHTML = `
    <div class="modal-head">
      <div><h2>角色签到 · ${escapeHtml(accountName)}</h2><p>勾选要参与每日签到的角色，取消勾选的角色会被跳过。只影响这个账号。</p></div>
      <button class="ghost icon-only" type="button" data-modal-cancel title="关闭">
        <svg><use href="#i-x"></use></svg>
      </button>
    </div>
    ${data.games.map(roleGameSection).join("")}
    <div class="modal-actions">
      <button class="ghost" type="button" data-modal-cancel>取消</button>
      <button class="primary" type="button" data-modal-confirm>保存角色范围</button>
    </div>`;
  return new Promise((resolve) => {
    let result = null;
    dialog.addEventListener("close", () => {
      dialog.remove();
      if (opener?.isConnected) opener.focus();
      resolve(result);
    }, { once: true });
    dialog.querySelectorAll("[data-modal-cancel]").forEach((button) => {
      button.addEventListener("click", () => dialog.close());
    });
    dialog.querySelector("[data-modal-confirm]").addEventListener("click", () => {
      const blackList = collectRoleBlackList(dialog);
      if (!Object.keys(blackList).length) {
        showToast("没有查询到可选择的角色，无法保存");
        return;
      }
      result = blackList;
      dialog.close();
    });
    dialog.addEventListener("click", (event) => {
      if (event.target !== dialog) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
    document.body.append(dialog);
    dialog.showModal();
  });
}

async function manageAccountRoles(index) {
  collectConfig();
  const account = config.accounts?.[index];
  if (!account || account._draft) throw new Error("请先保存账号");
  if (hasPendingConfigEdits() || configConflict) {
    throw new Error("请先完成当前设置的保存，再选择角色");
  }
  showToast("正在查询绑定角色…");
  const data = await api(`/api/accounts/roles?account_id=${encodeURIComponent(account.account_id)}`);
  if (!data.games?.length) {
    showToast("该账号没有启用游戏社区签到");
    return;
  }
  const blackList = await showRoleManageDialog(data.name || accountLabel(account), data);
  if (!blackList) return;
  if (config._revision !== data._revision) {
    throw new Error("配置已更新，请刷新页面后重新选择角色");
  }
  const version = configEditVersion;
  const result = await api("/api/accounts/roles", {
    method: "POST",
    body: JSON.stringify({ account_id: account.account_id, black_list: blackList, _revision: data._revision }),
  });
  if (configEditVersion !== version || hasPendingConfigEdits()) {
    showConfigSaveError("角色设置已保存，页面同时有新编辑，请核对后重新载入配置");
    return;
  }
  config._revision = result._revision;
  config._non_shop_revision = result._non_shop_revision;
  statusCache.snapshot = "";
  delete statusCache.shop_exchange;
  const current = config.accounts.find(item => item.account_id === account.account_id);
  if (current) current.tasks = result.after || {};
  const saved = savedConfig?.accounts.find(item => item.account_id === account.account_id);
  if (saved) saved.tasks = result.after || {};
  renderAccounts();
  showToast(result.changed ? "角色签到范围已保存" : "角色签到范围没有变化");
}

async function previewAccount(index) {
  collectConfig();
  const account = config.accounts[index];
  if (!account || account._draft) throw new Error("请先保存账号");
  const preview = await api(`/api/accounts/preview?account_id=${encodeURIComponent(account.account_id)}`);
  const labels = Object.fromEntries(gameOptions);
  const origin = (section, key) => Object.hasOwn(preview.overrides?.[section] || {}, key) ? "账号设置" : "跟随全局";
  const feature = key => `${preview.features[key] ? "开启" : "关闭"}（${origin("features", key)}）`;
  const games = Object.entries(preview.games.black_list || {}).filter(([, ids]) => ids?.length)
    .map(([game, ids]) => `${labels[game] || game} ${ids.join("、")}`);
  const cloud = Object.fromEntries(cloudGameOptions.map(([key, name]) => [key, name]));
  const description = [
    `已保存配置 · ${preview.name} · ${preview.enabled ? "总开关开启" : "总开关关闭"}`,
    `游戏签到 ${feature("game_checkin")} · ${origin("games", "enabled")}的游戏列表`,
    (preview.games.enabled || []).map(key => labels[key] || key).join("、") || "未选游戏",
    `角色排除 ${games.join("、") || "无"} · 远端角色尚未查询`,
    `云游戏 ${feature("cloud_game_checkin")} · ${origin("cloud_games", "enabled")}的游戏列表`,
    preview.cloud_games.map(key => `${cloud[key] || key}（${preview.credentials.cloud[key] ? "已配置 Token" : "缺少 Token"}）`).join("、") || "未选云游戏",
    `社区任务 ${feature("bbs_tasks")} · 社区签到${preview.bbs.checkin ? "开启" : "关闭"}（${origin("bbs", "checkin")}）`,
    `版块 ${(preview.bbs.forums || []).join("、") || "未选择"}（${origin("bbs", "forums")}）`,
    `Cookie ${preview.credentials.cookie ? "已配置" : "缺失"}，stoken ${preview.credentials.stoken ? "已配置" : "缺失"}`,
  ].join("\n");
  const action = await chooseShopOption("实际任务预览", description, "执行范围", [{ value: account.account_id, label: `只执行 ${preview.name}` }], "执行此账号");
  if (action === null) return;
  await api("/api/run", { method: "POST", body: JSON.stringify({ account_id: action, _revision: preview._revision }) });
  showToast("单账号任务已启动");
  await refreshStatus();
}

async function showLoginMethods(accountIndex) {
  collectConfig();
  const account = config.accounts[accountIndex];
  if (!account) {
    throw new Error("请先添加账号");
  }
  clearLoginCountdown();
  activeLoginIndex = accountIndex;
  localLoginPanel = { account_index: accountIndex, mode: "methods" };
  renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
}

function showCaptchaLogin(accountIndex) {
  clearLoginCountdown();
  localLoginPanel = {
    account_index: accountIndex,
    mode: "captcha",
    phone: "",
    captcha: "",
    attempt_id: "",
    countdown: 0,
    message: "",
    error: false,
  };
  activeLoginIndex = accountIndex;
  renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
  document.querySelector(`[data-login-phone="${accountIndex}"]`)?.focus();
}

async function resetLoginPanel() {
  try {
    await api("/api/login/cancel", { method: "POST", body: JSON.stringify({ account_id: config.accounts[activeLoginIndex]?.account_id }) });
  } catch (error) {
    showToast(error.message);
    return;
  }
  clearLoginCountdown();
  localLoginPanel = null;
  activeLoginIndex = null;
  renderLoginSlot({ running: false, status: "idle" });
}

function loginSendButtonText(panel) {
  const countdown = Number(panel.countdown || 0);
  if (panel.sending) return "发送中";
  if (countdown > 0) return `${countdown}s`;
  return panel.attempt_id ? "重发" : "发送验证码";
}

function parseLoginCountdown(value) {
  const seconds = Number.parseInt(String(value || ""), 10);
  return Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
}

function clearLoginCountdown() {
  if (loginCountdownTimer) {
    clearInterval(loginCountdownTimer);
    loginCountdownTimer = null;
  }
}

function startLoginCountdown(accountIndex, seconds) {
  clearLoginCountdown();
  const panel = localLoginPanel;
  if (!panel || panel.account_index !== accountIndex) return;
  panel.countdown = Math.max(Number(seconds || 0), 0);
  updateLoginCountdownView(panel);
  if (panel.countdown <= 0) return;
  loginCountdownTimer = setInterval(() => {
    const activePanel = localLoginPanel;
    if (!activePanel || activePanel.account_index !== accountIndex) {
      clearLoginCountdown();
      return;
    }
    activePanel.countdown = Math.max(Number(activePanel.countdown || 0) - 1, 0);
    if (activePanel.countdown <= 0) {
      activePanel.message = "验证码已发送，可重新发送";
      updateLoginCountdownView(activePanel);
      clearLoginCountdown();
      return;
    }
    updateLoginCountdownView(activePanel);
  }, 1000);
}

function updateLoginCountdownView(panel) {
  const button = document.querySelector(
    `[data-login-send-captcha="${panel.account_index}"]`,
  );
  if (button) {
    button.disabled =
      Boolean(panel.sending || panel.verifying) || Number(panel.countdown || 0) > 0;
    const label = button.querySelector("span");
    if (label) label.textContent = loginSendButtonText(panel);
  }
  const message = document.querySelector("[data-login-panel-message]");
  if (message && !panel.error) {
    message.textContent =
      Number(panel.countdown || 0) > 0
        ? `验证码已发送，${panel.countdown}s 后可重发`
        : panel.message || "";
  }
}

async function confirmScanLogin(accountIndex) {
  clearLoginCountdown();
  localLoginPanel = null;
  await startLogin(accountIndex);
}

function isAigisRequired(error) {
  return error?.code === "aigis_required" && error.aigis;
}

const loadedScripts = new Map();

function loadScriptOnce(src) {
  if (loadedScripts.has(src)) return loadedScripts.get(src);
  const promise = new Promise((resolve, reject) => {
    const existing = document.querySelector(`script[src="${src}"]`);
    if (existing) {
      resolve();
      return;
    }
    const script = document.createElement("script");
    script.src = src;
    script.async = true;
    script.onload = () => resolve();
    script.onerror = () => reject(new Error("安全验证脚本加载失败"));
    document.head.appendChild(script);
  });
  loadedScripts.set(src, promise);
  return promise;
}

async function completeAigisChallenge(rawAigis) {
  const aigis =
    typeof rawAigis === "string" ? JSON.parse(rawAigis) : rawAigis || {};
  const data =
    typeof aigis.data === "string" ? JSON.parse(aigis.data) : aigis.data || {};
  await loadScriptOnce("https://static.geetest.com/static/js/gt.0.4.9.js");
  await loadScriptOnce("https://static.geetest.com/v4/gt4.js");
  const validate = await showGeetestDialog(data, aigis);
  return `${aigis.session_id};${base64Json(validate)}`;
}

function base64Json(value) {
  return btoa(unescape(encodeURIComponent(JSON.stringify(value))));
}

function showGeetestDialog(data, aigis) {
  return new Promise((resolve, reject) => {
    const boxId = `geetestBox${Date.now()}`;
    const overlay = document.createElement("div");
    overlay.className = "modal-overlay";
    overlay.innerHTML = `
      <div class="modal-card geetest-dialog" role="dialog" aria-modal="true" aria-labelledby="geetestDialogTitle">
        <div class="modal-head">
          <div>
            <strong id="geetestDialogTitle">安全验证</strong>
            <p>请完成验证后继续登录</p>
          </div>
          <button class="ghost icon-only" type="button" data-geetest-cancel title="关闭">
            <svg><use href="#i-x"></use></svg>
          </button>
        </div>
        <div class="geetest-box" id="${boxId}"></div>
      </div>
    `;
    document.body.insertBefore(overlay, document.querySelector(".toast"));
    const cleanup = () => overlay.remove();
    const cancel = () => {
      cleanup();
      reject(new Error("安全验证已取消"));
    };
    overlay
      .querySelector("[data-geetest-cancel]")
      ?.addEventListener("click", cancel);

    if ("challenge" in data) {
      if (typeof window.initGeetest !== "function") {
        cancel();
        return;
      }
      window.initGeetest(
        {
          gt: data.gt,
          challenge: data.challenge,
          offline: false,
          new_captcha: true,
          product: "custom",
          area: `#${boxId}`,
          width: "250px",
          https: true,
        },
        (captchaObj) => {
          captchaObj.appendTo(`#${boxId}`);
          captchaObj.onClose(() => {
            const validate = captchaObj.getValidate();
            cleanup();
            if (!validate) {
              reject(new Error("安全验证已取消"));
              return;
            }
            resolve(validate);
          });
        },
      );
      return;
    }

    if (typeof window.initGeetest4 !== "function") {
      cancel();
      return;
    }
    window.initGeetest4(
      {
        captchaId: data.gt,
        riskType: data.risk_type,
        product: "popup",
        nextWidth: "250px",
        lang: "zho",
        userInfo: JSON.stringify({ session_id: aigis.session_id }),
        https: true,
        protocol: "https",
      },
      (captchaObj) => {
        captchaObj.appendTo(`#${boxId}`);
        captchaObj.onClose(cancel);
        captchaObj.onSuccess(() => {
          const validate = captchaObj.getValidate();
          cleanup();
          if (!validate) {
            reject(new Error("安全验证失败"));
            return;
          }
          resolve(validate);
        });
      },
    );
  });
}

async function sendCaptchaLogin(accountIndex) {
  collectConfig();
  const account = config.accounts[accountIndex];
  const panel = localLoginPanel;
  if (!account || !panel || panel.account_index !== accountIndex) {
    throw new Error("请先选择验证码登录");
  }
  panel.phone = String(
    document.querySelector(`[data-login-phone="${accountIndex}"]`)?.value ||
      panel.phone ||
      "",
  ).trim();
  panel.sending = true;
  panel.error = false;
  panel.message = "正在发送验证码";
  renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
  try {
    const response = await api("/api/login/captcha/send", {
      method: "POST",
      body: JSON.stringify({
        account_index: accountIndex,
        phone: panel.phone,
        draft: Boolean(account._draft),
        account: stripClientAccount(account),
        aigis: panel.aigis || "",
      }),
    });
    if (localLoginPanel !== panel) return;
    panel.sending = false;
    panel.attempt_id = response.attempt_id || "";
    panel.captcha = "";
    panel.aigis = "";
    const countdown = parseLoginCountdown(response.countdown) || 60;
    panel.countdown = countdown;
    panel.message = `验证码已发送，${countdown}s 后可重发`;
    panel.error = false;
    renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
    startLoginCountdown(accountIndex, countdown);
    document.querySelector(`[data-login-captcha="${accountIndex}"]`)?.focus();
    showToast("验证码已发送");
  } catch (error) {
    if (localLoginPanel !== panel) return;
    if (isAigisRequired(error)) {
      panel.sending = false;
      panel.error = false;
      panel.message = "请完成安全验证";
      renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
      panel.aigis = await completeAigisChallenge(error.aigis);
      if (localLoginPanel !== panel) return;
      return sendCaptchaLogin(accountIndex);
    }
    panel.sending = false;
    panel.attempt_id = "";
    panel.countdown = 0;
    panel.error = true;
    panel.message = error.message || "发送验证码失败";
    renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
    throw error;
  }
}

async function submitCaptchaLogin(accountIndex) {
  collectConfig();
  const account = config.accounts[accountIndex];
  const panel = localLoginPanel;
  if (!account || !panel || panel.account_index !== accountIndex) {
    throw new Error("请先选择验证码登录");
  }
  panel.phone = String(
    document.querySelector(`[data-login-phone="${accountIndex}"]`)?.value ||
      panel.phone ||
      "",
  ).trim();
  panel.captcha = String(
    document.querySelector(`[data-login-captcha="${accountIndex}"]`)?.value ||
      panel.captcha ||
      "",
  ).trim();
  if (!panel.attempt_id) {
    throw new Error("请先发送短信验证码");
  }
  if (!panel.captcha) {
    throw new Error("请输入短信验证码");
  }
  panel.verifying = true;
  panel.error = false;
  panel.message = "正在登录";
  renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
  try {
    const response = await api("/api/login/captcha/verify", {
      method: "POST",
      body: JSON.stringify({
        account_index: accountIndex,
        phone: panel.phone,
        captcha: panel.captcha,
        attempt_id: panel.attempt_id,
        draft: Boolean(account._draft),
        account: stripClientAccount(account),
        aigis: panel.aigis || "",
      }),
    });
    if (localLoginPanel !== panel) return;
    panel.aigis = "";
    clearLoginCountdown();
    localLoginPanel = null;
    activeLoginIndex = null;
    showToast(response.message || "登录成功");
    if (response.draft) {
      applyDraftLogin(response);
    } else {
      await loadConfig();
    }
    renderLoginSlot({ running: false, status: "idle" });
  } catch (error) {
    if (localLoginPanel !== panel) return;
    if (isAigisRequired(error)) {
      panel.verifying = false;
      panel.error = false;
      panel.message = "请完成安全验证";
      renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
      panel.aigis = await completeAigisChallenge(error.aigis);
      if (localLoginPanel !== panel) return;
      return submitCaptchaLogin(accountIndex);
    }
    panel.verifying = false;
    panel.error = true;
    panel.attempt_id = "";
    panel.countdown = 0;
    clearLoginCountdown();
    panel.message = `${error.message || "验证码登录失败"}，请重新发送验证码`;
    renderLoginSlot({ running: false, status: "idle" }, { forceLocal: true });
    throw error;
  }
}

async function startLogin(accountIndex) {
  collectConfig();
  const account = config.accounts[accountIndex];
  if (!account) {
    throw new Error("请先添加账号");
  }
  activeLoginIndex = accountIndex;
  clearLoginCountdown();
  localLoginPanel = null;
  renderLoginSlot({
    running: true,
    account_index: accountIndex,
    status: "starting",
    message: "正在生成二维码",
  });
  try {
    await api("/api/login/start", {
      method: "POST",
      body: JSON.stringify({
        account_index: accountIndex,
        timeout: 180,
        draft: Boolean(account._draft),
        account: stripClientAccount(account),
      }),
    });
    // Only treat status as a fresh attempt after the server accepted this login.
    // Before the POST completes, polling may still return the previous account's success.
    lastLoginStatus = "starting";
    showToast("登录流程已启动");
    await refreshStatus();
  } catch (error) {
    activeLoginIndex = null;
    renderLoginSlot({});
    throw error;
  }
}

async function refreshLoginQr() {
  const btn = document.querySelector(".qr-refresh-btn");
  if (!btn || btn.classList.contains("is-refreshing")) return;
  btn.classList.add("is-refreshing");
  btn.innerHTML = `<div class="qr-loading"></div><span class="qr-refresh-hint">刷新中…</span>`;
  btn.disabled = true;
  try {
    await api("/api/login/refresh", { method: "POST", body: "{}" });
  } catch (error) {
    showToast("刷新失败: " + error.message);
  }
}

async function runNow() {
  await autoSaveConfig();
  await api("/api/run", { method: "POST", body: "{}" });
  showToast("任务已启动");
  await refreshStatus();
}

async function stopRunNow() {
  const response = await api("/api/run/stop", { method: "POST", body: "{}" });
  showToast(response.ok ? "已发送停止指令，正在中断" : "已停止");
  await refreshStatus();
}

async function refreshDeliveries() {
  if (!$("deliveryPanel").open) return;
  const node = $("deliveryList");
  const labels = { sending: "发送中", success: "渠道已接受", failed: "明确失败", unknown: "回执未知，请先查收" };
  try {
    const data = await api("/api/notifications");
    node.innerHTML = data.events.map(event => `<div class="run-history-item">
      <strong>${event.parent ? "重发 · " : ""}${escapeHtml(event.summary)}</strong>
      ${event.deliveries.map(item => `<p>${escapeHtml(item.provider)} · ${escapeHtml(labels[item.status] || "未知状态")}
        ${escapeHtml(item.reason || "")} ${escapeHtml(formatTime(item.finished_at))}
        ${item.status === "failed" && !item.resent_by && !event.parent ? `<button class="ghost" type="button" data-resend="${escapeAttr(event.event_id)}" data-provider="${escapeAttr(item.provider)}">重发摘要</button>` : ""}</p>`).join("")}
    </div>`).join("") || "暂无通知记录";
  } catch {
    node.textContent = "无法读取通知记录，请检查数据目录";
  }
}

async function testPushNow(provider = "") {
  await autoSaveConfig();
  const response = await api("/api/push/test", {
    method: "POST",
    body: JSON.stringify({ provider }),
  });
  showToast(response.result || "推送测试已完成");
  await refreshDeliveries();
  await refreshStatus();
}

async function checkCaptchaEnv() {
  const resultNode = $("captchaCheckResult");
  if (resultNode) resultNode.textContent = "自检中：正在启动浏览器…";
  const data = await api("/api/captcha/check", { method: "POST", body: "{}" });
  const lines = [];
  if (data.ok) {
    lines.push(`✅ 本地识别环境可用（${data.browser || "?"}，耗时 ${data.seconds ?? "?"} 秒）`);
  } else {
    lines.push(`❌ 本地识别环境不可用：${data.error || "未知错误"}`);
    lines.push("签到触发验证码时会识别失败；可改用打码平台渠道。");
  }
  const text = lines.join(" ");
  if (resultNode) resultNode.textContent = text;
  showToast(text);
}

function renderScheduleWindow(scheduler) {
  const start = scheduler.next_run;
  const end = scheduler.window_end;
  const range = start && end && start !== end;
  $("nextRunLabel").textContent = range ? "下次执行窗口" : "下次执行";
  if (range) {
    const until = start.slice(0, 10) === end.slice(0, 10) ? end.slice(11, 16) : formatTime(end).slice(0, 16);
    $("nextRun").textContent = `${formatTime(start).slice(0, 16)} 至 ${until}`;
  }
  const schedule = scheduler.schedule || {};
  const startup = schedule.run_on_start ? "每次启动执行一次" : schedule.catch_up && schedule.enable ? "启动时补跑未完成任务" : "启动补跑关闭";
  const window = scheduler.waiting_jitter ? "已确定本次延后时间" : scheduler.enabled ? `每天 ${schedule.time} 起，最多延后 ${schedule.jitter_minutes} 分钟` : "每日自动执行已关闭";
  $("scheduleWindow").textContent = `服务时区 ${scheduler.timezone || "未知"} · ${window}。${startup}。自动执行期间需保持服务运行。`;
}

function renderSetupGuide() {
  if (!config) return;
  const accounts = config.accounts || [];
  const empty = !accounts.length;
  const add = $("addAccountBtn");
  add.classList.toggle("primary", empty);
  add.classList.toggle("ghost", !empty);
  add.querySelector("span").textContent = empty ? "添加账号" : "添加";
  $("accountHint").textContent = empty ? "添加后登录" : `${accounts.filter(account => !account._draft).length} 个已保存`;
  const guide = $("setupGuide");
  guide.hidden = empty || guideDismissed;
  if (guide.hidden) return;
  const draft = accounts.findIndex(account => account._draft);
  const index = draft >= 0 ? draft : Math.max(0, accounts.findIndex(account => account.account_id === guideAccountId));
  const account = accounts[index];
  const effective = accountEffectiveTasks(account.tasks);
  const cloudReady = effective.features.cloud_game_checkin && effective.cloudGames.some(game => account.cloud_games?.tokens?.[game]);
  const mainReady = (account.cookie || account.stoken) && ((effective.features.game_checkin && effective.games.length) || (effective.features.bbs_tasks && effective.bbsCheckin));
  const completed = statusCache.recent_runs?.some(run => run.accounts?.some(item => item.account_id === account.account_id && item.status === "success"));
  let hint, label, target;
  if (draft >= 0 && (account.login_ticket || hasAccountCloudToken(account))) {
    hint = "请先保存账号，再预览要执行的任务。";
    label = "定位保存按钮";
    target = editingAccountIndex === index ? `[data-save-account="${index}"]` : `[data-edit-account="${index}"]`;
  } else if (!account.cookie && !account.stoken && !hasAccountCloudToken(account)) {
    hint = "选择登录方式。只使用云游戏时，可点击账号卡上的云朵按钮填写凭证。";
    label = "选择登录方式";
    target = `[data-login="${index}"]`;
  } else if (!mainReady && !cloudReady) {
    hint = "请为已有凭证启用相应任务，并选择要签到的游戏或社区。";
    label = "检查任务设置";
    target = hasAccountTasks(account) ? `[data-toggle-tasks="${index}"]` : hasAccountCloudToken(account) ? "#cloudGameCheckin" : "#gameCheckin";
  } else if (!completed) {
    hint = "任务已配置，可以先核对执行范围，再单独运行此账号。";
    label = "预览与执行";
    target = `[data-preview-account="${index}"]`;
  } else {
    hint = "已有成功记录，可以查看自动执行时间和启动补跑设置。";
    label = "查看每日调度";
    target = "#scheduleEnable";
  }
  $("setupHint").textContent = `${accountLabel(account)} · ${hint}`;
  const next = $("setupNext");
  next.textContent = label;
  next.onclick = () => {
    const control = document.querySelector(target);
    if (!control) return;
    control.closest("details").open = true;
    if (control.matches("[data-login], [data-preview-account], [data-toggle-tasks][aria-expanded=false]")) control.click();
    control.focus();
  };
}

async function refreshDiagnostics() {
  const button = $("diagnosticsRefresh");
  if (button.disabled) return;
  button.disabled = true;
  $("diagnosticsPreview").hidden = true;
  $("diagnosticsSummary").textContent = "正在读取本机状态…";
  try {
    const data = await api("/api/diagnostics");
    const scheduler = data.scheduler;
    const delivery = data.last_run_deliveries;
    const exchange = data.exchange;
    const latest = { empty: "暂无记录", unreadable: "历史读取失败" }[data.last_result] || runStatusLabel(data.last_result);
    const thread = !scheduler.thread_alive ? "线程未运行" : scheduler.running ? "正在执行" : scheduler.waiting_jitter ? "等待延后执行" : scheduler.enabled ? "已启用" : "已关闭";
    $("diagnosticsSummary").textContent = [
      `服务在线 · 米游签 ${data.version} · Python ${data.python}`,
      `每日调度 · ${thread}${data.scheduler_error ? " · 上次执行有错误" : ""}`,
      `调度循环最近活动 · ${formatTime(scheduler.heartbeat)}${data.heartbeat_overdue ? " · 已超过 150 秒，请检查服务" : ""}`,
      `最近运行 · ${latest} · 待核对兑换 ${data.pending_exchanges ?? "读取失败"}`,
      delivery ? `本轮通知 · 渠道已接受 ${delivery.success} · 失败 ${delivery.failed} · 未知 ${delivery.unknown}` : "本轮通知记录读取失败",
      `兑换计划 ${exchange.plans} · 执行中 ${exchange.running} · 重复场次 ${exchange.duplicate_groups} 组${exchange.error ? " · 调度异常" : ""}`,
      `配置可读 · ${data.data_directory_writable ? "目录权限检查通过" : "请检查数据目录写入权限"}${scheduler.state_write_error ? " · 上次进度写入失败" : ""}`,
    ].join("\n");
    $("diagnosticsJson").textContent = JSON.stringify(data, null, 2);
    $("diagnosticsPreview").hidden = false;
  } catch {
    $("diagnosticsSummary").textContent = "诊断读取失败，请检查服务与配置。";
  } finally {
    button.disabled = false;
  }
}

function renderScheduleSummary() {
  const node = $("scheduleSummary");
  if (!node) return;
  const gap = config.account_gap || {};
  const enabled = gap.enable ?? true;
  const low = Number(gap.min_minutes ?? 60);
  const high = Number(gap.max_minutes ?? 120);
  let gapText;
  if (!enabled) {
    gapText = "账号间隔已关闭";
  } else if (Math.max(low, high) <= 0) {
    gapText = "账号间隔 0 分钟";
  } else {
    gapText = `账号间隔 ${Math.min(low, high)}~${Math.max(low, high)} 分钟`;
  }
  node.textContent = `${$("scheduleEnable").checked ? "自动运行" : "自动执行已关闭"} · ${gapText}`;
}

function renderIpGuardSummary() {
  const node = $("ipGuardSummary");
  if (!node) return;
  const guard = config.ip_guard || {};
  const dedicated = guard.domestic_interface != null;
  $("ipGuardEnable").disabled = dedicated;
  $("ipGuardBlockOnError").disabled = dedicated;
  if (dedicated) {
    node.textContent = `签到专用网卡 ${guard.domestic_interface} · 仅允许中国大陆出口`;
    return;
  }
  if (!guard.enable) {
    node.textContent = "未开启，境外 IP 也会照常签到";
    return;
  }
  const interval = Math.max(1, Math.round((guard.check_interval ?? 300) / 60));
  const hours = Math.round((guard.max_wait ?? 0) / 3600);
  node.textContent = `每 ${interval} 分钟复查 · 最多等 ${hours ? `${hours} 小时` : "不限"}`;
}

async function checkIpNow() {
  const node = $("ipCheckResult");
  if (node) node.textContent = "检测中…";
  const data = await api("/api/ip/check", { method: "POST", body: "{}" });
  const domestic = data.domestic || {};
  const overseas = data.overseas || {};
  const current = data.blocked
    ? [overseas, domestic].find((location) => location.ip && location.mainland === false) || data
    : overseas.ip ? overseas : domestic.ip ? domestic : data;
  const lines = [];
  if (data.domestic_interface != null) {
    lines.push(`签到专用网卡 ${data.domestic_interface}。`);
  }
  if (data.split) {
    lines.push(`两条探测链路出口不同：国内查询 ${domestic.ip || "?"}${
      domestic.region ? `（${domestic.region}）` : ""
    }，境外查询 ${overseas.ip || "?"}${overseas.region ? `（${overseas.region}）` : ""}`);
  }
  if (data.blocked) {
    lines.push(`🚫 检测到境外出口：${current.ip || "?"}${current.region ? ` · ${current.region}` : ""}`);
    lines.push(data.domestic_interface != null
      ? "签到会等待专用网卡恢复大陆出口。"
      : "IP 防护开启时，签到会等待出口恢复中国大陆。");
  } else if (data.mainland === true) {
    lines.push(`✅ 出口在中国大陆：${current.ip || "?"}${current.region ? ` · ${current.region}` : ""}`);
  } else {
    lines.push(`⚠️ 属地无法判断：${data.error || data.reason || "查询失败"}`);
    if (data.domestic_interface != null) lines.push("确认大陆出口后才会签到。");
  }
  if (!domestic.ip && overseas.ip) lines.push("国内查询接口暂不可用，当前展示备用查询结果。");
  if (data.proxy) lines.push(`系统代理：${data.proxy}`);
  const text = lines.join(" ");
  if (node) node.textContent = text;
  showToast(text);
}

function addAccount() {
  collectConfig();
  config.accounts.push(emptyAccount(nextAccountName()));
  editingAccountIndex = config.accounts.length - 1;
  renderAccounts();
  const row = document.querySelector(
    `.account-row[data-index="${editingAccountIndex}"]`,
  );
  row?.querySelector("[data-account-name-edit]")?.focus();
}

function emptyAccount(name) {
  return {
    name,
    account_id: crypto.randomUUID ? crypto.randomUUID() :
      Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, "0")).join(""),
    cookie: "",
    stuid: "",
    stoken: "",
    mid: "",
    cloud_games: emptyAccountCloudGames(),
    _draft: true,
    _draft_id: crypto.randomUUID ? crypto.randomUUID() :
      Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, "0")).join(""),
  };
}

function emptyAccountCloudGames() {
  return { tokens: { genshin: "", zzz: "" } };
}

function nextAccountName() {
  const names = new Set(
    (config.accounts || []).map((account) => account.name).filter(Boolean),
  );
  for (let index = 1; index < 1000; index += 1) {
    const name = `账号${index}`;
    if (!names.has(name)) return name;
  }
  return "账号";
}

function stripClientAccount(account) {
  const { _draft, _edit_name, ...payload } = account || {};
  if (_draft && _edit_name !== undefined) payload.name = _edit_name;
  return payload;
}

function loginAccountIndex(login) {
  if (!login.draft) {
    if (!login.account_id) return login.account_index ?? activeLoginIndex ?? -1;
    return (config.accounts || []).findIndex(account => account.account_id === login.account_id);
  }
  if (!login.draft_id) return -1;
  const matches = (config.accounts || []).map((account, index) => ({ account, index }))
    .filter(({ account }) => account._draft && account._draft_id === login.draft_id);
  return matches.length === 1 ? matches[0].index : -1;
}

function applyDraftLogin(login) {
  collectConfig();
  const index = loginAccountIndex({ ...login, draft: true });
  const account = config.accounts[index];
  const accountData = login.account_data || {};
  if (!account || !account._draft || !accountData.stuid || !login.login_ticket) {
    showToast("登录目标已变更，请重新登录");
    return;
  }
  Object.assign(account, {
    stuid: accountData.stuid || "",
    account_id: accountData.account_id || account.account_id,
    login_ticket: login.login_ticket,
    _draft: true,
  });
  editingAccountIndex = index;
  renderAccounts();
  const row = document.querySelector(`.account-row[data-index="${index}"]`);
  row?.querySelector("[data-account-name-edit]")?.focus();
}

function accountLabel(account) {
  return account.name || account.stuid || "未命名账号";
}

function latestResultText(scheduler, login, logs, run) {
  if (scheduler.running) return "正在签到";
  if (scheduler.migration_notice) return "旧进度待核对，自动补跑已暂停";
  if (scheduler.last_error) return "任务失败";
  if (run) {
    const needsVerification = ["failed", "partial"].includes(run.status) && run.accounts?.some(
      account => account.reason === "verification" || account.games?.some(game => game.reason === "verification"),
    );
    return needsVerification ? "需要验证" : runStatusLabel(run.status);
  }
  const latest = [...logs].reverse().find((line) => {
    return /任务汇总|签到汇总|签到成功|社区任务结束|获得|任务执行完成|登录成功|失败|触发验证码/.test(
      line,
    );
  });
  if (latest) {
    if (latest.includes("触发验证码")) return "需要验证";
    if (latest.includes("云游戏成功项")) return "云游戏成功";
    if (latest.includes("云游戏失败项")) return "云游戏部分失败";
    if (latest.includes("游戏社区成功项") || latest.includes("游戏成功项"))
      return "社区签到成功";
    if (latest.includes("游戏社区失败项") || latest.includes("游戏失败项"))
      return "社区部分失败";
    if (latest.includes("米游币任务汇总")) {
      const points = latest.match(/实际已获得\s*([^，\s]+)/);
      return points ? `米游币 ${points[1]}` : "米游币完成";
    }
    if (latest.includes("云游戏签到汇总"))
      return latest.includes("失败 0") ? "云游戏成功" : "云游戏部分失败";
    if (
      latest.includes("游戏社区签到汇总") ||
      latest.includes("游戏签到汇总")
    ) {
      return latest.includes("失败 0") ? "社区签到成功" : "社区部分失败";
    }
    if (latest.includes("社区任务结束")) {
      const points = latest.match(/今日已得\s*([^，\s]+)/);
      return points ? `米游币 ${points[1]}` : "米游币完成";
    }
    if (latest.includes("签到成功")) return "签到成功";
    if (latest.includes("任务执行完成")) return "任务完成";
    if (latest.includes("登录成功")) return "登录成功";
    if (latest.includes("失败")) return "任务失败";
    if (latest.includes("获得")) return "奖励已获取";
  }
  if (login.status && login.status !== "idle")
    return loginStatusText(login.status);
  if (scheduler.last_run) return "历史结果未记录";
  return "-";
}

function loginStatusText(status) {
  const labels = {
    starting: "生成二维码",
    waiting: "等待扫码",
    exchanging: "换取凭证",
    success: "登录成功",
    error: "登录失败",
  };
  return labels[status] || status;
}

function formatTime(value) {
  if (!value) return "-";
  return value.replace("T", " ");
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function escapeAttr(value) {
  return escapeHtml(value);
}

function switchView(view) {
  activeView = view || "dashboard";
  document.querySelectorAll("[data-view]").forEach((button) => {
    button.classList.toggle("is-active", button.dataset.view === activeView);
  });
  document.querySelectorAll("[data-view-panel]").forEach((panel) => {
    panel.classList.toggle("is-hidden", panel.dataset.viewPanel !== activeView);
  });
  document.querySelectorAll("[data-view-actions]").forEach((actions) => {
    actions.classList.toggle(
      "is-hidden",
      actions.dataset.viewActions !== activeView,
    );
  });
  if (activeView === "shop" && !shopGoodsUpdated && !shopGoodsLoading && !shopGoodsError) {
    loadShopGoods().catch((error) => showToast(error.message));
  }
  if (activeView === "shop") {
    syncShopAccount();
    if (shopAccount && ["error", "timeout", "stale", "unknown"].includes(shopBalanceState?.status)) refreshShopBalance();
    document.querySelectorAll("details.shop-plan[open]").forEach(details => refreshShopPlanAddresses(Number(details.dataset.shopPlan)));
  }
}
function initSelectArrows() {
  // 使用 mousedown 切换旋转状态（比 click 更早触发，且不会干扰下拉展开）
  document.addEventListener('mousedown', function(e) {
    const select = e.target.closest('select');
    if (!select) return;
    const wrapper = select.closest('.select-wrapper');
    if (!wrapper) return;
    // 阻止冒泡，避免外部点击监听误判
    e.stopPropagation();
    // 切换旋转状态
    wrapper.classList.toggle('arrow-rotated');
  });

  // 选择选项后关闭下拉 → 恢复旋转状态
  document.addEventListener('change', function(e) {
    const select = e.target.closest('select');
    if (!select) return;
    const wrapper = select.closest('.select-wrapper');
    if (!wrapper) return;
    wrapper.classList.remove('arrow-rotated');
  });

  // 失去焦点时恢复（键盘操作或点击外部）
  document.addEventListener('blur', function(e) {
    const select = e.target.closest('select');
    if (!select) return;
    const wrapper = select.closest('.select-wrapper');
    if (!wrapper) return;
    // 延迟检查，让浏览器先完成焦点切换
    setTimeout(() => {
      if (!select.matches(':focus')) {
        wrapper.classList.remove('arrow-rotated');
      }
    }, 10);
  }, true); // 捕获阶段

  // 点击页面空白处（非 select 区域）移除所有旋转状态
  document.addEventListener('click', function(e) {
    // 如果点击发生在 .select-wrapper 内部，则不处理（避免干扰）
    if (e.target.closest('.select-wrapper')) return;
    // 移除所有旋转类
    document.querySelectorAll('.select-wrapper.arrow-rotated').forEach(w => {
      w.classList.remove('arrow-rotated');
    });
  });
}

function injectArrowSymbol() {
  if (document.querySelector('#arrow-down')) return;
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.style.display = 'none';
  const symbol = document.createElementNS('http://www.w3.org/2000/svg', 'symbol');
  symbol.id = 'arrow-down';
  symbol.setAttribute('viewBox', '0 0 10 6');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('d', 'M1 1l4 4 4-4');
  path.setAttribute('stroke', 'currentColor');
  path.setAttribute('stroke-width', '1.5');
  path.setAttribute('fill', 'none');
  path.setAttribute('stroke-linecap', 'round');
  symbol.appendChild(path);
  svg.appendChild(symbol);
  document.body.prepend(svg);
}

function bindEvents() {
  $("connectionRetry").addEventListener("click", () => pollConsole());
  window.addEventListener("online", () => {
    if (!$("connectionNotice").hidden) pollConsole();
  });
  $("deliveryPanel").addEventListener("toggle", refreshDeliveries);
  $("deliveryRefresh").addEventListener("click", refreshDeliveries);
  $("deliveryList").addEventListener("click", async event => {
    const button = event.target.closest("[data-resend]");
    if (!button || button.disabled) return;
    const provider = button.dataset.provider;
    const summary = button.closest(".run-history-item").querySelector("strong").textContent;
    if (!window.confirm(`向当前已保存的 ${provider} 渠道重发以下摘要？\n${summary}`)) return;
    button.disabled = true;
    try {
      const response = await api("/api/notifications/resend", { method: "POST", body: JSON.stringify({event_id: button.dataset.resend, provider}) });
      showToast(response.result);
    } catch (error) { showToast(error.message); }
    finally { button.disabled = false; await refreshDeliveries(); }
  });
  $("runHistory").addEventListener("click", async event => {
    const button = event.target.closest("[data-retry-account], [data-review-account]");
    if (!button || button.disabled) return;
    button.disabled = true;
    try {
      if (button.dataset.reviewAccount) await reviewCheckin(button);
      else await retryFailedRoles(button);
    }
    catch (error) { showToast(error.message); }
    finally { button.disabled = false; }
  });
  $("diagnosticsPanel").addEventListener("toggle", event => {
    if (event.target.open) refreshDiagnostics();
  });
  $("diagnosticsRefresh").addEventListener("click", refreshDiagnostics);
  $("diagnosticsDownload").addEventListener("click", () => {
    const url = URL.createObjectURL(new Blob([$("diagnosticsJson").textContent], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "miyouqian-diagnostics.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  $("setupDismiss").addEventListener("click", () => {
    guideDismissed = true;
    try { localStorage.setItem("myq-guide-dismissed", "1"); } catch {}
    $("setupGuide").hidden = true;
  });
  $("setupReopen").addEventListener("click", () => {
    guideDismissed = false;
    try { localStorage.removeItem("myq-guide-dismissed"); } catch {}
    $("accountPanel").open = true;
    renderSetupGuide();
    ($("setupGuide").hidden ? $("addAccountBtn") : $("setupNext")).focus();
  });
  $("logoutBtn").addEventListener("click", logout);
  $("viewLatestRun").addEventListener("click", () => {
    for (const id of ["historyDate", "historyStatus", "historyAccount"]) $(id).value = "";
    renderRunHistory(statusCache.recent_runs || [], statusCache.history_error || "");
    const latest = $("runHistory").querySelector("details");
    if (!latest) return;
    latest.open = true;
    latest.querySelector("summary").focus({ preventScroll: true });
    latest.scrollIntoView({ block: "start" });
  });
  sessionEvents?.addEventListener("message", event => {
    if (event.data === "logout") lockConsole();
  });
  ["historyDate", "historyStatus", "historyAccount"].forEach(id => {
    $(id)?.addEventListener("input", () => renderRunHistory(statusCache.recent_runs || [], statusCache.history_error || ""));
  });
  $("configSaveRetry")?.addEventListener("click", () => {
    autoSaveConfig().catch(error => showConfigSaveError(error.message));
  });
  $("configSaveCompare").addEventListener("click", comparePreferences);
  $("configSaveReload")?.addEventListener("click", async () => {
    if (isSavingConfig) return;
    if (!window.confirm("重新载入会放弃本页未保存的修改和账号草稿。是否继续？")) return;
    clearTimeout(autoSaveTimer);
    const version = configEditVersion;
    try {
      await api("/api/login/cancel", { method: "POST", body: "{}" });
      const incoming = await api("/api/config");
      if (version !== configEditVersion || isSavingConfig) {
        showConfigSaveError("载入期间发生了新修改，请核对后重新载入");
        return;
      }
      replaceEditedConfig(incoming);
    } catch (error) {
      showConfigSaveError(error.message);
    }
  });
  document
    .querySelectorAll("summary button, summary input")
    .forEach((control) => {
      control.addEventListener("click", (event) => event.stopPropagation());
    });
  for (const id of ["shopSearch", "shopStatusFilter", "shopAccountFilter", "shopSort"]) {
    $(id)?.addEventListener(id === "shopSearch" ? "input" : "change", () => {
      shopCurrentPage = 1;
      renderShopGoods();
    });
  }
  document.addEventListener("change", (event) => {
    if (event.target?.matches?.("[data-autosave]")) {
      if (
        event.target.matches("#gameCheckin, #cloudGameCheckin, #bbsTasks, #bbsCheckin, [data-game], [data-cloud-game]")
      ) {
        updateTaskDependencyState();
      }
      if (event.target?.matches?.("[data-account-tasks-panel] input")) {
        event.target.dataset.edited = "1";
        if (event.target.matches("[data-account-tasks-enabled]") && !event.target.checked) {
          const index = Number(event.target.closest("[data-account-tasks-panel]").dataset.accountTasksPanel);
          if (config.accounts[index]) delete config.accounts[index].tasks;
        }
        updateAccountTaskInputs();
      }
      if (
        event.target.id === "scheduleEnable" ||
        event.target.id === "accountGapEnable" ||
        event.target.id === "accountGapMin" ||
        event.target.id === "accountGapMax"
      ) {
        renderScheduleSummary();
      }
      if (
        event.target.id === "shopRetrySeconds" ||
        event.target.id === "shopRetryInterval"
      ) {
        renderShopRetryHint();
      }
      scheduleAutoSave(event.target);
    }
  });
  document.addEventListener("input", (event) => {
    if (event.target?.matches?.("[data-account-name-edit]")) renderSaveStatus();
    if (
      event.target?.matches?.(
        'input[type="time"][data-autosave], input[type="datetime-local"][data-autosave], input[type="number"][data-autosave], input[type="text"][data-autosave], select[data-autosave], [data-account-cloud-token][data-autosave]',
      )
    ) {
      if (
        event.target.id === "shopRetrySeconds" ||
        event.target.id === "shopRetryInterval"
      ) {
        renderShopRetryHint();
      }
      scheduleAutoSave(event.target);
    }
  });
  $("refreshBtn").addEventListener("click", () => {
    Promise.all([loadConfig(), refreshStatus()]).catch((error) =>
      showToast(error.message),
    );
  });
  $("runBtn").addEventListener("click", () =>
    runNow().catch((error) => showToast(error.message)),
  );
  $("stopBtn")?.addEventListener("click", () =>
    stopRunNow().catch((error) => showToast(error.message)),
  );
  $("pushTestBtn")?.addEventListener("click", () =>
    testPushNow().catch((error) => showToast(error.message)),
  );
  $("captchaCheckBtn")?.addEventListener("click", () =>
    checkCaptchaEnv().catch((error) => {
      if ($("captchaCheckResult"))
        $("captchaCheckResult").textContent = `自检失败：${error.message}`;
      showToast(error.message);
    }),
  );
  $("ipCheckBtn")?.addEventListener("click", () =>
    checkIpNow().catch((error) => {
      if ($("ipCheckResult")) $("ipCheckResult").textContent = `检测失败：${error.message}`;
      showToast(error.message);
    }),
  );
  $("logs").addEventListener("scroll", () => {
    logsPinnedToBottom = isScrolledNearBottom($("logs"));
  });
  $("addAccountBtn").addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    addAccount();
  });
  $("deviceRerollBtn")?.addEventListener("click", () => {
    rerollDevice()
      .then((device) =>
        showToast(`已换成 ${device.name || "新设备"}（${device.model || ""}）`),
      )
      .catch((error) => showToast(error.message));
  });
  $("deviceApplyPresetBtn")?.addEventListener("click", () => {
    const preset = $("devicePreset")?.value || "";
    if (!preset) {
      showToast("请先选择机型");
      return;
    }
    rerollDevice(preset)
      .then((device) => showToast(`已换成 ${device.name || preset}`))
      .catch((error) => showToast(error.message));
  });
  document.querySelectorAll("[data-view]").forEach((button) => {
    button.addEventListener("click", () => switchView(button.dataset.view));
  });
  $("shopRefreshBtn")?.addEventListener("click", () =>
    loadShopGoods().catch((error) => showToast(error.message)),
  );
  $("shopGameFilter")?.addEventListener("change", () =>
    loadShopGoods().catch((error) => showToast(error.message)),
  );
  $("shopAccount")?.addEventListener("change", event => {
    const account = shopAccounts().find(item => item.account_id === event.target.value && !item.reason);
    selectShopAccount(account || null);
  });
  $("shopBalanceRefresh")?.addEventListener("click", () => refreshShopBalance());
  $("shopAccountManage")?.addEventListener("click", () => {
    switchView("dashboard");
    const panel = $("accountPanel");
    panel.open = true;
    panel.querySelector("summary").focus();
    panel.scrollIntoView({ block: "start" });
  });
}

bindEvents();
switchView(activeView);

// ---------------------------------------------------------------------------
// 认证流程
// ---------------------------------------------------------------------------
function lockConsole(expired = false) {
  if ($("authOverlay") || consoleLocking) return;
  consoleLocking = true;
  try {
    sessionStorage.removeItem("myq-pending-preferences");
    if (expired && pendingPreferences.size) {
      const values = Object.fromEntries([...pendingPreferences].map(([id, edit]) => [id, edit.value]));
      sessionStorage.setItem("myq-pending-preferences", JSON.stringify({ values, expires: Date.now() + 600000 }));
    }
  } catch { /* 浏览器禁用会话存储时仍需锁定界面。 */ }
  clearInterval(statusPollTimer);
  clearTimeout(autoSaveTimer);
  clearLoginCountdown();
  document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
  document.querySelector(".shell").hidden = true;
  window.location.reload();
}

async function reviewPendingPreferences() {
  if (!config || hasPendingConfigEdits()) return;
  let draft;
  try {
    draft = JSON.parse(sessionStorage.getItem("myq-pending-preferences"));
    sessionStorage.removeItem("myq-pending-preferences");
  } catch { return; }
  if (!draft?.values || !(draft.expires > Date.now())) return;
  const changes = [];
  for (const [id, [label]] of Object.entries(preferenceFields)) {
    const control = $(id);
    const value = draft.values[id];
    const checkbox = control.type === "checkbox";
    const current = checkbox ? control.checked : control.value;
    if (typeof value !== typeof current || current === value || value === "") continue;
    if (!checkbox) {
      const probe = control.cloneNode();
      probe.value = value;
      if (probe.value !== value || !probe.validity.valid) continue;
    }
    changes.push({ control, checkbox, value, text: `${label} · ${describePreference(current)} → ${describePreference(value)}` });
  }
  if (!changes.length) return;
  const revision = config._revision;
  const accept = window.confirm(`会话过期前有未保存的普通设置。是否按下列变更保存？\n${changes.map(change => change.text).join("\n")}\n取消将保留服务器当前设置。`);
  if (!accept || revision !== config._revision || hasPendingConfigEdits()) return;
  for (const { control, checkbox, value } of changes) {
    if (checkbox) control.checked = value;
    else control.value = value;
    pendingPreferences.set(control.id, { value, version: configEditVersion + 1 });
  }
  updateTaskDependencyState();
  await autoSaveConfig();
  showToast("已保存上次编辑的设置");
}

async function logout() {
  if (isSavingConfig) {
    showToast("正在保存，请稍后退出");
    return;
  }
  if ((hasPendingConfigEdits() || config?.accounts?.some(account => account._draft) || activeLoginIndex !== null)
      && !window.confirm("退出后将丢弃未保存的修改和登录草稿，是否继续？")) return;
  const button = $("logoutBtn");
  button.disabled = true;
  try {
    await api("/api/auth/logout", { method: "POST", body: "{}" });
    sessionEvents?.postMessage("logout");
    lockConsole();
  } catch (error) {
    button.disabled = false;
    showToast(`退出失败，${error.message}`);
  }
}

async function checkAuthAndInit() {
  if (authCheckInFlight) return;
  authCheckInFlight = true;
  try {
    const authStatus = await api("/api/auth/status");
    $("connectionNotice").hidden = true;
    $("logoutBtn").hidden = !authStatus.need_auth;
    if (!authStatus.need_auth || authStatus.authenticated) {
      startApp();
    } else {
      showAuthPage(authStatus.password_set, authStatus.setup_allowed);
    }
  } catch {
    showConnectionFailure();
    if (!statusPollTimer) statusPollTimer = setInterval(checkAuthAndInit, 3000);
  } finally {
    authCheckInFlight = false;
  }
}

function showAuthPage(passwordSet, setupAllowed) {
  if (statusPollTimer) clearInterval(statusPollTimer);
  statusPollTimer = null;
  if ($("authOverlay")) return;
  document.querySelector(".shell").hidden = true;
  const needsServer = !passwordSet && !setupAllowed;
  const subtitle = needsServer ? "请在服务器项目目录运行 python main.py web-password，设置后重新检查。Docker 用户请参阅部署说明。"
    : passwordSet ? "请输入访问密码" : "首次使用，请设置访问密码";
  const buttonText = passwordSet ? "登录" : "设置密码";
  const inputPlaceholder = passwordSet ? "输入密码" : "设置密码（至少 4 位）";

  const overlay = document.createElement("div");
  overlay.className = "auth-overlay";
  overlay.id = "authOverlay";
  overlay.innerHTML = `
    <div class="auth-card">
      <span class="brand-mark">
        <img src="/assets/myq_logo_clip.png" alt="米游签" />
      </span>
      <h2>米游签</h2>
      <p class="auth-subtitle">${subtitle}</p>
      ${needsServer ? "" : `<input id="authPassword" type="password" aria-label="访问密码" placeholder="${inputPlaceholder}" autocomplete="${passwordSet ? "current-password" : "new-password"}" />`}
      <button class="primary" id="authSubmit" type="button">${needsServer ? "重新检查" : buttonText}</button>
      <p class="auth-error" id="authError" role="alert"></p>
    </div>
  `;
  document.body.insertBefore(overlay, document.querySelector(".toast"));

  const passwordInput = document.getElementById("authPassword");
  const submitBtn = document.getElementById("authSubmit");
  const errorEl = document.getElementById("authError");
  if (needsServer) {
    submitBtn.addEventListener("click", () => window.location.reload());
    submitBtn.focus();
    return;
  }

  const submit = async () => {
    if (submitBtn.disabled) return;
    const password = passwordInput.value;
    if (!password) {
      errorEl.textContent = "请输入密码";
      return;
    }
    if (!passwordSet && password.length < 4) {
      errorEl.textContent = "密码至少 4 位";
      return;
    }
    submitBtn.disabled = true;
    errorEl.textContent = "";
    try {
      const endpoint = passwordSet ? "/api/auth/login" : "/api/auth/setup";
      await api(endpoint, {
        method: "POST",
        body: JSON.stringify({ password }),
      });
      const state = await api("/api/auth/status");
      if (!state.authenticated) throw new Error("会话未建立，请检查浏览器 Cookie 和 HTTPS 设置后刷新");
      overlay.remove();
      startApp();
    } catch (error) {
      errorEl.textContent = error.message || "操作失败";
      submitBtn.disabled = false;
    }
  };

  submitBtn.addEventListener("click", submit);
  passwordInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") submit();
  });
  passwordInput.focus();
}

async function pollConsole() {
  if (consoleLocking || $("authOverlay") || $("connectionRetry").disabled) return;
  if (!consoleReady) return checkAuthAndInit();
  $("connectionRetry").disabled = true;
  try {
    if (!config) {
      await loadConfig();
      document.querySelector(".shell").hidden = false;
      await reviewPendingPreferences();
    }
    await refreshStatus({ background: true });
  } catch (error) {
    if (!config && error.status !== 401) showConnectionFailure();
  } finally {
    $("connectionRetry").disabled = false;
  }
}

function startApp() {
  consoleReady = true;
  if (statusPollTimer) clearInterval(statusPollTimer);
  initSelectArrows()
  injectArrowSymbol()
  statusPollTimer = setInterval(pollConsole, 3000);
  pollConsole();
}

checkAuthAndInit();
