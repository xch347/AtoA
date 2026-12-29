"use strict";
const $ = id => document.getElementById(id);
const input = $("input"), stream = $("stream"), popup = $("popup");
const dialog = document.querySelector("dialog");
const paths = {
  folder:"M2 6a2 2 0 0 1 2-2h5l3 3h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2z",
  plus:"M12 5v14M5 12h14", menu:"M3 6h18M3 12h18M3 18h18",
  spark:"M10 3Q10 12 2 13Q10 14 10 22Q11 14 19 13Q11 12 10 3ZM19 2v6M16 5h6",
  refresh:"M20 10a8 8 0 1 0-1 7M20 4v6h-6",
  trash:"M3 6h18M6 6l1 15h10l1-15M9 6V3h6v3M10 10v7M14 10v7",
  stop:"M6 6h12v12H6z", close:"M5 5l14 14M19 5L5 19",
  users:"M2 20a7 7 0 0 1 14 0M9 4a3.5 3.5 0 1 0 .01 0M16 4a3.5 3.5 0 0 1 0 7M17 14q5 1 5 6",
  send:"M2 3l20 9-20 9 4-9zM6 12h16",
  bulb:"M9 18c0-4-4-4-4-9a7 7 0 0 1 14 0c0 5-4 5-4 9zM10 21h4",
  edit:"M4 16L17 3l4 4L8 20l-5 1zM14 6l4 4"
};
const icon = key => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[key]}"/></svg>`;
document.querySelectorAll("[data-icon]").forEach(el => el.insertAdjacentHTML("afterbegin", icon(el.dataset.icon)));

const esc = value => String(value ?? "").replace(/[&<>"']/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);

function markdown(text) {
  const inline = s => s.replace(/\x60([^\x60]+)\x60|\*\*([^*]+)\*\*|(?<![\w])@[\w-]+/g,
    (match, code, bold) => code ? `<code>${code}</code>` : bold ? `<b>${bold}</b>` : `<em>${match}</em>`);
  return esc(text).split(/\x60{3}/).map((block, index) => {
    if (index % 2) return `<pre><code>${block.replace(/^[\w+-]*\r?\n/, "")}</code></pre>`;
    const lines = block.split(/\r?\n/), out = [];
    for (let i = 0; i < lines.length;) {
      if (!/^- /.test(lines[i])) out.push(inline(lines[i++]));
      else {
        const items = [];
        while (lines[i]?.startsWith("- ")) items.push(`<li>${inline(lines[i++].slice(2))}</li>`);
        out.push(`<ul>${items.join("")}</ul>`);
      }
    }
    return out.join("\n");
  }).join("");
}

let groups = [], group, members = [], statuses = {}, notes = {}, catalog = {}, socket, timer, revision = 0;
const messages = new Map(), drafts = new Map(), replies = new Map();
function preview(m) {
  return (m.sender_type==="human"?"群主":m.sender_name)+"："+m.content.slice(0,90).replace(/\s+/g," ");
}
function setReply(m) {
  if (m) replies.set(group.id,m.id);
  else if (group) replies.delete(group.id);
  $("replyChip").hidden = !m;
  $("replyChip").firstElementChild.textContent = m ? "正在回复 "+preview(m) : "";
}
$("cancelReply").onclick = () => { setReply(); input.focus(); };
const root = "/api/groups";
const url = () => root + "/" + group.id;
function toast(message) {
  const node = $("toast");
  const top = [$("inspector"), $("picker"), dialog].find(d => d?.open) || document.body;
  top.append(node);
  node.textContent = message;
  node.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => node.hidden = true, 3500);
}
async function api(path, method = "GET", data) {
  const res = await fetch(path, {method, headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)});
  const json = await res.json();
  if (!res.ok) throw Error(Array.isArray(json.detail) ? json.detail.map(x => x.msg).join(" / ") : json.detail);
  return json;
}
window.addEventListener("unhandledrejection", event => toast(event.reason.message));
function drawer(side) {
  for (const id of ["left","right"]) $(id).classList.toggle("open", id === side);
  $("shade").hidden = !side;
}
$("shade").onclick = () => drawer();
$("menu").onclick = () => drawer("left");
$("people").onclick = () => drawer("right");
async function loadModels(refresh = false) {
  try { catalog = await api("/api/models" + (refresh ? "?refresh=1" : "")); }
  catch {}
}
$("check").onclick = async () => {
  $("binaries").textContent = "检测中…";
  const [result] = await Promise.all([api("/api/diagnostics"), loadModels(true)]);
  $("binaries").innerHTML = Object.entries(result).map(([key, b]) =>
    `<div title="${esc([b.path,b.version,b.error].join(" "))}"><i class="${b.available?"ok":""}"></i>${({codex:"Codex",agy:"Antigravity",ark:"火山引擎订阅",claude:"Claude"})[key]}<small>${b.available?"可用":"未检测到"}</small></div>`).join("");
};

