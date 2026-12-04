const AdminState = {
  mods: [],
  categories: [],
  editingModId: null,
  editingCatId: null,
  activeTab: "mods",
};

async function renderAdminPage() {
  document.title = "Admin Paneli — BedrockVault";
  const root = document.getElementById("appRoot");

  if (!AppState.user || AppState.user.role !== "admin") {
    root.innerHTML = `
      <div class="container section-block">
        <div class="empty-state" style="max-width:520px; margin:0 auto;">
          <h2>Yetkisiz Erişim</h2>
          <p>Bu yönetim paneli yalnızca site yöneticisine (Admin) özeldir ve sunucu tarafında korunmaktadır.</p>
          <button type="button" class="btn btn-accent" id="adminPromptLoginBtn">Admin Girişi Yap</button>
        </div>
      </div>
    `;
    document.getElementById("adminPromptLoginBtn").addEventListener("click", () => openAuthModal("admin-login"));
    return;
  }

  root.innerHTML = `<div class="container admin-shell"><p>Admin paneli yükleniyor...</p></div>`;

  try {
    const [statsRes, modsRes, catsRes, versRes] = await Promise.all([
      Api.adminGetStats(),
      Api.adminGetMods(),
      Api.getCategories(),
      Api.getVersions(),
    ]);
    AdminState.mods = modsRes.mods;
    AdminState.categories = catsRes.categories;
    AppState.categories = catsRes.categories;
    AppState.versions = versRes.versions;

    const s = statsRes.stats;
    root.innerHTML = `
      <div class="container admin-shell">
        <div class="section-header">
          <div>
            <h1 class="section-title">Admin Yönetim Paneli</h1>
            <p class="section-subtitle">Modları, kategorileri, çoklu sürümleri, videoları, görselleri ve mod dosyalarını yönetin.</p>
          </div>
          <button type="button" class="btn btn-primary" id="newModShortcutBtn">+ Yeni Mod Ekle</button>
        </div>

        <div class="admin-stats-grid">
          <div class="stat-card"><div class="stat-label">Toplam Mod</div><div class="stat-value">${s.total_mods}</div></div>
          <div class="stat-card"><div class="stat-label">Yayındaki Mod</div><div class="stat-value">${s.published_mods}</div></div>
          <div class="stat-card"><div class="stat-label">Kategori</div><div class="stat-value">${s.total_categories}</div></div>
          <div class="stat-card"><div class="stat-label">Toplam İndirme</div><div class="stat-value">${s.total_downloads}</div></div>
          <div class="stat-card"><div class="stat-label">Kayıtlı Kullanıcı</div><div class="stat-value">${s.total_users}</div></div>
        </div>

        <div class="admin-tabs">
          <button type="button" class="btn ${AdminState.activeTab === "mods" ? "btn-primary" : "btn-secondary"}" data-admin-tab="mods">Mod Yönetimi</button>
          <button type="button" class="btn ${AdminState.activeTab === "mod-form" ? "btn-primary" : "btn-secondary"}" data-admin-tab="mod-form">${AdminState.editingModId ? "Modu Düzenle" : "Yeni Mod Ekle"}</button>
          <button type="button" class="btn ${AdminState.activeTab === "categories" ? "btn-primary" : "btn-secondary"}" data-admin-tab="categories">Kategori Yönetimi</button>
        </div>

        <div id="adminTabContent" class="admin-panel-card"></div>
      </div>
    `;

    document.getElementById("newModShortcutBtn").addEventListener("click", () => {
      AdminState.editingModId = null;
      AdminState.activeTab = "mod-form";
      renderAdminPage();
    });

    root.querySelectorAll("[data-admin-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        AdminState.activeTab = btn.dataset.adminTab;
        if (AdminState.activeTab === "mods") AdminState.editingModId = null;
        renderAdminPage();
      });
    });

    if (AdminState.activeTab === "mods") renderAdminModsTable();
    else if (AdminState.activeTab === "mod-form") renderAdminModForm();
    else if (AdminState.activeTab === "categories") renderAdminCategoriesTab();
  } catch (err) {
    root.innerHTML = `<div class="container admin-shell"><div class="alert alert-error">${escapeHtml(err.message)}</div></div>`;
  }
}

