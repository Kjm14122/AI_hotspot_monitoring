const state = {
  overview: null,
  notificationIds: null,
  page: 1,
  requestSequence: 0,
};

const byId = (id) => document.getElementById(id);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
}[char]));

function safeUrl(value) {
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

function showToast(message, isError = false) {
  const toast = document.createElement("div");
  toast.className = `toast${isError ? " error" : ""}`;
  toast.textContent = message;
  byId("toast-region").append(toast);
  window.setTimeout(() => toast.remove(), 4200);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    let detail = `请求失败 (${response.status})`;
    try {
      const body = await response.json();
      detail = typeof body.detail === "string" ? body.detail : detail;
    } catch {
      // Keep the HTTP status as the actionable fallback.
    }
    throw new Error(detail);
  }
  if (response.status === 204) return null;
  return response.json();
}

function timeLabel(value) {
  if (!value) return "时间未知";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "时间未知";
  const minutes = Math.max(0, Math.floor((Date.now() - date.getTime()) / 60000));
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

function fullTimestamp(value) {
  if (!value) return "时间未知";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "时间未知";
  const pad = (part) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function formatClock(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false }).format(date);
}

function evidenceLabel(status) {
  const labels = {
    primary_confirmed: ["官方一手", "official"],
    corroborated: ["多源佐证", "verified"],
    unverified: ["单源待核验", "review"],
    suspicious: ["存疑线索", "alert"],
    assessment_failed: ["AI 评估失败", "alert"],
    needs_review: ["待核验", "review"],
  };
  return labels[status] || ["待核验", "review"];
}

function compactCount(value) {
  const count = Number(value);
  return Number.isFinite(count)
    ? new Intl.NumberFormat("zh-CN", {
      notation: "compact",
      maximumFractionDigits: 1,
    }).format(count)
    : escapeHtml(value);
}

function renderMonitors(monitors) {
  const active = monitors.filter((monitor) => monitor.enabled);
  byId("watch-count").textContent = String(active.length);
  byId("metric-monitors").textContent = String(active.length).padStart(2, "0");

  byId("sidebar-monitors").innerHTML = active.length
    ? active.map((monitor) => `<div class="mini-monitor">${escapeHtml(monitor.query)}</div>`).join("")
    : '<p class="sidebar-empty">添加主题后，它们会出现在这里。</p>';

  byId("monitor-list").innerHTML = monitors.length
    ? monitors.map((monitor) => `
      <div class="monitor-item${monitor.enabled ? "" : " disabled"}">
        <span class="monitor-dot" aria-hidden="true"></span>
        <div class="monitor-details">
          <div class="monitor-query" title="${escapeHtml(monitor.query)}">${escapeHtml(monitor.query)}</div>
          <div class="monitor-kind">${monitor.kind === "topic" ? "领域 / 话题" : "关键词"}${monitor.enabled ? " · 监听中" : " · 已暂停"}</div>
        </div>
        <div class="monitor-actions">
          <button class="icon-button" type="button" data-action="toggle" data-id="${monitor.id}" data-enabled="${monitor.enabled ? "false" : "true"}" aria-label="${monitor.enabled ? "暂停" : "启用"} ${escapeHtml(monitor.query)}">${monitor.enabled ? "Ⅱ" : "▶"}</button>
          <button class="icon-button delete" type="button" data-action="delete" data-id="${monitor.id}" aria-label="删除 ${escapeHtml(monitor.query)}">×</button>
        </div>
      </div>`).join("")
    : '<p class="monitor-empty">还没有监控主题。</p>';
}