const labels = {idle:"空闲",thinking:"思考中",replying:"回复中",disabled:"已禁用"};
const permissions = {chat:"纯聊天",read:"只读",edit:"可写",dev:"开发"};
function avatar(a, name, state) {
  const style = {agy:"acy",ark:"aark",claude:"acl",api:"aapi",mock:"amock",codex:""}[a?.adapter_type] ?? "";
  if (a?.adapter_type === "ark") name = "火";
  return `<span class="avatar ${style}">${esc(Array.from(name)[0])}${state?`<i class="${state}"></i>`:""}</span>`;
}
function roster() {
  $("count").textContent = members.length;
  const active = [];
  $("members").innerHTML = members.map(a => {
    const state = a.enabled ? statuses[a.id] || "idle" : "disabled";
    if (["thinking","replying"].includes(state)) active.push(a.display_name + " " + labels[state]);
    const spec = [a.profile, a.model, a.effort].filter(Boolean).join(" · ");
    const statusText = a.enabled && notes[a.id] || labels[state];
    return `<div class="member"><button title="${esc([statusText,spec].filter(Boolean).join(" · "))}" data-id="${a.id}">${avatar(a,a.display_name,state)}
      <span class="memberInfo"><span class="bar"><span class="truncate">${esc(a.display_name)}</span><span class="pill ${a.permission}">${permissions[a.permission]}</span></span>
      <small class="truncate">@${esc(a.handle)}${spec ? " · " + esc(spec) : ""}</small><small class="truncate">${esc(statusText)}</small></span></button>
      <button title="重置会话" data-reset="${a.id}">${icon("refresh")}</button></div>`;
  }).join("");
  $("typing").textContent = active.join(" · ");
  $("hint").textContent = members.length && members.every(a => a.adapter_type === "mock") ? "Mock · 零额度" : "";
}

