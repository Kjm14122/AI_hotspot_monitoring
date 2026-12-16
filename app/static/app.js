const state = {
  overview: null,
  storyFilter: "all",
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

function formatClock(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false }).format(date);
}

function evidenceLabel(status) {
  const labels = {
    primary_confirmed: ["官方一手来源", "verified"],
    corroborated: ["多源佐证", "verified"],
    unverified: ["单源 / 待核验", "review"],
    suspicious: ["存疑线索", "alert"],
    assessment_failed: ["AI 评估失败", "alert"],
    needs_review: ["待核验", "review"],
  };
  return labels[status] || ["待核验", "review"];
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
  byId("story-count").textContent = String(data.story_total || 0);
  byId("nav-story-count").textContent = String(counts.total || 0);

  if (!stories.length) {
    const hasStories = counts.total > 0;
    const hotlistSource = byId("story-hotlist-source").value;
    const message = hotlistSource && hasStories
      ? "历史记录尚未保存该榜单的热度数据；下一轮采集后即可按热度筛选或排序。"
      : "调整筛选条件，或等待下一轮扫描。";
    byId("stories").innerHTML = hasStories
      ? `<div class="empty-state"><span class="empty-orbit" aria-hidden="true"><i></i></span><strong>没有找到匹配的发现</strong><p>${escapeHtml(message)}</p></div>`
      : '<div class="empty-state"><span class="empty-orbit" aria-hidden="true"><i></i></span><strong>雷达已就绪，等待第一束信号</strong><p>添加监控关键词或领域，然后点击“立即扫描”。<br>发现会附上来源与 AI 证据判断，不确定的信息会明确标记。</p><a href="#watchlist">先添加一个监控主题 <span aria-hidden="true">↗</span></a></div>';
    renderPagination(data);
    return;
  }

  byId("stories").innerHTML = stories.map((story, index) => {
    const [label, badge] = evidenceLabel(story.evidence_status);
    const sources = (story.evidence_urls || []).map((url, sourceIndex) => {
      const href = safeUrl(url);
      if (!href) return "";
      const sourceName = story.source_names?.[sourceIndex] || new URL(href).hostname;
      return `<a class="source-pill" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(sourceName)} ↗</a>`;
    }).join("");
    const queryTags = (story.matched_queries || []).map((query) =>
      `<span class="story-tag">${escapeHtml(query)}</span>`,
    ).join("");
    const popularity = (story.source_popularity || []).map((item) => {
      if (item.rank != null) {
        return `<span class="source-pill story-popularity">${escapeHtml(item.source_name)} #${escapeHtml(item.rank)}</span>`;
      }
      if (item.hot_value != null) {
        return `<span class="source-pill story-popularity">${escapeHtml(item.source_name)} ${escapeHtml(item.hot_value)}</span>`;
      }
      return "";
    }).join("");
    const confidence = Math.round(Number(story.confidence_score || 0) * 100);
    return `
      <article class="story-card" id="story-${story.id}" style="animation-delay:${Math.min(index, 6) * 35}ms">
        <div class="story-meta">
          <span class="story-time">${escapeHtml(timeLabel(story.published_at || story.first_seen_at))}</span>
          <span class="story-separator">/</span>
          ${queryTags}
          <span class="evidence-badge ${badge}">${label}</span>
        </div>
        <h3>${escapeHtml(story.title)}</h3>
        <p>${escapeHtml(story.summary || "暂时没有可展示的摘要。")}</p>
        ${story.assessment_reason ? `<p class="story-reason">判断依据：${escapeHtml(story.assessment_reason)}</p>` : ""}
        <div class="story-bottom">
          <div class="story-sources">${sources || `<a class="source-pill" href="${escapeHtml(safeUrl(story.url))}" target="_blank" rel="noopener noreferrer">查看来源 ↗</a>`}${popularity}</div>
          <span class="story-confidence">AI ${confidence}%</span>
        </div>
      </article>`;
  }).join("");
  renderPagination(data);
}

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

