// 直接运行 app.js 的真实函数，假 DOM / 假 API / 可控响应，不访问服务。
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const src = fs.readFileSync(new URL("../miyouqian/webui/app.js", import.meta.url), "utf8");
function extract(name) {
  const start = src.search(new RegExp(`^(?:async )?function ${name}\\(`, "m"));
  assert.ok(start >= 0, `缺少函数 ${name}`);
  const rest = src.slice(start + 1);
  const next = rest.search(/^(?:async )?function \w+\(/m);
  return src.slice(start, next < 0 ? src.length : start + 1 + next);
}
const clone = (value) => JSON.parse(JSON.stringify(value));
const tick = () => new Promise((resolve) => setImmediate(resolve));
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
const queueFunctions = ["hasPendingConfigEdits", "enqueueConfigSave", "autoSaveConfig", "saveConfig", "scheduleAutoSave"];
const accountA = { account_id: "a", account_uid: "101" };
function context(names = queueFunctions, overrides = {}) {
  const timers = new Map();
  let timerId = 0;
  const c = vm.createContext({
    config: { accounts: [], schedule: { catch_up: true }, shop_exchange: { plans: [] } },
    savedConfig: null,
    configSaveQueue: Promise.resolve(), configEditVersion: 0, configSavedVersion: 0,
    pendingConfigSaves: 0, isSavingConfig: false, autoSaveTimer: null, configLoadSeq: 0,
    configConflict: false, pendingPreferences: new Map(), showConfigSaveError() {}, renderSaveStatus() {},
    statusCache: {}, statusRequest: null, addressRequests: new Map(), shopPlanAddressCache: new Map(),
    shopAccount: null, shopBalanceState: null, shopRequestInFlight: false, activeView: "shop", shopGoodsLoading: false,
    SHOP_BALANCE_MAX_AGE: 300_000, shopBalanceRequests: new Map(), shopLastBalances: new Map(), URLSearchParams, AbortSignal,
    showToast() {}, loadConfig() {}, collectConfig() {}, validateUniqueAccountUids() {},
    renderRunHistory() {}, runStatusLabel: status => status,
    renderScheduleWindow() {}, renderSetupGuide() {}, hasAccountCloudToken: () => false,
    confirmShopTarget: async () => true,
    renderExchangeReview() {}, renderShopGoods() {},
    serverConfig() { return clone(c.config); },
    setTimeout(fn) { timers.set(++timerId, fn); return timerId; },
    clearTimeout(id) { timers.delete(id); },
    flushTimers() { const pending = [...timers.values()]; timers.clear(); pending.forEach((fn) => fn()); },
    document: { querySelectorAll: () => [], activeElement: null },
    $: () => ({ checked: false, value: "", querySelector: () => null }),
    ...overrides,
  });
  const functions = [...new Set([...names, "shopAccountMetaUrl", "sameShopAccount"])];
  if (names.includes("refreshStatus")) functions.push("readStatus");
  if (names.includes("buildShopPlan")) functions.push("readShopDetail", "chooseShopTarget", "nextShopStart");
  vm.runInContext(functions.map(extract).join("\n"), c);
  return c;
}
let passed = 0;
async function check(label, fn) {
  await fn();
  passed += 1;
  console.log(`  ok   ${label}`);
}

await check("设备来源和专用通道提示随配置更新", () => {
  const nodes = { deviceFpSource: {}, captchaMode: {}, captchaChannels: {} };
  const page = context(["renderDevice", "renderCaptchaChannels", "bindCaptchaChannelEvents"], {
    $: id => nodes[id], captchaChannelOptions: [],
    config: { device: { id: "test", fp: "0123456789abc" }, ip_guard: { domestic_interface: 1 } },
  });
  page.renderDevice();
  page.renderCaptchaChannels();
  assert.equal(nodes.deviceFpSource.textContent, "未确认服务器签发");
  assert.match(nodes.captchaMode.textContent, /国内专用网卡 1.*同一 IP/);
  page.config.device.fp_source = "server";
  page.config.ip_guard.domestic_interface = null;
  page.renderDevice();
  page.renderCaptchaChannels();
  assert.equal(nodes.deviceFpSource.textContent, "配置标记为服务器签发");
  page.config.device.fp = "bad";
  page.renderDevice();
  assert.match(nodes.deviceFpSource.textContent, /格式异常/);
  assert.doesNotMatch(nodes.captchaMode.textContent, /国内专用网卡/);
});

await check("首页区分待验证、运行中和已完成，兼容旧角色记录和日志", () => {
  const page = context(["latestResultText"]);
  const logs = ["游戏社区失败项：角色触发验证码"];
  const run = { status: "partial", accounts: [{ reason: "verification" }] };
  assert.equal(page.latestResultText({}, {}, [], run), "需要验证");
  assert.equal(page.latestResultText({ running: true }, {}, [], run), "正在签到");
  run.accounts = [{ reason: "task_failed", games: [{ reason: "verification" }] }];
  assert.equal(page.latestResultText({}, {}, [], run), "需要验证");
  assert.equal(page.latestResultText({}, {}, logs), "需要验证");
  assert.equal(page.latestResultText({}, {}, logs, { status: "success" }), "success");
});

await check("两个快速保存串行提交，最终服务端保留两项新值", async () => {
  const first = deferred(), requests = [];
  let server;
  const c = context(queueFunctions, { api: async (_url, options) => {
    const payload = JSON.parse(options.body);
    requests.push(payload);
    if (requests.length === 1) await first.promise;
    server = payload;
    return { ok: true, config: payload };
  } });
  c.config.schedule.time = "10:00";
  const a = c.autoSaveConfig();
  await tick();
  c.config.schedule.jitter_minutes = 12;
  const b = c.autoSaveConfig();
  await tick();
  assert.equal(requests.length, 1, "并发发出了第二个 POST");
  first.resolve();
  await Promise.all([a, b]);
  assert.equal(server.schedule.time, "10:00");
  assert.equal(server.schedule.jitter_minutes, 12);
  assert.equal(c.isSavingConfig, false);
  assert.equal(c.hasPendingConfigEdits(), false);
});

await check("保存尚未返回时发生的新编辑仍会触发自动保存", async () => {
  const first = deferred(), requests = [];
  const c = context(queueFunctions, { api: async (_url, options) => {
    requests.push(JSON.parse(options.body));
    if (requests.length === 1) await first.promise;
    return { ok: true };
  } });
  const a = c.autoSaveConfig();
  await tick();
  c.config.schedule.time = "11:30";
  c.scheduleAutoSave();
  c.flushTimers();
  await tick();
  assert.equal(requests.length, 1);
  first.resolve();
  await a;
  await c.configSaveQueue;
  assert.equal(requests.length, 2);
  assert.equal(requests[1].schedule.time, "11:30");
});

await check("某次保存失败不会堵塞后续编辑，失败期间保留 dirty 状态", async () => {
  let calls = 0;
  const c = context(queueFunctions, { api: async () => {
    if (++calls === 1) throw new Error("fake offline");
    return { ok: true };
  } });
  await assert.rejects(c.autoSaveConfig(), /fake offline/);
  assert.equal(c.hasPendingConfigEdits(), true);
  await c.autoSaveConfig();
  assert.equal(c.hasPendingConfigEdits(), false);
});

await check("显式保存后的慢 GET 不覆盖期间刚编辑的控件", async () => {
  const get = deferred();
  const c = context([...queueFunctions, "loadConfig"], {
    api: async (_url, options) => options ? { ok: true } : get.promise,
    renderConfig() { throw new Error("不应重绘过时配置"); },
  });
  const saved = c.saveConfig();
  await tick();
  c.config.schedule.time = "23:45";
  c.scheduleAutoSave();
  get.resolve({ accounts: [], schedule: { time: "09:00" } });
  await saved;
  assert.equal(c.config.schedule.time, "23:45");
  assert.equal(c.hasPendingConfigEdits(), true);
});

await check("状态请求返回前已编辑并保存，也不能用旧状态覆盖计划", async () => {
  const status = deferred();
  let renders = 0;
  const c = context([...queueFunctions, "refreshStatus"], {
    api: async (url) => url === "/api/status" ? status.promise : { ok: true },
    shopRequestInFlight: false, lastLoginStatus: "", formatTime: () => "", latestResultText: () => "",
    updateLogs() {}, renderLoginSlot() {}, isEditingShopConfig: () => false,
    renderShopConfig() { renders += 1; },
  });
  const refresh = c.refreshStatus();
  c.config.shop_exchange.plans = [{ plan_id: "new" }];
  await c.autoSaveConfig();
  status.resolve({ shop_exchange: { plans: [{ plan_id: "old" }] } });
  await refresh;
  assert.equal(c.config.shop_exchange.plans[0].plan_id, "new");
  assert.equal(renders, 0);
});

await check("采集普通表单字段保留 schedule.catch_up", () => {
  const c = context(["collectConfig", "collectChipSelection"], {
    renderScheduleSummary() {}, collectShopExchange: () => ({ plans: [] }),
    collectPushChannel() {}, cleanPushChannel() {}, shouldSavePushChannel() {}, collectCaptchaChannel() {},
  });
  c.collectConfig();
  assert.equal(c.config.schedule.catch_up, true);
});

await check("计划按钮先保存，再发送 plan_id 与服务端版本；商品直兑仍可用", async () => {
  const requests = [];
  const c = context([...queueFunctions, "shopPlanAccountIndex", "exchangePlanNow"], {
    refreshStatus: async () => {},
    readShopDetail: async () => ({ goods_id: "direct", type: 0, price: 1 }),
    canShopGoodExchangeNow: () => true, renderShopPlans() {},
    api: async (url, options) => {
      const body = JSON.parse(options.body);
      requests.push({ url, body });
      if (url === "/api/config") {
        body.shop_exchange.plans[0].plan_version = "server-v2";
        return { ok: true, config: body };
      }
      return { result: { message: "fake done" } };
    },
  });
  c.config.accounts = [{ stuid: "101", cookie: "masked" }];
  c.config.shop_exchange.plans = [{ plan_id: "stable", account_uid: "101", goods_id: "direct", type: 0 }];
  await c.exchangePlanNow(0);
  assert.deepEqual(requests.map((r) => r.url), ["/api/config", "/api/shop/exchange"]);
  assert.deepEqual(requests[1].body, { plan_id: "stable", plan_version: "server-v2", expected_active_time: 0 });
  await c.exchangePlanNow({ account_uid: "101", goods_id: "direct" });
  assert.equal(requests[2].body.plan.goods_id, "direct");
  await assert.rejects(c.exchangePlanNow({ account_index: 0 }), /选择已登录账号/);
});

await check("旧计划要求明确选择 UID，账号重排后仍选原绑定账号", () => {
  const c = context(["shopPlanAccountIndex", "shopPlanRow", "shopPlanStatus"], {
    shopOpenPlans: new Set(), shopRoleDisplay: () => "", shopServerDisplay: () => "",
    accountLabel: (a) => a.stuid, escapeHtml: String, escapeAttr: String,
    timestampToLocalInput: () => "", shopPlanAddressSelectHtml: () => "",
  });
  c.config.accounts = [{ account_id: "b", stuid: "202", cookie: "masked" }, { account_id: "a", stuid: "101", cookie: "masked" }];
  const legacy = c.shopPlanRow({ goods_id: "gift", account_index: 0, enable: false }, 0);
  assert.match(legacy, /请重新选择并确认账号/);
  assert.match(legacy, /data-shop-plan-now="0"[^>]*disabled/);
  assert.match(legacy, /data-shop-plan-field="enable"[^>]*disabled/);
  assert.equal(c.shopPlanAccountIndex({ account_uid: "101", account_index: 0 }), 1);
  const bound = c.shopPlanRow({ goods_id: "gift", account_uid: "101", plan_id: "stable", plan_version: "v1" }, 0);
  assert.match(bound, /value="a" selected/);
  assert.match(bound, /data-shop-plan-field="plan_id"[^>]*value="stable"/);
});

await check("地址的过期响应不能污染改绑后的计划", async () => {
  const response = deferred();
  const select = { isConnected: true };
  const c = context(["shopPlanAccountIndex", "refreshShopPlanAddresses"], {
    api: () => response.promise, document: { querySelector: () => select },
    escapeAttr: String,
    shopPlanAddressCache: new Map(), renderShopPlans() { throw new Error("过期响应触发了重绘"); },
  });
  c.config.accounts = [{ stuid: "101", cookie: "masked" }, { stuid: "202", cookie: "masked" }];
  const plan = { plan_id: "stable", account_uid: "101", address_id: "", type: 1 };
  c.config.shop_exchange.plans = [plan];
  const pending = c.refreshShopPlanAddresses(0);
  plan.account_uid = "202";
  response.resolve({ addresses: [{ id: "wrong-address" }] });
  await pending;
  assert.equal(plan.address_id, "");
});

await check("改绑取消保留原账号和角色，确认后按计划 ID 更新并暂停", async () => {
  const accountB = { account_id: "b", account_uid: "202" };
  let choice = null;
  let saves = 0;
  const c = context(["shopPlanAccountIndex", "rebindShopPlan", "chooseShopTarget", "chooseShopRole"], {
    api: async url => {
      assert.match(url, /account_uid=202&account_id=b&section=roles&game_biz=game$/);
      return { roles: [{ uid: "correct-role", region: "server", nickname: "role" }] };
    },
    chooseShopOption: () => choice,
    renderShopPlans() {},
    collectConfig() { c.config.shop_exchange.plans = clone(c.config.shop_exchange.plans); },
    autoSaveConfig: async () => { saves += 1; },
  });
  c.config.accounts = [
    { account_id: "a", stuid: "101", cookie: "masked" },
    { account_id: "b", stuid: "202", cookie: "masked" },
  ];
  c.config.shop_exchange.plans = [
    { plan_id: "stable", ...accountA, goods_name: "礼物", type: 2, game_biz: "game", uid: "old", exchange_at: 1, enable: true },
    { plan_id: "other", account_uid: "101", game_biz: "other", uid: "unchanged" },
  ];
  await c.rebindShopPlan("stable", accountB);
  assert.equal(c.config.shop_exchange.plans[0].uid, "old");
  assert.equal(c.config.shop_exchange.plans[0].account_id, "a");
  assert.equal(saves, 0);
  const confirmation = deferred();
  choice = confirmation.promise;
  const pending = c.rebindShopPlan("stable", accountB);
  c.config.shop_exchange.plans = clone(c.config.shop_exchange.plans).reverse();
  c.config.shop_exchange.plans[0].exchange_at = 42;
  confirmation.resolve("0");
  await pending;
  assert.equal(c.config.shop_exchange.plans[1].uid, "correct-role");
  assert.equal(c.config.shop_exchange.plans[1].account_id, "b");
  assert.equal(c.config.shop_exchange.plans[1].enable, false);
  assert.equal(c.config.shop_exchange.plans[1].exchange_at, 1);
  assert.equal(c.config.shop_exchange.plans[0].uid, "unchanged");
  assert.equal(c.config.shop_exchange.plans[0].exchange_at, 42);
  assert.equal(saves, 1);
});

await check("地址加载中保留旧值，保存复制计划后仍可更新下拉框", async () => {
  const response = deferred();
  const select = { isConnected: true };
  const c = context(["shopPlanAccountIndex", "refreshShopPlanAddresses", "shopPlanAddressSelectHtml", "buildAddressOptions"], {
    api: () => response.promise,
    escapeAttr: String, escapeHtml: String,
    document: { querySelector: () => select },
    shopPlanAddressCache: new Map(),
    collectConfig() { c.config.shop_exchange.plans = clone(c.config.shop_exchange.plans); },
  });
  c.config.accounts = [{ stuid: "101", cookie: "masked" }];
  c.config.shop_exchange.plans = [{ plan_id: "stable", account_uid: "101", address_id: "saved-address", type: 1 }];
  assert.match(c.shopPlanAddressSelectHtml(c.config.shop_exchange.plans[0]), /value="saved-address"/);
  const pending = c.refreshShopPlanAddresses(0);
  assert.match(select.innerHTML, /value="saved-address"/);
  assert.equal(select.disabled, true);
  c.config.shop_exchange.plans = clone(c.config.shop_exchange.plans);
  response.resolve({ addresses: [{ id: "saved-address", name: "my address" }] });
  await pending;
  assert.match(select.innerHTML, /value="saved-address" selected/);
  assert.equal(c.config.shop_exchange.plans[0].address_id, "saved-address");
  assert.equal(select.disabled, false);
});

await check("新增计划按稳定账号校验，最终确认期间重排账号不会错绑或丢表单编辑", async () => {
  const confirmation = deferred();
  let pendingEdit = false;
  const c = context(["addShopPlan", "buildShopPlan", "shopPlanAccountIndex"], {
    canShopGoodAddPlan: () => true, chooseShopPlanAccount: async () => accountA,
    confirmShopTarget: () => confirmation.promise,
    accountLabel: (a) => a.stuid, crypto: { randomUUID: () => "new-plan" },
    renderShopPlans() {}, changeConfigItem: async (action, id, plan) => c.config.shop_exchange.plans.push(plan),
    collectConfig() {
      if (pendingEdit) c.config.shop_exchange.plans[0].exchange_at = 42;
    },
    api: async (url) => {
      if (url === "/api/shop/device-fp") return { device_fp: "fake-fp" };
      return { goods_id: "gift", type: 0, sale_start_timestamp: Math.floor(Date.now() / 1000) + 600 };
    },
  });
  c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }, { account_id: "b", stuid: "202", cookie: "masked" }];
  c.config.shop_exchange.plans = [{ plan_id: "other", account_uid: "202", goods_id: "other", exchange_at: 1 }];
  const adding = c.addShopPlan({ goods_id: "gift" });
  await tick();
  c.config.accounts.reverse();
  pendingEdit = true;
  confirmation.resolve(true);
  await adding;
  assert.equal(c.config.shop_exchange.plans[1].account_id, "a");
  assert.equal(c.config.shop_exchange.plans[1].account_uid, "101");
  assert.equal(c.config.shop_exchange.plans[1].account_index, 1);
  assert.equal(c.config.shop_exchange.plans[0].exchange_at, 42);
});