function welcome() {
  const mock = $("hint").textContent;
  const prompts = mock ? ["接力讨论周末计划","一起设计一款小游戏","请沉默"] :
    ["今天有什么好点子？", ...members.filter(a => a.enabled).slice(0,2).map(a => "@"+a.handle+" 介绍一下自己")];
  stream.innerHTML = `<div class="empty">
    <svg class="art" viewBox="0 0 230 148" fill="none" stroke-linejoin="round">
      <ellipse cx="115" cy="78" rx="98" ry="49" stroke="#385353" stroke-dasharray="4 7" transform="rotate(-14 115 78)"/>
      <path d="M132 54h39q15 0 15 15v28q0 13-13 13v13l-18-13h-23q-14 0-14-14V68q0-14 14-14Z" fill="#283b61" stroke="#93b7ff" stroke-width="2"/>
      <path d="M74 32h57q18 0 18 18v34q0 15-17 15H91l-23 16V98q-14-3-14-17V50q0-18 20-18Z" fill="#1d4844" stroke="#65e4bf" stroke-width="3"/>
      <path d="M85 58v9m31-9v9m-24 12q9 7 18 0M166 76h5m-5 10h5" stroke="#95f6dc" stroke-width="5" stroke-linecap="round"/>
      <path d="M170 14l3 10 10 3-10 3-3 10-3-10-10-3 10-3ZM34 83l3 7 7 3-7 2-3 7-2-7-7-2 7-3Z" fill="#90b6ff"/>
    </svg><h2>${group ? "开始群聊" : "欢迎使用 AtoA"}</h2>
    <p>${!group?"先创建一个群聊":!members.length?"添加成员，开始第一次对话":group.mode==="auto"?"所有启用成员会同时收到消息，@ 可邀请优先回应":"输入 @ 邀请成员，直接发送将调用所有启用的成员"}</p>
    <div class="suggestions">${(members.length?prompts:[group?"添加成员":"创建 Mock 演示群"]).map(p=>`<button>${esc(p)}</button>`).join("")}</div></div>`;
}
stream.onclick = event => {
  const reply = event.target.closest("[data-reply]");
  if (reply) {
    setReply(messages.get(+reply.dataset.reply));
    return input.focus();
  }
  const quote = event.target.closest("[data-quote]");
  if (quote) {
    const target = $("msg"+quote.dataset.quote);
    if (!target) return toast("找不到原消息");
    target.scrollIntoView({behavior:"smooth",block:"center"});
    target.animate([{backgroundColor:"#65e4bf40"},{backgroundColor:"transparent"}],1500);
    return;
  }
  const chip = event.target.closest(".suggestions button");
  if (!chip) return;
  if (!group) return $("demo").click();
  if (!members.length) return $("add").click();
  input.value = chip.textContent;
  input.focus();
};
function render(m, force = false) {
  messages.set(m.id,m);
  const pin = force || stream.scrollHeight - stream.scrollTop - stream.clientHeight < 75;
  stream.querySelector(".empty")?.remove();
  let node = $("msg"+m.id);
  if (!node) {
    node = document.createElement(m.sender_type === "system" ? "div" : "article");
    node.id = "msg"+m.id;
    stream.append(node);
  } else if (m.status==="streaming" && node.querySelector(".streaming .body")) {
    node.querySelector(".body").innerHTML = markdown(m.content);
    if (pin) stream.scrollTop = stream.scrollHeight;
    return;
  }
  if (m.status === "passed") node.hidden = true;
  else if (m.sender_type === "system") {
    node.className = "notice";
    node.textContent = m.content;
  } else {
    const a = members.find(a => a.id === m.agent_id);
    const human = m.sender_type === "human";
    const time = new Date(m.created_at).toLocaleTimeString("zh-CN",{hour:"2-digit",minute:"2-digit"});
    const meta = m.meta || {}, u = meta.usage || {};
    const tokens = u.total_tokens || (u.input_tokens||0)+(u.output_tokens||0);
    const acts = meta.activities || [];
    const actions = acts.length ? `<ul class="actions">${acts.map(a=>`<li>${esc(a.summary)}${a.exit_code!=null?" · 退出码 "+esc(a.exit_code):""}</li>`).join("")}</ul>` : "";
    const info = [acts.length?acts.length+" 项代码操作":"",m.status==="aborted"?"已中断":"",m.status==="error"?"调用失败":"",
      meta.duration_ms!=null?(meta.duration_ms/1000).toFixed(2)+" s":"",tokens?tokens+" tokens":""].filter(Boolean);
    node.className = m.sender_type;
    const parent = messages.get(m.reply_to_id);
    const quote = m.reply_to_id ? `<button class="quote truncate" data-quote="${m.reply_to_id}">↩ ${parent?esc(preview(parent)):"#"+m.reply_to_id}</button>` : "";
    node.innerHTML = `${human?'<span class="avatar me">我</span>':avatar(a,m.sender_name)}
      <div><b style="color:${human?"var(--accent)":"var(--blue)"}">${esc(m.sender_name)}</b><time>${time}</time>
      <button class="reply" data-reply="${m.id}">回复</button>
      <div class="bubble ${m.status}">${quote}<div class="body">${markdown(m.content)}</div></div>
      ${info.length?`<details><summary>${esc(info.join(" · "))}</summary>${actions}<pre>${esc(JSON.stringify(meta,null,2))}</pre></details>`:""}</div>`;
  }
  if (m.sender_type!=="system") {
    stream.querySelectorAll(`[data-quote="${m.id}"]`).forEach(el=>el.textContent="↩ "+preview(m));
    if (replies.get(group.id)===m.id) setReply(m);
  }
  if (pin) stream.scrollTop = stream.scrollHeight;
}
function busy(value) {
  for (const id of ["mode","hops","clear","add","add2"]) $(id).disabled = value || !group;
  $("stop").disabled = !value;
}
function receive({type,data}) {
  if (type==="workspace_updated" && data.group_id===group.id) refreshWorkspace();
  if (data.message) render(data.message, data.message.sender_type==="human");
  if (type==="message_delta" && messages.has(data.id)) render({...messages.get(data.id),content:data.content});
  if (type==="agent_status") {
    statuses[data.agent_id] = data.status;
    notes[data.agent_id] = data.note || "";
    roster();
  }
  if (type==="group_status") {
    busy(data.busy);
    if (data.notes) notes = data.notes;
    if (data.statuses) { statuses = data.statuses; roster(); }
    if (data.refresh) load(group.id);
  }
}
function connect(id, rev) {
  const ws = socket = new WebSocket(`${location.protocol==="https:"?"wss":"ws"}://${location.host}/ws/groups/${id}`);
  let backlog = [];
  ws.onmessage = event => {
    if (rev !== revision) return;
    const payload = JSON.parse(event.data);
    if (backlog) backlog.push(payload);
    else receive(payload);
  };
  ws.onopen = async () => {
    try {
      const rows = await api(root+"/"+id+"/messages");
      if (rev !== revision) return;
      messages.clear();
      stream.replaceChildren();
      if (!rows.length) welcome();
      rows.forEach(m=>render(m));
      setReply(messages.get(replies.get(id)));
      stream.scrollTop = stream.scrollHeight;
      $("connection").textContent = "已连接";
      backlog.forEach(receive);
      backlog = null;
    } catch { ws.close(); }
  };
  ws.onclose = () => {
    if (rev !== revision) return;
    $("connection").textContent = "连接中断，正在重连…";
    setTimeout(()=>{ if (rev === revision) load(id); },1500);
  };
}
async function load(id) {
  const rev = ++revision;
  socket?.close();
  $("connection").textContent = "正在连接";
  const list = await api(root);
  const next = list.find(g=>g.id === id) || list[0];
  const agents = next ? await api(root+"/"+next.id+"/agents") : [];
  if (rev !== revision) return;
  if (group) drafts.set(group.id,input.value);
  groups = list; group = next; members = agents; statuses = {}; notes = {};
  refreshWorkspace();
  messages.clear();
  $("replyChip").hidden = true;
  localStorage.setItem("atoa.group",group?.id || "");
  input.value = drafts.get(group?.id) || "";
  popup.hidden = true;
  $("groups").innerHTML = groups.map(g=>`<button data-id="${g.id}" class="${g===group?"selected":""}"><span class="avatar">${icon("users")}</span><span class="truncate">${esc(g.name)}<small>${g.mode==="auto"?"自由抢答（并行）":"点名模式"}</small></span></button>`).join("");
  $("title").innerHTML = group?`<div>${esc(group.name)}${icon("edit")}</div><small>${esc(group.topic || members.length+" 位成员")}</small>`:"新建群聊";
  $("mode").value = group?.mode || "mention";
  $("hops").value = group?.max_hops ?? 3;
  input.disabled = $("at").disabled = $("send").disabled = !group;
  busy(false);
  roster();
  stream.replaceChildren();
  if (group) connect(group.id,rev);
  else { welcome(); $("connection").textContent = "本地模式"; }
}

