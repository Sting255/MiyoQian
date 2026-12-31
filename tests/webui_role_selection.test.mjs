// 角色签到管理的回归：勾选框 → 账号级角色排除列表。直接跑 app.js 的真实函数。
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
function context(names, overrides = {}) {
  const c = vm.createContext({ ...overrides });
  vm.runInContext(names.map(extract).join("\n"), c);
  return c;
}

let passed = 0;
function check(label, fn) {
  fn();
  passed += 1;
  console.log(`  ok   ${label}`);
}

console.log("角色签到：勾选状态 → 排除列表");

check("取消勾选的 UID 进入排除列表，全选时为空列表", () => {
  const c = context(["collectRoleBlackList"]);
  const box = (uid, checked) => ({ checked, dataset: { roleUid: uid } });
  const group = (game, boxes) => ({
    dataset: { roleGroup: game },
    querySelectorAll: (selector) => (selector === "[data-role-uid]" ? boxes : []),
  });
  const dialog = {
    querySelectorAll: (selector) => (selector === "[data-role-group]" ? [
      group("honkai3rd", [box("171596688", true), box("200028456", false), box("7876456", false)]),
      group("genshin", [box("104335735", true)]),
    ] : []),
  };
  assert.deepEqual(JSON.parse(JSON.stringify(c.collectRoleBlackList(dialog))), {
    honkai3rd: ["200028456", "7876456"],
    genshin: [],
  });
});

check("角色查询失败或没有角色的游戏不写入排除列表", () => {
  const c = context(["collectRoleBlackList"]);
  const dialog = {
    querySelectorAll: (selector) => (selector === "[data-role-group]" ? [
      { dataset: { roleGroup: "genshin" }, querySelectorAll: () => [] },
    ] : []),
  };
  assert.deepEqual(JSON.parse(JSON.stringify(c.collectRoleBlackList(dialog))), {});
});

check("每个游戏分组渲染勾选状态、昵称与查询失败提示，且转义文本", () => {
  const c = context(["roleGameSection", "escapeHtml", "escapeAttr"]);
  const html = c.roleGameSection({
    game: "honkai3rd",
    name: "崩坏3",
    roles: [
      { uid: "171596688", nickname: "Sting", region: "android01", region_name: "安卓01", excluded: false },
      { uid: "200028456", nickname: "<b>坏名字</b>", region: "android01", excluded: true },
    ],
  });
  assert.match(html, /data-role-group="honkai3rd"/);
  assert.match(html, /崩坏3/);
  assert.match(html, /2 个角色/);
  assert.match(html, /data-role-uid="171596688" checked/);
  assert.doesNotMatch(html, /data-role-uid="200028456" checked/);
  assert.match(html, /Sting/);
  assert.match(html, /安卓01/);
  assert.doesNotMatch(html, /<b>坏名字<\/b>/);
  assert.match(html, /&lt;b&gt;坏名字&lt;\/b&gt;/);
  const failed = c.roleGameSection({ game: "genshin", name: "原神", roles: [], error: "登录失效(-100)" });
  assert.match(failed, /查询失败：登录失效\(-100\)/);
  assert.doesNotMatch(failed, /data-role-uid=/);
  const empty = c.roleGameSection({ game: "genshin", name: "原神", roles: [], error: "" });
  assert.match(empty, /未找到绑定角色/);
});

console.log(`\n${passed} 项通过`);
