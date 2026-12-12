// 今日页「点开看明细」弹窗：整块卡片可点，弹出近全屏明细。
// 数据由服务端渲染在 #detail-data 里，这里只负责排版和开合。
(function () {
  const sheet = document.getElementById("detail-sheet");
  const dataNode = document.getElementById("detail-data");
  if (!sheet || !dataNode) return;

  const body = sheet.querySelector("[data-detail-body]");
  const title = sheet.querySelector("[data-detail-title]");
  const sub = sheet.querySelector("[data-detail-sub]");

  let payload = {};
  try {
    payload = JSON.parse(dataNode.textContent || "{}");
  } catch (e) {
    payload = {};
  }

  const esc = (value) =>
    String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));

  const initial = (name) => esc(String(name || "?").trim().slice(0, 1) || "?");

  const avatarHtml = (person, tone) => {
    const src = person && person.avatar ? esc(person.avatar) : "";
    if (src) {
      return `<img class="person-avatar" src="${src}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.parentNode.classList.add('no-img');this.remove()">`;
    }
    return `<span class="person-avatar person-avatar-fallback tone-${tone}">${initial(person && person.name)}</span>`;
  };

  const CHIPS = [
    { key: "confirmed", label: "已续上", tone: "ok" },
    { key: "pending", label: "待发送", tone: "idle" },
    { key: "unconfirmed", label: "待确认", tone: "warn" },
    { key: "failed", label: "失败", tone: "bad" },
  ];

  const groupAvatar = (g) => {
    const src = g && g.avatar ? esc(g.avatar) : "";
    if (src) {
      return `<img class="person-avatar person-avatar-mini" src="${src}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.remove()">`;
    }
    return `<span class="person-avatar person-avatar-mini person-avatar-fallback tone-idle">${initial(g && g.name)}</span>`;
  };

  function renderStreak(accounts) {
    if (!accounts.length) return '<p class="detail-empty">还没有启用续火花的账号</p>';
    return accounts
      .map((acc) => {
        const total =
          (acc.confirmed || []).length +
          (acc.pending || []).length +
          (acc.unconfirmed || []).length +
          (acc.failed || []).length;
        const sections = CHIPS.map((chip) => {
          const list = acc[chip.key] || [];
          if (!list.length) return "";
          const items = list
            .map(
              (person) => `
              <li class="person tone-${chip.tone}">
                ${avatarHtml(person, chip.tone)}
                <span class="person-name">${esc(person.name)}</span>
                <span class="person-state">${chip.label}</span>
              </li>`
            )
            .join("");
          return `<div class="detail-group"><h4>${chip.label}<b>${list.length}</b></h4><ul>${items}</ul></div>`;
        }).join("");
        return `<section class="detail-card">
            <header class="detail-card-head">
              <h3>${esc(acc.account || "账号")}</h3>
              <span class="detail-card-count">${(acc.confirmed || []).length}/${total || 0} 已续上</span>
            </header>
            ${sections || '<p class="detail-empty">今天还没有目标记录</p>'}
          </section>`;
      })
      .join("");
  }

  function renderGroup(accounts) {
    if (!accounts.length) return '<p class="detail-empty">群聊保活还没开启，或还没读到群</p>';
    return accounts
      .map((acc) => {
        const rows = (acc.groups || [])
          .map(
            (g) => `
          <tr class="${g.due ? "is-due" : ""}">
            <td class="group-name">${groupAvatar(g)}${esc(g.name)}</td>
            <td>${g.due ? '<span class="pill-state warn">待保活</span>' : '<span class="pill-state ok">已保活</span>'}</td>
            <td class="muted">${esc(g.lastSent || "从未")}</td>
            <td class="muted">${esc(g.nextDue || "-")}</td>
          </tr>`
          )
          .join("");
        return `<section class="detail-card">
            <header class="detail-card-head"><h3>${esc(acc.account || "账号")}</h3></header>
            <table class="detail-table">
              <thead><tr><th>群</th><th>状态</th><th>上次保活</th><th>下次到期</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </section>`;
      })
      .join("");
  }

  function open(kind) {
    if (kind === "group") {
      const accounts = payload.group || [];
      const total = accounts.reduce((n, a) => n + (a.groups || []).length, 0);
      const due = accounts.reduce((n, a) => n + (a.groups || []).filter((g) => g.due).length, 0);
      title.textContent = "群聊保活明细";
      sub.textContent = `共 ${total} 个群 · 待保活 ${due} 个`;
      body.innerHTML = renderGroup(accounts);
    } else {
      const accounts = payload.streak || [];
      const sent = accounts.reduce((n, a) => n + (a.confirmed || []).length, 0);
      const total = accounts.reduce(
        (n, a) =>
          n + (a.confirmed || []).length + (a.pending || []).length + (a.unconfirmed || []).length + (a.failed || []).length,
        0
      );
      title.textContent = "续火花明细";
      sub.textContent = `共 ${total} 个好友 · 已续上 ${sent} 个`;
      body.innerHTML = renderStreak(accounts);
    }
    if (typeof sheet.showModal === "function") sheet.showModal();
    else sheet.setAttribute("open", "");
  }

  document.querySelectorAll("[data-detail-open]").forEach((node) => {
    const kind = node.getAttribute("data-detail-open");
    node.addEventListener("click", (event) => {
      // 卡片里的链接/按钮保持原行为，不要被弹窗抢走
      if (event.target.closest("a")) return;
      // 弹窗在卡片内部渲染，点弹窗空白处会冒泡到卡片；这里直接忽略
      if (event.target.closest("#detail-sheet")) return;
      // 群卡片嵌在主卡片里：不拦冒泡的话会先开群、再被外层覆盖成续火花
      event.stopPropagation();
      open(kind);
    });
    node.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        event.stopPropagation();
        open(kind);
      }
    });
  });

  // 关闭：用委托到 document 的方式，避免弹窗内部结构/层叠把点击吃掉
  const closeSheet = () => {
    try {
      if (typeof sheet.close === "function" && sheet.open) sheet.close();
      else sheet.removeAttribute("open");
    } catch (err) {
      sheet.removeAttribute("open");
    }
  };

  // 弹窗内部的所有点击都不再往上冒，避免触发下面卡片的"打开续火花"
  sheet.addEventListener("click", (event) => event.stopPropagation());
  sheet.addEventListener("keydown", (event) => event.stopPropagation());

  document.addEventListener(
    "click",
    (event) => {
      if (event.target.closest("[data-detail-close]")) {
        event.preventDefault();
        event.stopPropagation();
        closeSheet();
        return;
      }
      if (event.target === sheet) closeSheet();
    },
    true
  );

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && sheet.open) closeSheet();
  });
})();