$("groups").onclick = e => {
  const button = e.target.closest("button");
  if (button) { drawer(); load(+button.dataset.id); }
};
$("demo").onclick = async () => {
  drawer();
  await load((await api(root+"/demo-mock","POST")).id);
};
$("stop").onclick = () => api(url()+"/stop","POST");
$("clear").onclick = async () => {
  if (confirm("清空消息并重置所有会话？")) {
    const id = group.id;
    await api(url()+"/clear","POST");
    if (group?.id===id) load(id);
  }
};
$("mode").onchange = $("hops").onchange = async () => {
  if (!$("hops").reportValidity() || !$("hops").value) return $("hops").value = group.max_hops;
  const id = group.id;
  try { await api(url(),"PATCH",{mode:$("mode").value,max_hops:+$("hops").value}); }
  finally { if (group?.id===id) load(id); }
};

async function reset(path) {
  if (!confirm("重置该成员会话？下次发言将重新读取群聊记录。")) return;
  await api(path+"/reset-session","POST");
  dialog.close();
  toast("会话已重置");
}
const effortNames = {
  none: "none · 关闭思考",
  low: "low · 快速",
  medium: "medium · 均衡",
  high: "high · 深度",
  xhigh: "xhigh · 极高",
  max: "max · 最大",
  ultra: "ultra · 超高",
  persistent: "persistent · 长程"
};
const adapterNames = {codex:"Codex",agy:"Antigravity (agy)",ark:"火山引擎 · 订阅 CLI",claude:"Claude",api:"付费 API（OpenAI 兼容）",mock:"Mock（零额度）"};
function populateModelControls(adapterSel, profileSel, modelSel, effortSel, initialProfile = "", initialModel = "", initialEffort = "") {
  const adapter = adapterSel.value;
  const info = catalog[adapter] || {models: [], efforts: [], profiles: []};
  const profiles = info.profiles || [];
  const isMock = adapter === "mock";
  const hasProfiles = adapter === "codex" && (profiles.length > 0 || !!initialProfile);

  const profOpts = [`<option value="">${adapter === "codex" ? "默认配置 (config.toml)" : "不适用"}</option>`];
  const seenP = new Set([""]);
  for (const p of profiles) {
    seenP.add(p.id);
    profOpts.push(`<option value="${esc(p.id)}">${esc(p.label || p.id)}</option>`);
  }
  if (initialProfile && !seenP.has(initialProfile)) {
    profOpts.push(`<option value="${esc(initialProfile)}">${esc(initialProfile)}（自定义）</option>`);
  }
  profileSel.innerHTML = profOpts.join("");
  profileSel.value = hasProfiles && (seenP.has(initialProfile) || initialProfile) ? initialProfile : "";
  profileSel.disabled = !hasProfiles;

  const refreshModels = (keepModel, keepEffort) => {
    const activeProfile = profiles.find(p => p.id === profileSel.value);
    const models = activeProfile
      ? (activeProfile.model ? [{id: activeProfile.model, label: activeProfile.model, efforts: info.efforts || []}] : [])
      : (info.models || []);

    const defaultLabel = isMock
      ? "Mock 无需选择"
      : activeProfile
        ? (activeProfile.model ? `跟随 Profile 默认（${activeProfile.model}）` : "跟随 Profile 默认模型")
        : adapter === "ark" ? "选择套餐模型" : "跟随 CLI 默认模型";
    const modelOpts = [`<option value="">${esc(defaultLabel)}</option>`];
    const seen = new Set([""]);
    for (const m of models) {
      seen.add(m.id);
      const text = adapter === "ark" ? m.label : m.label && m.label !== m.id ? `${m.label} (${m.id})` : m.id;
      modelOpts.push(`<option value="${esc(m.id)}">${esc(text)}</option>`);
    }
    if (keepModel && !seen.has(keepModel)) {
      modelOpts.push(`<option value="${esc(keepModel)}">${esc(keepModel)}（自定义）</option>`);
    }
    modelSel.innerHTML = modelOpts.join("");
    modelSel.value = seen.has(keepModel) || keepModel ? keepModel : "";
    modelSel.disabled = isMock;

    const refreshEfforts = keep => {
      const picked = models.find(m => m.id === modelSel.value);
      const efforts = (picked?.efforts?.length ? picked.efforts : info.efforts) || [];
      const baked = adapter === "agy" && /-(low|medium|high|xhigh|max)$/.test(modelSel.value);
      const effortDefault = isMock
        ? "Mock 无需选择"
        : baked
          ? "默认（已包含在模型名中）"
          : activeProfile?.effort
            ? `跟随 Profile 默认（${activeProfile.effort}）`
            : "跟随默认强度";
      const opts = [`<option value="">${esc(effortDefault)}</option>`];
      const seenE = new Set([""]);
      for (const lv of efforts) {
        seenE.add(lv);
        opts.push(`<option value="${esc(lv)}">${esc(effortNames[lv] || lv)}</option>`);
      }
      if (keep && !seenE.has(keep)) {
        opts.push(`<option value="${esc(keep)}">${esc(keep)}（自定义）</option>`);
      }
      effortSel.innerHTML = opts.join("");
      effortSel.value = keep && (seenE.has(keep) || keep) ? keep : "";
      effortSel.disabled = isMock || (!efforts.length && !keep);
    };
    refreshEfforts(keepEffort);
    modelSel.onchange = () => refreshEfforts(effortSel.value);
  };
  refreshModels(initialModel, initialEffort);
  profileSel.onchange = () => refreshModels("", "");
}
function configureProvider(row, gid) {
  const panel = $("apiFields"), preset = $("preset"), base = $("apiBase"), key = $("apiKey");
  const model = $("apiModel"), fetchButton = $("fetchModels"), status = $("modelStatus");
  const clear = $("clearKey");
  const suggest = ids => $("apiModelList").replaceChildren(...ids.map(id => new Option(id, id)));
  let presets = [];
  function syncBase() {
    const selected = presets.find(p => p.base_url === base.value.trim().replace(/\/+$/, ""));
    preset.value = selected?.base_url || "";
    suggest(selected?.models || []);
    status.textContent = "";
  }
  preset.onchange = () => {
    base.value = preset.value;
    model.value = "";
    key.value = "";
    syncBase();
    model.focus();
  };
  base.oninput = syncBase;
  fetchButton.onclick = async () => {
    if (!base.reportValidity()) return;
    const body = {api_base_url:base.value, api_key:key.value};
    if (row.adapter_type === "api" && row.id && !clear.checked) Object.assign(body, {agent_id:row.id, group_id:gid});
    fetchButton.disabled = true;
    status.textContent = "正在拉取模型…";
    try {
      const {models} = await api("/api/providers/models","POST",body);
      if (!panel.isConnected || base.value !== body.api_base_url) return;
      suggest(models.map(m => m.id));
      status.textContent = "已拉取 " + models.length + " 个模型，也可手动输入";
      model.focus();
    } catch (err) {
      status.textContent = err.message;
    } finally {
      fetchButton.disabled = false;
    }
  };
  return () => {
    presets = catalog.api?.presets || [];
    preset.replaceChildren(new Option("自定义", ""), ...presets.map(p => new Option(p.name, p.base_url)));
    syncBase();
  };
}

