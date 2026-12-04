const AppState = {
  user: null,
  categories: [],
  versions: [],
  searchTimer: null,
};

function navigate(path) {
  if (window.location.pathname + window.location.search !== path) {
    window.history.pushState({}, "", path);
  }
  renderRoute();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function updateHeaderAuth() {
  const slot = document.getElementById("authHeaderSlot");
  const adminNav = document.getElementById("navAdminLink");
  if (!slot) return;

  if (AppState.user) {
    const isAdmin = AppState.user.role === "admin";
    if (adminNav) adminNav.classList.toggle("hidden", !isAdmin);
    slot.innerHTML = `
      <div class="user-pill">
        <span>${escapeHtml(AppState.user.username)}</span>
        <span class="user-role-badge ${isAdmin ? "admin" : ""}">${isAdmin ? "Admin" : "Üye"}</span>
        <button type="button" class="btn btn-secondary btn-sm" id="logoutBtn">Çıkış</button>
      </div>
    `;
    document.getElementById("logoutBtn").addEventListener("click", async () => {
      await Api.logout();
      AppState.user = null;
      updateHeaderAuth();
      showToast("Oturum kapatıldı.");
      if (window.location.pathname.startsWith("/admin")) navigate("/");
      else renderRoute();
    });
  } else {
    if (adminNav) adminNav.classList.add("hidden");
    slot.innerHTML = `
      <button type="button" class="btn btn-primary btn-sm" id="openAuthBtn">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><polyline points="10 17 15 12 10 7"/><line x1="15" y1="12" x2="3" y2="12"/></svg>
        Giriş Yap
      </button>
    `;
    document.getElementById("openAuthBtn").addEventListener("click", () => openAuthModal("user-login"));
  }
}

function openAuthModal(defaultTab = "user-login") {
  const modal = document.getElementById("authModal");
  modal.classList.remove("hidden");
  switchAuthTab(defaultTab);
}

function closeAuthModal() {
  document.getElementById("authModal").classList.add("hidden");
  document.getElementById("authErrorBox").classList.add("hidden");
}

function switchAuthTab(tabName) {
  document.querySelectorAll(".auth-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.authTab === tabName);
  });
  document.getElementById("userLoginForm").classList.toggle("hidden", tabName !== "user-login");
  document.getElementById("userRegisterForm").classList.toggle("hidden", tabName !== "user-register");
  document.getElementById("adminLoginForm").classList.toggle("hidden", tabName !== "admin-login");
  document.getElementById("authErrorBox").classList.add("hidden");
}

function renderModCard(mod) {
  const imgUrl = mod.thumbnail_image_url || mod.cover_image_url;
  const mediaHtml = imgUrl
    ? `<img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(mod.title)}" loading="lazy" />`
    : `<div class="mod-placeholder-art"><svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg></div>`;

  const badges = [];
  if (mod.is_featured) badges.push(`<span class="badge badge-featured">Öne Çıkan</span>`);
  if (mod.is_popular) badges.push(`<span class="badge badge-popular">Popüler</span>`);
  if (mod.is_new) badges.push(`<span class="badge badge-new">Yeni</span>`);

  const verText = mod.versions && mod.versions.length ? mod.versions.slice(0, 2).join(", ") : "Bedrock";
  const extBadge = mod.mod_file_ext ? `<span class="badge badge-ext">${escapeHtml(mod.mod_file_ext)}</span>` : "";

  return `
    <article class="mod-card" data-mod-slug="${escapeHtml(mod.slug)}">
      <div class="mod-card-media">
        ${mediaHtml}
        <div class="mod-card-badges">${badges.join("")}</div>
      </div>
      <div class="mod-card-body">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
          <span class="badge badge-cat">${escapeHtml(mod.category ? mod.category.name : "Genel")}</span>
          ${extBadge}
        </div>
        <h3 class="mod-card-title">${escapeHtml(mod.title)}</h3>
        <p class="mod-card-desc">${escapeHtml(mod.short_description || "MCPE Bedrock modu.")}</p>
        <div class="mod-card-footer">
          <span class="badge badge-ver">MC ${escapeHtml(verText)}</span>
          <span>${mod.download_count || 0} indirme</span>
        </div>
      </div>
    </article>
  `;
}