await check("构造计划期间删除账号必须拒绝，不能改用当前位置的账号", async () => {
  const fp = deferred();
  const c = context(["buildShopPlan", "shopPlanAccountIndex"], {
    crypto: { randomUUID: () => "new-plan" },
    api: async (url) => url === "/api/shop/device-fp" ? fp.promise : { goods_id: "gift", type: 0 },
  });
  c.config.accounts = [{ stuid: "101", cookie: "masked" }, { stuid: "202", cookie: "masked" }];
  const building = c.buildShopPlan({ goods_id: "gift" }, { account_uid: "101" });
  const rejected = assert.rejects(building, /账号/);
  c.config.accounts.shift();
  fp.resolve({ device_fp: "fake-fp" });
  await rejected;
});

await check("两个同时添加的请求返回时重新去重，只保留一条同账号商品计划", async () => {
  const confirmation = deferred();
  let seq = 0;
  const c = context(["addShopPlan", "buildShopPlan", "shopPlanAccountIndex"], {
    canShopGoodAddPlan: () => true, chooseShopPlanAccount: async () => accountA,
    confirmShopTarget: () => confirmation.promise,
    accountLabel: (a) => a.stuid, crypto: { randomUUID: () => `new-${++seq}` },
    renderShopPlans() {}, changeConfigItem: async (action, id, plan) => c.config.shop_exchange.plans.push(plan),
    api: async url => url === "/api/shop/device-fp" ? { device_fp: "fake-fp" }
      : { goods_id: "gift", type: 0, sale_start_timestamp: Math.floor(Date.now() / 1000) + 600 },
  });
  c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }];
  const a = c.addShopPlan({ goods_id: "gift" }), b = c.addShopPlan({ goods_id: "gift" });
  await tick();
  confirmation.resolve(true);
  await Promise.all([a, b]);
  assert.equal(c.config.shop_exchange.plans.length, 1);
});