function edit(agent, row = {}) {
  drawer();
  const base = agent ? url()+"/agents" : root;
  const path = base + (row.id?"/"+row.id:"");
  const gid = group?.id;
  dialog.querySelector("h2").textContent = agent ? (row.id?"编辑成员":"添加成员") : (row.id?"编辑群聊":"新建群聊");
  $("arkBadge").hidden = true;
  const fields = agent ? [
    ["display_name","显示名称",'required maxlength=80 placeholder="例如 方案评审"'],["handle","标识（不含 @）","required pattern=[A-Za-z0-9_\\-]{1,32}"],
    ["adapter_type","平台","adapter"],["provider","","provider"],["profile","配置文件（Codex Profile）","profile"],
    ["model","模型","model"],["effort","思考强度","effort"],
    ["permission","操作权限","permission"],
    ["enabled","启用成员","checkbox"],["role_prompt","角色提示词","textarea"],["cli_path","CLI 路径（留空自动查找）","wide"]
  ] : [["name","群名称","required maxlength=80"],["topic","讨论主题","textarea"],["workspace_path","项目目录（可选）","folder"]];
  const defaultAdapter = row.adapter_type || "codex";
  function keyFields(adapter, keyId, clearId, label, placeholder) {
    const saved = defaultAdapter === adapter && row.has_api_key;
    const hint = saved ? `已保存：${row.api_key_hint}（留空保持不变）` : placeholder;
    return `<label class="wide">${label}<input id="${keyId}" type="password" name="api_key" autocomplete="new-password" maxlength="500" placeholder="${esc(hint)}"></label>
      <label class="wide" ${saved?"":"hidden"}><input id="${clearId}" type="checkbox" name="clear_api_key" ${saved?"":"disabled"}> 清除已保存的密钥</label>`;
  }
  $("fields").innerHTML = fields.map(([name,label,type=""])=>{
    let control;
    if (type==="folder") return `<div class="wide"><label for="directory">${label}</label><div class="bar"><input id="directory" name="workspace_path" maxlength="500" placeholder="留空使用纯聊天模式" value="${esc(row[name])}"><button type="button" id="browse">浏览…</button></div></div>`;
    if (type==="permission") return `<label class="wide">${label}<select name="permission">
      <option value="chat">纯聊天（禁读禁写）</option><option value="read">只读代码（查代码/评审）</option>
      <option value="edit">读写代码（改文件，禁命令）</option><option value="dev">开发执行（改文件 + 跑命令）</option>
      </select><small id="warning" hidden>尚未绑定项目目录，当前仅可聊天。请在群设置中绑定目录。</small></label>`;
    if (type==="provider") return `<fieldset id="apiFields" hidden disabled>
      <label>服务商预设<select id="preset"></select></label>
      <label class="wide">API Base URL<input id="apiBase" type="url" required maxlength="500" name="api_base_url" placeholder="https://api.deepseek.com/v1" value="${esc(row.api_base_url)}"></label>
      ${keyFields("api", "apiKey", "clearKey", "API Key（支持 env:变量名）", "本地 Ollama 可留空")}
      <div class="wide"><label for="apiModel">模型 ID</label><div class="bar">
        <input id="apiModel" name="model" list="apiModelList" required maxlength="120" placeholder="选择模型或输入端点 ID" value="${defaultAdapter==="api"?esc(row.model):""}">
        <datalist id="apiModelList"></datalist><button type="button" id="fetchModels">拉取模型</button>
      </div><small id="modelStatus" role="status"></small></div>
      <label class="wide">思考强度（可选）<select name="effort"><option value="">跟随默认</option>
        ${["low","medium","high"].map(v=>`<option ${defaultAdapter==="api" && v===row.effort?"selected":""}>${v}</option>`).join("")}</select></label>
      <small class="wide">付费 API 成员仅参与群聊讨论，不读写本地文件</small>
    </fieldset>
    <fieldset id="arkFields" hidden disabled>
      ${keyFields("ark", "arkApiKey", "clearArkKey", "订阅 API Key（支持 env:变量名，留空读环境变量）", "粘贴火山方舟订阅 Key，或留空读取环境变量")}
    </fieldset>`;
    if (type==="adapter") control = `<select name="${name}">${Object.keys(adapterNames).map(t=>`<option value="${t}" ${defaultAdapter===t?"selected":""}>${adapterNames[t]}</option>`).join("")}</select>`;
    else if (type==="model") return `<div class="modelField"><div class="modelHeader">
      <label for="cliModel">模型</label><button type="button" id="refreshArkModels" hidden>↻ 刷新清单</button>
      </div><select id="cliModel" name="model"></select></div>`;
    else if (["profile","effort"].includes(type)) control = `<select name="${name}"></select>`;
    else if (type==="textarea") control = `<textarea rows="4" name="${name}">${esc(row[name])}</textarea>`;
    else if (type==="checkbox") control = `<input type="checkbox" name="enabled" ${row.enabled===false?"":"checked"}>`;
    else control = `<input name="${name}" value="${esc(row[name])}" ${type}>`;
    return `<label class="${!agent||["wide","textarea"].includes(type)?"wide":""}">${label}${control}</label>`;
  }).join("");
  if (!agent) $("browse").onclick = openPicker;
  if (agent) {
    const permission = $("editor").elements.permission;
    permission.value = row.permission || "chat";
    permission.onchange = () => $("warning").hidden = !!group.workspace_path || permission.value==="chat";
    permission.onchange();
    const adapterSel = $("editor").elements.adapter_type;
    const profileSel = $("editor").elements.profile;
    const modelSel = $("cliModel");
    const refreshArk = $("refreshArkModels");
    refreshArk.onclick = async () => {
      refreshArk.disabled = true;
      refreshArk.textContent = "刷新中…";
      try {
        catalog = await api("/api/models?refresh=1");
        if (!dialog.open || !adapterSel.isConnected || adapterSel.value !== "ark") return;
        populateModelControls(adapterSel, profileSel, modelSel, effortSel, "", modelSel.value, effortSel.value);
        toast(`已刷新 ${catalog.ark.models.length} 个套餐模型`);
      } catch (err) {
        toast(err.message);
      } finally {
        refreshArk.disabled = false;
        refreshArk.textContent = "↻ 刷新清单";
      }
    };
    const effortSel = document.querySelector("#fields > label select[name=effort]");
    for (const [key, clear] of [[$("apiKey"), $("clearKey")], [$("arkApiKey"), $("clearArkKey")]]) {
      clear.onchange = () => {
        key.disabled = clear.checked;
        if (clear.checked) key.value = "";
      };
    }
    const refreshProvider = configureProvider(row, gid);
    refreshProvider();
    let cliPermission = permission.value;
    function toggleAdapter() {
      const isApi = adapterSel.value === "api";
      const isArk = adapterSel.value === "ark";
      $("arkBadge").hidden = refreshArk.hidden = !isArk;
      adapterSel.parentElement.classList.toggle("wide", isArk);
      modelSel.parentElement.classList.toggle("wide", isArk);
      $("apiFields").hidden = $("apiFields").disabled = !isApi;
      $("arkFields").hidden = $("arkFields").disabled = !isArk;
      if (!permission.disabled) cliPermission = permission.value;
      permission.value = isApi ? "chat" : cliPermission;
      permission.disabled = isApi;
      permission.onchange();
      for (const field of [profileSel, modelSel, effortSel, $("editor").elements.cli_path]) {
        const hidden = isApi || (isArk && (field === profileSel || field.name === "cli_path"));
        field.parentElement.hidden = field.disabled = hidden;
      }
      if (!isApi) {
        const saved = adapterSel.value === defaultAdapter ? row : {};
        populateModelControls(adapterSel, profileSel, modelSel, effortSel, saved.profile, saved.model, saved.effort);
      }
    }
    adapterSel.onchange = toggleAdapter;
    toggleAdapter();
    if (!Object.keys(catalog).length) {
      loadModels().then(() => {
        if (!dialog.open || !adapterSel.isConnected) return;
        refreshProvider();
        if (adapterSel.value !== "api") populateModelControls(adapterSel, profileSel, modelSel, effortSel, profileSel.value, modelSel.value, effortSel.value);
      });
    }
  }
  $("remove").hidden = !row.id;
  $("reset").hidden = !agent || !row.id;
  $("reset").onclick = () => reset(path);
  $("remove").onclick = async () => {
    if (!confirm(agent?"删除该成员？":"永久删除该群及所有消息？")) return;
    await api(path,"DELETE");
    dialog.close();
    load(gid);
  };
  $("editor").onsubmit = async e => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    if (agent) {
      data.enabled = !!data.enabled;
      if (data.adapter_type === "api") data.permission = "chat";
      if (data.adapter_type === "ark") {
        data.cli_path = "";
        data.profile = defaultAdapter === "ark" ? row.profile : "";
      }
      if (data.clear_api_key) data.clear_api_key = true;
      data.profile = data.profile || "";
      data.model = data.model || "";
      data.effort = data.effort || "";
    }
    const saved = await api(path,row.id?"PATCH":"POST",data);
    dialog.close();
    load(agent?gid:saved.id);
  };
  dialog.showModal();
}
$("new").onclick = () => edit(false);
$("title").onclick = () => edit(false,group);
$("close").onclick = () => dialog.close();
dialog.addEventListener("close", () => {
  if ($("apiKey")) $("apiKey").value = "";
  if ($("arkApiKey")) $("arkApiKey").value = "";
});
$("add").onclick = $("add2").onclick = () => edit(true);
$("members").onclick = e => {
  const button = e.target.closest("button");
  if (!button) return;
  if (button.dataset.reset) reset(url()+"/agents/"+button.dataset.reset);
  else edit(true,members.find(a=>a.id===+button.dataset.id));
};