function renderCategoryCard(cat) {
  const thumb = cat.image_url
    ? `<img src="${escapeHtml(cat.image_url)}" alt="${escapeHtml(cat.name)}" loading="lazy" />`
    : `<span>${escapeHtml(cat.name.slice(0, 2).toUpperCase())}</span>`;
  return `
    <div class="category-card" data-cat-slug="${escapeHtml(cat.slug)}">
      <div class="category-thumb">${thumb}</div>
      <div class="category-info">
        <h3>${escapeHtml(cat.name)}</h3>
        <span>${cat.mod_count || 0} mod</span>
      </div>
    </div>
  `;
}

function bindCardClicks(container) {
  container.querySelectorAll("[data-mod-slug]").forEach((el) => {
    el.addEventListener("click", () => navigate(`/mod/${el.dataset.modSlug}`));
  });
  container.querySelectorAll("[data-cat-slug]").forEach((el) => {
    el.addEventListener("click", () => navigate(`/mods?category=${encodeURIComponent(el.dataset.catSlug)}`));
  });
}

function setupSearchEngine(root, initialQ = "", initialCat = "", initialVer = "") {
  const input = root.querySelector("#heroSearchInput");
  const catSel = root.querySelector("#heroCatSelect");
  const verSel = root.querySelector("#heroVerSelect");
  const btn = root.querySelector("#heroSearchBtn");
  const dropdown = root.querySelector("#liveSearchDropdown");
  if (!input) return;

  input.value = initialQ;
  if (catSel && initialCat) catSel.value = initialCat;
  if (verSel && initialVer) verSel.value = initialVer;

  const runLiveSearch = async () => {
    const q = input.value.trim();
    const category = catSel ? catSel.value : "";
    const version = verSel ? verSel.value : "";
    if (!q && !category && !version) {
      dropdown.classList.add("hidden");
      dropdown.innerHTML = "";
      return;
    }
    try {
      const res = await Api.searchMods(q, category, version);
      if (!res.mods.length) {
        dropdown.innerHTML = `<div class="live-result-item"><span>Eşleşen mod bulunamadı.</span></div>`;
      } else {
        dropdown.innerHTML = res.mods
          .map((m) => {
            const thumb = m.thumbnail_image_url || m.cover_image_url || "";
            const imgEl = thumb
              ? `<img class="live-result-thumb" src="${escapeHtml(thumb)}" alt="${escapeHtml(m.title)}" />`
              : `<div class="live-result-thumb"></div>`;
            return `
              <div class="live-result-item" data-live-slug="${escapeHtml(m.slug)}">
                ${imgEl}
                <div class="live-result-meta">
                  <div class="live-result-title">${escapeHtml(m.title)}</div>
                  <div class="live-result-sub">${escapeHtml(m.category ? m.category.name : "Genel")} · ${escapeHtml((m.versions || []).slice(0, 3).join(", ") || "Bedrock")}</div>
                </div>
              </div>
            `;
          })
          .join("");
        dropdown.querySelectorAll("[data-live-slug]").forEach((item) => {
          item.addEventListener("click", () => {
            dropdown.classList.add("hidden");
            navigate(`/mod/${item.dataset.liveSlug}`);
          });
        });
      }
      dropdown.classList.remove("hidden");
    } catch {
      dropdown.classList.add("hidden");
    }
  };

  input.addEventListener("input", () => {
    clearTimeout(AppState.searchTimer);
    AppState.searchTimer = setTimeout(runLiveSearch, 220);
  });
  if (catSel) catSel.addEventListener("change", runLiveSearch);
  if (verSel) verSel.addEventListener("change", runLiveSearch);

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".search-engine-wrap")) {
      dropdown.classList.add("hidden");
    }
  });

  const submitSearch = () => {
    dropdown.classList.add("hidden");
    const qs = new URLSearchParams();
    if (input.value.trim()) qs.set("q", input.value.trim());
    if (catSel && catSel.value) qs.set("category", catSel.value);
    if (verSel && verSel.value) qs.set("version", verSel.value);
    navigate(`/mods${qs.toString() ? "?" + qs.toString() : ""}`);
  };

  btn.addEventListener("click", submitSearch);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitSearch();
    }
  });
}

