const assert = require("node:assert/strict");
const { execFileSync, spawn } = require("node:child_process");
const fs = require("node:fs/promises");
const { existsSync } = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { setTimeout: wait } = require("node:timers/promises");

const repo = path.resolve(__dirname, "..");
const venvPython = path.join(repo, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const python = process.env.MYQ_PYTHON || (existsSync(venvPython) ? venvPython : "python");
const browserPath = process.env.MYQ_BROWSER_PATH || (process.platform === "win32"
  ? path.join(process.env.ProgramFiles || "C:/Program Files", "Google/Chrome/Application/chrome.exe")
  : "google-chrome");
const config = JSON.parse(execFileSync(python, ["-c",
  "import json; from miyouqian.core.config import DEFAULT_CONFIG; print(json.dumps(DEFAULT_CONFIG))"
], { cwd: repo, encoding: "utf8" }));
config._revision = "mock-revision";
config.accounts = [
  {name:"甲账号", stuid:"101", cookie:"fake-a", account_id:"account-a"},
  {name:"较长的账号名称测试用", stuid:"202", cookie:"fake-b", account_id:"account-b"},
];
const start = Math.floor(Date.now() / 1000) + 600;
const goods = [
  { goods_id:"large", goods_name:"测试礼盒长名称".repeat(10), price:14000, next_exchange_timestamp:start + 600, next_stock:"50" },
  { goods_id:"small", goods_name:"测试小礼盒", price:5000, next_exchange_timestamp:start, next_stock:"15" },
  { goods_id:"unknown", goods_name:"测试待定商品", price:0, price_known:false, next_stock:"未知" },
].map(good => ({ sold_out:true, stock_status:"sold_out", display_status:"sold_out_with_next",
  type:0, type_known:true, price_known:true, exchange_timestamp:start, ...good }));
config.shop_exchange.plans = [{
  plan_id:"plan-a", plan_version:"version-a", account_uid:"101", account_id:"account-a",
  goods_id:"large", goods_name:goods[0].goods_name, type:1, address_id:"address-a",
  device_fp:"fake-fp", price:14000, exchange_at:start, enable:true,
}, {
  plan_id:"legacy", account_index:0, goods_id:"legacy-good", goods_name:"旧计划", enable:false,
}];
let failGoods = false, failBalance = false, changePrice = false, writes = 0;
let nextBalanceDelay = 0, temporaryBalanceFailures = 0, balanceReads = 0;
let savedPlan, repeatRequest;
let releaseExchange;
let exchangePlan;
const status = { scheduler:{}, exchange_records:[
  { operation_id:"pending-a", goods_name:"待核对商品", account_name:"甲账号", status:"pending_review" },
  { operation_id:"sync-a", goods_name:"待同步商品", account_name:"甲账号", status:"success", plan_sync_pending:true },
] };
const server = http.createServer(async (request, response) => {
  const url = new URL(request.url, "http://localhost");
  const json = (value, code = 200) => {
    response.writeHead(code, {"Content-Type":"application/json"});
    response.end(JSON.stringify(value));
  };
  if (request.method !== "GET") {
    writes++;
    if (url.pathname === "/api/config/item") {
      let text = "";
      for await (const chunk of request) text += chunk;
      const body = JSON.parse(text);
      if (body.action !== "add_plan") return json({ error: "fixture refused write" }, 400);
      savedPlan = body.plan;
      config.shop_exchange.plans.push(savedPlan);
      return json({ _revision: config._revision, shop_exchange: config.shop_exchange });
    }
    if (url.pathname === "/api/shop/exchange") {
      let body = "";
      for await (const chunk of request) body += chunk;
      const payload = JSON.parse(body);
      if (!payload.repeat_operation_id) return json({ code: "shop_repeat_confirmation", error: "本场次待核对",
        previous: { operation_id: "previous-success", goods_name: "测试现货", started_at: "2026-12-14T08:00:00+08:00" } }, 409);
      repeatRequest = payload;
      exchangePlan = payload.plan;
      await new Promise(resolve => { releaseExchange = resolve; });
      status.exchange_records.push({ operation_id:"timeout", goods_name:"测试现货", account_name:"乙账号", status:"pending_review" });
      return json({result:{ok:false, uncertain:true, message:"回执不明"}});
    }
    return json({error:"fixture refused write"}, 400);
  }
  const accountA = url.searchParams.get("account_uid") === "101";
  switch (url.pathname) {
    case "/api/auth/status": return json({authenticated:true, need_auth:false});
    case "/api/config": return json(config);
    case "/api/status": return json(status);
    case "/api/shop/goods": return failGoods ? json({ error:"mock goods failure" }, 503) : json({goods});
    case "/api/shop/good-detail": {
      const good = goods.find(item => item.goods_id === url.searchParams.get("goods_id"));
      return json({ ...good, price: changePrice ? good.price + 1 : good.price });
    }
    case "/api/shop/device-fp": return json({device_fp:"fake-device"});
    case "/api/shop/account-meta":
      if (url.searchParams.get("section") === "addresses") {
        return json({addresses:[{id: accountA ? "address-a" : "address-b", name:"测试收件人", address:"虚构地址"}]});
      }
      if (url.searchParams.get("section") === "roles") {
        return json({roles:[{uid:"role-one", region:"server", nickname:"角色一"},
          {uid:"role-two", region:"server", nickname:"角色二"}]});
      }
      balanceReads++;
      if (nextBalanceDelay) {
        const delay = nextBalanceDelay;
        nextBalanceDelay = 0;
        await wait(delay);
      }
      if (temporaryBalanceFailures > 0) {
        temporaryBalanceFailures--;
        return json({points_error:"mock connection reset", points_retryable:true});
      }
      return failBalance ? json({points_error:"mock balance failure"}) : json({balance:accountA ? 15680 : 8520});
  }
  const filename = {"/":"index.html", "/app.js":"app.js", "/app.css":"app.css"}[url.pathname];
  if (!filename) return response.writeHead(404).end();
  const contentType = {"index.html":"text/html", "app.js":"text/javascript", "app.css":"text/css"}[filename];
  response.writeHead(200, {"Content-Type":`${contentType}; charset=utf-8`});
  response.end(await fs.readFile(path.join(repo, "miyouqian/webui", filename)));
});

async function until(check, label, milliseconds = 10_000) {
  const deadline = Date.now() + milliseconds;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await wait(100);
  }
  throw Error(label);
}