function renderAdminModsTable() {
  const container = document.getElementById("adminTabContent");
  if (!AdminState.mods.length) {
    container.innerHTML = `<div class="empty-state">Henüz mod eklenmedi. "Yeni Mod Ekle" butonuna basarak ilk modunuzu yükleyebilirsiniz.</div>`;
    return;
  }

  container.innerHTML = `
    <div class="table-responsive">
      <table class="data-table">
        <thead>
          <tr>
            <th>Mod</th>
            <th>Kategori</th>
            <th>Dosya</th>
            <th>Durum &amp; Etiketler</th>
            <th>İndirme</th>
            <th>İşlemler</th>
          </tr>
        </thead>
        <tbody>
          ${AdminState.mods
            .map((m) => `
              <tr>
                <td>
                  <strong>${escapeHtml(m.title)}</strong>
                  <div style="font-size:0.78rem; color:var(--text-muted);">${escapeHtml((m.versions || []).join(", ") || "Sürüm yok")}</div>
                </td>
                <td>${escapeHtml(m.category ? m.category.name : "-")}</td>
                <td>
                  ${m.has_file ? `<span class="badge badge-ext">${escapeHtml(m.mod_file_ext)}</span> <span style="font-size:0.78rem;">${escapeHtml(m.mod_file_size_formatted)}</span>` : `<span style="color:var(--text-dim);">Dosya yok</span>`}
                </td>
                <td>
                  <div style="display:flex; flex-wrap:wrap; gap:6px;">
                    <button type="button" class="btn btn-sm ${m.is_published ? "btn-success" : "btn-secondary"}" data-flag-id="${m.id}" data-flag-key="is_published" data-flag-val="${!m.is_published}">${m.is_published ? "Yayında" : "Taslak"}</button>
                    <button type="button" class="btn btn-sm ${m.is_featured ? "btn-primary" : "btn-secondary"}" data-flag-id="${m.id}" data-flag-key="is_featured" data-flag-val="${!m.is_featured}">Öne Çıkar</button>
                    <button type="button" class="btn btn-sm ${m.is_popular ? "btn-accent" : "btn-secondary"}" data-flag-id="${m.id}" data-flag-key="is_popular" data-flag-val="${!m.is_popular}">Popüler</button>
                    <button type="button" class="btn btn-sm ${m.is_new ? "btn-primary" : "btn-secondary"}" data-flag-id="${m.id}" data-flag-key="is_new" data-flag-val="${!m.is_new}">Yeni</button>
                  </div>
                </td>
                <td>${m.download_count || 0}</td>
                <td>
                  <div style="display:flex; gap:6px;">
                    <button type="button" class="btn btn-secondary btn-sm" data-edit-mod="${m.id}">Düzenle</button>
                    <button type="button" class="btn btn-danger btn-sm" data-del-mod="${m.id}">Sil</button>
                  </div>
                </td>
              </tr>
            `)
            .join("")}
        </tbody>
      </table>
    </div>
  `;

  container.querySelectorAll("[data-flag-id]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await Api.adminToggleModFlags(Number(btn.dataset.flagId), {
          [btn.dataset.flagKey]: btn.dataset.flagVal === "true",
        });
        showToast("Mod durumu güncellendi.");
        renderAdminPage();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });

  container.querySelectorAll("[data-edit-mod]").forEach((btn) => {
    btn.addEventListener("click", () => {
      AdminState.editingModId = Number(btn.dataset.editMod);
      AdminState.activeTab = "mod-form";
      renderAdminPage();
    });
  });

  container.querySelectorAll("[data-del-mod]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("Bu modu ve tüm dosyalarını kalıcı olarak silmek istediğinize emin misiniz?")) return;
      try {
        await Api.adminDeleteMod(Number(btn.dataset.delMod));
        showToast("Mod silindi.");
        renderAdminPage();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });
}