function searchBarHtml() {
  const catOpts = AppState.categories
    .map((c) => `<option value="${escapeHtml(c.slug)}">${escapeHtml(c.name)}</option>`)
    .join("");
  const verOpts = AppState.versions
    .map((v) => `<option value="${escapeHtml(v)}">${escapeHtml(v)}</option>`)
    .join("");

  return `
    <div class="search-engine-wrap">
      <div class="search-bar-card">
        <div class="search-input-wrap">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
          <input type="text" id="heroSearchInput" class="search-input" placeholder="Mod adı veya özellik ara (örn: silah, shader, ejderha)..." autocomplete="off" />
        </div>
        <select id="heroCatSelect" class="search-select" aria-label="Kategori Filtresi">
          <option value="">Tüm Kategoriler</option>
          ${catOpts}
        </select>
        <select id="heroVerSelect" class="search-select" aria-label="Minecraft Sürümü Filtresi">
          <option value="">Tüm Sürümler</option>
          ${verOpts}
        </select>
        <button type="button" id="heroSearchBtn" class="btn btn-primary">Mod Ara</button>
      </div>
      <div id="liveSearchDropdown" class="live-search-dropdown hidden"></div>
    </div>
  `;
}

async function renderHomePage() {
  document.title = "BedrockVault — Reklamsız Modern MCPE Mod Platformu";
  const root = document.getElementById("appRoot");
  root.innerHTML = `
    <section class="hero-section">
      <div class="container hero-content">
        <div class="hero-badge">Reklamsız · Doğrudan Sunucudan İndirme · MCPE Bedrock</div>
        <h1 class="hero-title">Minecraft Bedrock Modlarını <span>Hızlı ve Güvenle</span> İndir</h1>
        <p class="hero-subtitle">Bekleme sayfası yok, yönlendirme yok, reklam yok. Aradığın .mcaddon, .mcpack ve .mcworld dosyalarını tek tıkla doğrudan indir.</p>
        ${searchBarHtml()}
      </div>
    </section>

    <section class="section-block">
      <div class="container">
        <div class="section-header">
          <div>
            <h2 class="section-title">Öne Çıkan Modlar</h2>
            <p class="section-subtitle">Editör tarafından seçilmiş en kaliteli MCPE eklentileri</p>
          </div>
          <a href="/mods" class="btn btn-secondary btn-sm" data-link="/mods">Tümünü Gör</a>
        </div>
        <div id="featuredModsGrid" class="mods-grid"></div>
      </div>
    </section>

    <section class="section-block" style="padding-top:10px;">
      <div class="container">
        <div class="section-header">
          <div>
            <h2 class="section-title">Son Eklenen Modlar</h2>
            <p class="section-subtitle">Platforma yeni yüklenen güncel modlar</p>
          </div>
        </div>
        <div id="latestModsGrid" class="mods-grid"></div>
      </div>
    </section>

    <section class="section-block" style="padding-top:10px;">
      <div class="container">
        <div class="section-header">
          <div>
            <h2 class="section-title">Popüler Modlar</h2>
            <p class="section-subtitle">Oyuncular tarafından en çok tercih edilen paketler</p>
          </div>
        </div>
        <div id="popularModsGrid" class="mods-grid"></div>
      </div>
    </section>

    <section class="section-block" style="padding-top:10px;">
      <div class="container">
        <div class="section-header">
          <div>
            <h2 class="section-title">Mod Kategorileri</h2>
            <p class="section-subtitle">İlgilendiğin türe göre modları keşfet</p>
          </div>
          <a href="/categories" class="btn btn-secondary btn-sm" data-link="/categories">Tüm Kategoriler</a>
        </div>
        <div id="homeCategoriesGrid" class="categories-grid"></div>
      </div>
    </section>
  `;

  setupSearchEngine(root);

  const [featuredRes, latestRes, popularRes] = await Promise.all([
    Api.getMods({ section: "featured", limit: 6 }),
    Api.getMods({ section: "latest", limit: 6 }),
    Api.getMods({ section: "popular", limit: 6 }),
  ]);

  const fillGrid = (id, mods, emptyMsg) => {
    const el = document.getElementById(id);
    if (!el) return;
    if (!mods.length) {
      el.className = "";
      el.innerHTML = `<div class="empty-state">${emptyMsg}</div>`;
    } else {
      el.className = "mods-grid";
      el.innerHTML = mods.map(renderModCard).join("");
      bindCardClicks(el);
    }
  };

  fillGrid("featuredModsGrid", featuredRes.mods, "Henüz öne çıkarılmış mod bulunmuyor.");
  fillGrid("latestModsGrid", latestRes.mods, "Henüz eklenmiş mod bulunmuyor.");
  fillGrid("popularModsGrid", popularRes.mods, "Henüz popüler mod bulunmuyor.");

  const catEl = document.getElementById("homeCategoriesGrid");
  catEl.innerHTML = AppState.categories.map(renderCategoryCard).join("");
  bindCardClicks(catEl);
}