await check("两个商品入口默认选中浏览账号，确认前重排账号仍保留原身份", async () => {
  for (const name of ["chooseShopExchangeAccount", "chooseShopPlanAccount"]) {
    let html = "", confirm;
    const events = new Map();
    const select = { value: "a", focus() {} };
    const overlay = {
      set innerHTML(value) { html = value; },
      querySelector: (selector) => selector === "select" ? select : {
        addEventListener(_event, callback) { confirm = callback; },
      },
      querySelectorAll: () => [],
      setAttribute() {}, showModal() {}, remove() {},
      addEventListener(event, callback) { events.set(event, callback); },
      close() { events.get("close")(); },
    };
    const c = context(["shopAccounts", "shopPlanAccountIndex", name, "chooseShopAccount", "chooseShopOption"], {
      shopAccount: accountA,
      accountLabel: (a) => a.stuid, escapeHtml: String, escapeAttr: String,
      document: { createElement: () => overlay, body: { append() {} } },
    });
    c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }, { account_id: "b", stuid: "202", cookie: "masked" }];
    const choosing = c[name]({ goods_name: "gift" });
    c.config.accounts.reverse();
    confirm();
    assert.match(html, /option value="a" selected/);
    const selected = await choosing;
    assert.equal(selected.account_id, "a");
    assert.equal(selected.account_uid, "101");
  }
});