function updateFilterHint() {
  const dateFrom = byId("story-date-from").value;
  const dateTo = byId("story-date-to").value;
  if (byId("story-time-range").value === "custom") {
    if (!dateFrom && !dateTo) {
      byId("story-filter-hint").textContent = "自定义时间范围至少填写开始或结束日期。";
      return;
    }
    if (dateFrom && dateTo && dateFrom > dateTo) {
      byId("story-filter-hint").textContent = "开始日期不能晚于结束日期。";
      return;
    }
  }
  const source = byId("story-hotlist-source").value;
  const popularitySort = byId("story-sort").value.startsWith("popularity:");
  const hint = byId("story-filter-hint");
  if (popularitySort && !source) {
    hint.textContent = "热度排序请先选择百度或头条榜单；不同来源不做跨榜比较。";
    return;
  }
  if (source) {
    const sourceName = source === "baidu-hot" ? "百度热搜" : source === "toutiao-hot" ? "今日头条" : "";
    hint.textContent = sourceName
      ? `${popularitySort ? "热度排序" : "热榜筛选"}仅针对 ${sourceName}，不跨来源比较。`
      : "";
    return;
  }
  hint.textContent = "";
}

function storyQueryParams() {
  const [sortBy, sortDirection] = byId("story-sort").value.split(":");
  const params = new URLSearchParams({
    search: byId("story-filter").value.trim(),
    page: String(state.page),
    page_size: "20",
    sort_by: sortBy,
    sort_direction: sortDirection,
    evidence_group: state.storyFilter,
    evidence_status: byId("story-evidence").value,
    monitor: byId("story-monitor").value,
    publisher: byId("story-publisher").value,
    time_range: byId("story-time-range").value,
    date_basis: byId("story-date-basis").value,
    read_status: byId("story-read-status").value,
    min_relevance: String(Number(byId("story-min-relevance").value || 0) / 100),
    min_confidence: String(Number(byId("story-min-confidence").value || 0) / 100),
    corroboration: byId("story-corroboration").value,
    email_status: byId("story-email-status").value,
    hotlist_source: byId("story-hotlist-source").value,
    rank_max: byId("story-rank-max").value,
    hot_value_min: byId("story-hot-value-min").value,
  });
  if (byId("story-time-range").value === "custom") {
    params.set("date_from", byId("story-date-from").value);
    params.set("date_to", byId("story-date-to").value);
    params.set("timezone_offset_minutes", String(-new Date().getTimezoneOffset()));
  }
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
      const tone = source.status === "ok"
        ? "ok"
        : source.status === "pending"
          ? ""
          : source.status === "retrying"
            ? "retrying"
            : "error";
      const label = source.status === "ok"
        ? `${source.item_count} 条`
        : source.status === "pending"
          ? "待扫描"
          : source.status === "retrying"
            ? `重试 ${source.consecutive_failures}/3`
            : "异常";
      const lastSuccess = source.last_success_at
        ? `上次成功：${formatClock(source.last_success_at)}`
        : "尚无成功记录";
      const policy = `每 ${source.poll_interval_minutes} 分钟检查，单轮最多尝试 ${source.max_attempts} 次`;
      return `
        <div class="source-row" title="${escapeHtml([policy, lastSuccess, source.error].filter(Boolean).join(" · "))}">
          <span class="source-dot ${tone}" aria-hidden="true"></span>
          <span class="source-name">${escapeHtml(source.source_name)}</span>
          <span class="source-state ${tone}">${label}</span>
        </div>`;
    }).join("")
    : '<p class="source-empty">扫描后显示各来源状态。</p>';
}

