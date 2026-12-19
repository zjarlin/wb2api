/* 注册机面板：代理池 / 接码平台 / 批量注册。
 *
 * 三条约定（不是为了整齐，是为了不出现「界面显示成功、实际没生效」）：
 * 1. 每个写操作都要把**服务端返回的权威快照**重绘回来 —— 乐观更新在
 *    「导入 20 条只成功 17 条」这种场景下必然对不上。
 * 2. 进度靠轮询，但页面隐藏时自动停轮（用户切走了就不该继续打接口）。
 * 3. 所有用户可见文本一律转义；spec 是用户粘进来的任意 JSON，绝不能直接插 HTML。
 */
window.WBRegister = (() => {
  const e = v => String(v ?? "").replace(/[&<>"']/g,
    c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const num = v => Number(v || 0).toLocaleString("zh-CN");
  const $safe = id => document.getElementById(id);

  const STEP_LABELS = {
    select_proxy: "分配出口", get_phone: "取号", start_login: "铺授权链",
    send_sms: "上游发码", poll_code: "等验证码", verify: "校验凭证",
    store: "入池", done: "完成", retry: "重试", release: "释放号码",
  };
  const KIND_LABELS = {
    sms_no_provider: "无可用接码平台", sms_no_phone: "平台无号",
    sms_no_code: "平台收不到码", sms_release: "释放号码失败",
    login_start: "铺授权链失败", sms_send: "上游发码失败",
    verify_timeout: "等码超时", verify_reject: "上游拒绝验证码",
    credential_invalid: "凭证校验不过", duplicate: "号已存在",
    proxy_dead: "代理不可用", config: "配置问题", need_captcha: "需人工验证", stopped: "已停止",
    internal: "内部错误",
  };

  let state = { overview: null, timer: null, busy: false, providers: [],
    batches: [], sources: [], templates: [], templateId: "", testProjects: [] };

  async function request(path, options) {
    const res = await api(path, options);
    const { ok, data } = await safeJson(res);
    if (!ok) {
      const detail = data && data.detail;
      const msg = (detail && (detail.message || detail)) || `HTTP ${res.status}`;
      const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
      err.code = detail && detail.code;
      throw err;
    }
    return data;
  }
  const json = (method, body) => ({
    method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const warn = (id, text, kind = "warn") => {
    const host = $safe(id);
    if (!host) return;
    if (!text) { host.classList.add("hidden"); host.innerHTML = ""; return; }
    host.classList.remove("hidden");
    host.style.borderColor = kind === "err" ? "var(--danger,#dc2626)" : "";
    host.textContent = text;
  };

  /* ---------------- 渲染 ---------------- */

  /* 统计卡沿用全局 statCard（index.html 里定义，产出 .stat 结构）。
     自己造 .stat-cell 会导致 .stat-grid 里没有卡片样式 —— 只落到裸文字。 */
  function stat(label, value, sub, tone) {
    if (typeof window.statCard === "function") {
      return window.statCard(label, value, { sub, tone });
    }
    return `<div class="stat"><div class="stat-label">${e(label)}</div>` +
      `<div class="stat-value">${e(value)}</div>` +
      (sub ? `<div class="stat-sub">${e(sub)}</div>` : "") + `</div>`;
  }

  function renderStats(ov) {
    const px = ov.proxies || {};
    const host = $safe("regStats");
    if (!host) return;
    const providers = ov.providers || [];
    const sources = ov.sources || [];
    const expired = px.expired || 0;
    host.innerHTML = [
      stat("可用出口", num(px.usable),
        `共 ${num(px.total)} 条 · 健康 ${num(px.healthy)}` +
        (expired ? ` · 过期 ${num(expired)}` : "")),
      stat("出口 IP", num(px.exit_ips), "体检后回显真实出网 IP"),
      stat("已注册", num(ov.registered_total), "本机累计成功入池"),
      stat("接码平台", num(providers.length),
        `启用 ${num(providers.filter(p => p.enabled).length)} 个` +
        (sources.length ? ` · 动态源 ${num(sources.length)}` : "")),
    ].join("");
  }

  const PROXY_KIND_LABELS = { static: "固定", tunnel: "隧道", api: "提取" };

  function renderProxies(ov) {
    const px = ov.proxies || {};
    const stats = $safe("regProxyStats");
    if (stats) {
      stats.innerHTML = [
        stat("总数", num(px.total)), stat("可用", num(px.usable)),
        stat("健康", num(px.healthy)),
        stat("已判死", num(px.dead), "连续失败 3 次后置死"),
      ].join("");
    }
    const body = $safe("regProxyBody");
    if (!body) return;
    const items = px.items || [];
    body.innerHTML = items.map(row => {
      const healthClass = row.health === "healthy" ? "reg-ok"
        : row.health === "dead" ? "reg-bad" : "reg-idle";
      const kindLabel = PROXY_KIND_LABELS[row.kind] || row.kind || "固定";
      const kindHint = row.kind === "tunnel"
        ? (row.shared_exit ? "共享出口（未配会话模板）" : "每号独立会话")
        : (row.kind === "api" ? "按提取 TTL 过期" : "");
      const expireText = row.expired
        ? `<span class="reg-badge reg-bad">已过期</span>`
        : (row.expire_at ? fmtTime(row.expire_at) : "—");
      return `<tr>
        <td class="font-mono text-xs">${e(row.url)}</td>
        <td>${e(row.label || "—")}<div class="text-xs" style="color:var(--fg-subtle)">${e(row.region || "")}</div></td>
        <td>${e(kindLabel)}${kindHint ? `<div class="text-xs" style="color:var(--fg-subtle)">${e(kindHint)}</div>` : ""}</td>
        <td><span class="reg-badge ${healthClass}">${e(row.cooling ? "冷却中" : (row.health || "未检"))}</span></td>
        <td class="text-right font-mono">${row.latency_ms == null ? "—" : e(row.latency_ms) + "ms"}</td>
        <td class="font-mono text-xs">${e(row.exit_ip || "—")}</td>
        <td class="text-xs">${expireText}</td>
        <td class="text-right font-mono">${num(row.ok_count)}/${num(row.fail_count)}</td>
        <td class="text-right font-mono">${num(row.use_count)}</td>
        <td class="whitespace-nowrap">
          <button class="console-btn quiet" onclick="WBRegister.toggleProxy(${row.id})">${row.enabled ? "停用" : "启用"}</button>
          <button class="console-btn quiet" onclick="WBRegister.checkOne(${row.id})">体检</button>
          <button class="console-btn quiet" onclick="WBRegister.removeProxy(${row.id})">删除</button>
        </td>
      </tr>`;
    }).join("") || `<tr><td colspan="10" class="text-center py-4" style="color:var(--fg-subtle)">还没有代理。每号一个出口能显著降低被动风险；留空则走服务器直连。</td></tr>`;
  }

  /* ---------------- 动态提取源 ---------------- */

  function renderSources(ov) {
    state.sources = ov.sources || [];
    const body = $safe("regSourceBody");
    if (!body) return;
    body.innerHTML = state.sources.map(s => {
      const okCls = s.last_ok ? "reg-ok" : (s.last_error ? "reg-bad" : "reg-idle");
      const okText = s.last_ok ? "正常" : (s.last_error ? "失败" : "未拉取");
      const detail = s.last_error
        ? `<div class="text-xs" style="color:var(--danger,#dc2626)">${e(s.last_error)}</div>`
        : `<div class="text-xs" style="color:var(--fg-subtle)">上次新增 ${num(s.last_added)} / 解析 ${num(s.last_total)}</div>`;
      return `<tr>
        <td><span class="font-medium">${e(s.name)}</span>
          <div class="text-xs" style="color:var(--fg-subtle)">${e(s.kind === "api" ? "提取式（带 TTL）" : "隧道式")}${s.enabled ? "" : " · 已停用"}</div></td>
        <td class="text-xs">${e(s.fmt)}${s.json_path ? ` · ${e(s.json_path)}` : ""}</td>
        <td class="text-right font-mono">${s.interval_s ? e(s.interval_s) + "s" : "手动"}</td>
        <td class="text-right font-mono">${s.ttl_s ? e(s.ttl_s) + "s" : "—"}</td>
        <td><span class="reg-badge ${okCls}">${e(okText)}</span>${detail}</td>
        <td class="text-xs">${s.last_pull_at ? fmtTime(s.last_pull_at) : "—"}
          ${s.due ? `<div class="text-xs" style="color:var(--fg-subtle)">待补货</div>` : ""}</td>
        <td class="whitespace-nowrap">
          <button class="console-btn quiet" onclick="WBRegister.pullSource(${s.id})">立即拉取</button>
          <button class="console-btn quiet" onclick="WBRegister.toggleSource(${s.id})">${s.enabled ? "停用" : "启用"}</button>
          <button class="console-btn quiet" onclick="WBRegister.fillSource(${s.id})">载入</button>
          <button class="console-btn quiet" onclick="WBRegister.removeSource(${s.id}, '${e(s.name)}')">删除</button>
        </td>
      </tr>`;
    }).join("") || `<tr><td colspan="7" class="text-center py-4" style="color:var(--fg-subtle)">还没有动态源。提取式代理（一批 ip:port + TTL）和隧道式入口都在这里配：填提取地址、选格式、定 TTL，后台按周期自动补货。</td></tr>`;
  }

  function renderProviders(ov) {
    state.providers = ov.providers || [];
    const body = $safe("regProviderBody");
    if (!body) return;
    body.innerHTML = state.providers.map((p, i) => {
      const stateText = p.cooling ? "熔断中" : (p.state === "error" ? "异常" : "正常");
      const stateCls = p.state === "error" || p.cooling ? "reg-bad" : "reg-ok";
      const probe = p.last_probe_msg
        ? `<div class="text-xs" style="color:var(--fg-subtle)">${e(p.last_probe_msg)}${p.last_probe_ms != null ? ` · ${e(p.last_probe_ms)}ms` : ""}</div>`
        : `<div class="text-xs" style="color:var(--fg-subtle)">未自检</div>`;
      return `<tr>
        <td><span class="font-medium">${e(p.name)}</span>
          <div class="text-xs" style="color:var(--fg-subtle)">${e(p.kind)}${p.has_token ? " · 已配 token" : ""}</div></td>
        <td>${e(p.kind === "manual" ? "人工" : "通用 HTTP")}</td>
        <td><span class="reg-badge ${stateCls}">${e(stateText)}</span>
          ${p.last_error ? `<div class="text-xs reg-err-text">${e(p.last_error)}</div>` : ""}</td>
        <td>${probe}</td>
        <td class="text-right font-mono">${num(p.ok_count)}/${num(p.fail_count)}</td>
        <td class="whitespace-nowrap">
          <button class="console-btn quiet" onclick="WBRegister.probe(${i})">自检</button>
          ${p.kind === "manual" ? `<button class="console-btn quiet" onclick="WBRegister.pushInbox()">填码</button>` : ""}
          <button class="console-btn quiet" onclick="WBRegister.showLogs(${p.id})">调用日志</button>
          <button class="console-btn quiet" onclick="WBRegister.toggleProvider(${i})">${p.enabled ? "停用" : "启用"}</button>
          <button class="console-btn quiet" onclick="WBRegister.removeProvider(${p.id},'${e(p.name)}')">删除</button>
        </td>
      </tr>`;
    }).join("") || `<tr><td colspan="6" class="text-center py-4" style="color:var(--fg-subtle)">还没有接码平台。点上方「插入示例」看适配结构，按你实际用的平台填 4 个端点即可。</td></tr>`;

    // 人工填码那一行只在「有启用中的人工平台」时出现：没有它就不该占版面
    const manual = state.providers.find(p => p.kind === "manual" && p.enabled);
    const row = $safe("regInboxRow");
    if (row) row.classList.toggle("hidden", !manual);
    const hint = $safe("regInboxHint");
    if (hint) hint.textContent = manual ? `投递给「${manual.name}」` : "";
  }

  function renderBatches(ov) {    state.batches = ov.batches || [];
    const body = $safe("regBatchesBody");
    if (!body) return;
    body.innerHTML = state.batches.map(b => {
      const cls = b.status === "finished" ? (b.failed ? "reg-idle" : "reg-ok")
        : b.status === "running" ? "reg-idle" : "reg-bad";
      const kinds = (b.summary && b.summary.fail_kinds) || [];
      const kindText = kinds.length
        ? `<div class="text-xs" style="color:var(--fg-subtle)">${kinds.map(([k, v]) => `${e(KIND_LABELS[k] || k)}×${v}`).join("、")}</div>` : "";
      return `<tr>
        <td>#${b.id}</td>
        <td><span class="reg-badge ${cls}">${e(b.status)}</span>${kindText}</td>
        <td class="font-mono">${num(b.success)}/${num(b.failed)}</td>
        <td class="text-xs">${b.started_at ? e(fmtTime(b.started_at)) : "—"}</td>
        <td class="text-xs">${b.finished_at ? e(fmtTime(b.finished_at)) : "—"}</td>
        <td><button class="console-btn quiet" onclick="WBRegister.showBatch(${b.id})">明细</button></td>
      </tr>`;
    }).join("") || `<tr><td colspan="6" class="text-center py-4" style="color:var(--fg-subtle)">还没有批次</td></tr>`;
  }

  function renderProgress(ov) {
    const box = $safe("regProgress");
    const bar = $safe("regProgressBar");
    const title = $safe("regProgressTitle");
    const meta = $safe("regProgressMeta");
    const phase = $safe("regProgressPhase");
    const body = $safe("regItemsBody");
    const prog = ov.progress || {};
    const job = prog.job;
    if (!job) {
      if (box) box.classList.add("hidden");
      if (body) body.innerHTML = "";
      return;
    }
    if (box) box.classList.remove("hidden");
    const pct = Math.max(0, Math.min(100, Number(job.percent || 0)));
    if (bar) bar.style.width = pct + "%";
    if (title) title.textContent = job.title || "批量注册";
    if (meta) meta.textContent = `${job.done}/${job.total} · ${job.status}` +
      (job.elapsed_s ? ` · ${Math.round(job.elapsed_s)}s` : "");
    if (phase) {
      const cur = job.task_current || "";
      const parts = [];
      if (job.phase) parts.push(`阶段：${job.phase}`);
      if (cur) parts.push(`在跑：${cur}`);
      if (job.result && job.result.fail_kinds && job.result.fail_kinds.length) {
        parts.push("失败归因：" + job.result.fail_kinds.map(([k, v]) =>
          `${KIND_LABELS[k] || k}×${v}`).join("、"));
      }
      if (job.error) parts.push("错误：" + job.error);
      phase.textContent = parts.join(" · ");
    }
    const items = job.items || [];
    if (body) {
      body.innerHTML = items.slice().reverse().map(it => {
        const step = STEP_LABELS[it.step] || it.step || "";
        const result = it.ok
          ? `<span class="reg-badge reg-ok">成功</span>`
          : `<span class="reg-badge reg-bad">${e(KIND_LABELS[it.error_kind] || it.error_kind || "失败")}</span>`;
        const manual = it.manual_url
          ? `<a class="console-btn quiet" style="margin-left:6px" href="${e(it.manual_url)}" target="_blank" rel="noopener noreferrer">人工验证</a>`
          : "";
        return `<tr>
          <td>#${e(it.idx)}</td>
          <td class="font-mono">${e(it.phone || "—")}</td>
          <td>${e(it.provider || "—")}</td>
          <td>${e(it.proxy || "直连")}</td>
          <td>${e(step)}</td>
          <td>${result}${manual}</td>
          <td class="text-right font-mono">${it.duration_ms ? Math.round(it.duration_ms / 1000) + "s" : "—"}</td>
          <td class="text-xs">${e(it.error_msg || (it.ok ? "已入池" : ""))}</td>
        </tr>`;
      }).join("");
    }
  }

  const STATE_BADGES = ["regStateBadge", "proxyStateBadge", "smsStateBadge"];

  /**
   * 三个面板（注册机 / 代理池 / 接码平台）共用同一份总开关状态。
   * 徽章按 id 逐个写，提示条按 data-reg-tip 统一切换 —— 少写一个面板
   * 就会出现「注册机说未启用、代理池说已启用」的自相矛盾。
   */
  function setEnabled(on) {
    STATE_BADGES.forEach(id => {
      const b = $safe(id);
      if (!b) return;
      b.textContent = on ? "已启用" : "未启用";
      b.className = "reg-badge " + (on ? "reg-ok" : "reg-bad");
    });
    document.querySelectorAll("[data-reg-tip], #regDisabledTip").forEach(tip => {
      // 启用时加 hidden（收起提示），未启用时显示 —— 与徽章状态同源
      tip.classList.toggle("hidden", !!on);
    });
  }

  function renderDeps(ov) {
    const host = $safe("regDepsHint");
    if (!host) return;
    const px = ov.proxies || {};
    const providers = ov.providers || [];
    const on = providers.filter(p => p.enabled).length;
    host.textContent = `当前可用出口 ${num(px.usable)} 条 · 启用平台 ${num(on)} 个`;
  }

  function render(ov) {
    state.overview = ov;
    setEnabled(!!ov.enabled);
    const dot = $safe("sideRegisterDot");
    if (dot) {
      const running = ov.running ? 1 : 0;
      dot.textContent = String(running);
      dot.classList.toggle("hidden", !running);
    }
    renderStats(ov);
    renderDeps(ov);
    renderProxies(ov);
    renderSources(ov);
    renderProviders(ov);
    renderBatches(ov);
    renderProgress(ov);
  }

  /* ---------------- 轮询 ---------------- */

  function stopPolling() {
    if (state.timer) { clearTimeout(state.timer); state.timer = null; }
  }

  function schedulePoll() {
    stopPolling();
    if (document.hidden) return;
    state.timer = setTimeout(async () => {
      try {
        const ov = await request("/api/register/overview");
        render(ov);
        if (ov.running) schedulePoll();
      } catch (err) {
        // 403（未启用）不必反复打；其它错误下轮再试。
        if (err.code !== "register_disabled") schedulePoll();
      }
    }, 2500);
  }

  async function load() {
    try {
      const ov = await request("/api/register/overview");
      render(ov);
      if (ov.running) schedulePoll();
      return ov;
    } catch (err) {
      if (err.code === "register_disabled") {
        // 未启用时 overview 本身也会 403：退回只显示提示条，不报错弹窗。
        setEnabled(false);
        return null;
      }
      toast(err.message, "err");
      return null;
    }
  }

  /* 模板清单只在首次进入时拉一次：它不随批次变化，没必要跟着 2.5s 轮询刷。 */
  async function loadTemplates(force) {
    if (state.templates.length && !force) return;
    try {
      const res = await request("/api/register/sms-templates");
      state.templates = res.items || [];
      if (!state.templateId && state.templates.length) {
        // 默认停在第一个「推荐」模板，但**不自动填表单** —— 用户没点之前
        // 不该出现一个看起来已经配好的假象。
        state.templateId = "";
      }
      renderTemplates();
    } catch (err) {
      const box = $safe("regTemplateList");
      if (box) box.innerHTML = `<span class="text-xs" style="color:var(--fg-subtle)">模板读取失败：${e(err.message)}</span>`;
    }
  }

  function enter() {
    load();
    loadTemplates(true);
  }

  /* ---------------- 代理池操作 ---------------- */

  async function addProxies() {
    const lines = ($safe("regProxyLines")?.value || "").trim();
    if (!lines) { toast("先粘贴代理列表", "err"); return; }
    const kind = $safe("regProxyKind")?.value || "static";
    const ttl = Number($safe("regProxyTtl")?.value || 0);
    const tpl = ($safe("regProxyTpl")?.value || "").trim();
    if (kind === "tunnel" && !tpl) {
      // 不拦，只提醒：有的场景就是要所有号共享一个出口。
      toast("隧道型未填会话模板：所有号会共用同一出口", "err");
    }
    try {
      const res = await request("/api/register/proxies", json("POST", {
        lines,
        label: $safe("regProxyLabel")?.value || "",
        region: $safe("regProxyRegion")?.value || "",
        kind, session_tpl: tpl, ttl_s: ttl > 0 ? ttl : 0,
      }));
      const msg = `导入 ${res.added} 条，跳过重复 ${res.skipped} 条` +
        (res.invalid_count ? `，格式错误 ${res.invalid_count} 条` : "");
      toast(msg, res.invalid_count ? "err" : "ok");
      if ($safe("regProxyLines")) $safe("regProxyLines").value = "";
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  /* ---------------- 动态源操作 ---------------- */

  function sourcePayload() {
    const v = id => ($safe(id)?.value || "").trim();
    const n = id => Number($safe(id)?.value || 0);
    return {
      name: v("regSourceName"),
      pull_url: v("regSourceUrl"),
      // 空 = 不传（后端 null 表示「保留原值」）；创建时后端会补成 "{}"。
      pull_headers: v("regSourceHeaders") || null,
      fmt: $safe("regSourceFmt")?.value || "txt",
      json_path: v("regSourcePath"),
      ip_field: v("regSourceIpField"),
      port_field: v("regSourcePortField"),
      user_field: v("regSourceUserField"),
      pass_field: v("regSourcePassField"),
      scheme: v("regSourceScheme"),
      label: v("regSourceLabel"),
      region: v("regSourceRegion"),
      interval_s: n("regSourceInterval"),
      ttl_s: n("regSourceTtl"),
      count_limit: n("regSourceCount"),
    };
  }

  async function saveSource() {
    const payload = sourcePayload();
    if (!payload.name) { toast("先填源名称", "err"); return; }
    if (!payload.pull_url) { toast("先填提取地址", "err"); return; }
    const editing = Number($safe("regSourceId")?.value || 0);
    try {
      if (editing) {
        await request(`/api/register/sources/${editing}`, json("PATCH", payload));
        toast("已更新提取源");
      } else {
        await request("/api/register/sources", json("POST", payload));
        toast("已保存提取源");
      }
      const idBox = $safe("regSourceId");
      if (idBox) idBox.value = "";
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  function fillSource(id) {
    const s = state.sources.find(x => x.id === id);
    if (!s) return;
    const set = (el, val) => { if ($safe(el)) $safe(el).value = val ?? ""; };
    set("regSourceId", s.id);
    set("regSourceName", s.name);
    set("regSourceUrl", s.pull_url);
    set("regSourcePath", s.json_path);
    set("regSourceIpField", s.ip_field);
    set("regSourcePortField", s.port_field);
    set("regSourceUserField", s.user_field);
    set("regSourcePassField", s.pass_field);
    set("regSourceScheme", s.scheme);
    set("regSourceLabel", s.label);
    set("regSourceRegion", s.region);
    set("regSourceInterval", s.interval_s);
    set("regSourceTtl", s.ttl_s);
    set("regSourceCount", s.count_limit);
    if ($safe("regSourceFmt")) $safe("regSourceFmt").value = s.fmt;
    // 请求头是只写字段（可能含 token），接口不回显；这里不动输入框，
    // 用户改完直接保存会覆盖成当前框里的内容，所以给一句明示。
    toast(`已载入「${s.name}」；请求头不回显，留空则保留原值`);
  }

  async function pullSource(id) {
    try {
      const res = await request(`/api/register/sources/${id}/pull`, { method: "POST" });
      const r = res.result || {};
      toast(r.ok ? `拉取成功：解析 ${r.total} 条，新增 ${r.added}` : `拉取失败：${r.error || "未知原因"}`,
        r.ok ? "ok" : "err");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function pullAllSources() {
    try {
      const res = await request("/api/register/sources/pull-all", { method: "POST" });
      const added = (res.results || []).reduce((a, r) => a + (r.added || 0), 0);
      const failed = (res.results || []).filter(r => !r.ok).length;
      toast(`已拉取 ${(res.results || []).length} 个源，新增 ${added} 条` +
        (failed ? `，${failed} 个失败` : ""), failed ? "err" : "ok");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function toggleSource(id) {
    const s = state.sources.find(x => x.id === id);
    if (!s) return;
    try {
      await request(`/api/register/sources/${id}`, json("PATCH", { enabled: s.enabled ? 0 : 1 }));
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function removeSource(id, name) {
    if (!await uiConfirm({ title: "删除提取源",
      message: `确认删除提取源「${name || id}」？已灌入的代理不会被删除。` })) return;
    try {
      await request(`/api/register/sources/${id}`, { method: "DELETE" });
      toast("已删除");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function toggleProxy(id) {
    const row = (state.overview?.proxies?.items || []).find(x => x.id === id);
    try {
      await request(`/api/register/proxies/${id}`, json("PATCH",
        { enabled: row && row.enabled ? 0 : 1 }));
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function removeProxy(id) {
    if (!await uiConfirm({ title: "删除代理", message: "确认删除这条出口？" })) return;
    try {
      await request(`/api/register/proxies/${id}`, { method: "DELETE" });
      toast("已删除");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function checkOne(id) {
    try {
      const res = await request("/api/register/proxies/check?ids=" + id + "&wait=true",
        { method: "POST" });
      const one = (res.check?.result || [])[0];
      toast(one ? `体检：${one.health}${one.latency_ms ? ` ${one.latency_ms}ms` : ""}` : "体检完成");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function checkProxies() {
    try {
      const res = await request("/api/register/proxies/check", { method: "POST" });
      toast(res.started ? "已开始后台体检，稍后刷新看结果" : "体检正在进行中");
      schedulePoll();
    } catch (err) { toast(err.message, "err"); }
  }

  async function clearDead() {
    if (!await uiConfirm({ title: "清理失效出口", message: "删除所有被判死的代理？" })) return;
    try {
      const res = await request("/api/register/proxies/clear-dead", { method: "POST" });
      toast(`已清理 ${res.removed} 条`);
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function exportProxies() {
    try {
      const res = await request("/api/register/proxies/export");
      const blob = new Blob([res.text || ""], { type: "text/plain;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "wb2api-proxies.txt";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      toast(`导出 ${res.total} 条`);
    } catch (err) { toast(err.message, "err"); }
  }

  /* ---------------- 接码平台：向导（选模板 → 测连 → 保存） ---------------- */

  function currentTemplate() {
    return state.templates.find(t => t.id === state.templateId) || null;
  }

  function renderTemplates() {
    const box = $safe("regTemplateList");
    if (!box) return;
    if (!state.templates.length) {
      box.innerHTML = `<span class="text-xs" style="color:var(--fg-subtle)">没读到模板，可在「高级」里手写 spec</span>`;
      return;
    }
    box.innerHTML = state.templates.map(t => `
      <button type="button" class="reg-tpl${t.id === state.templateId ? " on" : ""}"
              onclick="WBRegister.pickTemplate('${t.id}')">
        <span class="reg-tpl-name">${e(t.name)}${t.badge ? `<i>${e(t.badge)}</i>` : ""}</span>
        <span class="reg-tpl-desc">${e(t.tagline || "")}</span>
      </button>`).join("");
    const hint = $safe("regTemplateHint");
    const tpl = currentTemplate();
    if (hint) hint.textContent = tpl ? (tpl.desc || "") : "";
  }

  function pickTemplate(id) {
    const tpl = state.templates.find(t => t.id === id);
    if (!tpl) return;
    state.templateId = id;
    state.testProjects = [];
    const set = (key, val) => { const el = $safe(key); if (el) el.value = val; };
    set("regProviderKind", tpl.kind || "generic");
    set("regProviderBase", tpl.base_url || "");
    set("regProviderName", tpl.defaults?.name || tpl.name || "");
    set("regProviderProject", tpl.defaults?.project_id || "");
    set("regProviderEngine", tpl.defaults?.engine || "");
    // 选模板不往 textarea 里灌 spec：保持「没手改」状态，保存时由后端按模板生成。
    set("regProviderSpec", "");
    set("regProviderKeyword", tpl.defaults?.keyword || "");
    const box = $safe("regTestResult");
    if (box) { box.classList.add("hidden"); box.innerHTML = ""; }
    const result = $safe("regSpecResult");
    if (result) result.classList.add("hidden");
    renderTemplates();
  }

  function clearSpec() {
    const spec = $safe("regProviderSpec");
    if (spec) spec.value = "";
    const box = $safe("regSpecResult");
    if (box) box.classList.add("hidden");
    toast("已清空 spec，保存时改用所选模板");
  }

  async function testProvider() {
    const btn = $safe("regTestBtn");
    const box = $safe("regTestResult");
    const template = state.templateId || "";
    const spec = ($safe("regProviderSpec")?.value || "").trim();
    const payload = {
      template: spec ? "" : template,
      spec,
      base_url: ($safe("regProviderBase")?.value || "").trim(),
      token: ($safe("regProviderToken")?.value || "").trim(),
      keyword: ($safe("regProviderKeyword")?.value || "").trim(),
    };
    if (!payload.template && !payload.spec) { toast("先在上面选一个平台", "err"); return; }
    if (btn) btn.disabled = true;
    if (box) { box.classList.remove("hidden"); box.innerHTML = `<span class="hint">正在连接…</span>`; }
    try {
      const res = await request("/api/register/sms-test", json("POST", payload));
      state.testProjects = res.projects || [];
      if (!box) return;
      const okHead = res.ok
        ? `<span class="reg-badge reg-ok">连通</span><span>${e(res.message || "")}</span>`
        : `<span class="reg-badge reg-bad">失败</span><span>${e(res.message || "")}</span>`;
      const pools = state.testProjects.length
        ? `<div class="reg-pool-list">${state.testProjects.map(p => `
             <button type="button" class="reg-pool" onclick="WBRegister.usePool('${e(p.id)}')">
               <b>${e(p.name || p.id)}</b><i>${e(p.id)}</i>
             </button>`).join("")}</div>
           <p class="reg-note">点一个卡池就会填进上面的「卡池 ID」</p>`
        : `<p class="reg-note">${res.ok ? "接口通了，但没列出卡池（有的平台不给列表，直接填卡池 ID 即可）" : "按上面的提示改 Token / 接口地址再试"}</p>`;
      box.innerHTML = `<div class="reg-test-head">${okHead}<span class="hint">${res.ms || 0}ms</span></div>${pools}`;
      if (res.ok) {
        toast(state.testProjects.length ? `连上了，看到 ${state.testProjects.length} 个卡池` : "连上了");
      } else { toast(res.message || "连接失败", "err"); }
    } catch (err) {
      if (box) box.innerHTML = `<div class="reg-test-head"><span class="reg-badge reg-bad">失败</span><span>${e(err.message)}</span></div>`;
      toast(err.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function usePool(id) {
    const el = $safe("regProviderProject");
    if (el) el.value = id;
    toast("已填入卡池 " + id);
  }

  function kindChanged() {
    const manual = $safe("regProviderKind")?.value === "manual";
    const spec = $safe("regProviderSpec");
    if (spec) {
      spec.disabled = manual;
      spec.placeholder = manual ? "人工模式无需 spec" : "点「插入示例」看结构";
    }
  }

  async function insertExample(kind) {
    try {
      const res = await request("/api/register/sms-spec-example?kind=" + encodeURIComponent(kind));
      const spec = $safe("regProviderSpec");
      if (spec) spec.value = res.spec;
      toast("已插入示例，按实际平台改端点与字段路径");
    } catch (err) { toast(err.message, "err"); }
  }

  async function validateSpec() {
    const spec = $safe("regProviderSpec")?.value || "";
    if (!spec.trim()) { toast("spec 为空", "err"); return; }
    try {
      const res = await request("/api/register/providers/validate", json("POST", { spec }));
      const box = $safe("regSpecResult");
      if (box) { box.classList.remove("hidden"); box.textContent = res.spec; }
      toast("spec 校验通过（右侧是补全默认值后的结果）");
    } catch (err) {
      const box = $safe("regSpecResult");
      if (box) { box.classList.remove("hidden"); box.textContent = err.message; }
      toast(err.message, "err");
    }
  }

  async function saveProvider() {
    const name = ($safe("regProviderName")?.value || "").trim();
    if (!name) { toast("平台名称必填", "err"); return; }
    const kind = $safe("regProviderKind")?.value || "generic";
    const spec = ($safe("regProviderSpec")?.value || "").trim();
    const body = {
      name, kind,
      spec: kind === "manual" ? "" : spec,
      token: $safe("regProviderToken")?.value || "",
      default_project_id: $safe("regProviderProject")?.value || "",
      default_engine: $safe("regProviderEngine")?.value || "",
      base_url: ($safe("regProviderBase")?.value || "").trim(),
      enabled: 1,
    };
    // 手改过 spec 就按 spec 存；没改过就让后端按模板生成 —— 少一次「前端拼 spec」的分叉。
    if (kind !== "manual" && !spec && state.templateId) body.template = state.templateId;
    try {
      const res = await request("/api/register/providers", json("POST", body));
      toast(res.item?.has_token
        ? "已保存。回「注册机」页就能开跑"
        : "已保存，但这个平台没有 Token，取号可能失败");
      if ($safe("regProviderName")) $safe("regProviderName").value = "";
      if ($safe("regProviderSpec")) $safe("regProviderSpec").value = "";
      if ($safe("regProviderToken")) $safe("regProviderToken").value = "";
      const box = $safe("regTestResult");
      if (box) box.classList.add("hidden");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function toggleProvider(index) {
    const p = state.providers[index];
    if (!p) return;
    try {
      await request(`/api/register/providers/${p.id}`, json("PATCH", { enabled: p.enabled ? 0 : 1 }));
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function removeProvider(id, name) {
    if (!await uiConfirm({
      title: "删除接码平台",
      message: `确认删除「${name}」？已跑完的调用日志会一并消失（批次记录仍保留）。`,
    })) return;
    try {
      await request(`/api/register/providers/${id}`, { method: "DELETE" });
      toast("已删除");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function probe(index) {
    const p = state.providers[index];
    if (!p) return;
    toast("正在自检（只查卡池，不取号不花钱）…");
    try {
      const res = await request(`/api/register/providers/${p.id}/probe`, { method: "POST" });
      toast(`${res.ok ? "自检通过" : "自检失败"}：${res.message}`, res.ok ? "ok" : "err");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function showLogs(id) {
    try {
      const res = await request(`/api/register/providers/${id}/logs?limit=30`);
      const box = $safe("regProviderLogs");
      if (!box) return;
      box.classList.remove("hidden");
      box.textContent = (res.items || []).map(r =>
        `[${fmtTime(r.created_at)}] ${r.action} ${r.ok ? "OK" : "FAIL"}`
        + (r.status_code ? ` http=${r.status_code}` : "")
        + (r.elapsed_ms != null ? ` ${r.elapsed_ms}ms` : "")
        + (r.phone ? ` phone=${r.phone}` : "")
        + (r.error_msg ? ` err=${r.error_kind}: ${r.error_msg}` : "")
      ).join("\n") || "（暂无调用记录）";
    } catch (err) { toast(err.message, "err"); }
  }

  /* ---------------- 注册任务 ---------------- */

  async function pushInbox() {
    const manual = (state.providers || []).find(p => p.kind === "manual" && p.enabled);
    if (!manual) { toast("先添加并启用一个「人工填码」类型的平台", "err"); return; }
    const el = $safe("regInboxCode");
    const code = (el?.value || "").replace(/\D/g, "");
    if (code.length < 4 || code.length > 8) { toast("填 4~8 位验证码", "err"); return; }
    try {
      await request(`/api/register/providers/${manual.id}/inbox?code=${encodeURIComponent(code)}`, { method: "POST" });
      if (el) el.value = "";
      toast(`验证码已投递给「${manual.name}」，正在等码的号会立刻取走`);
    } catch (err) { toast(err.message, "err"); }
  }

  async function start() {
    if (state.busy) return;
    const count = Number($safe("regCount")?.value || 1);
    const ov = state.overview || {};
    const usable = ov.proxies?.usable || 0;
    const providers = (ov.providers || []).filter(p => p.enabled);
    const phones = ($safe("regPhones")?.value || "")
      .split(/[\s,，;；、]+/).map(s => s.trim()).filter(Boolean);
    const tips = [];
    if (providers.length === 0) { toast("先添加并启用一个接码平台", "err"); return; }
    if (providers.every(p => p.kind === "manual") && phones.length === 0) {
      toast("当前只有「人工填码」平台：请在「指定手机号」里填至少一个号码", "err");
      return;
    }
    if (phones.length && phones.length < count) {
      tips.push(`只给了 ${phones.length} 个号，够跑 ${phones.length} 个，其余会转向接码平台取号`);
    }
    if (usable === 0) tips.push("代理池没有可用出口，将走服务器直连");
    if (!$safe("regStrategy") || $safe("regStrategy").value === "none") {
      tips.push("本次不走代理");
    }
    //: 号段策略要在确认框里说清 —— 选错一档的代价是整批号白取、白扣费。
    const cardType = $safe("regCardType")?.value || "all";
    const vp = (ov.virtual_prefixes || []).join("/") || "170/171/162/165/167";
    if (cardType === "physical") {
      tips.push(`只收实体号：${vp} 开头的号会立即归还并换号，连续 3 次就停`);
    } else if (cardType === "virtual") {
      tips.push(`只收虚拟号（${vp} 开头）：实体号会立即归还并换号，连续 3 次就停`);
    }
    const cost = `即将注册 ${count} 个号，每个号会占用一条接码平台的号码并产生费用。`;
    if (!await uiConfirm({
      title: "开始批量注册",
      message: cost + (tips.length ? "\n\n注意：" + tips.join("；") : ""),
    })) return;
    const body = {
      count,
      concurrency: Number($safe("regConcurrency")?.value || 0),
      interval_between: Number($safe("regInterval")?.value || 0),
      proxy_strategy: $safe("regStrategy")?.value || "round_robin",
      card_type: $safe("regCardType")?.value || "all",
      country_code: $safe("regCountry")?.value || "86",
      max_wait: Number($safe("regMaxWait")?.value || 0),
      max_retries: Number($safe("regRetries")?.value || 0),
      provider_chain: providers.map(p => p.id),
    };
    if (phones.length) body.phones = phones;
    state.busy = true;
    try {
      const res = await request("/api/register/start", json("POST", body));
      if (res.started) toast("已开始，进度会自动刷新");
      else toast("已有一批在跑，先停掉它");
      if (res.warnings && res.warnings.length) toast(res.warnings.join("；"), "err");
      await load();
      schedulePoll();
    } catch (err) { toast(err.message, "err"); }
    finally { state.busy = false; }
  }

  async function stop() {
    if (!await uiConfirm({ title: "停止批次", message: "停止后已取出的号码会尽量释放，正在跑的号跑完当前步就退出。确认停止？" })) return;
    try {
      await request("/api/register/stop", { method: "POST" });
      toast("已发送停止信号");
      await load();
    } catch (err) { toast(err.message, "err"); }
  }

  async function showBatch(id) {
    try {
      const res = await request(`/api/register/batches/${id}`);
      const lines = (res.items || []).map(it => {
        const trace = (it.trace || []).map(t =>
          `    · ${STEP_LABELS[t.step] || t.step} ${t.ok ? "OK" : "FAIL"}`
          + (t.kind ? ` ${KIND_LABELS[t.kind] || t.kind}` : "")
          + (t.msg ? ` ${t.msg}` : "")).join("\n");
        return `#${it.idx} ${it.phone || "-"} ${it.ok ? "成功" : "失败：" + (KIND_LABELS[it.error_kind] || it.error_kind || "")}`
          + `\n  provider=${it.provider || "-"} proxy=${it.proxy || "直连"} attempts=${it.attempts}`
          + (it.error_msg ? `\n  ${it.error_msg}` : "") + (trace ? "\n" + trace : "");
      }).join("\n\n");
      const box = $safe("regProviderLogs");
      if (box) {
        box.classList.remove("hidden");
        box.textContent = `批次 #${id}（${res.batch.status}，成功 ${res.batch.success} / 失败 ${res.batch.failed}）\n\n` + (lines || "（无明细）");
      }
    } catch (err) { toast(err.message, "err"); }
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.overview?.running) schedulePoll();
    if (document.hidden) stopPolling();
  });

  return {
    load, enter, addProxies, toggleProxy, removeProxy, checkOne, checkProxies,
    clearDead, exportProxies, kindChanged, insertExample, validateSpec,
    saveProvider, toggleProvider, removeProvider, probe, showLogs,
    saveSource, fillSource, pullSource, pullAllSources, toggleSource, removeSource,
    start, stop, showBatch, pushInbox,
    loadTemplates, pickTemplate, testProvider, usePool, clearSpec,
  };
})();