await check("商品直兑在选择框等待期间重排账号，仍用原账号获取角色并执行", async () => {
  const choice = deferred(), requests = [], exchanged = [];
  const c = context(["exchangeGoodNow", "buildShopPlan", "shopPlanAccountIndex", "chooseShopRole"], {
    isShopGoodSoldOut: () => false, canShopGoodExchangeNow: () => true,
    chooseShopExchangeAccount: () => choice.promise,
    crypto: { randomUUID: () => "direct-plan" },
    shopRequestInFlight: false, shopExchangeNowGoodsId: "", renderShopGoods() {},
    exchangePlanNow: async (plan) => exchanged.push(plan),
    api: async (url) => {
      requests.push(url);
      if (url === "/api/shop/device-fp") return { device_fp: "fake-fp" };
      if (url.startsWith("/api/shop/good-detail?")) return { goods_id: "gift", type: 2, game_biz: "fake-game" };
      return { roles: [{ uid: "correct-role", region: "fake-server" }] };
    },
  });
  c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }, { account_id: "b", stuid: "202", cookie: "masked" }];
  const exchanging = c.exchangeGoodNow({ goods_id: "gift" });
  c.config.accounts.reverse();
  choice.resolve(accountA);
  await exchanging;
  assert.equal(exchanged[0].account_uid, "101");
  assert.equal(exchanged[0].account_index, 1);
  assert.equal(exchanged[0].uid, "correct-role");
  assert.ok(requests.includes("/api/shop/account-meta?account_uid=101&account_id=a&section=roles&game_biz=fake-game"));
  assert.equal(c.shopRequestInFlight, false);
});

await check("地址列表不含旧地址时，后续重绘仍保留已失效的选中值", async () => {
  const select = { isConnected: true };
  const c = context(["shopPlanAccountIndex", "refreshShopPlanAddresses", "shopPlanAddressSelectHtml", "buildAddressOptions"], {
    api: async () => ({ addresses: [{ id: "other", name: "new" }] }),
    escapeAttr: String, escapeHtml: String, document: { querySelector: () => select },
    shopPlanAddressCache: new Map(),
  });
  c.config.accounts = [{ stuid: "101", cookie: "masked" }];
  const plan = { plan_id: "stable", account_uid: "101", address_id: "saved-address", type: 1 };
  c.config.shop_exchange.plans = [plan];
  await c.refreshShopPlanAddresses(0);
  assert.match(c.shopPlanAddressSelectHtml(plan), /value="saved-address" selected/);
  assert.equal(plan.address_id, "saved-address");
});

await check("地址接口报错不清空缓存或当前地址，错误返回前的重排也不会覆盖其他计划", async () => {
  for (const reorder of [false, true]) {
    const response = deferred();
    const selects = [{ isConnected: true }, { isConnected: true }];
    const c = context(["shopPlanAccountIndex", "refreshShopPlanAddresses", "buildAddressOptions"], {
      api: () => response.promise, escapeAttr: String, escapeHtml: String,
      document: { querySelector: (selector) => selects[Number(selector.match(/data-shop-plan="(\d+)"/)[1])] },
      shopPlanAddressCache: new Map([["101", [{ id: "saved-address" }]]]),
    });
    c.config.accounts = [{ stuid: "101", cookie: "masked" }];
    c.config.shop_exchange.plans = [
      { plan_id: "stable", account_uid: "101", address_id: "saved-address", type: 1 },
      { plan_id: "other", account_uid: "101", address_id: "other-address", type: 1 },
    ];
    const pending = c.refreshShopPlanAddresses(0);
    if (reorder) {
      c.config.shop_exchange.plans.reverse();
      selects[0].innerHTML = "other-plan";
    }
    response.resolve({ addresses_error: "fake temporary error" });
    await pending;
    assert.equal(c.shopPlanAddressCache.get("101")[0].id, "saved-address");
    if (reorder) assert.equal(selects[0].innerHTML, "other-plan");
    assert.equal(c.config.shop_exchange.plans[reorder ? 1 : 0].address_id, "saved-address");
  }
});

await check("草稿登录按唯一草稿 ID 回填，删除、重排或缺失身份时不会填错卡片", () => {
  for (const action of ["reorder", "delete", "missing", "duplicate"]) {
    const c = context(["applyDraftLogin", "loginAccountIndex"], {
      activeLoginIndex: 1, editingAccountIndex: null, renderAccounts() {},
      document: { querySelector() {} },
    });
    const target = { _draft: true, _draft_id: "target", stuid: "", cookie: "" };
    const other = { _draft: true, _draft_id: "other", stuid: "", cookie: "" };
    c.config.accounts = [other, target];
    const login = { account_index: 1, draft_id: "target", login_ticket: "fake-ticket", account_data: { stuid: "303", cookie: "__MYQ_MASKED__" } };
    if (action === "reorder") c.config.accounts.reverse();
    if (action === "delete") c.config.accounts = [other];
    if (action === "missing") delete login.draft_id;
    if (action === "duplicate") other._draft_id = "target";
    c.applyDraftLogin(login);
    assert.equal(other.stuid, "");
    assert.equal(target.stuid, action === "reorder" ? "303" : "");
    if (action === "reorder") assert.equal(c.editingAccountIndex, 0);
  }
});