async function renderModsListPage() {
  const params = new URLSearchParams(window.location.search);
  const q = params.get("q") || "";
  const category = params.get("category") || "";
  const version = params.get("version") || "";
  document.title = "Tüm Modlar — BedrockVault";

  const root = document.getElementById("appRoot");
  root.innerHTML = `
    <section class="hero-section" style="padding:32px 0;">
      <div class="container">
        <h1 style="margin:0 0 16px; text-align:center;">Mod Kataloğu ve Gelişmiş Arama</h1>
        ${searchBarHtml()}
      </div>
    </section>
    <section class="section-block">
      <div class="container">
        <div class="section-header">
          <div>
            <h2 class="section-title">Sonuçlar</h2>
            <p class="section-subtitle" id="modsCountSubtitle">Yükleniyor...</p>
          </div>
          ${(q || category || version) ? `<button type="button" class="btn btn-secondary btn-sm" id="clearFiltersBtn">Filtreleri Temizle</button>` : ""}
        </div>
        <div id="catalogModsGrid" class="mods-grid"></div>
      </div>
    </section>
  `;

  setupSearchEngine(root, q, category, version);
  const clearBtn = document.getElementById("clearFiltersBtn");
  if (clearBtn) clearBtn.addEventListener("click", () => navigate("/mods"));

  const res = await Api.getMods({ q, category, version, limit: 60 });
  document.getElementById("modsCountSubtitle").textContent = `${res.total} mod bulundu`;
  const grid = document.getElementById("catalogModsGrid");
  if (!res.mods.length) {
    grid.className = "";
    grid.innerHTML = `<div class="empty-state">Arama kriterlerinize uygun yayınlanmış mod bulunamadı.</div>`;
  } else {
    grid.innerHTML = res.mods.map(renderModCard).join("");
    bindCardClicks(grid);
  }
}

async function renderCategoriesPage() {
  document.title = "Kategoriler — BedrockVault";
  const root = document.getElementById("appRoot");
  const res = await Api.getCategories();
  AppState.categories = res.categories;
  root.innerHTML = `
    <section class="section-block">
      <div class="container">
        <div class="section-header">
          <div>
            <h1 class="section-title">Mod Kategorileri</h1>
            <p class="section-subtitle">Minecraft Bedrock modlarını kategorilere göre filtreleyin</p>
          </div>
        </div>
        <div class="categories-grid" id="allCategoriesGrid">
          ${AppState.categories.map(renderCategoryCard).join("")}
        </div>
      </div>
    </section>
  `;
  bindCardClicks(root);
}

