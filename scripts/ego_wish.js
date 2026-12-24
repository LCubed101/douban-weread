// Executed only by ego-browser nodejs. The caller injects one validated job as data.
const SPACE = "Douban-Weread 想读接力";
// Ego snapshots default to the viewport. Both the controls and the dialog can be below it.
const fullSnapshot = page => page.snapshot({scope: "full_page"});
async function view(page, book) {
  const snapshot = await fullSnapshot(page);
  if (/豆瓣安全验证|点击证明|登录豆瓣|扫码登录/.test(snapshot.slice(0, 900))) return "human";
  const state = await page.evaluate(b => {
    const section = document.querySelector("#interest_sect_level");
    const text = section?.innerText || "";
    const actions = [...(section?.querySelectorAll('input[type="submit"],button,[role="button"]') || [])]
      .filter(el => !el.disabled && el.getClientRects().length)
      .map(el => (el.innerText || el.value || "").trim());
    const info = document.querySelector("#info")?.innerText || "";
    const title = document.querySelector("h1")?.innerText.trim();
    const isbn = info.match(/ISBN[:：]\s*([0-9X]{10,13})/)?.[1];
    const login = !!document.querySelector('#db-global-nav a[href*="/mine/"]');
    const match = location.origin === "https://book.douban.com" &&
      location.pathname === "/subject/" + b.id + "/" && title === b.title && isbn === b.isbn;
    return { login, match, actions, text: text.trim().slice(0, 120),
      other: /(?:你|我)[^\n]{0,8}(?:其他版本|其它版本)/.test(document.body.innerText) };
  }, book);
  if (!state.login) return "human";
  if (!state.match) return "version_conflict";
  if (/^我想读这本书/.test(state.text)) return "wish";
  if (/^我(?:正在|在)读这本书/.test(state.text)) return "reading";
  if (/^我读过这本书/.test(state.text)) return "read";
  if (state.other || snapshot.includes("删除这个收藏") || /修改|删除/.test(state.text)) return "review";
  return ["想读", "在读", "读过"].every(x => state.actions.filter(a => a === x).length === 1 &&
    snapshot.includes('loc=role:button[name="'+x+'"]')) ? "empty" : "review";
}

async function onPage(page, job) {
  const crypto = await import("node:crypto");
  await page.goto("https://book.douban.com/mine");
  const user = await page.evaluate(() => {
    if (location.origin !== "https://book.douban.com") return "";
    const ids = [...document.links].filter(a => /^(想读|在读|读过)$/.test(a.innerText.trim()))
      .map(a => a.pathname.match(/^\/people\/(\d+)\/(?:do|wish|collect)\/?$/)?.[1]).filter(Boolean);
    return ids.length >= 3 && new Set(ids).size === 1 ? ids[0] : "";
  });
  if (!user) return "human";
  if (crypto.createHash("sha256").update("douban-wish-v1/"+user).digest("hex").slice(0,24) !== job.account)
    return "account_mismatch";
  for (const other of job.others) {
    await page.goto("https://book.douban.com/subject/"+other.id+"/");
    const prior = await view(page, other);
    if (prior !== "empty") return prior === "human" ? "human" : "other_edition_review";
  }
  const book = job.target;
  await page.goto("https://book.douban.com/subject/"+book.id+"/");
  const before = await view(page, book);
  if (before !== "empty" || !job.write) return before;
  await page.click('loc=role:button[name="想读"]');
  try {
    await page.waitForSelector('input[name="save"]', {state:"visible",timeout:6000});
  } catch {
    return /安全验证|点击证明|登录豆瓣|扫码登录/.test(await fullSnapshot(page)) ? "human" : "review";
  }
  const snap = await fullSnapshot(page);
  const clean = await page.evaluate(id => {
    const f = document.querySelector('input[name="share-shuo"]')?.form;
    return !!f && f.action === "https://book.douban.com/j/subject/"+id+"/interest"
      && f.querySelector('[name="interest"]')?.value === "wish"
      && f.querySelector('[name="save"]')?.value === "保存"
      && ![...f.querySelectorAll('input[type=checkbox]:checked')].some(e => e.name !== "private")
      && f.querySelector('[name="tags"]')?.value === "" && f.querySelector('[name="comment"]')?.value === "";
  }, book.id);
  if (!clean || !snap.includes("添加收藏：我想读这本书") || !snap.includes("保存")
      || await view(page, book) !== "empty") return "review";
  await page.click('input[name="save"]');
  try {
    await page.waitForFunction(() => document.querySelector("#interest_sect_level")?.innerText.includes("我想读这本书")
      && !document.querySelector('input[name="save"]')?.offsetWidth, undefined, {timeout:8000});
  } catch {
    return /安全验证|点击证明|登录豆瓣|扫码登录/.test(await fullSnapshot(page)) ? "human_check" : "unverified";
  }
  await page.reload();
  const after = await view(page, book);
  if (after === "human") return "human_check";
  return after === "wish" ? "added_verified" : "unverified";
}

async function runEgo(job) {
  const entry = (await listTaskSpaces()).find(s => s.name === SPACE);
  if (job.finish) {
    if (entry?.ownership === "agent") await (await useTaskSpace(SPACE)).finish({keep:[]});
    return "done";
  }
  if (entry && !(job.resume && entry.ownership === "agentDelegatedToUser")) return "paused";
  const task = entry ? await takeOverTaskSpace(SPACE) : await createTaskSpace(SPACE);
  const page = entry ? task.userPage() : task.page("p1");
  const result = await onPage(page, job);
  if (result === "human" || result === "human_check") await task.handOff();
  return result;
}