await check("打开小号登录面板不会重放大号上一次的登录成功状态", async () => {
  const toasts = [];
  const node = { textContent: "", disabled: false, querySelector: () => null };
  const c = context(["showLoginMethods", "refreshStatus"], {
    config: { accounts: [{ name: "大号" }, { name: "小号" }] },
    lastLoginStatus: "success",
    activeLoginIndex: null,
    localLoginPanel: null,
    configEditVersion: 0,
    hasPendingConfigEdits: () => false,
    api: async () => ({
      scheduler: {}, exchange_scheduler: {}, logs: [],
      login: { running: false, status: "success", account_index: 0, message: "账号 大号 登录成功" },
    }),
    collectConfig() {}, clearLoginCountdown() {},
    renderLoginSlot() {}, updateLogs() {},
    showToast: (message) => toasts.push(message),
    loadConfig: async () => {},
    formatTime: () => "", latestResultText: () => "",
    document: { querySelectorAll: () => [] },
    $: () => node,
  });

  await c.showLoginMethods(1);
  await c.refreshStatus();

  assert.equal(c.localLoginPanel.account_index, 1);
  assert.deepEqual(toasts, []);
  assert.equal(c.lastLoginStatus, "success");
});

await check("小号扫码请求完成前的状态轮询忽略大号旧成功，随后处理小号新结果", async () => {
  const startRequest = deferred();
  const toasts = [];
  const node = { textContent: "", disabled: false, querySelector: () => null };
  let statusCount = 0;
  const c = context(["startLogin", "refreshStatus", "stripClientAccount"], {
    config: { accounts: [{ name: "大号" }, { name: "小号" }] },
    lastLoginStatus: "success",
    activeLoginIndex: null,
    localLoginPanel: { account_index: 1, mode: "methods" },
    configEditVersion: 0,
    hasPendingConfigEdits: () => false,
    api: async (url) => {
      if (url === "/api/login/start") return startRequest.promise;
      statusCount += 1;
      const isOld = statusCount === 1;
      return {
        scheduler: {}, exchange_scheduler: {}, logs: [],
        login: {
          running: false, status: "success", account_index: isOld ? 0 : 1,
          message: isOld ? "账号 大号 登录成功" : "账号 小号 登录成功",
        },
      };
    },
    collectConfig() {}, clearLoginCountdown() {},
    renderLoginSlot() {}, updateLogs() {},
    showToast: (message) => toasts.push(message),
    loadConfig: async () => {},
    formatTime: () => "", latestResultText: () => "",
    document: { querySelectorAll: () => [] },
    $: () => node,
  });

  const starting = c.startLogin(1);
  await tick();
  await c.refreshStatus();
  assert.deepEqual(toasts, []);
  assert.equal(c.lastLoginStatus, "success");

  startRequest.resolve({ ok: true });
  await starting;
  assert.deepEqual(toasts, ["登录流程已启动", "账号 小号 登录成功"]);
});

await check("草稿身份随表单采集保留，仅登录请求携带，保存配置时移除", () => {
  let seq = 0;
  const c = context(["emptyAccount", "emptyAccountCloudGames", "stripClientAccount", "serverConfig", "collectConfig", "collectChipSelection"], {
    crypto: { randomUUID: () => `draft-${++seq}` },
    renderScheduleSummary() {}, collectShopExchange: () => ({ plans: [] }),
    collectPushChannel() {}, cleanPushChannel() {}, shouldSavePushChannel() {}, collectCaptchaChannel() {},
    collectAccountCloudGames: () => ({}), collectAccountTasks: () => null,
  });
  const first = c.emptyAccount("A"), second = c.emptyAccount("B");
  assert.ok(first._draft_id);
  assert.notEqual(first._draft_id, second._draft_id);
  c.config.accounts = [first];
  c.document.querySelectorAll = (selector) => selector === ".account-row" ? [{
    dataset: { draft: "1", draftId: first._draft_id },
    querySelector: () => null,
    querySelectorAll: () => [{ dataset: { field: "account_id" }, value: first.account_id }],
  }] : [];
  c.collectConfig();
  assert.equal(c.config.accounts[0]._draft_id, first._draft_id);
  assert.equal(c.stripClientAccount(c.config.accounts[0])._draft_id, first._draft_id);
  assert.equal(c.serverConfig().accounts[0]._draft_id, undefined);
  assert.equal(c.serverConfig().accounts[0].account_id, first.account_id);
});

await check("账号任务保存保留隐藏规则与稀疏继承，实际取消勾选仍可清空", () => {
  const previous = {
    games: { black_list: { genshin: ["blocked-role"] } },
    bbs: { forums: [2] },
  };
  const game = { checked: true, disabled: false, dataset: { accountGame: "genshin" } };
  const feature = { checked: true, dataset: { accountFeature: "game_checkin" } };
  const checkin = { checked: true, dataset: {} };
  const row = {
    querySelector: selector => selector === "[data-account-tasks-enabled]" ? { checked: true } : checkin,
    querySelectorAll: selector => ({
      "[data-account-feature]": [feature], "[data-account-game]": [game],
      "[data-account-cloud-game]": [],
    })[selector] || [],
  };
  const c = context(["collectAccountTasks", "collectChipSelection"]);
  c.config.games = { enabled: ["genshin"] };
  assert.deepEqual(clone(c.collectAccountTasks(row, previous)), previous);
  game.checked = false;
  game.dataset.edited = "1";
  const edited = c.collectAccountTasks(row, previous);
  assert.deepEqual(clone(edited.games.enabled), []);
  assert.deepEqual(clone(edited.games.black_list), previous.games.black_list);
  assert.deepEqual(clone(edited.bbs), previous.bbs);
  assert.equal(edited.features, undefined);
  assert.equal(previous.games.enabled, undefined);
});

await check("计划保存保留秒精度，编辑为另一个日期后仍精确到秒", () => {
  const original = 1893456047;
  const field = { dataset: { shopPlanField: "exchange_at" }, value: "" };
  const row = { dataset: { shopPlan: "0" }, querySelectorAll: () => [field] };
  const c = context(["timestampToLocalInput", "localInputToTimestamp", "collectShopExchange"], {
    $: () => null, shopPlanAccountIndex: () => 0,
    document: { querySelectorAll: () => [row] },
  });
  c.config.shop_exchange.plans = [{ goods_id: "gift", exchange_at: original }];
  field.value = c.timestampToLocalInput(original);
  assert.match(field.value, /:47$/);
  assert.equal(c.collectShopExchange().plans[0].exchange_at, original);
  field.value = c.timestampToLocalInput(original + 86403);
  assert.equal(c.collectShopExchange().plans[0].exchange_at, original + 86403);
  assert.equal(c.localInputToTimestamp("2030-01-01T08:00"), 1893456000);
});