function renderAdminModForm() {
  const container = document.getElementById("adminTabContent");
  const mod = AdminState.editingModId
    ? AdminState.mods.find((m) => m.id === AdminState.editingModId)
    : null;

  const selectedVersions = new Set(mod ? mod.versions : []);
  const allVersions = Array.from(new Set([...AppState.versions, ...selectedVersions]));

  container.innerHTML = `
    <h2 style="margin-top:0;">${mod ? `Modu Düzenle: ${escapeHtml(mod.title)}` : "Yeni Mod Ekle"}</h2>
    <form id="adminModForm" class="admin-form-grid">
      <div class="form-group">
        <label for="modTitle">Mod Adı *</label>
        <input type="text" id="modTitle" required value="${escapeHtml(mod ? mod.title : "")}" placeholder="Örn: Ultra Weapons Pack" />
      </div>

      <div class="form-group">
        <label for="modCategory">Kategori</label>
        <select id="modCategory">
          <option value="">Kategori Seçin</option>
          ${AdminState.categories
            .map((c) => `<option value="${c.id}" ${mod && mod.category_id === c.id ? "selected" : ""}>${escapeHtml(c.name)}</option>`)
            .join("")}
        </select>
      </div>

      <div class="form-group form-span-2">
        <label for="modShortDesc">Kısa Açıklama</label>
        <input type="text" id="modShortDesc" value="${escapeHtml(mod ? mod.short_description : "")}" placeholder="Mod kartlarında görünecek kısa özet..." />
      </div>

      <div class="form-group form-span-2">
        <label for="modDetailDesc">Detaylı Açıklama</label>
        <textarea id="modDetailDesc" rows="4" placeholder="Mod hakkında detaylı bilgi...">${escapeHtml(mod ? mod.detailed_description : "")}</textarea>
      </div>

      <div class="form-group">
        <label for="modFeatures">Mod Özellikleri (Her satıra 1 özellik)</label>
        <textarea id="modFeatures" rows="4" placeholder="Özel 3D silah modelleri\nSurvival uyumlu tarifler">${escapeHtml(mod && mod.features ? mod.features.join("\n") : "")}</textarea>
      </div>

      <div class="form-group">
        <label for="modInstall">Kurulum Talimatları</label>
        <textarea id="modInstall" rows="4" placeholder="Dosyayı indirin ve Minecraft ile açın...">${escapeHtml(mod ? mod.install_instructions : "")}</textarea>
      </div>

      <div class="form-group form-span-2">
        <label>Desteklenen Minecraft Sürümleri (Çoklu Seçim)</label>
        <div class="versions-picker" id="versionsPicker">
          ${allVersions
            .map((v) => `
              <label class="version-chip">
                <input type="checkbox" value="${escapeHtml(v)}" ${selectedVersions.has(v) ? "checked" : ""} />
                <span>${escapeHtml(v)}</span>
              </label>
            `)
            .join("")}
        </div>
        <div style="display:flex; gap:8px; margin-top:10px;">
          <input type="text" id="customVersionInput" placeholder="Özel sürüm ekle (örn: 1.21.60)" style="max-width:240px;" />
          <button type="button" class="btn btn-secondary btn-sm" id="addCustomVerBtn">Sürüm Ekle</button>
        </div>
      </div>

      <div class="form-group form-span-2">
        <label for="modYoutubeUrl">YouTube Video Bağlantısı</label>
        <div style="display:flex; gap:8px; align-items:center;">
          <input type="url" id="modYoutubeUrl" value="${escapeHtml(mod && mod.youtube_url ? mod.youtube_url : "")}" placeholder="https://www.youtube.com/watch?v=..." />
          ${mod && mod.youtube_url ? `<label style="display:inline-flex; align-items:center; gap:6px; white-space:nowrap; margin:0;"><input type="checkbox" id="clearYoutubeChk" /> Videoyu Kaldır</label>` : ""}
        </div>
      </div>

      <div class="form-group">
        <label for="modCoverFile">Kapak Görseli (PNG/JPG/WEBP)</label>
        <input type="file" id="modCoverFile" accept=".png,.jpg,.jpeg,.webp,.gif" />
      </div>

      <div class="form-group">
        <label for="modThumbFile">Küçük Resim / Thumbnail (Opsiyonel)</label>
        <input type="file" id="modThumbFile" accept=".png,.jpg,.jpeg,.webp,.gif" />
      </div>

      <div class="form-group form-span-2">
        <label for="modGalleryFiles">Detay Sayfası Ek Görselleri (Birden fazla seçebilirsiniz)</label>
        <input type="file" id="modGalleryFiles" accept=".png,.jpg,.jpeg,.webp,.gif" multiple />
        ${
          mod && mod.gallery && mod.gallery.length
            ? `<div class="existing-gallery-list">${mod.gallery
                .map((g) => `<div class="existing-gallery-thumb"><img src="${escapeHtml(g.image_url)}" alt="Galeri" /><button type="button" data-del-gal="${g.id}" title="Sil">&times;</button></div>`)
                .join("")}</div>`
            : ""
        }
      </div>

      <div class="form-group form-span-2">
        <label for="modPackageFile">Mod Dosyası (.mcaddon, .mcpack, .mcworld, .zip) ${mod && mod.mod_original_filename ? `— Mevcut: ${escapeHtml(mod.mod_original_filename)} (${escapeHtml(mod.mod_file_size_formatted)})` : ""}</label>
        <input type="file" id="modPackageFile" accept=".mcaddon,.mcpack,.mcworld,.zip" />
      </div>

      <div class="form-group form-span-2">
        <div class="flags-row">
          <label><input type="checkbox" id="flagPublished" ${!mod || mod.is_published ? "checked" : ""} /> Yayında</label>
          <label><input type="checkbox" id="flagFeatured" ${mod && mod.is_featured ? "checked" : ""} /> Öne Çıkan</label>
          <label><input type="checkbox" id="flagPopular" ${mod && mod.is_popular ? "checked" : ""} /> Popüler</label>
          <label><input type="checkbox" id="flagNew" ${!mod || mod.is_new ? "checked" : ""} /> Yeni Eklenen</label>
        </div>
      </div>

      <div class="form-span-2" style="display:flex; gap:10px; justify-content:flex-end;">
        <button type="button" class="btn btn-secondary" id="cancelModFormBtn">İptal</button>
        <button type="submit" class="btn btn-primary">${mod ? "Değişiklikleri Kaydet" : "Modu Yayınla"}</button>
      </div>
    </form>
  `;

  document.getElementById("addCustomVerBtn").addEventListener("click", () => {
    const inp = document.getElementById("customVersionInput");
    const val = inp.value.trim();
    if (!val) return;
    const picker = document.getElementById("versionsPicker");
    const chip = document.createElement("label");
    chip.className = "version-chip";
    chip.innerHTML = `<input type="checkbox" value="${escapeHtml(val)}" checked /><span>${escapeHtml(val)}</span>`;
    picker.appendChild(chip);
    inp.value = "";
  });

  container.querySelectorAll("[data-del-gal]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await Api.adminDeleteGalleryImage(mod.id, Number(btn.dataset.delGal));
        showToast("Galeri görseli silindi.");
        renderAdminPage();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });

  document.getElementById("cancelModFormBtn").addEventListener("click", () => {
    AdminState.editingModId = null;
    AdminState.activeTab = "mods";
    renderAdminPage();
  });

  document.getElementById("adminModForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData();
    fd.append("title", document.getElementById("modTitle").value);
    fd.append("category_id", document.getElementById("modCategory").value);
    fd.append("short_description", document.getElementById("modShortDesc").value);
    fd.append("detailed_description", document.getElementById("modDetailDesc").value);
    fd.append("features", document.getElementById("modFeatures").value);
    fd.append("install_instructions", document.getElementById("modInstall").value);

    const selectedVers = Array.from(document.querySelectorAll("#versionsPicker input:checked")).map((i) => i.value);
    fd.append("versions", JSON.stringify(selectedVers));
    fd.append("youtube_url", document.getElementById("modYoutubeUrl").value);

    const clearYt = document.getElementById("clearYoutubeChk");
    if (clearYt) fd.append("clear_youtube", String(clearYt.checked));

    fd.append("is_published", String(document.getElementById("flagPublished").checked));
    fd.append("is_featured", String(document.getElementById("flagFeatured").checked));
    fd.append("is_popular", String(document.getElementById("flagPopular").checked));
    fd.append("is_new", String(document.getElementById("flagNew").checked));

    const coverFile = document.getElementById("modCoverFile").files[0];
    if (coverFile) fd.append("cover_image", coverFile);

    const thumbFile = document.getElementById("modThumbFile").files[0];
    if (thumbFile) fd.append("thumbnail_image", thumbFile);

    const galleryFiles = document.getElementById("modGalleryFiles").files;
    for (let i = 0; i < galleryFiles.length; i++) {
      fd.append("gallery_images", galleryFiles[i]);
    }

    const modFile = document.getElementById("modPackageFile").files[0];
    if (modFile) fd.append("mod_file", modFile);

    try {
      if (mod) {
        await Api.adminUpdateMod(mod.id, fd);
        showToast("Mod başarıyla güncellendi!");
      } else {
        await Api.adminCreateMod(fd);
        showToast("Yeni mod başarıyla eklendi!");
      }
      AdminState.editingModId = null;
      AdminState.activeTab = "mods";
      renderAdminPage();
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}

function renderAdminCategoriesTab() {
  const container = document.getElementById("adminTabContent");
  const editCat = AdminState.editingCatId
    ? AdminState.categories.find((c) => c.id === AdminState.editingCatId)
    : null;

  container.innerHTML = `
    <div style="display:grid; gap:24px;">
      <form id="adminCategoryForm" class="admin-form-grid">
        <h3 class="form-span-2" style="margin:0;">${editCat ? `Kategoriyi Düzenle: ${escapeHtml(editCat.name)}` : "Yeni Kategori Oluştur"}</h3>
        <div class="form-group">
          <label for="catName">Kategori Adı *</label>
          <input type="text" id="catName" required value="${escapeHtml(editCat ? editCat.name : "")}" placeholder="Örn: Dungeons" />
        </div>
        <div class="form-group">
          <label for="catImage">Kategori Görseli (PNG/JPG/WEBP)</label>
          <input type="file" id="catImage" accept=".png,.jpg,.jpeg,.webp,.gif" />
        </div>
        <div class="form-group form-span-2">
          <label for="catDesc">Açıklama</label>
          <input type="text" id="catDesc" value="${escapeHtml(editCat ? editCat.description : "")}" placeholder="Kategori açıklaması..." />
        </div>
        <div class="form-span-2" style="display:flex; gap:10px; justify-content:flex-end;">
          ${editCat ? `<button type="button" class="btn btn-secondary" id="cancelCatEditBtn">İptal</button>` : ""}
          <button type="submit" class="btn btn-primary">${editCat ? "Kategoriyi Güncelle" : "Kategori Ekle"}</button>
        </div>
      </form>

      <div class="table-responsive">
        <table class="data-table">
          <thead>
            <tr>
              <th>Görsel</th>
              <th>Kategori Adı</th>
              <th>Açıklama</th>
              <th>Mod Sayısı</th>
              <th>İşlemler</th>
            </tr>
          </thead>
          <tbody>
            ${AdminState.categories
              .map((c) => `
                <tr>
                  <td>${c.image_url ? `<img src="${escapeHtml(c.image_url)}" alt="${escapeHtml(c.name)}" style="width:40px; height:40px; border-radius:6px; object-fit:cover;" />` : "-"}</td>
                  <td><strong>${escapeHtml(c.name)}</strong></td>
                  <td style="color:var(--text-muted);">${escapeHtml(c.description || "-")}</td>
                  <td>${c.mod_count || 0}</td>
                  <td>
                    <div style="display:flex; gap:6px;">
                      <button type="button" class="btn btn-secondary btn-sm" data-edit-cat="${c.id}">Düzenle</button>
                      <button type="button" class="btn btn-danger btn-sm" data-del-cat="${c.id}">Sil</button>
                    </div>
                  </td>
                </tr>
              `)
              .join("")}
          </tbody>
        </table>
      </div>
    </div>
  `;

  const cancelBtn = document.getElementById("cancelCatEditBtn");
  if (cancelBtn) {
    cancelBtn.addEventListener("click", () => {
      AdminState.editingCatId = null;
      renderAdminCategoriesTab();
    });
  }

  document.getElementById("adminCategoryForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData();
    fd.append("name", document.getElementById("catName").value);
    fd.append("description", document.getElementById("catDesc").value);
    const imgFile = document.getElementById("catImage").files[0];
    if (imgFile) fd.append("image", imgFile);

    try {
      if (editCat) {
        await Api.adminUpdateCategory(editCat.id, fd);
        showToast("Kategori güncellendi.");
        AdminState.editingCatId = null;
      } else {
        await Api.adminCreateCategory(fd);
        showToast("Kategori oluşturuldu.");
      }
      renderAdminPage();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  container.querySelectorAll("[data-edit-cat]").forEach((btn) => {
    btn.addEventListener("click", () => {
      AdminState.editingCatId = Number(btn.dataset.editCat);
      renderAdminCategoriesTab();
    });
  });

  container.querySelectorAll("[data-del-cat]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("Bu kategoriyi silmek istediğinize emin misiniz?")) return;
      try {
        await Api.adminDeleteCategory(Number(btn.dataset.delCat));
        showToast("Kategori silindi.");
        renderAdminPage();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });
}