function renderScan(scan, isRunning) {
  const running = isRunning || scan.status === "in_progress";
  byId("sidebar-status").textContent = running
    ? "正在扫描"
    : scan.status === "partial"
      ? "部分来源异常"
      : "雷达已就绪";
  document.querySelector(".status-pulse").classList.toggle("busy", running);
  byId("scan-now").disabled = running;
  byId("scan-caption").textContent = running
    ? "正在拉取公开来源并评估证据…"
    : scan.completed_at
      ? `上次扫描 ${formatClock(scan.completed_at)} · 每 ${state.overview?.poll_interval_minutes || 15} 分钟自动检查`
      : "首次扫描后，这里会出现真实发现";
  byId("metric-last-scan").textContent = formatClock(scan.completed_at);
  byId("metric-next-scan").textContent = running ? "扫描进行中" : "定时扫描已启用";

  const priorError = document.querySelector(".scan-error");
  if (priorError) priorError.remove();
  if (scan.error && scan.status !== "in_progress") {
    const error = document.createElement("div");
    error.className = "scan-error";
    error.textContent = scan.error;
    byId("stories").prepend(error);
  }
}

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
  if (byId("story-time-range").value === "custom"
    && (!byId("story-date-from").value && !byId("story-date-to").value
      || byId("story-date-from").value && byId("story-date-to").value
        && byId("story-date-from").value > byId("story-date-to").value)) {
    updateFilterHint();
    return;
  }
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
    renderScan(data.scan, data.scan_running);
    renderConfig(data);
    updateFilterHint();
  } catch (error) {
    if (requestSequence !== state.requestSequence) return;
    byId("sidebar-status").textContent = "连接失败";
    showToast(error.message, true);
  }
}

function resetStoryFilters() {
  state.storyFilter = "all";
  state.page = 1;
  document.querySelectorAll(".feed-tab").forEach((tab) =>
    tab.classList.toggle("active", tab.dataset.filter === "all"),
  );
  byId("story-filter").value = "";
  byId("story-sort").value = "published_at:desc";
  byId("story-evidence").value = "";
  byId("story-monitor").value = "";
  byId("story-publisher").value = "";
  byId("story-time-range").value = "all";
  byId("story-date-basis").value = "published";
  byId("story-date-from").value = "";
  byId("story-date-to").value = "";
  byId("story-read-status").value = "all";
  byId("story-min-relevance").value = "0";
  byId("story-min-confidence").value = "0";
  byId("story-corroboration").value = "all";
  byId("story-email-status").value = "all";
  byId("story-hotlist-source").value = "";
  byId("story-rank-max").value = "";
  byId("story-hot-value-min").value = "";
  updateConditionalFilters();
}

function updateConditionalFilters() {
  const timeRange = byId("story-time-range").value;
  byId("custom-date-range").hidden = timeRange !== "custom";
  const source = byId("story-hotlist-source").value;
  byId("story-rank-max").disabled = source === "toutiao-hot";
  byId("story-hot-value-min").disabled = source === "baidu-hot";
  updateFilterHint();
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

document.querySelector(".feed-tabs").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-filter]");
  if (!button) return;
  state.storyFilter = button.dataset.filter;
  state.page = 1;
  document.querySelectorAll(".feed-tab").forEach((tab) => tab.classList.toggle("active", tab === button));
  refreshOverview();
});

let searchTimer;
byId("story-filter").addEventListener("input", () => {
  state.page = 1;
  window.clearTimeout(searchTimer);
  searchTimer = window.setTimeout(refreshOverview, 250);
});

byId("feed-controls").addEventListener("change", (event) => {
  if (!event.target.matches("select, input")) return;
  if (event.target.id === "story-sort" && event.target.value.startsWith("popularity:")
    && !byId("story-hotlist-source").value) {
    byId("story-hotlist-source").value = "baidu-hot";
  }
  if (event.target.id === "story-rank-max" && event.target.value
    && !byId("story-hotlist-source").value) {
    byId("story-hotlist-source").value = "baidu-hot";
  }
  if (event.target.id === "story-hot-value-min" && event.target.value
    && !byId("story-hotlist-source").value) {
    byId("story-hotlist-source").value = "toutiao-hot";
  }
  if (event.target.id === "story-hotlist-source") {
    if (event.target.value === "baidu-hot") byId("story-hot-value-min").value = "";
    if (event.target.value === "toutiao-hot") byId("story-rank-max").value = "";
  }
  updateConditionalFilters();
  state.page = 1;
  refreshOverview();
});

byId("feed-controls").addEventListener("input", (event) => {
  if (!event.target.matches("input[type=number], input[type=date]")) return;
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

updateConditionalFilters();
refreshOverview();
window.setInterval(refreshOverview, 10_000);