await check("多角色必须按用户选择，取消角色选择会终止直兑", async () => {
  const roles = [{ uid: "a", region: "server-a" }, { uid: "b", region: "server-b" }];
  let choice = "1";
  const c = context(["chooseShopRole"], { chooseShopOption: async () => choice });
  assert.equal((await c.chooseShopRole(roles, "gift")).uid, "b");
  choice = null;
  assert.equal(await c.chooseShopRole(roles, "gift"), null);

  let exchanges = 0;
  const direct = context(["exchangeGoodNow"], {
    isShopGoodSoldOut: () => false, canShopGoodExchangeNow: () => true,
    chooseShopExchangeAccount: async () => "101", shopPlanAccountIndex: () => 0,
    renderShopGoods() {}, buildShopPlan: async () => null,
    exchangePlanNow: async () => { exchanges += 1; },
  });
  await direct.exchangeGoodNow({ goods_id: "gift" });
  assert.equal(exchanges, 0);
  assert.equal(direct.shopRequestInFlight, false);
});

await check("账号从跟随全局切换到独立配置后，任务开关恢复可操作", () => {
  const master = { checked: false, dataset: {} };
  const feature = { checked: true, disabled: false, dataset: { accountFeature: "game_checkin" } };
  const game = { disabled: false, dataset: { accountGame: "genshin" } };
  const cloud = { disabled: false, dataset: { accountCloudGame: "genshin" } };
  const checkin = { disabled: false, dataset: {} };
  const panel = {
    dataset: { accountTasksPanel: "0" },
    classList: { toggle() {} },
    querySelector: selector => {
      if (selector === "[data-account-tasks-enabled]") return master;
      if (selector === ".account-subhead small") return {};
      if (selector === "[data-account-bbs-checkin]") return checkin;
      return feature;
    },
    querySelectorAll: selector => {
      if (selector === "[data-account-feature]") return [feature];
      if (selector === "[data-account-game]") return [game];
      if (selector.startsWith("[data-account-cloud-game]")) return [cloud];
      if (selector === "[data-account-bbs-checkin]") return [checkin];
      return [feature, game, cloud, checkin];
    },
  };
  const c = context(["updateAccountTaskInputs", "accountEffectiveTasks", "collectChipSelection"], {
    $: () => ({ checked: true }),
    document: { querySelectorAll: selector => selector === "[data-account-tasks-panel]" ? [panel] : [] },
  });
  c.updateAccountTaskInputs();
  assert.equal(feature.disabled, true);
  master.checked = true;
  c.updateAccountTaskInputs();
  for (const input of [feature, game, cloud, checkin]) assert.equal(input.disabled, false);
});

await check("保存队列使用上次确认版本，冲突后保留修改且停止后续写入", async () => {
  const requests = [];
  const c = context(queueFunctions, { api: async (_url, options) => {
    const body = JSON.parse(options.body);
    requests.push(body);
    if (requests.length === 3) {
      const error = new Error("配置冲突");
      error.code = "config_conflict";
      throw error;
    }
    return { config: { _revision: `v${requests.length + 1}` } };
  } });
  c.config._revision = "v1";
  const first = c.autoSaveConfig();
  const second = c.autoSaveConfig();
  await Promise.all([first, second]);
  assert.equal(requests[0]._revision, "v1");
  assert.equal(requests[1]._revision, "v2");
  await assert.rejects(c.autoSaveConfig(), /冲突/);
  assert.equal(c.configConflict, true);
  assert.equal(c.hasPendingConfigEdits(), true);
  await assert.rejects(c.autoSaveConfig(), /冲突/);
  assert.equal(requests.length, 3);
});

await check("本地账号 ID 隔离相同 UID 的删除重建，并定位重排后的登录卡片", async () => {
  const c = context(["shopPlanAccountIndex", "loginAccountIndex"], {
    activeLoginIndex: 0,
    config: { accounts: [
      { account_id: "other", stuid: "202", cookie: "fake" },
      { account_id: "new-instance", stuid: "101", cookie: "fake" },
    ] },
  });
  assert.equal(c.shopPlanAccountIndex({ account_id: "old-instance", account_uid: "101" }), -1);
  assert.equal(c.shopPlanAccountIndex({ account_id: "new-instance", account_uid: "101" }), 1);
  assert.equal(c.loginAccountIndex({ account_id: "new-instance", account_index: 0 }), 1);
  assert.equal(c.loginAccountIndex({ account_id: "old-instance", account_index: 1 }), -1);
});

await check("实物商品必须选择地址，取消与地址查询失败都终止构造", async () => {
  const c = context(["buildShopPlan", "shopPlanAccountIndex"], {
    crypto: { randomUUID: () => "physical-plan" },
    chooseShopOption: async () => null,
    api: async url => url === "/api/shop/device-fp" ? { device_fp: "fp" } :
      url.startsWith("/api/shop/account-meta") ? { addresses: [{ id: "address-2", name: "test", phone: "12345678901", address: "test address" }] } :
      { goods_id: "gift", goods_name: "physical", type: 1 },
  });
  c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }];
  assert.equal(await c.buildShopPlan({ goods_id: "gift" }, accountA), null);
  c.chooseShopOption = async () => "address-2";
  assert.equal((await c.buildShopPlan({ goods_id: "gift" }, accountA)).address_id, "address-2");
  const api = c.api;
  c.api = async url => url.startsWith("/api/shop/account-meta") ? { addresses_error: "地址查询失败" } : api(url);
  await assert.rejects(c.buildShopPlan({ goods_id: "gift" }, accountA), /地址查询失败/);
});