function renderStories(stories, data) {
  const counts = data.story_counts || { total: data.story_total, verified: 0 };
  byId("metric-verified").textContent = String(counts.verified || 0).padStart(2, "0");
  byId("nav-story-count").textContent = String(counts.total || 0);

  if (!stories.length) {
    const hasStories = counts.total > 0;
    byId("stories").innerHTML = hasStories
      ? '<div class="empty-state"><span class="empty-orbit" aria-hidden="true"><i></i></span><strong>没有找到匹配的发现</strong><p>调整筛选条件，或等待下一轮扫描。</p></div>'
      : '<div class="empty-state"><span class="empty-orbit" aria-hidden="true"><i></i></span><strong>雷达已就绪，等待第一束信号</strong><p>添加监控关键词或领域，然后点击“立即扫描”。<br>发现会附上来源与 AI 证据判断，不确定的信息会明确标记。</p><a href="#watchlist">先添加一个监控主题 <span aria-hidden="true">↗</span></a></div>';
    renderPagination(data);
    return;
  }

  byId("stories").innerHTML = stories.map((story, index) => {
    const [label, badge] = evidenceLabel(story.evidence_status);
    const heatScore = Math.min(100, Math.max(0, Math.round(Number(story.heat_score) || 0)));
    const relevance = Math.min(100, Math.max(0, Math.round(Number(story.relevance_score || 0) * 100)));
    const confidence = Math.min(100, Math.max(0, Math.round(Number(story.confidence_score || 0) * 100)));
    const heatTone = heatScore <= 30
      ? "muted"
      : heatScore <= 60
        ? "orange"
        : heatScore <= 85
          ? "blue"
          : "red";
    const relevanceTone = relevance > 80 ? "good" : relevance >= 50 ? "medium" : "muted";
    const importanceLabels = { critical: "紧急", high: "重要", medium: "一般", low: "较低" };
    const timestamp = story.published_at || story.first_seen_at;
    const sourceName = story.source_names?.[0]
      || story.publisher_names?.[0]
      || (safeUrl(story.url) ? new URL(safeUrl(story.url)).hostname : "未知来源");
    const sourceUrl = safeUrl(story.url) || safeUrl(story.evidence_urls?.[0]);
    const sourceCount = new Set((story.source_names || []).filter(Boolean)).size;
    const popularity = (story.source_popularity || []).flatMap((item) => (
      [["likes", "赞"], ["favorites", "藏"], ["views", "浏览"]]
        .filter(([key]) => item[key] != null)
        .map(([key, metricLabel]) => `
          <span class="engagement-item" title="${escapeHtml(item.source_name || sourceName)} · ${metricLabel}">
            <span>${metricLabel}</span><strong>${compactCount(item[key])}</strong>
          </span>`)
    )).join("");
    const reason = story.assessment_reason
      ? escapeHtml(story.assessment_reason)
      : "暂无判断依据。";
    const titleUrl = safeUrl(story.url) || safeUrl(story.evidence_urls?.[0]);
    const titleMarkup = titleUrl
      ? `<a class="story-title-link" href="${escapeHtml(titleUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(story.title)}</a>`
      : escapeHtml(story.title);
    const heatBasis = story.heat_data_available
      ? "依据可用热度信号估算"
      : "暂无热榜或互动计数，按来源覆盖度估算";

    return `
      <article class="story-card" id="story-${story.id}" style="animation-delay:${Math.min(index, 6) * 35}ms">
        <div class="story-meta">
          <div class="story-meta-main">
            <span class="story-trend" aria-hidden="true">↗</span>
            <time class="story-time" datetime="${escapeHtml(timestamp || "")}" title="${escapeHtml(fullTimestamp(timestamp))}">${escapeHtml(timeLabel(timestamp))}</time>
            ${sourceUrl
              ? `<a class="story-source-name" href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(sourceName)}</a>`
              : `<span class="story-source-name">${escapeHtml(sourceName)}</span>`}
          </div>
          <div class="story-actions" aria-label="热点操作">
            <button type="button" class="story-action" data-story-copy="link" data-story-id="${story.id}" aria-label="复制原文链接" title="复制原文链接">
              <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6.5 9.5 9.5 6.5M5.2 11.8l-1 1a2.1 2.1 0 0 1-3-3l3-3a2.1 2.1 0 0 1 3 0M10.8 4.2l1-1a2.1 2.1 0 0 1 3 3l-3 3a2.1 2.1 0 0 1-3 0"/></svg>
            </button>
            <button type="button" class="story-action" data-story-copy="title" data-story-id="${story.id}" aria-label="复制标题" title="复制标题">
              <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 3.5h12M2 6.5h12M2 9.5h8M2 12.5h6"/></svg>
            </button>
          </div>
        </div>
        <h3 class="story-title">${titleMarkup}</h3>
        <div class="story-metrics" aria-label="热点指标">
          <div class="heat-metric ${heatTone}" title="${escapeHtml(heatBasis)}">
            <span class="metric-label">热度</span>
            <span class="heat-track" role="progressbar" aria-label="综合热度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${heatScore}">
              <span class="heat-fill" style="width:${heatScore}%"></span>
            </span>
            <strong>${heatScore}</strong>
          </div>
          <span class="metric-divider" aria-hidden="true"></span>
          <span class="relevance-metric ${relevanceTone}">相关 ${relevance}%</span>
          <span class="metric-divider" aria-hidden="true"></span>
          <span class="evidence-badge ${badge}" title="AI 置信度 ${confidence}%">${label} · ${confidence}%</span>
          ${sourceCount > 1
            ? `<span class="metric-divider" aria-hidden="true"></span><span class="source-count">${sourceCount} 来源</span>`
            : ""}
          <span class="metric-divider" aria-hidden="true"></span>
          <span class="importance-badge">重要性：${escapeHtml(importanceLabels[story.importance_level] || "一般")}</span>
        </div>
        <p class="story-summary">${escapeHtml(story.summary || "暂时没有可展示的摘要。")}</p>
        <div class="story-bottom">
          <details class="story-reason">
            <summary><span class="reason-chevron" aria-hidden="true">›</span>判断依据</summary>
            <p>${reason}</p>
          </details>
          <div class="story-engagement" aria-label="互动数据">${popularity || '<span class="engagement-empty">暂无互动数据</span>'}</div>
        </div>
      </article>`;
  }).join("");
  renderPagination(data);
}