let choices = [], selected = 0, start;
function suggest() {
  const match = input.value.slice(0,input.selectionStart).match(/(?<!\w)@([\w-]*)$/);
  popup.hidden = true;
  if (!match) return;
  start = match.index;
  choices = [{handle:"all",display_name:"所有成员"},...members.filter(a=>a.enabled)]
    .filter(a=>a.handle.startsWith(match[1].toLowerCase()));
  if (!choices.length) return;
  selected = 0;
  popup.hidden = false;
  popup.innerHTML = choices.map((a,i)=>`<button data-index="${i}" class="${i?"":"chosen"}">@${esc(a.handle)} · ${esc(a.display_name)}</button>`).join("");
}
function choose(index) {
  input.setRangeText("@"+choices[index].handle+" ", start, input.selectionStart, "end");
  popup.hidden = true;
  input.focus();
}
popup.onmousedown = e => e.preventDefault();
popup.onclick = e => { if (e.target.matches("button")) choose(+e.target.dataset.index); };
input.oninput = input.onclick = suggest;
input.onblur = () => popup.hidden = true;
$("at").onclick = () => {
  input.focus();
  input.setRangeText(/\w$/.test(input.value.slice(0,input.selectionStart))?" @":"@",input.selectionStart,input.selectionEnd,"end");
  suggest();
};
input.onkeydown = e => {
  if (e.isComposing) return;
  if (!popup.hidden && ["ArrowDown","ArrowUp","Escape","Tab","Enter"].includes(e.key) && !e.shiftKey) {
    e.preventDefault();
    if (e.key==="Escape") return popup.hidden = true;
    if (["Enter","Tab"].includes(e.key)) return choose(selected);
    popup.children[selected].classList.remove("chosen");
    selected = (selected + (e.key==="ArrowDown"?1:-1) + choices.length) % choices.length;
    popup.children[selected].classList.add("chosen");
    popup.children[selected].scrollIntoView({block:"nearest"});
  } else if (e.key==="Enter" && !e.shiftKey) {
    e.preventDefault();
    $("send").click();
  }
};
$("send").onclick = async () => {
  const content = input.value.trim(), id = group?.id;
  if (!content || !id) return;
  const reply_to_id = replies.get(id);
  setReply();
  input.value = "";
  popup.hidden = true;
  input.focus();
  try {
    const sent = await api(url()+"/messages","POST",{content,reply_to_id});
    if (group?.id===id && !messages.has(sent.id)) render(sent,true);
  } catch (err) {
    if (reply_to_id && !replies.has(id) && group?.id===id) setReply(messages.get(reply_to_id));
    if (group?.id===id) input.value = content + "\n" + input.value;
    else drafts.set(id, content);
    throw err;
  }
};
const picker = $("picker"), inspector = $("inspector");
let folderRequest = 0, workspaceRequest = 0, diffRequest = 0;
document.querySelectorAll("[data-dismiss]").forEach(b=>b.onclick=()=>b.closest("dialog").close());
function openPicker() {
  picker.showModal();
  browse($("directory").value.trim());
}
async function browse(path) {
  const request = ++folderRequest;
  $("selectFolder").disabled = $("up").disabled = true;
  $("folders").replaceChildren();
  $("current").textContent = "正在读取目录…";
  let listing;
  try { listing = await api("/api/fs/dirs?path="+encodeURIComponent(path)); }
  catch (err) {
    if (request===folderRequest) $("current").textContent = err.message+"，请返回根目录";
    return;
  }
  if (request!==folderRequest || !picker.open) return;
  const {current,parent,dirs} = listing;
  $("current").textContent = current || "根目录";
  $("selectFolder").disabled = !current;
  $("selectFolder").onclick = () => { $("directory").value=current; picker.close(); };
  $("up").disabled = !current;
  $("up").onclick = () => browse(parent);
  $("folders").innerHTML = dirs.map(d=>`<button>${icon("folder")}<span class="truncate">${esc(d.name)}</span></button>`).join("") || "<small>没有可浏览的子目录</small>";
  $("folders").querySelectorAll("button").forEach((b,i)=>b.onclick=()=>browse(dirs[i].path));
  $("folders").scrollTop = 0;
}
$("roots").onclick = () => browse("");
async function refreshWorkspace() {
  const bar = $("workspace"), request = ++workspaceRequest;
  bar.hidden = !group;
  if (!group?.workspace_path) {
    inspector.close();
    bar.innerHTML = `<button id="bind">${icon("folder")}纯聊天模式 · 点击绑定项目目录以启用代码协作</button>`;
    $("bind").onclick = () => { edit(false,group); openPicker(); };
    return;
  }
  bar.innerHTML = `${icon("folder")}<span class="truncate" title="${esc(group.workspace_path)}">${esc(group.workspace_path)}</span>
    <span id="gitState">检查中…</span><button id="inspect" hidden>查看改动</button>
    <button id="rescan" title="刷新工作区">${icon("refresh")}</button><button id="bind">更换目录</button>`;
  $("bind").onclick = () => { edit(false,group); openPicker(); };
  $("rescan").onclick = refreshWorkspace;
  const ws = await api(url()+"/workspace");
  if (request!==workspaceRequest) return;
  $("gitState").innerHTML = !ws.exists ? '<span class="error">目录不可用 · 仅聊天</span>' :
    !ws.is_git ? "非 Git 仓库" : `<span class="pill read truncate">${esc(ws.branch)}</span>
    <span class="pill ${ws.dirty_count?"edit":"dev"}">${ws.dirty_count?ws.dirty_count+" 个改动":"工作区干净"}</span>`;
  $("inspect").hidden = !ws.is_git;
  $("inspect").onclick = () => showChanges(ws);
  if (inspector.open) showChanges(ws);
}
function showChanges(ws) {
  const files = $("files");
  const selected = files.querySelector(".chosen")?.title;
  ++diffRequest;
  if (!inspector.open) inspector.showModal();
  $("diffTitle").textContent = ws.name+" · 工作区改动";
  $("diffInfo").textContent = ws.dirty_count>ws.changes.length?"仅列出前 50 个文件":"";
  files.innerHTML = ws.changes.map(c=>`<button title="${esc(c.path)}"><code>${esc(c.status)}</code>${esc(c.path)}</button>`).join("");
  $("diff").textContent = ws.is_git?"工作区干净":"Git 仓库不可用";
  files.querySelectorAll("button").forEach((b,i)=>b.onclick=async()=>{
    const request = ++diffRequest;
    files.querySelector(".chosen")?.classList.remove("chosen");
    b.classList.add("chosen");
    const pane = $("diff");
    pane.textContent = "正在读取…";
    try {
      const data = await api(url()+"/workspace/diff?file="+encodeURIComponent(ws.changes[i].path));
      if (request!==diffRequest) return;
      pane.textContent = (data.diff || "没有可显示的文本改动") + (data.truncated?"\n\n… 已截断":"");
      pane.scrollTo(0,0);
    } catch (err) { if (request===diffRequest) pane.textContent = err.message; }
  });
  (Array.from(files.children).find(b=>b.title===selected) || files.firstElementChild)?.click();
}
load(+localStorage.getItem("atoa.group"));
$("check").click();