await check("快速 A→B→A 只接受最后一次 A 的余额，连点刷新合并且计划绑定保持原样", async () => {
  const requests = [];
  const c = context(["selectShopAccount", "refreshShopBalance", "readShopBalance", "shopLoginError",
    "shopPlanAccountIndex", "shopBalanceDelta"], {
    renderShopAccount() {}, renderShopPlansMetric() {},
    api(url) {
      const request = deferred();
      requests.push({ url, ...request });
      return request.promise;
    },
  });
  const accountB = { account_id: "b", account_uid: "202" };
  c.config.accounts = [
    { account_id: "a", stuid: "101", cookie: "masked" },
    { account_id: "b", stuid: "202", cookie: "masked" },
  ];
  c.config.shop_exchange.plans = [{ plan_id: "p", ...accountB, address_id: "b-address" }];
  c.selectShopAccount(accountA);
  await c.refreshShopBalance();
  c.selectShopAccount(accountB);
  c.selectShopAccount(accountA);
  assert.equal(requests.length, 3);
  assert.match(requests[0].url, /account_uid=101&account_id=a&section=points$/);
  assert.match(requests[1].url, /account_uid=202&account_id=b&section=points$/);
  requests[2].resolve({ balance: 14000 });
  requests[1].resolve({ balance: 8520 });
  requests[0].resolve({ balance: 15680 });
  await tick();
  assert.equal(c.shopBalanceState.balance, 14000);
  assert.equal(c.shopBalanceDelta(accountA, { price: 14000 }), 0);
  assert.equal(c.shopBalanceDelta(accountA, { price: 0, price_known: false }), null);
  assert.equal(c.shopBalanceDelta(accountB, { price: 14000 }), null);
  assert.deepEqual(c.config.shop_exchange.plans, [{ plan_id: "p", ...accountB, address_id: "b-address" }]);
  c.flushTimers();
  assert.equal(c.shopBalanceState.status, "stale");
  assert.equal(c.shopBalanceDelta(accountA, { price: 14000 }), null);
});

await check("余额为零、余额字段缺失、请求失败和登录失效分别呈现", async () => {
  let response;
  const c = context(["readShopBalance", "shopLoginError"], { api: async () => {
    if (response instanceof Error) throw response;
    return response;
  } });
  for (const [data, expected] of [
    [{ balance: 0 }, "ready"], [{ balance: null }, "unknown"],
    [new Error("timeout"), "error"], [{ points_error: "米游社登录失效" }, "login"],
  ]) {
    response = data;
    assert.equal((await c.readShopBalance(accountA)).status, expected);
  }
});

await check("余额查询给服务器留出响应时间，临时连接错误只重试一次，共用超时", async () => {
  const signals = [];
  let timeoutMs;
  const signal = { aborted: false };
  let replies = [];
  const c = context(["readShopBalance", "shopLoginError"], {
    AbortSignal: { timeout(ms) { timeoutMs = ms; return signal; } },
    async api(_url, options) {
      signals.push(options.signal);
      const response = replies.shift();
      if (response instanceof Error) throw response;
      return response;
    },
  });
  replies = [{ points_error: "断线", points_retryable: true }, { balance: 0 }];
  assert.equal((await c.readShopBalance(accountA)).balance, 0);
  assert.ok(timeoutMs > 25_000);
  assert.deepEqual(signals, [signal, signal]);
  replies = [new TypeError("Failed to fetch"), { points_error: "断线", points_retryable: true }, { balance: 1 }];
  assert.equal((await c.readShopBalance(accountA)).status, "error");
  assert.equal(replies.length, 1);
  replies = [{ points_error: "登录失效", points_retryable: true }, { balance: 1 }];
  assert.equal((await c.readShopBalance(accountA)).status, "login");
  assert.equal(replies.length, 1);
  signal.aborted = true;
  replies = [new DOMException("signal timed out", "TimeoutError"), { balance: 1 }];
  assert.equal((await c.readShopBalance(accountA)).status, "timeout");
  assert.equal(replies.length, 1);
});

await check("刷新失败只显示同一账号上次余额，不能据此计算差额", async () => {
  const accountB = { account_id: "b", account_uid: "202" };
  let reply = { status: "ready", balance: 15680, checkedAt: Date.now() };
  const c = context(["refreshShopBalance", "shopBalanceDelta", "shopPlanAccountIndex"], {
    renderShopAccount() {},
    readShopBalance: async () => ({ ...reply }),
  });
  c.config.accounts = [
    { account_id: "a", stuid: "101", cookie: "masked" },
    { account_id: "b", stuid: "202", cookie: "masked" },
  ];
  c.shopAccount = accountA;
  await c.refreshShopBalance();
  reply = { status: "error" };
  await c.refreshShopBalance();
  assert.equal(c.shopBalanceState.lastKnown.balance, 15680);
  assert.equal(c.shopBalanceDelta(accountA, { price: 5000 }), null);
  c.shopAccount = accountB;
  await c.refreshShopBalance();
  assert.equal(c.shopBalanceState.lastKnown, undefined);
});

await check("单可用账号自动选中，退出或更换身份后清空选择", () => {
  let queries = 0;
  const c = context(["syncShopAccount", "shopAccounts", "shopPlanAccountIndex", "selectShopAccount"], {
    shopAccountAutoSelect: true, renderShopAccount() {}, renderShopPlansMetric() {},
    refreshShopBalance() { queries += 1; },
  });
  c.syncShopAccount();
  assert.equal(c.shopAccount, null);
  assert.equal(queries, 0);
  c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }];
  c.syncShopAccount();
  assert.equal(c.shopAccount.account_id, "a");
  assert.equal(queries, 1);
  c.config.accounts = [{ account_id: "b", stuid: "202", cookie: "masked" }];
  c.syncShopAccount();
  assert.equal(c.shopAccount, null);
  assert.equal(c.shopBalanceState, null);
  assert.equal(queries, 1);
});

await check("已保存计划确认与直兑使用计划账号，成功后不覆盖浏览账号余额", async () => {
  const response = deferred();
  const accountB = { account_id: "b", account_uid: "202" };
  const balanceB = { status: "ready", balance: 8520 };
  const c = context(["exchangePlanNow", "shopPlanAccountIndex"], {
    shopAccount: accountA, shopBalanceState: { status: "ready", balance: 15680 },
    api: (_url, options) => {
      assert.equal(JSON.parse(options.body).plan.account_id, "a");
      return response.promise;
    },
    loadShopGoods: async () => {}, refreshStatus: async () => {},
    refreshShopBalance() { throw new Error("不能刷新浏览中的 B"); },
  });
  c.config.accounts = [
    { account_id: "a", stuid: "101", cookie: "masked" },
    { account_id: "b", stuid: "202", cookie: "masked" },
  ];
  const exchanging = c.exchangePlanNow({ ...accountA, goods_id: "gift" });
  await tick();
  c.shopAccount = accountB;
  c.shopBalanceState = balanceB;
  response.resolve({ result: { ok: true } });
  await exchanging;
  assert.equal(c.shopBalanceState, balanceB);
});