byId("stories").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-story-copy]");
  if (!button) return;

  const story = state.overview?.stories.find(
    (item) => String(item.id) === button.dataset.storyId,
  );
  if (!story) {
    showToast("无法找到这条热点，请刷新页面后重试。", true);
    return;
  }

  const copyType = button.dataset.storyCopy;
  const text = copyType === "title"
    ? story.title
    : safeUrl(story.url) || safeUrl(story.evidence_urls?.[0]);
  if (!text) {
    showToast("这条热点没有可复制的原文链接。", true);
    return;
  }

  try {
    await navigator.clipboard.writeText(text);
    showToast(copyType === "title" ? "标题已复制。" : "原文链接已复制。");
  } catch {
    showToast("复制失败，请检查浏览器剪贴板权限。", true);
  }
});

function renderPagination(data) {
  const pagination = byId("story-pagination");
  const pageCount = Number(data.story_page_count || 0);
  pagination.hidden = pageCount < 2;
  byId("story-page-info").textContent = `共 ${data.story_total || 0} 条 · 第 ${data.story_page || 1} / ${pageCount || 1} 页`;
  byId("story-prev").disabled = Number(data.story_page || 1) <= 1;
  byId("story-next").disabled = Number(data.story_page || 1) >= pageCount;
}

function replaceOptions(select, values, placeholder) {
  const selected = select.value;
  select.innerHTML = `<option value="">${escapeHtml(placeholder)}</option>`
    + values.map((value) => `<option value="${escapeHtml(value)}">${escapeHtml(value)}</option>`).join("");
  select.value = values.includes(selected) ? selected : "";
}

function renderFilterOptions(data) {
  replaceOptions(
    byId("story-monitor"),
    data.monitors.map((monitor) => monitor.query),
    "全部监控项",
  );
  const options = [
    ...(data.filter_options?.sources || []),
    ...(data.filter_options?.publishers || []),
  ];
  replaceOptions(byId("story-publisher"), [...new Set(options)].sort(), "全部来源");
}

function storyQueryParams() {
  const params = new URLSearchParams({
    search: byId("story-filter").value.trim(),
    page: String(state.page),
    page_size: "10",
    sort_by: byId("story-sort").value,
    monitor: byId("story-monitor").value,
    source: byId("story-publisher").value,
    importance: byId("story-importance").value,
    time_range: byId("story-time-range").value,
    email_status: byId("story-email-status").value,
  });
  for (const [key, value] of [...params.entries()]) {
    if (!value) params.delete(key);
  }
  return params;
}

function renderSources(sources) {
  const okay = sources.filter((source) => source.status === "ok").length;
  byId("metric-sources").textContent = String(okay).padStart(2, "0");
  byId("source-total").textContent = String(sources.length).padStart(2, "0");
  byId("metric-source-caption").textContent = sources.length ? `${okay} 个来源最近可用` : "等待首次扫描";
  byId("source-list").innerHTML = sources.length
    ? sources.map((source) => {
      const tone = {
        ok: "ok",
        pending: "",
        retrying: "retrying",
        disabled: "disabled",
      }[source.status] || "error";
      const labels = {
        ok: `${source.item_count} 条`,
        pending: "待扫描",
        retrying: `重试 ${source.consecutive_failures}/${source.failure_threshold || 3}`,
        disabled: source.enabled ? "冷却中" : "已停用",
      };
      const label = labels[source.status] || "异常";
      const lastSuccess = source.last_success_at
        ? `上次成功：${formatClock(source.last_success_at)}`
        : "尚无成功记录";
      const threshold = source.failure_threshold || 3;
      const cooldown = source.cooldown_seconds ?? 3600;
      const policy = `每 ${source.poll_interval_minutes} 分钟检查，连续失败 ${threshold} 次后冷却 ${cooldown} 秒`;
      return `
        <div class="source-row" title="${escapeHtml([policy, lastSuccess, source.error].filter(Boolean).join(" · "))}">
          <span class="source-dot ${tone}" aria-hidden="true"></span>
          <span class="source-name">${escapeHtml(source.source_name)}</span>
          <span class="source-state ${tone}">${label}</span>
        </div>`;
    }).join("")
    : '<p class="source-empty">扫描后显示各来源状态。</p>';
}