async function renderModDetailPage(slug) {
  const root = document.getElementById("appRoot");
  root.innerHTML = `<div class="container section-block"><p>Mod yükleniyor...</p></div>`;
  try {
    const res = await Api.getModDetail(slug);
    const mod = res.mod;
    document.title = `${mod.title} — BedrockVault`;

    const coverHtml = mod.cover_image_url
      ? `<img class="detail-cover" src="${escapeHtml(mod.cover_image_url)}" alt="${escapeHtml(mod.title)}" />`
      : `<div class="detail-cover mod-placeholder-art"><svg width="64" height="64" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg></div>`;

    const versionBadges = (mod.versions || []).length
      ? mod.versions.map((v) => `<span class="badge badge-ver">MC ${escapeHtml(v)}</span>`).join("")
      : `<span class="badge badge-ver">Bedrock</span>`;

    const videoSection = mod.youtube_id
      ? `
        <div class="detail-panel">
          <h2>Tanıtım &amp; Oynanış Videosu</h2>
          <div class="video-embed-wrap">
            <iframe src="https://www.youtube.com/embed/${escapeHtml(mod.youtube_id)}" title="${escapeHtml(mod.title)} Video" allowfullscreen loading="lazy"></iframe>
          </div>
        </div>
      `
      : "";

    const featuresSection = (mod.features || []).length
      ? `
        <div class="detail-panel">
          <h2>Mod Özellikleri</h2>
          <ul class="feature-list">
            ${mod.features.map((f) => `<li><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="2" style="flex-shrink:0;margin-top:2px;"><polyline points="20 6 9 17 4 12"/></svg><span>${escapeHtml(f)}</span></li>`).join("")}
          </ul>
        </div>
      `
      : "";

    const gallerySection = (mod.gallery || []).length
      ? `
        <div class="detail-panel">
          <h2>Ekran Görüntüleri</h2>
          <div class="gallery-grid">
            ${mod.gallery.map((g) => `<div class="gallery-item" data-lightbox-img="${escapeHtml(g.image_url)}"><img src="${escapeHtml(g.image_url)}" alt="${escapeHtml(mod.title)}" loading="lazy" /></div>`).join("")}
          </div>
        </div>
      `
      : "";

    root.innerHTML = `
      <div class="container section-block">
        <div style="margin-bottom:14px;">
          <a href="/mods" class="btn btn-secondary btn-sm" data-link="/mods">&larr; Tüm Modlara Dön</a>
        </div>

        <div class="detail-hero">
          ${coverHtml}
        </div>

        <div class="detail-layout">
          <div class="detail-main">
            <div class="detail-panel">
              <div style="display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
                ${mod.category ? `<a href="/mods?category=${escapeHtml(mod.category.slug)}" class="badge badge-cat" data-link="/mods?category=${escapeHtml(mod.category.slug)}">${escapeHtml(mod.category.name)}</a>` : ""}
                ${mod.is_featured ? `<span class="badge badge-featured">Öne Çıkan</span>` : ""}
                ${mod.is_popular ? `<span class="badge badge-popular">Popüler</span>` : ""}
                ${mod.is_new ? `<span class="badge badge-new">Yeni</span>` : ""}
              </div>
              <h1 style="margin:0 0 10px; font-size:2rem;">${escapeHtml(mod.title)}</h1>
              <p style="color:var(--text-muted); font-size:1.05rem; margin:0 0 16px;">${escapeHtml(mod.short_description)}</p>
              <div style="display:flex; flex-wrap:wrap; gap:6px;">${versionBadges}</div>
            </div>

            ${videoSection}

            <div class="detail-panel">
              <h2>Mod Hakkında Detaylı Bilgi</h2>
              <div style="white-space:pre-line; color:#cbd5e1;">${escapeHtml(mod.detailed_description || "Detaylı açıklama eklenmemiş.")}</div>
            </div>

            ${featuresSection}
            ${gallerySection}

            <div class="detail-panel">
              <h2>Kurulum Talimatları</h2>
              <div style="white-space:pre-line; color:#cbd5e1;">${escapeHtml(mod.install_instructions || "1. DIRECT DOWNLOAD butonuna basarak dosyayı indirin.\n2. İndirilen .mcaddon / .mcpack / .mcworld dosyasının üzerine dokunun.\n3. Minecraft Bedrock otomatik olarak açılacak ve modu içe aktaracaktır.")}</div>
            </div>
          </div>

          <aside class="download-sidebar">
            <div class="detail-panel">
              <h3>Doğrudan Sunucudan İndir</h3>
              <div class="meta-table">
                <div class="meta-row">
                  <span class="meta-label">Dosya Türü</span>
                  <strong>${escapeHtml(mod.mod_file_ext || "Belirtilmedi")}</strong>
                </div>
                <div class="meta-row">
                  <span class="meta-label">Dosya Boyutu</span>
                  <strong>${escapeHtml(mod.mod_file_size_formatted || "0 B")}</strong>
                </div>
                <div class="meta-row">
                  <span class="meta-label">İndirme Sayısı</span>
                  <strong>${mod.download_count || 0}</strong>
                </div>
                <div class="meta-row">
                  <span class="meta-label">Reklam / Bekleme</span>
                  <strong style="color:var(--success);">Yok (%100 Direkt)</strong>
                </div>
              </div>

              ${
                mod.has_file
                  ? `<button type="button" id="directDownloadBtn" class="btn btn-success btn-lg btn-full">
                      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                      DIRECT DOWNLOAD
                    </button>`
                  : `<button type="button" class="btn btn-secondary btn-lg btn-full" disabled>Dosya Henüz Yüklenmedi</button>`
              }

              <div id="dlStatusBox" class="download-status-box hidden">
                <div id="dlStatusText">Hazırlanıyor...</div>
                <div class="progress-track"><div id="dlProgressBar" class="progress-fill"></div></div>
              </div>
            </div>
          </aside>
        </div>
      </div>
    `;

    const dlBtn = document.getElementById("directDownloadBtn");
    if (dlBtn) {
      dlBtn.addEventListener("click", () => {
        triggerDirectDownload(mod, "dlStatusBox", "dlProgressBar", "dlStatusText");
      });
    }

    root.querySelectorAll("[data-lightbox-img]").forEach((el) => {
      el.addEventListener("click", () => {
        const infoModal = document.getElementById("infoModal");
        document.getElementById("infoModalBody").innerHTML = `<img src="${escapeHtml(el.dataset.lightboxImg)}" alt="Önizleme" style="width:100%; border-radius:10px;" />`;
        infoModal.classList.remove("hidden");
      });
    });
  } catch (err) {
    root.innerHTML = `
      <div class="container section-block">
        <div class="empty-state">
          <h2>Mod Bulunamadı</h2>
          <p>${escapeHtml(err.message)}</p>
          <a href="/" class="btn btn-primary" data-link="/">Ana Sayfaya Dön</a>
        </div>
      </div>
    `;
  }
}