await check("余额不足停止直兑，余额未知须确认，库存未知时详情复查阻止提交", async () => {
  const plan = { ...accountA, goods_id: "gift", goods_name: "礼物", type: 0, price: 14000 };
  let balance = { status: "ready", balance: 8520 };
  let summary = "";
  const c = context(["confirmShopTarget", "shopBalanceEstimate", "shopBalanceDelta", "shopPlanAccountIndex",
    "canShopGoodExchangeNow", "isShopGoodSoldOut"], {
    readShopBalance: async () => balance,
    chooseShopOption: async (_title, description) => { summary = description; return "confirm"; },
    readShopDetail: async () => ({
      ...plan, type_known: true, price_known: true, stock_status: "unknown", display_status: "online",
    }),
  });
  c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked", name: "账号 A" }];
  await assert.rejects(c.confirmShopTarget(plan, "立即兑换", plan.price), /还差 5,480 米游币/);
  assert.equal(summary, "");
  balance = { status: "unknown" };
  await assert.rejects(c.confirmShopTarget(plan, "立即兑换", plan.price), /售罄或未开放兑换/);
  assert.match(summary, /执行账号 账号 A/);
  assert.match(summary, /可用余额待确认/);
});

await check("开售和补货分开显示，排序与默认时间一致，场次变化或过期会阻止保存", async () => {
  const now = Math.floor(Date.now() / 1000);
  const opening = now + 60, restock = now + 600;
  const plan = { ...accountA, goods_id: "gift", goods_name: "礼物", type: 0, price: 100,
    exchange_at: opening, offered_exchange_at: opening, enable: true };
  const upcoming = { ...plan, type_known: true, price_known: true, stock_status: "limited",
    sale_start_timestamp: opening, sale_start_time: "08:00", next_exchange_timestamp: restock,
    next_exchange_time: "09:00", display_status: "scheduled" };
  let latest = upcoming;
  const c = context(["nextShopStart", "shopGoodInfo", "confirmShopTarget", "shopPlanAccountIndex",
    "canShopGoodAddPlan", "canShopGoodExchangeNow", "isShopGoodSoldOut", "shopPlanStatus"], {
    readShopBalance: async () => ({ status: "unknown" }),
    chooseShopOption: async () => "confirm",
    readShopDetail: async () => latest,
    timestampToBeijingText: String, timestampToIso: String, formatTime: String,
  });
  c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }];
  assert.deepEqual(Array.from(c.shopGoodInfo(upcoming)).slice(1, 3), ["开售 08:00", "补货 09:00"]);
  assert.equal(c.nextShopStart(upcoming, now), opening);
  assert.equal(c.nextShopStart({ ...upcoming, sold_out: true }, now), restock);
  assert.equal(await c.confirmShopTarget(plan, "加入计划"), true);
  latest = { ...upcoming, sale_start_timestamp: 0, next_exchange_timestamp: 0 };
  await assert.rejects(c.confirmShopTarget(plan, "加入计划"), /场次已变化/);
  latest = { ...upcoming, sale_start_timestamp: now - 1 };
  await assert.rejects(c.confirmShopTarget(plan, "加入计划"), /过期/);
  latest = { ...upcoming, display_status: "online", active_exchange_timestamp: 0 };
  await assert.rejects(c.confirmShopTarget({ ...plan, active_exchange_timestamp: now - 60 }, "立即兑换"), /场次已变化/);
  assert.match(c.shopPlanStatus({ ...plan, exchange_at: now - 1 }), /已过期/);
  c.config.shop_exchange.enable = false;
  assert.match(c.shopPlanStatus(plan), /调度已关闭/);
});

await check("直兑重复确认绑定服务端上一笔操作编号，取消不再提交", async () => {
  for (const decision of [null, "repeat"]) {
    const payloads = [];
    const c = context(["exchangePlanNow", "shopPlanAccountIndex"], {
      formatTime: String,
      chooseShopOption: async (_title, description) => {
        assert.match(description, /上次成功/);
        return decision;
      },
      refreshStatus: async () => {},
      api: async (_path, options) => {
        payloads.push(JSON.parse(options.body));
        if (payloads.length === 1) {
          throw Object.assign(new Error("请再次确认"), {
            code: "shop_repeat_confirmation", data: { previous: { operation_id: "first", goods_name: "礼物", started_at: "08:00" } },
          });
        }
        return { result: { ok: false } };
      },
    });
    c.config.accounts = [{ account_id: "a", stuid: "101", cookie: "masked" }];
    await c.exchangePlanNow({ ...accountA, goods_id: "gift", active_exchange_timestamp: 0 });
    assert.equal(payloads.length, decision ? 2 : 1);
    if (decision) assert.equal(payloads[1].repeat_operation_id, "first");
  }
});

await check("社区单独失败也能只读核对，核对结果安全显示", async () => {
  const node = { dataset: {}, innerHTML: "", querySelectorAll: () => [] };
  const requests = [];
  const page = context(["renderRunHistory", "runStatusLabel", "escapeHtml", "escapeAttr", "reviewCheckin"], {
    $: () => node, formatTime: value => value, gameOptions: [], refreshStatus: async () => {},
    api: async (path, options) => requests.push([path, JSON.parse(options.body)]),
  });
  const account = { name: "A", account_id: "a", tasks: { bbs: "failed" }, status: "failed", can_review: true };
  const runs = [{ run_id: "r", status: "failed", source: "manual", accounts: [account] }];
  page.renderRunHistory(runs, "");
  assert.match(node.innerHTML, /data-review-account="a"/);
  assert.doesNotMatch(node.innerHTML, /data-retry-account/);
  await page.reviewCheckin({ dataset: { reviewAccount: "a" }, closest: () => ({ dataset: { runId: "r" } }) });
  assert.deepEqual(requests, [["/api/runs/review", { run_id: "r", account_id: "a" }]]);
  account.review = { checked_at: "today", results: ["<img>"] };
  page.renderRunHistory(runs, "");
  assert.match(node.innerHTML, /&lt;img&gt;/);
});

await check("历史渲染转义账号名称并在无变化轮询时保留节点", () => {
  const node = { dataset: {}, innerHTML: "", querySelectorAll: () => [] };
  const c = context(["renderRunHistory", "runStatusLabel", "escapeHtml", "escapeAttr"], {
    $: () => node, formatTime: value => value, gameOptions: [],
  });
  const runs = [{ run_id: "r", status: "partial", source: "manual", started_at: "2026-12-13", accounts: [
    { name: '<img src=x onerror="bad()">', status: "failed", tasks: { game: "failed" } },
  ] }];
  c.renderRunHistory(runs, "");
  assert.ok(node.innerHTML.includes("&lt;img"));
  assert.ok(!node.innerHTML.includes("<img"));
  node.innerHTML = "preserve-open-detail";
  c.renderRunHistory(runs, "");
  assert.equal(node.innerHTML, "preserve-open-detail");
});

console.log(`\n${passed} 项数据完整性前端检查通过`);