function sourceErrorType(error) {
  const detail = String(error || "").replace(/^[^:]+:\s*/, "").trim();
  const robotStatus = detail.match(/robots\.txt[^\n]*?HTTP\s+\d{3}/i);
  if (robotStatus) return robotStatus[0];
  if (/robots\.txt/i.test(detail)) return "robots.txt 规则错误";
  const timeout = detail.match(/\b[A-Za-z]*Timeout(?:Error)?\b/i);
  if (timeout) return timeout[0];
  const httpStatus = detail.match(/\bHTTP\s+\d{3}\b/i);
  if (httpStatus) return httpStatus[0];
  const exception = detail.match(/\b[A-Za-z]+(?:Error|Exception)\b/);
  if (exception) return exception[0];
  return detail.split(/[.;]/, 1)[0].trim().slice(0, 48) || "未知错误";
}

function renderSourceErrors(sources, scan, running) {
  const sourceGroups = new Map();
  for (const source of sources) {
    if (!source.error) continue;
    const key = String(source.source_key || source.source_name).replace(/-\d+$/, "");
    const group = sourceGroups.get(key) || {
      sourceName: (source.source_name || key).split(" · ")[0],
      attemptedAt: source.last_attempt_at,
      messages: [],
    };
    group.messages.push(...String(source.error).split("\n").filter(Boolean));
    if (
      source.last_attempt_at
      && (!group.attemptedAt || source.last_attempt_at > group.attemptedAt)
    ) {
      group.attemptedAt = source.last_attempt_at;
    }
    sourceGroups.set(key, group);
  }

  const knownSourceErrors = new Set(
    [...sourceGroups.values()].flatMap((group) => group.messages.map((message) => message.trim())),
  );
  const scanErrors = String(scan.error || "")
    .split("\n")
    .map((message) => message.trim())
    .filter((message) => message && !knownSourceErrors.has(message));
  const hasErrors = sourceGroups.size > 0 || scanErrors.length > 0;
  const toggle = byId("sidebar-status");
  const panel = byId("source-error-panel");
  const expanded = hasErrors && toggle.getAttribute("aria-expanded") === "true";
  const sidebarBottom = document.querySelector(".sidebar-bottom");

  toggle.textContent = running
    ? "正在扫描"
    : sourceGroups.size
      ? "部分来源异常"
      : scanErrors.length
        ? "扫描存在异常"
        : scan.status === "failed"
          ? "扫描失败"
          : "雷达已就绪";
  toggle.disabled = !hasErrors;
  toggle.setAttribute("aria-expanded", String(expanded));
  byId("sidebar-status-detail").textContent = sourceGroups.size
    ? `${sourceGroups.size} 个数据源异常 · 点击查看详情`
    : scanErrors.length
      ? `${scanErrors.length} 条扫描错误 · 点击查看详情`
      : `多源扫描 · 每 ${state.overview?.poll_interval_minutes || 15} 分钟`;
  panel.hidden = !expanded;
  sidebarBottom.classList.toggle("has-source-errors", hasErrors);

  const groups = [...sourceGroups.values()].map((group) => ({
    sourceName: group.sourceName,
    attemptedAt: group.attemptedAt,
    messages: group.messages,
  }));
  if (scanErrors.length) {
    groups.push({
      sourceName: "扫描流程",
      attemptedAt: scan.completed_at || scan.started_at,
      messages: scanErrors,
    });
  }

  byId("source-error-list").innerHTML = groups.length
    ? groups.map((group) => `
      <section class="source-error-group">
        <div class="source-error-heading">
          <strong>${escapeHtml(group.sourceName)}</strong>
          <time datetime="${escapeHtml(group.attemptedAt || "")}" title="最近一次错误时间">
            最近错误 ${escapeHtml(group.attemptedAt ? fullTimestamp(group.attemptedAt) : "时间未知")}
          </time>
        </div>
        ${group.messages.map((message) => `
          <div class="source-error-item">
            <span class="source-error-type">${escapeHtml(sourceErrorType(message))}</span>
            <p>${escapeHtml(message)}</p>
          </div>`).join("")}
      </section>`).join("")
    : "";
}