function renderRoute() {
  const path = window.location.pathname;
  document.querySelectorAll(".nav-link").forEach((a) => {
    a.classList.toggle("active", a.getAttribute("href") === path);
  });
  document.getElementById("mainNav").classList.remove("open");

  if (path === "/" || path === "") {
    renderHomePage();
  } else if (path === "/mods") {
    renderModsListPage();
  } else if (path === "/categories") {
    renderCategoriesPage();
  } else if (path.startsWith("/mod/")) {
    const slug = path.replace(/^\/mod\//, "").split("/")[0];
    renderModDetailPage(slug);
  } else if (path === "/admin") {
    renderAdminPage();
  } else {
    renderHomePage();
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  // Navigation link delegation
  document.body.addEventListener("click", (e) => {
    const link = e.target.closest("[data-link]");
    if (link) {
      e.preventDefault();
      navigate(link.dataset.link);
    }
  });

  // Mobile menu
  const mobileBtn = document.getElementById("mobileMenuBtn");
  const mainNav = document.getElementById("mainNav");
  mobileBtn.addEventListener("click", () => {
    const open = mainNav.classList.toggle("open");
    mobileBtn.setAttribute("aria-expanded", String(open));
  });

  // Auth Modal Controls
  document.getElementById("closeAuthModal").addEventListener("click", closeAuthModal);
  document.getElementById("authModal").addEventListener("click", (e) => {
    if (e.target.id === "authModal") closeAuthModal();
  });
  document.querySelectorAll(".auth-tab").forEach((tab) => {
    tab.addEventListener("click", () => switchAuthTab(tab.dataset.authTab));
  });

  document.getElementById("closeInfoModal").addEventListener("click", () => {
    document.getElementById("infoModal").classList.add("hidden");
  });
  document.getElementById("infoModal").addEventListener("click", (e) => {
    if (e.target.id === "infoModal") e.target.classList.add("hidden");
  });

  // Footer info modals
  document.getElementById("footerAboutLink").addEventListener("click", (e) => {
    e.preventDefault();
    document.getElementById("infoModalBody").innerHTML = `
      <h2>BedrockVault Hakkında</h2>
      <p style="color:var(--text-muted);">BedrockVault, Minecraft Pocket Edition / Bedrock Edition oyuncuları için geliştirilmiş, tamamen reklamsız ve doğrudan sunucu indirmeli bir mod platformudur. Üçüncü taraf kısaltma linkleri veya bekleme sayfaları olmadan dosyaları güvenle indirebilirsiniz.</p>
    `;
    document.getElementById("infoModal").classList.remove("hidden");
  });

  document.getElementById("footerGuideLink").addEventListener("click", (e) => {
    e.preventDefault();
    document.getElementById("infoModalBody").innerHTML = `
      <h2>MCPE Kurulum Rehberi</h2>
      <ol style="color:#cbd5e1; padding-left:20px; display:grid; gap:8px;">
        <li>İndirmek istediğiniz modun detay sayfasında <strong>DIRECT DOWNLOAD</strong> butonuna basın.</li>
        <li><strong>.mcaddon</strong>, <strong>.mcpack</strong> veya <strong>.mcworld</strong> dosyası cihazınıza doğrudan inecektir.</li>
        <li>Android veya iOS cihazınızda indirilen dosyaya dokunup "Minecraft ile Aç" seçeneğini seçin.</li>
        <li>Oyun içi dünya ayarlarından Kaynak Paketleri ve Davranış Paketleri bölümlerinden modu aktif edin.</li>
      </ol>
    `;
    document.getElementById("infoModal").classList.remove("hidden");
  });

  // Auth Form Submissions
  const showAuthErr = (msg) => {
    const box = document.getElementById("authErrorBox");
    box.textContent = msg;
    box.classList.remove("hidden");
  };

  document.getElementById("userLoginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await Api.loginUser(
        document.getElementById("loginIdentifier").value,
        document.getElementById("loginPassword").value
      );
      AppState.user = res.user;
      updateHeaderAuth();
      closeAuthModal();
      showToast(`Hoş geldin, ${res.user.username}!`);
    } catch (err) {
      showAuthErr(err.message);
    }
  });

  document.getElementById("userRegisterForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await Api.registerUser(
        document.getElementById("regUsername").value,
        document.getElementById("regEmail").value,
        document.getElementById("regPassword").value
      );
      AppState.user = res.user;
      updateHeaderAuth();
      closeAuthModal();
      showToast("Hesabınız oluşturuldu ve giriş yapıldı!");
    } catch (err) {
      showAuthErr(err.message);
    }
  });

  document.getElementById("adminLoginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await Api.loginAdmin(
        document.getElementById("adminIdentifier").value,
        document.getElementById("adminPassword").value
      );
      AppState.user = res.user;
      updateHeaderAuth();
      closeAuthModal();
      showToast("Admin girişi başarılı!");
      navigate("/admin");
    } catch (err) {
      showAuthErr(err.message);
    }
  });

  window.addEventListener("popstate", renderRoute);

  // Initial Boot Fetch
  try {
    const [meRes, catRes, verRes] = await Promise.all([
      Api.getMe(),
      Api.getCategories(),
      Api.getVersions(),
    ]);
    AppState.user = meRes.user;
    AppState.categories = catRes.categories;
    AppState.versions = verRes.versions;
  } catch (err) {
    console.error("Başlangıç verisi yüklenemedi:", err);
  }
  updateHeaderAuth();
  renderRoute();
});