(async () => {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const tempDir = path.resolve(os.tmpdir());
  const profile = path.resolve(await fs.mkdtemp(path.join(tempDir, "myq-browser-")));
  const browser = spawn(browserPath,
    ["--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "about:blank"],
    {windowsHide:true, stdio:"ignore"});
  let browserError;
  browser.on("error", error => { browserError = error; });
  let socket;
  try {
    const info = await until(() => {
      if (browserError) throw browserError;
      return fs.readFile(path.join(profile, "DevToolsActivePort"), "utf8").catch(() => null);
    }, "Chrome startup");
    const [page] = await (await fetch(`http://127.0.0.1:${info.trim().split(/\s+/)[0]}/json/list`)).json();
    socket = new WebSocket(page.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
    let requestId = 0;
    const replies = new Map();
    socket.onmessage = ({data}) => {
      const reply = JSON.parse(data);
      replies.get(reply.id)?.(reply);
      replies.delete(reply.id);
    };
    const send = (method, params = {}) => new Promise((resolve, reject) => {
      replies.set(++requestId, reply => reply.error ? reject(Error(reply.error.message)) : resolve(reply.result));
      socket.send(JSON.stringify({id:requestId, method, params}));
    });
    const read = async expression => {
      const reply = await send("Runtime.evaluate", {expression, returnByValue:true});
      if (reply.exceptionDetails) throw Error(reply.exceptionDetails.exception?.description || "Browser script error");
      return reply.result.value;
    };
    const click = selector => read(`document.querySelector(${JSON.stringify(selector)}).click()`);
    const change = (selector, value, event = "change") => read(`(() => {
      const control = document.querySelector(${JSON.stringify(selector)});
      control.value = ${JSON.stringify(value)};
      control.dispatchEvent(new Event(${JSON.stringify(event)}, {bubbles:true}));
    })()`);
    const text = selector => read(`document.querySelector(${JSON.stringify(selector)})?.textContent || ""`);
    const has = (selector, fragment) => until(async () => (await text(selector)).includes(fragment), `${selector}: missing ${fragment}`);
    const key = async (name, windowsVirtualKeyCode) => {
      await send("Input.dispatchKeyEvent", {type:"keyDown", key:name, code:name, windowsVirtualKeyCode,
        ...(name === "Enter" ? {text:"\r", unmodifiedText:"\r"} : {})});
      await send("Input.dispatchKeyEvent", {type:"keyUp", key:name, code:name, windowsVirtualKeyCode});
    };
    const viewport = width => send("Emulation.setDeviceMetricsOverride",
      {width, height:900, deviceScaleFactor:1, mobile:false});
    const checkPageWidth = async (width, view) => {
      await viewport(width);
      assert.equal(await read("document.documentElement.scrollWidth <= window.innerWidth"), true,
        `${view} overflows at ${width}px`);
    };
    const checkAccountLayout = async widths => {
      for (const width of widths) {
        await checkPageWidth(width, "Dashboard");
        const issues = await read(`Array.from(document.querySelectorAll("#accounts .account-row")).flatMap(row => {
          const title = row.querySelector(".account-title").getBoundingClientRect();
          const actions = row.querySelector(".account-actions").getBoundingClientRect();
          const card = row.getBoundingClientRect();
          const name = row.querySelector(".account-name-text");
          const issues = [];
          if (title.width < card.width * 0.8 || actions.top < title.bottom) issues.push("account title squeezed");
          if (name && name.scrollWidth > name.clientWidth + 1) issues.push("account name clipped");
          if (window.innerWidth >= 1280 && name && actions.height > 42) issues.push("wide card actions use multiple lines");
          for (const status of row.querySelectorAll(".account-title small")) {
            if (status.getBoundingClientRect().height > 3 * parseFloat(getComputedStyle(status).lineHeight)) {
              issues.push("account status wraps onto too many lines");
            }
          }
          for (const button of row.querySelectorAll(".account-actions button")) {
            const bounds = button.getBoundingClientRect();
            if (bounds.left < card.left || bounds.right > card.right || bounds.height > 42) {
              issues.push("account action wraps or overflows");
            }
          }
          return issues;
        })`);
        assert.deepEqual(issues, [], `Dashboard account cards at ${width}px`);
      }
    };
    await send("Page.navigate", {url:process.env.MYQ_SMOKE_URL || `http://127.0.0.1:${server.address().port}`});
    await until(() => read(`typeof config !== "undefined" && Boolean(config)`), "Console configuration");
    await until(() => read(`document.querySelector("#accounts .account-row") !== null`), "Dashboard accounts");
    await checkAccountLayout([921, 1024, 1280, 1440, 1640, 920, 768, 480, 390, 320]);
    await viewport(1440);
    if (process.env.MYQ_SMOKE_URL) {
      await click("[data-view-balance]");
      const expectBalance = () => until(() => read(
        `shopBalanceState?.status === "ready" && document.querySelector("#shopBalance").textContent.includes("米游币")`
      ), "Live account balance", 47_000);
      await expectBalance();
      const accounts = await read(`Array.from(document.querySelector("#shopAccount").options).filter(option => option.value && !option.disabled).map(option => option.value)`);
      for (const account of accounts) {
        await change("#shopAccount", account);
        await expectBalance();
        await click("#shopBalanceRefresh");
        await expectBalance();
      }
      await until(() => read(`document.querySelector('.shop-good') !== null`), "Live goods");
      for (const width of [320, 390, 768, 920, 921, 1024, 1440]) await checkPageWidth(width, "Live shop");
      await viewport(1440);
      const firstName = (await text(".shop-good .good-detail-link")).trim();
      await change("#shopSearch", firstName, "input");
      await change("#shopSort", "price-asc");
      await has(".shop-good", firstName);
      await change("#shopSearch", "no-item-matches-9021", "input");
      await has("#shopGoods", "没有符合筛选条件的商品");
      console.log(`Live Chrome verified: both views, balance entry and refresh for ${accounts.length} accounts, goods search, sort and empty result.`);
      return;
    }
    await click("#accounts [data-edit-account]");
    await checkAccountLayout([320, 921, 1440]);
    await click("#accounts [data-cancel-account]");
    await click('[data-view="shop"]');
    await has("#shopGoodsSummary", "显示 3 件");
    nextBalanceDelay = 20_250;
    await change("#shopAccount", "account-a");
    await has("#shopBalance", "正在查询");
    await until(async () => (await text("#shopBalance")).includes("15,680"), "Slow balance returns after the old timeout", 30_000);
    await has("#shopGoods", "预计兑换后剩余 1,680");
    await change("#shopAccount", "account-b");
    await has("#shopBalance", "8,520");
    await has("#shopGoods", "还差 5,480");
    const beforeRetry = balanceReads;
    temporaryBalanceFailures = 1;
    await click("#shopBalanceRefresh");
    await until(() => balanceReads === beforeRetry + 2, "A transient balance error triggers exactly one retry");
    await has("#shopBalance", "8,520");
    await has("#exchangeReview", "待核对商品");
    await has("#exchangeReview", "计划状态待同步");
    assert.equal(await read(`document.querySelector('[data-shop-rebind]').value`), "account-a");
    assert.equal(await read(`document.querySelectorAll('[data-shop-rebind]')[1].value`), "");

    await read(`document.querySelector('[data-shop-plan]').open = true`);
    await change("[data-shop-rebind]", "account-b");
    await has("dialog[open]", "确认收货地址");
    assert.equal(await read(`document.querySelector('dialog[open] select').value`), "address-b");
    await key("Escape", 27);
    await until(() => read(`!document.querySelector('dialog[open]') && !shopRequestInFlight`), "Rebind cancel");
    assert.equal(await read(`document.querySelector('[data-shop-rebind]').value`), "account-a");

    await change("#shopStatusFilter", "sold_out");
    await change("#shopSearch", "礼盒", "input");
    await change("#shopSort", "price-asc");
    await has("#shopGoodsSummary", "显示 2 件");
    const second = "[data-shop-good]:nth-child(2) [data-shop-add]";
    await read(`document.querySelector('${second}').focus()`);
    await key("Enter", 13);
    await has("dialog[open]", "测试礼盒长名称");
    await key("Escape", 27);
    await until(() => read(`!shopRequestInFlight && document.activeElement.matches('${second}')`), "Focus returns to sorted card");
    assert.equal(writes, 0);
    await read(`document.querySelector('#shopSearch').focus()`);
    await key("Tab", 9);
    await until(() => read(`document.activeElement.id === 'shopGameFilter'`), "Keyboard navigation from search to section");
    await click(second);
    await has("dialog[open]", "选择计划账号");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "确认加入计划");
    await has("dialog[open]", "还差 5,480");
    changePrice = true;
    await click("dialog[open] [data-modal-confirm]");
    await until(() => read(`document.body.textContent.includes('商品信息再次发生变化')`), "Price changes stop plan saves");
    changePrice = false;
    assert.equal(writes, 0);

    await change("#shopAccountFilter", "planned");
    await has("#shopGoodsSummary", "显示 0 件");
    await change("#shopAccount", "account-a");
    await has("#shopGoodsSummary", "显示 1 件");
    await change("#shopSearch", "测试", "input");
    await change("#shopAccountFilter", "affordable");
    await has("#shopGoodsSummary", "1 件余额或价格待确认");
    await has("#shopGoodsSummary", "显示 2 件");
    await change("#shopAccountFilter", "");
    await change("#shopStatusFilter", "restock");
    await change("#shopSort", "next");
    await has("#shopGoodsSummary", "显示 2 件");
    await has(".shop-good:first-child", "测试小礼盒");

    for (const width of [320, 390, 480, 865, 920, 921, 1024, 1440]) await checkPageWidth(width, "Shop fixture");
    failGoods = true;
    await click("#shopRefreshBtn");
    await has("#shopGoods", "暂时无法读取商品");
    await change("#shopAccount", "account-b");
    await has("#shopBalance", "8,520");
    await change("[data-shop-rebind]", "account-b");
    await has("dialog[open]", "确认收货地址");
    await key("Escape", 27);
    await until(() => read(`!shopRequestInFlight`), "Plan remains editable after goods request failure");
    failGoods = false;
    failBalance = true;
    await click("#shopRefreshBtn");
    await click("#shopBalanceRefresh");
    await has("#shopBalance", "暂时无法查询余额");
    await has("#shopAccountHint", "上次余额 8,520 米游币");
    await change("#shopAccountFilter", "affordable");
    await has("#shopGoodsSummary", "余额或价格待确认");
    await change("#shopAccountFilter", "");
    await has("#shopGoodsSummary", "显示 2 件");
    assert.equal(writes, 0);

    failBalance = false;
    await click("#shopBalanceRefresh");
    await has("#shopBalance", "8,520");
    goods.push({goods_id:"role-good", goods_name:"测试角色商品", price:200, price_known:true, type:2,
      type_known:true, game_biz:"test_game", stock_status:"limited", stock:"1", display_status:"online"});
    goods.push({goods_id:"online", goods_name:"测试现货", price:100, price_known:true, type:0,
      type_known:true, stock_status:"limited", stock:"1", display_status:"online"});
    await change("#shopStatusFilter", "available");
    await click("#shopRefreshBtn");
    await has("#shopGoods", "测试角色商品");
    await change("#shopSearch", "测试角色商品", "input");
    await click("[data-shop-add]");
    await has("dialog[open]", "选择计划账号");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "角色二");
    await change("dialog[open] select", "1");
    await key("Escape", 27);
    await until(() => read(`!document.querySelector('dialog[open]') && !shopRequestInFlight`), "Role cancel");
    assert.equal(writes, 0);
    await change("#shopSearch", "测试现货", "input");
    await has("#shopGoods", "测试现货");
    await click("[data-shop-add]");
    await has("dialog[open]", "选择计划账号");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "安排兑换时间");
    await click("dialog[open] [data-modal-confirm]");
    assert.equal(await read(`document.querySelector("dialog[open] input[type='datetime-local']").validationMessage`), "请选择未来的北京时间");
    const manualTime = Math.floor(Date.now() / 1000) + 7200;
    await change("dialog[open] input[type='datetime-local']", await read(`timestampToLocalInput(${manualTime})`), "input");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "计划时间");
    await key("Escape", 27);
    await until(() => read(`!shopRequestInFlight`), "Manual schedule cancellation");
    await click("[data-shop-add]");
    await has("dialog[open]", "选择计划账号");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "安排兑换时间");
    await change("dialog[open] select", "paused");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "保存为暂停计划");
    await click("dialog[open] [data-modal-confirm]");
    await until(() => savedPlan, "Paused plan reached the mock endpoint");
    assert.equal(savedPlan.enable, false);
    assert.equal(savedPlan.exchange_at, 0);
    await until(() => read(`!shopRequestInFlight`), "Paused plan save");

    await read(`(() => { const button = document.querySelector('[data-shop-now]'); button.click(); button.click(); })()`);
    await has("dialog[open]", "选择兑换账号");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "确认立即兑换");
    await click("dialog[open] [data-modal-confirm]");
    await has("dialog[open]", "确认再次兑换");
    await has("dialog[open]", "上次成功");
    assert.equal(releaseExchange, undefined);
    await click("dialog[open] [data-modal-confirm]");
    await until(() => releaseExchange, "Exchange request reached the mock endpoint");
    assert.equal(repeatRequest.repeat_operation_id, "previous-success");
    assert.equal(repeatRequest.expected_active_time, 0);
    assert.equal(exchangePlan.account_id, "account-b");
    await change("#shopAccount", "account-a");
    await has("#shopBalance", "15,680");
    releaseExchange();
    await has("#exchangeReview", "测试现货");
    await has("#shopBalance", "15,680");
    assert.equal(writes, 3);
    console.log("Chrome fixture passed: dashboard cards, balances, sorting, stale price, responsive layout, manual and paused scheduling, repeat confirmation, and isolated timeout.");
  } finally {
    releaseExchange?.();
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({id:99999, method:"Browser.close"}));
    socket?.close();
    browser.kill();
    server.close();
    if (path.dirname(profile) === tempDir && path.basename(profile).startsWith("myq-browser-")) {
      await fs.rm(profile, { recursive: true, force: true, maxRetries: 5 }).catch(() => {});
    }
  }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