function renderScan(scan, isRunning, sources) {
  const running = isRunning || scan.status === "in_progress";
  document.querySelector(".status-pulse").classList.toggle("busy", running);
  byId("scan-now").disabled = running;
  byId("scan-caption").textContent = running
    ? "正在拉取公开来源并评估证据…"
    : scan.completed_at
      ? `上次扫描 ${formatClock(scan.completed_at)} · 每 ${state.overview?.poll_interval_minutes || 15} 分钟自动检查`
      : "首次扫描后，这里会出现真实发现";
  byId("metric-last-scan").textContent = formatClock(scan.completed_at);
  byId("metric-next-scan").textContent = running ? "扫描进行中" : "定时扫描已启用";
  renderSourceErrors(sources, scan, running);
}

byId("sidebar-status").addEventListener("click", () => {
  const toggle = byId("sidebar-status");
  if (toggle.disabled) return;
  const expanded = toggle.getAttribute("aria-expanded") !== "true";
  toggle.setAttribute("aria-expanded", String(expanded));
  byId("source-error-panel").hidden = !expanded;
});

function renderNotifications(notifications, unreadCount) {
  const badge = byId("notification-badge");
  badge.textContent = unreadCount > 9 ? "9+" : String(unreadCount);
  badge.hidden = unreadCount < 1;
  byId("notification-bell").setAttribute(
    "aria-label",
    unreadCount ? `通知，有 ${unreadCount} 条未读发现` : "通知，没有未读发现",
  );

  const previousIds = state.notificationIds;
  const currentIds = new Set(notifications.map((item) => item.id));
  if (previousIds !== null) {
    notifications
      .filter((item) => !previousIds.has(item.id))
      .slice(0, 3)
      .forEach((item) => showToast(`发现新热点：${item.title}`));
  }
  state.notificationIds = currentIds;

  byId("notification-list").innerHTML = notifications.length
    ? notifications.map((item) => `
      <button class="notification-entry${item.unread ? " unread" : ""}" type="button"
        data-notification-id="${item.id}" data-story-id="${item.story_id}">
        <span class="notification-unread-dot" aria-hidden="true"></span>
        <span class="notification-copy">
          <span class="notification-title">${escapeHtml(item.title)}</span>
          <span class="notification-summary">${escapeHtml(item.summary || "打开查看这条热点发现。")}</span>
        </span>
        <span class="notification-meta">${escapeHtml(timeLabel(item.created_at))}</span>
      </button>`).join("")
    : '<p class="notification-empty">暂时没有新发现。</p>';
}

function renderConfig(data) {
  byId("email-recipient").value = data.email_recipient || "";
  const notes = [];
  if (!data.siliconflow_configured) notes.push("未配置 SILICONFLOW_API_KEY，AI 评估不可用。");
  if (!data.smtp_configured) notes.push("未配置 SMTP，暂不能发送邮件。");
  byId("config-note").textContent = notes.length
    ? notes.join(" ")
    : "硅基流动与 SMTP 已配置。仅对达到证据门槛的新发现发送邮件。";
  byId("config-note").classList.toggle("warning", notes.length > 0);
}

async function refreshOverview() {
  const requestSequence = ++state.requestSequence;
  try {
    const data = await api(`/api/overview?${storyQueryParams().toString()}`);
    if (requestSequence !== state.requestSequence) return;
    state.overview = data;
    renderMonitors(data.monitors);
    renderFilterOptions(data);
    renderStories(data.stories, data);
    renderNotifications(
      data.browser_notifications,
      data.unread_notification_count,
    );
    renderSources(data.sources);
    renderScan(data.scan, data.scan_running, data.sources);
    renderConfig(data);
  } catch (error) {
    if (requestSequence !== state.requestSequence) return;
    byId("sidebar-status").textContent = "连接失败";
    showToast(error.message, true);
  }
}

function resetStoryFilters() {
  state.page = 1;
  byId("story-filter").value = "";
  byId("story-sort").value = "heat_score";
  byId("story-monitor").value = "";
  byId("story-publisher").value = "";
  byId("story-time-range").value = "all";
  byId("story-importance").value = "";
  byId("story-email-status").value = "all";
}

