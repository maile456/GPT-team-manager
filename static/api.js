/* Shared UI utilities, API wrapper, and formatters for GPT Team Manager */
(function (global) {
  "use strict";

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  let toastTimer = null;
  function showToast(msg, type = "ok") {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.className = `toast ${type === "err" ? "err" : ""}`;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.hidden = true;
    }, 3400);
  }

  async function copyText(text, label = "内容") {
    try {
      await navigator.clipboard.writeText(text);
      showToast(`已复制${label}`);
      return true;
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
        showToast(`已复制${label}`);
        return true;
      } catch (e) {
        showToast("复制失败，请手动选中复制", "err");
        return false;
      } finally {
        ta.remove();
      }
    }
  }

  async function api(url, opts = {}) {
    const init = {
      method: opts.method || "GET",
      headers: { Accept: "application/json", ...(opts.headers || {}) },
    };
    if (opts.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(url, init);
    if (resp.status === 401) {
      window.location.href = "/login";
      throw new Error("未登录或会话已过期");
    }
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch (_) {
      throw new Error(text.slice(0, 180) || `HTTP ${resp.status}`);
    }
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function _openDialog({ title, message, showInput = false, defaultValue = "", okText = "确认", danger = false }) {
    return new Promise((resolve) => {
      const modal = document.getElementById("uiDialogModal");
      const titleEl = document.getElementById("uiDialogTitle");
      const msgEl = document.getElementById("uiDialogMsg");
      const inputEl = document.getElementById("uiDialogInput");
      const okBtn = document.getElementById("uiDialogOk");
      const cancelBtn = document.getElementById("uiDialogCancel");
      const closeBtn = document.getElementById("uiDialogClose");
      if (!modal || !okBtn || !cancelBtn) {
        resolve(showInput ? null : false);
        return;
      }
      titleEl.textContent = title || "确认操作";
      msgEl.textContent = message || "";
      okBtn.textContent = okText;
      okBtn.className = `btn sm ${danger ? "danger" : "primary"}`;
      inputEl.hidden = !showInput;
      inputEl.value = showInput ? String(defaultValue ?? "") : "";
      modal.hidden = false;
      if (showInput) {
        setTimeout(() => {
          inputEl.focus();
          inputEl.select();
        }, 20);
      } else {
        setTimeout(() => okBtn.focus(), 20);
      }

      const done = (val) => {
        modal.hidden = true;
        okBtn.removeEventListener("click", onOk);
        cancelBtn.removeEventListener("click", onCancel);
        closeBtn?.removeEventListener("click", onCancel);
        modal.removeEventListener("click", onBg);
        document.removeEventListener("keydown", onKey);
        resolve(val);
      };
      const onOk = () => done(showInput ? inputEl.value : true);
      const onCancel = () => done(showInput ? null : false);
      const onBg = (e) => {
        if (e.target === modal) onCancel();
      };
      const onKey = (e) => {
        if (e.key === "Escape") onCancel();
        else if (e.key === "Enter" && !modal.hidden) {
          e.preventDefault();
          onOk();
        }
      };
      okBtn.addEventListener("click", onOk);
      cancelBtn.addEventListener("click", onCancel);
      closeBtn?.addEventListener("click", onCancel);
      modal.addEventListener("click", onBg);
      document.addEventListener("keydown", onKey);
    });
  }

  function uiConfirm(message, title = "确认操作", danger = true) {
    return _openDialog({ title, message, showInput: false, okText: "确认", danger });
  }

  function uiPrompt(message, defaultValue = "", title = "请输入") {
    return _openDialog({ title, message, showInput: true, defaultValue, okText: "确定", danger: false });
  }

  global.TeamUI = { esc, showToast, copyText, api, uiConfirm, uiPrompt };
})(window);
