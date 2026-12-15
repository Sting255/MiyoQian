// 余额提醒阈值必须能在网页「自动兑换」面板里读写并通过前端校验。
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.join(here, "..");
const appJs = fs.readFileSync(path.join(root, "miyouqian", "webui", "app.js"), "utf8");
const indexHtml = fs.readFileSync(path.join(root, "miyouqian", "webui", "index.html"), "utf8");

let failures = 0;
function check(label, fn) {
  try {
    fn();
    console.log(`  ok   ${label}`);
  } catch (error) {
    failures += 1;
    console.log(`  FAIL ${label}\n       ${error.message}`);
  }
}

console.log("米游币余额提醒设置");

check("面板里有阈值输入框和说明", () => {
  assert.match(indexHtml, /id="shopBalanceReminder"/, "缺少 #shopBalanceReminder");
  assert.match(indexHtml, /type="number"/, "阈值输入应为数字框");
  assert.match(indexHtml, /min="0"/, "阈值不允许为负数");
  assert.match(indexHtml, /余额提醒阈值/, "缺少「余额提醒阈值」标签");
  assert.match(indexHtml, /填 0 关闭/, "说明应写明 0 关闭");
});

check("renderShopConfig 回填阈值", () => {
  assert.match(appJs, /\$\("shopBalanceReminder"\)\.value = shop\.balance_reminder \?\? 0/);
});

check("collectShopExchange 收集并回退到原值", () => {
  const start = appJs.indexOf("function collectShopExchange()");
  assert.ok(start >= 0, "找不到 collectShopExchange");
  const body = appJs.slice(start, appJs.indexOf("\n}", start) + 2);
  assert.match(body, /balance_reminder/);
  assert.match(body, /\$\("shopBalanceReminder"\)\?\.value/);
});

check("serverConfig 校验负数和空值", () => {
  const start = appJs.indexOf("function serverConfig(");
  assert.ok(start >= 0, "找不到 serverConfig");
  const body = appJs.slice(start, appJs.indexOf("\n}", start) + 2);
  assert.match(body, /shopBalanceReminder/);
  assert.match(body, /请填写有效的米游币余额提醒阈值/);
});

check("编辑阈值时不被自动渲染覆盖", () => {
  const start = appJs.indexOf("function isEditingShopConfig()");
  assert.ok(start >= 0, "找不到 isEditingShopConfig");
  const body = appJs.slice(start, appJs.indexOf("\n}", start) + 2);
  assert.match(body, /#shopBalanceReminder/);
});

if (failures) {
  console.error(`\n${failures} 个检查未通过`);
  process.exit(1);
}
console.log("\n全部通过");