byId("monitor-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = byId("monitor-message");
  message.className = "form-message";
  try {
    await api("/api/monitors", {
      method: "POST",
      body: JSON.stringify({
        query: byId("monitor-query").value,
        kind: byId("monitor-kind").value,
      }),
    });
    byId("monitor-query").value = "";
    message.textContent = "已加入雷达。";
    await refreshOverview();
  } catch (error) {
    message.textContent = error.message;
    message.classList.add("error");
  }
});

byId("monitor-list").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  try {
    if (button.dataset.action === "toggle") {
      await api(`/api/monitors/${button.dataset.id}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled: button.dataset.enabled === "true" }),
      });
    } else {
      await api(`/api/monitors/${button.dataset.id}`, { method: "DELETE" });
    }
    await refreshOverview();
  } catch (error) {
    showToast(error.message, true);
  }
});

byId("email-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = byId("email-message");
  message.className = "form-message";
  try {
    const result = await api("/api/settings/email", {
      method: "PUT",
      body: JSON.stringify({ recipient: byId("email-recipient").value }),
    });
    message.textContent = result.recipient ? "接收地址已保存。" : "已清空接收地址。";
    await refreshOverview();
  } catch (error) {
    message.textContent = error.message;
    message.classList.add("error");
  }
});

byId("scan-now").addEventListener("click", async () => {
  try {
    await api("/api/scan", { method: "POST" });
    showToast("扫描已开始。符合证据门槛的新发现会通过邮件送达。");
    await refreshOverview();
  } catch (error) {
    showToast(error.message, true);
  }
});

byId("notification-bell").addEventListener("click", () => {
  const panel = byId("notification-panel");
  const isOpening = panel.hidden;
  panel.hidden = !isOpening;
  byId("notification-bell").setAttribute("aria-expanded", String(isOpening));
});

byId("mark-all-read").addEventListener("click", async () => {
  try {
    await api("/api/notifications/read", { method: "POST" });
    await refreshOverview();
  } catch (error) {
    showToast(error.message, true);
  }
});

byId("notification-list").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-notification-id]");
  if (!button) return;
  try {
    await api(`/api/notifications/${button.dataset.notificationId}/read`, {
      method: "PATCH",
    });
    const title = button.querySelector(".notification-title").textContent;
    resetStoryFilters();
    byId("story-filter").value = title;
    byId("notification-panel").hidden = true;
    byId("notification-bell").setAttribute("aria-expanded", "false");
    await refreshOverview();
    document.getElementById(`story-${button.dataset.storyId}`)?.scrollIntoView({
      behavior: "smooth",
      block: "center",
    });
  } catch (error) {
    showToast(error.message, true);
  }
});

document.addEventListener("click", (event) => {
  const menu = document.querySelector(".notification-menu");
  if (!menu.contains(event.target)) {
    byId("notification-panel").hidden = true;
    byId("notification-bell").setAttribute("aria-expanded", "false");
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    byId("notification-panel").hidden = true;
    byId("notification-bell").setAttribute("aria-expanded", "false");
  }
});

let searchTimer;
byId("story-filter").addEventListener("input", () => {
  state.page = 1;
  window.clearTimeout(searchTimer);
  searchTimer = window.setTimeout(refreshOverview, 250);
});

byId("feed-controls").addEventListener("change", (event) => {
  if (!event.target.matches("select, input")) return;
  state.page = 1;
  refreshOverview();
});

byId("feed-controls").addEventListener("input", (event) => {
  if (!event.target.matches("input")) return;
  window.clearTimeout(searchTimer);
  searchTimer = window.setTimeout(() => {
    state.page = 1;
    refreshOverview();
  }, 250);
});

byId("story-filter-reset").addEventListener("click", () => {
  resetStoryFilters();
  refreshOverview();
});

byId("story-prev").addEventListener("click", () => {
  if (state.page <= 1) return;
  state.page -= 1;
  refreshOverview();
});

byId("story-next").addEventListener("click", () => {
  const pageCount = Number(state.overview?.story_page_count || 0);
  if (state.page >= pageCount) return;
  state.page += 1;
  refreshOverview();
});

document.addEventListener("keydown", (event) => {
  if (event.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
    event.preventDefault();
    byId("story-filter").focus();
  }
});

byId("today-stamp").textContent = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  weekday: "short",
}).format(new Date()).replaceAll("/", ".");

refreshOverview();
window.setInterval(refreshOverview, 10_000);
