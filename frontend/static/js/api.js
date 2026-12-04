function getCookie(name) {
  const match = document.cookie.match(new RegExp("(^| )" + name + "=([^;]+)"));
  return match ? decodeURIComponent(match[2]) : "";
}

const Api = {
  async request(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      const csrf = getCookie("mcpe_csrf");
      if (csrf && !headers.has("X-CSRF-Token")) {
        headers.set("X-CSRF-Token", csrf);
      }
    }
    const opts = {
      credentials: "same-origin",
      ...options,
      headers,
    };
    const res = await fetch(url, opts);
    const contentType = res.headers.get("content-type") || "";
    let data = null;
    if (contentType.includes("application/json")) {
      data = await res.json();
    } else {
      data = await res.text();
    }
    if (!res.ok) {
      const msg = (data && data.detail) ? data.detail : `İstek hatası (${res.status})`;
      throw new Error(msg);
    }
    return data;
  },

  getMe() {
    return this.request("/api/auth/me");
  },

  loginUser(identifier, password) {
    return this.request("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ identifier, password }),
    });
  },

  registerUser(username, email, password) {
    return this.request("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, email, password }),
    });
  },

  loginAdmin(identifier, password) {
    return this.request("/api/auth/admin-login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ identifier, password }),
    });
  },

  logout() {
    return this.request("/api/auth/logout", { method: "POST" });
  },

  getCategories() {
    return this.request("/api/categories");
  },

  getVersions() {
    return this.request("/api/meta/versions");
  },

  getMods(params = {}) {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") qs.set(k, v);
    });
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return this.request(`/api/mods${suffix}`);
  },

  searchMods(q, category = "", version = "") {
    const qs = new URLSearchParams({ q: q || "" });
    if (category) qs.set("category", category);
    if (version) qs.set("version", version);
    return this.request(`/api/mods/search?${qs.toString()}`);
  },

  getModDetail(slugOrId) {
    return this.request(`/api/mods/${encodeURIComponent(slugOrId)}`);
  },

  // Admin APIs
  adminGetStats() {
    return this.request("/api/admin/stats");
  },
  adminGetMods() {
    return this.request("/api/admin/mods");
  },
  adminCreateMod(formData) {
    return this.request("/api/admin/mods", { method: "POST", body: formData });
  },
  adminUpdateMod(modId, formData) {
    return this.request(`/api/admin/mods/${modId}`, { method: "PUT", body: formData });
  },
  adminToggleModFlags(modId, flags) {
    return this.request(`/api/admin/mods/${modId}/flags`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(flags),
    });
  },
  adminDeleteMod(modId) {
    return this.request(`/api/admin/mods/${modId}`, { method: "DELETE" });
  },
  adminDeleteGalleryImage(modId, imageId) {
    return this.request(`/api/admin/mods/${modId}/gallery/${imageId}`, { method: "DELETE" });
  },
  adminCreateCategory(formData) {
    return this.request("/api/admin/categories", { method: "POST", body: formData });
  },
  adminUpdateCategory(catId, formData) {
    return this.request(`/api/admin/categories/${catId}`, { method: "PUT", body: formData });
  },
  adminDeleteCategory(catId) {
    return this.request(`/api/admin/categories/${catId}`, { method: "DELETE" });
  },
};

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showToast(message, type = "success") {
  const container = document.getElementById("toastContainer");
  if (!container) return;
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

async function triggerDirectDownload(mod, statusBoxId, progressId, textId) {
  const box = document.getElementById(statusBoxId);
  const bar = document.getElementById(progressId);
  const txt = document.getElementById(textId);
  if (!mod.download_url) return;

  if (box) box.classList.remove("hidden");
  if (bar) bar.style.width = "10%";
  if (txt) txt.textContent = "Sunucuya bağlanılıyor...";

  try {
    const response = await fetch(mod.download_url, { credentials: "same-origin" });
    if (!response.ok) {
      throw new Error("İndirme başlatılamadı.");
    }

    const contentLength = Number(response.headers.get("Content-Length") || mod.mod_file_size || 0);
    const reader = response.body ? response.body.getReader() : null;
    const chunks = [];
    let received = 0;

    if (reader) {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value);
        received += value.length;
        if (contentLength > 0 && bar && txt) {
          const pct = Math.min(100, Math.round((received / contentLength) * 100));
          bar.style.width = `${pct}%`;
          txt.textContent = `İndiriliyor... %${pct}`;
        }
      }
    } else {
      const blobFallback = await response.blob();
      chunks.push(blobFallback);
    }

    const blob = new Blob(chunks, { type: "application/octet-stream" });
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = blobUrl;
    a.download = mod.mod_original_filename || `${mod.slug}${mod.mod_file_ext || ".mcaddon"}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);

    if (bar) bar.style.width = "100%";
    if (txt) txt.textContent = "İndirme tamamlandı! Dosyayı açarak Minecraft'a aktarabilirsiniz.";
    showToast("Mod dosyası doğrudan indirildi.", "success");
  } catch (err) {
    if (txt) txt.textContent = `Hata: ${err.message}`;
    showToast(err.message, "error");
  }
}
