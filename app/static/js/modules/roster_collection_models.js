// Kolekcja Faza 2b/2b.1 — „Tryb modeli" w prawym panelu edytora rozpiski.
// Samodzielny moduł (nie sięga do domknięcia roster_editor.js): czyta aktywny
// oddział z DOM, pobiera modele kolekcji dla tego oddziału i pozwala SKOMPONOWAĆ
// oddział z egzemplarzy (modele → suma). Broń/aktywne/aury/liczność liczy
// AUTORYTATYWNIE backend z selekcji; tutaj wysyłamy selekcję + pasywne. Zapis
// automatyczny (debounce), aktualizacja kosztu w miejscu. Limit modeli miękki:
// nadwyżka ponad „dostępne" = proxy tego wariantu; nowe wpisy proxy dla broni
// nieposiadanej. Pasywne edytowalne (reuse renderPassiveEditor).
(function () {
  const trUI = (text, values) => globalThis.SZOPI18n ? globalThis.SZOPI18n.t(text, values) : text;

  const SAVE_DEBOUNCE_MS = 400;

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, (c) =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function init() {
    const root = document.querySelector('[data-roster-root]');
    if (!root) return;
    const rosterId = root.dataset.rosterId || '';
    const editor = root.querySelector('[data-roster-editor]');
    const toggle = root.querySelector('[data-roster-models-toggle]');
    const panel = root.querySelector('[data-roster-models-panel]');
    if (!rosterId || !editor || !toggle || !panel) return;

    let modelsMode = false;
    let activeItem = null;
    let rosterUnitId = '';
    let data = null;                 // odpowiedź endpointu
    let editNumber = 0;
    const edits = new Map();
    const selections = new Map();    // collection_model_id (str) -> qty (może > available = proxy)
    let proxies = [];                // [{weapons: {wid: cnt}, qty}] — proxy wariantów nieposiadanych
    const passiveMap = new Map();    // slug -> 0/1
    const mountedByModel = new Map(); // model id (str) -> {slotId(str): weapon_id|null} (override magnetyzacji, per-oddział)

    let saveTimer = null;
    let saving = null;
    let pendingChanges = false;
    let savedSomething = false;
    if (window.SZOPI18n) {
      window.SZOPI18n.beforeLanguageChange.push(async () => {
        if (!modelsMode || !rosterUnitId) return;
        if (!await flushChanges()) {
          throw new Error('Unsaved model composition');
        }
      });
    }


    const hideEls = () => Array.from(editor.querySelectorAll('[data-models-hide]'));
    const getActiveItem = () => root.querySelector('[data-roster-item].active');
    const weaponName = (wid) => ((data && data.weapon_names) || {})[String(wid)] || `${trUI('Broń')} #${wid}`;
    const abilityName = (aid) => (window.SZOPI18n ? window.SZOPI18n.abilityLabel(((data && data.ability_names) || {})[String(aid)]) : ((data && data.ability_names) || {})[String(aid)]) || `${trUI('Zdolność')} #${aid}`;
    const mountValue = value => String(value).startsWith('a:') ? value : Number(value) || null;
    const availableOf = (m) => {
      const inventoryId = m.inventoryId ?? m.id;
      const usedByVariants = data.models.reduce((total, row) =>
        row !== m && (row.inventoryId ?? row.id) === inventoryId
          ? total + (selections.get(String(row.id)) || 0) : total, 0);
      return Math.max(0, Number(m.available ?? m.count) - usedByVariants);
    };

    // W trybie modeli chowamy CAŁY klasyczny formularz (jego puste, rozciągliwe
    // `flex-grow-1` sekcje zostawiałyby lukę pod statystykami w szerokim układzie).
    // Etykietę custom-name (w nagłówku, poza formularzem) robimy read-only — jej
    // edycja odpaliłaby autosave klasycznego edytora ze starym loadoutem.
    function setClassicHidden(on) {
      const classicForm = editor.querySelector('[data-roster-editor-form]');
      const customLabel = editor.querySelector('[data-roster-editor-custom-label]');
      if (classicForm) classicForm.classList.toggle('d-none', on);
      if (customLabel) customLabel.classList.toggle('roster-models-readonly', on);
    }

    function restoreClassicSections() {
      modelsMode = false;
      toggle.setAttribute('aria-pressed', 'false');
      toggle.classList.remove('active');
      toggle.textContent = trUI('Tryb modeli');
      panel.classList.add('d-none');
      panel.innerHTML = '';
      hideEls().forEach((el) => el.classList.remove('d-none'));
      setClassicHidden(false);
      data = null;
      edits.clear();
      selections.clear();
      proxies = [];
      passiveMap.clear();
      mountedByModel.clear();
      activeItem = null;
      rosterUnitId = '';
    }

    async function exitModelsMode() {
      if (!await flushChanges()) return;
      if (savedSomething && rosterUnitId) {
        window.location.href = `/rosters/${rosterId}?selected=${rosterUnitId}`;
        return;
      }
      restoreClassicSections();
    }

    async function enterModelsMode(itemOverride) {
      // itemOverride — jawny oddział (przy przełączaniu w Trybie modeli); domyślnie
      // aktywny z listy (przy ręcznym włączeniu trybu).
      const item = itemOverride || getActiveItem();
      if (!item) {
        window.alert(trUI('Najpierw wybierz oddział z listy.'));
        return;
      }
      const unitId = item.getAttribute('data-roster-unit-id');
      if (!unitId) return;
      data = null;
      edits.clear();
      selections.clear();
      proxies = [];
      mountedByModel.clear();
      activeItem = item;
      rosterUnitId = unitId;
      modelsMode = true;
      savedSomething = false;
      pendingChanges = false;
      toggle.setAttribute('aria-pressed', 'true');
      toggle.classList.add('active');
      toggle.textContent = trUI('Tryb klasyczny');
      hideEls().forEach((el) => el.classList.add('d-none'));
      setClassicHidden(true);
      panel.classList.remove('d-none');
      panel.innerHTML = '<div class="text-muted small">Wczytywanie modeli…</div>';
      try {
        const resp = await fetch(
          `/rosters/${rosterId}/units/${rosterUnitId}/collection-models`,
          { headers: { Accept: 'application/json' }, credentials: 'same-origin' },
        );
        if (rosterUnitId !== unitId || !modelsMode) return;
        if (resp.status === 409) {
          const conflict = await resp.json();
          panel.textContent = conflict.detail;
          return;
        }
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const responseData = await resp.json();
        if (rosterUnitId !== unitId || !modelsMode) return;
        data = responseData;
      } catch (err) {
        if (rosterUnitId !== unitId || !modelsMode) return;
        panel.innerHTML = `<div class="text-danger small">${escapeHtml(trUI('Nie udało się wczytać modeli kolekcji.'))}</div>`;
        return;
      }
      // Wstępna selekcja: zapisana kompozycja lub derywacja suma→modele (z serwera).
      selections.clear();
      proxies = [];
      // Domyślna magnetyzacja z zapisanej konfiguracji modelu (slot.selected).
      mountedByModel.clear();
      (data.models || []).forEach((m) => {
        if (Array.isArray(m.slots) && m.slots.length) {
          const d = {};
          m.slots.forEach((slot) => { d[String(slot.id)] = mountValue(slot.selected); });
          mountedByModel.set(String(m.id), d);
        }
      });
      // Each mount variant has a separate local row and shares the same stock.
      let variantId = -1;
      (Array.isArray(data.composed) ? data.composed : []).forEach((entry) => {
        if (!entry) return;
        const qty = Math.max(0, parseInt(entry.qty, 10) || 0);
        if (qty <= 0) return;
        if (entry.id != null) {
          const source = data.models.find(m => m.id === entry.id);
          if (!source) return;
          let row = source;
          if (selections.has(String(entry.id)) && source.slots?.length) {
            row = { ...source, inventoryId: source.id, id: variantId-- };
            data.models.push(row);
          }
          const rowId = String(row.id);
          selections.set(rowId, (selections.get(rowId) || 0) + qty);
          if (source.slots?.length) {
            const choices = {};
            source.slots.forEach(slot => {
              const sid = String(slot.id);
              choices[sid] = mountValue(Object.hasOwn(entry.mounted || {}, sid)
                ? entry.mounted[sid] : slot.selected);
            });
            mountedByModel.set(rowId, choices);
          }
        } else {
          proxies.push({
            weapons: entry.weapons && typeof entry.weapons === 'object' ? entry.weapons : {},
            abilities: Array.isArray(entry.abilities) ? entry.abilities : [],
            qty,
          });
        }
      });
      passiveMap.clear();
      const passiveState = (data.passive_state && typeof data.passive_state === 'object') ? data.passive_state : {};
      Object.entries(passiveState).forEach(([slug, val]) => passiveMap.set(String(slug), val ? 1 : 0));
      renderPanel();
    }

    // Efektywna broń modelu = bazowa + aktualnie wybrane sloty magnetyzacji.
    // Dla modeli bez slotów zwraca gotowe `m.weapons` (serwer autorytatywny;
    // ten podgląd tylko odzwierciedla bieżące wybory magnetyzacji na żywo).
    function effectiveAbilities(m) {
      if (!m.base_abilities) return null;
      const keys = [...m.base_abilities];
      const mounted = mountedByModel.get(String(m.id)) || {};
      for (const slot of m.slots || []) {
        const choice = mounted[String(slot.id)];
        if (typeof choice === 'string') keys.push(choice.slice(2));
      }
      return keys;
    }

    function effectiveWeapons(m) {
      if (!Array.isArray(m.slots) || !m.slots.length) return m.weapons || {};
      const eff = {};
      Object.entries(m.base_weapons || {}).forEach(([wid, c]) => { eff[wid] = (eff[wid] || 0) + (Number(c) || 0); });
      const mounted = mountedByModel.get(String(m.id)) || {};
      m.slots.forEach((slot) => {
        let wid = mounted[String(slot.id)];
        if (wid === undefined) wid = slot.selected;
        if (typeof wid === "number") eff[String(wid)] = (eff[String(wid)] || 0) + 1;
      });
      return eff;
    }

    function aggregate() {
      let count = 0;
      const weapons = {};
      const add = (wid, n) => { weapons[wid] = (weapons[wid] || 0) + n; };
      ((data && data.models) || []).forEach((m) => {
        const qty = selections.get(String(m.id)) || 0;
        if (qty <= 0) return;
        count += qty;
        Object.entries(effectiveWeapons(m)).forEach(([wid, c]) => add(wid, qty * (Number(c) || 0)));
      });
      proxies.forEach((p) => {
        const qty = Math.max(0, parseInt(p.qty, 10) || 0);
        if (qty <= 0) return;
        count += qty;
        Object.entries(p.weapons || {}).forEach(([wid, c]) => add(wid, qty * (Number(c) || 0)));
      });
      return { count, weapons };
    }

    function aggregateSummary(weapons) {
      const parts = Object.keys(weapons)
        .sort((a, b) => Number(a) - Number(b))
        .map((wid) => (weapons[wid] > 1 ? `${weaponName(wid)} ×${weapons[wid]}` : weaponName(wid)));
      return parts.length ? parts.join(', ') : '—';
    }

    // „Pełny koszt modelu" (Rozpiska): baza stat + broń (z żywej magnetyzacji) +
    // zdolności modelu. base_cost/weapon_costs/ability_cost z serwera (SSOT).
    const weaponCost = (wid) => Number(((data && data.weapon_costs) || {})[String(wid)]) || 0;
    const baseCost = () => Number(data && data.base_cost) || 0;
    const fmtCost = (v) => String(Math.round(Number(v) || 0));
    function modelCost(m, eff) {
      const keys = effectiveAbilities(m);
      let c = baseCost() + (keys ? keys.reduce((sum, key) => sum + abilityCost(key), 0) : Number(m.ability_cost) || 0);
      Object.entries(eff || effectiveWeapons(m)).forEach(([wid, n]) => { c += weaponCost(wid) * (Number(n) || 0); });
      return c;
    }
    const abilityCost = (aid) => Number(((data && data.ability_costs) || {})[String(aid)]) || 0;
    function proxyCost(p) {
      let c = baseCost();
      Object.entries(p.weapons || {}).forEach(([wid, n]) => { c += weaponCost(wid) * (Number(n) || 0); });
      (p.abilities || []).forEach((aid) => { c += abilityCost(aid); });
      return c;
    }
    // Opis modelu = broń z żywej magnetyzacji + zdolności (spójny z kosztem i
    // agregatem, w przeciwieństwie do statycznego m.summary).
    function modelDetail(m, eff) {
      const wsum = aggregateSummary(eff || effectiveWeapons(m));
      const abil = effectiveAbilities(m)?.map(abilityName).join(", ") ?? (m.abilities || []).map(text => window.SZOPI18n ? window.SZOPI18n.abilityLabel(text) : text).join(', ');
      return abil ? `${wsum} • ${abil}` : wsum;
    }

    function quantityControlHtml(kind, id, qty) {
      const label = kind === 'models' ? trUI('modeli') : 'proxy';
      const inputId = `${kind}-qty-${id}`;
      return `<div class="input-group model-count-control" data-model-count-control data-model-count-event="input">
        <button type="button" class="btn btn-outline-secondary" data-model-count-step="-1" aria-label="${escapeHtml(trUI('Zmniejsz liczbę'))} ${label}" aria-controls="${inputId}">−</button>
        <input type="number" inputmode="numeric" class="form-control" id="${inputId}"
               min="0" value="${qty}" data-${kind}-qty="${id}" aria-label="${escapeHtml(trUI('Liczba'))} ${label}" />
        <button type="button" class="btn btn-outline-secondary" data-model-count-step="1" aria-label="${escapeHtml(trUI('Zwiększ liczbę'))} ${label}" aria-controls="${inputId}">+</button>
      </div>`;
    }

    function ownedRowsHtml() {
      const models = (data && data.models) || [];
      if (!models.length) {
        return '<div class="alert alert-info py-2 px-3 small mb-2">'
          + escapeHtml(trUI('Brak modeli tego oddziału w kolekcji. Dodaj je w zakładce '))
          + `<a href="/collections">${escapeHtml(trUI('Kolekcja'))}</a>${escapeHtml(trUI(' lub użyj proxy poniżej.'))}</div>`;
      }
      return models.map((m) => {
        const qty = selections.get(String(m.id)) || 0;
        const avail = availableOf(m);
        const overflow = Math.max(qty - avail, 0);
        const eff = effectiveWeapons(m);  // raz na wiersz — koszt i opis go współdzielą
        const costChip = `<span class="badge text-bg-light border text-body-secondary fw-normal ms-1" data-model-cost="${m.id}">${fmtCost(modelCost(m, eff))} ${trUI('pkt')}</span>`;
        const labelLine = `<div class="small fw-semibold">${m.label ? escapeHtml(m.label) : 'Model'}${costChip}</div>`;
        const proxyTag = overflow > 0
          ? ` <span class="badge text-bg-warning" title="${escapeHtml(trUI('Sztuki ponad dostępne traktowane jako proxy'))}">proxy +${overflow}</span>`
          : '';
        // Sloty magnetyzacji — wybór zamontowanej broni (per-oddział).
        const slotHtml = (Array.isArray(m.slots) ? m.slots : []).map((slot) => {
          const mounted = mountedByModel.get(String(m.id)) || {};
          let cur = mounted[String(slot.id)];
          if (cur === undefined) cur = slot.selected;
          const opts = [`<option value=""${cur == null ? ' selected' : ''}>${escapeHtml(trUI('— pusty —'))}</option>`].concat(
            (slot.options || []).map((o) =>
              `<option value="${escapeHtml(String(o.id))}"${String(cur) === String(o.id) ? ' selected' : ''}>${escapeHtml(o.name)}</option>`),
          ).join('');
          return `<div class="d-flex align-items-center gap-1 mt-1">
              <span class="text-muted small" style="min-width:5rem">${escapeHtml(slot.name)}</span>
              <select class="form-select form-select-sm" style="max-width:11rem" data-slot-mounted="${m.id}:${slot.id}" aria-label="${escapeHtml(trUI('Magnetyzacja:'))} ${escapeHtml(slot.name)}">${opts}</select>
            </div>`;
        }).join('');
        return `
          <div class="d-flex align-items-center gap-2 border rounded p-2 mb-2">
            <div class="flex-grow-1">
              ${labelLine}
              <div class="text-muted small">${escapeHtml(modelDetail(m, eff))}${proxyTag}</div>
              ${slotHtml}
            </div>
            <div class="d-flex align-items-center gap-1 flex-shrink-0">
              ${quantityControlHtml('models', m.id, qty)}
              <span class="text-muted small">/ ${avail}</span>
            </div>
          </div>`;
      }).join('');
    }

    function proxyRowsHtml() {
      const opts = Object.keys((data && data.weapon_names) || {})
        .map((wid) => `<option value="${wid}">${escapeHtml(weaponName(wid))}</option>`)
        .join('');
      const abilOpts = ((data && data.proxy_ability_options) || [])
        .map((a) => `<option value="${escapeHtml(String(a.id))}">${escapeHtml(window.SZOPI18n ? window.SZOPI18n.abilityLabel(a.name) : a.name)}</option>`)
        .join('');
      const list = proxies.map((p, i) => {
        const wsum = aggregateSummary(
          Object.fromEntries(Object.entries(p.weapons || {}).map(([w, c]) => [w, Number(c) || 0])),
        );
        const abilSum = (p.abilities || []).map(abilityName).join(', ');
        const detail = abilSum ? `${escapeHtml(wsum)} • ${escapeHtml(abilSum)}` : escapeHtml(wsum);
        return `
          <div class="d-flex align-items-center gap-2 border border-dashed rounded p-2 mb-2" data-proxy-row="${i}">
            <div class="flex-grow-1">
              <div class="small fw-semibold">Proxy <span class="badge text-bg-secondary">${escapeHtml(trUI('brak w kolekcji'))}</span>
                <span class="badge text-bg-light border text-body-secondary fw-normal ms-1">${fmtCost(proxyCost(p))} ${trUI('pkt')}</span></div>
              <div class="text-muted small">${detail}</div>
            </div>
            <div class="d-flex align-items-center gap-1 flex-shrink-0">
              ${quantityControlHtml('proxy', i, p.qty)}
              <button type="button" class="btn btn-outline-danger btn-sm py-0 px-1" data-proxy-remove="${i}" title="${escapeHtml(trUI('Usuń'))}">✕</button>
            </div>
          </div>`;
      }).join('');
      const abilFooter = abilOpts
        ? `<div class="d-flex align-items-center gap-2 mt-1">
            <select class="form-select form-select-sm" style="max-width:14rem" data-proxy-ability>
              <option value="">${escapeHtml(trUI('— zdolność —'))}</option>
              ${abilOpts}
            </select>
            <button type="button" class="btn btn-outline-secondary btn-sm" data-proxy-add-ability title="${escapeHtml(trUI('Dodaj wybraną zdolność do ostatniego modelu proxy'))}">${escapeHtml(trUI('+ Dodaj zdolność'))}</button>
          </div>`
        : '';
      return `
        ${list}
        <div class="d-flex align-items-center gap-2 mt-1">
          <select class="form-select form-select-sm" style="max-width:14rem" data-proxy-weapon>
            <option value="">${escapeHtml(trUI('— bez broni —'))}</option>
            ${opts}
          </select>
          <button type="button" class="btn btn-outline-secondary btn-sm" data-proxy-add>${escapeHtml(trUI('+ Dodaj proxy'))}</button>
          <button type="button" class="btn btn-outline-secondary btn-sm" data-proxy-add-weapon title="${escapeHtml(trUI('Dodaj wybraną broń do ostatniego modelu proxy (proxy z wieloma broniami)'))}">${escapeHtml(trUI('+ Dodaj broń'))}</button>
        </div>
        ${abilFooter}`;
    }

    function manualList() {
      const entries = data?.manual || [];
      if (!entries.length) return '';
      return '<details class="mb-2"><summary>' + escapeHtml(trUI('Dodane ręcznie do oddziału')) +
        ' (' + entries.length + ')</summary><ol class="small">' +
        entries.map(entry => {
          const parts = Object.entries(entry.weapons || {}).map(([id, n]) =>
            n + ' × ' + (data.weapon_names?.[id] || '#' + id));
          for (const id of entry.abilities || []) parts.push(data.ability_names?.[id] || '#' + id);
          return '<li>' + escapeHtml(parts.join(', ') || '—') + '</li>';
        }).join('') + '</ol></details>';
    }

    function renderPanel() {
      const agg = aggregate();
      panel.innerHTML = `
        <div class="fw-semibold small text-uppercase text-muted mb-1">${escapeHtml(trUI('Zdolności pasywne'))}</div>
        <div data-models-passives class="mb-2"></div>
        <div class="py-2 mb-2 border-top border-bottom">
          <div class="small">${escapeHtml(trUI('Skomponowany oddział:'))}
            <strong data-models-preview-count>${agg.count}</strong> ${escapeHtml(trUI('modeli'))}
            <span class="text-muted ms-1" data-models-status></span>
          </div>
          <div class="text-muted small" data-models-preview-weapons>${escapeHtml(aggregateSummary(agg.weapons))}</div>
        </div>
        <div class="fw-semibold small text-uppercase text-muted mb-1">${escapeHtml(trUI('Modele'))}</div>
        <div data-manual-list>${manualList()}</div>
        <div data-models-list>${ownedRowsHtml()}</div>
        <div class="fw-semibold small text-uppercase text-muted mt-2 mb-1">${escapeHtml(trUI('Proxy (uzupełnienie braków)'))}</div>
        <div data-proxy-list>${proxyRowsHtml()}</div>`;
      renderPassives(agg.count);
    }

    function renderPassives(modelCount) {
      const container = panel.querySelector('[data-models-passives]');
      const rendering = window.SZOPRosterRendering || {};
      if (!container || typeof rendering.renderPassiveEditor !== 'function') {
        if (container) container.innerHTML = '<span class="text-muted small">—</span>';
        return;
      }
      const heroContext = activeItem && activeItem.getAttribute('data-is-hero') === 'true' ? {
        rosterId,
        rosterUnitId,
        currentParentId: activeItem.getAttribute('data-parent-roster-unit-id') || '',
        attachable: Array.from(root.querySelectorAll('[data-roster-item]'))
          .filter((item) => item.getAttribute('data-is-hero') !== 'true')
          .map((item) => ({
            id: item.getAttribute('data-roster-unit-id'),
            label: item.getAttribute('data-unit-custom-name') || item.getAttribute('data-unit-name'),
          })),
        beforeAttach: async () => {
          if (saveTimer) {
            window.clearTimeout(saveTimer);
            saveTimer = null;
          }
          if (aggregate().count <= 0) return false;
          return doSave();
        },
      } : null;
      rendering.renderPassiveEditor(
        container,
        (data && data.passive_items) || [],
        passiveMap,
        modelCount != null ? modelCount : aggregate().count,
        true,
        () => scheduleSave(),
        undefined,
        heroContext,
      );
    }

    function setStatus(text, isError) {
      const el = panel.querySelector('[data-models-status]');
      if (!el) return;
      el.textContent = text || '';
      el.classList.toggle('text-danger', Boolean(isError));
    }

    function updatePreview() {
      const agg = aggregate();
      const countEl = panel.querySelector('[data-models-preview-count]');
      const weaponsEl = panel.querySelector('[data-models-preview-weapons]');
      if (countEl) countEl.textContent = String(agg.count);
      if (weaponsEl) weaponsEl.textContent = aggregateSummary(agg.weapons);
    }

    function scheduleSave() {
      pendingChanges = true;
      if (saveTimer) window.clearTimeout(saveTimer);
      saveTimer = window.setTimeout(() => {
        saveTimer = null;
        doSave();
      }, SAVE_DEBOUNCE_MS);
    }

    function buildSelectionPayload(order) {
      const out = [];
      selections.forEach((qty, id) => {
        if (qty <= 0) return;
        const model = ((data && data.models) || []).find((m) => String(m.id) === String(id));
        const entry = { id: model?.inventoryId ?? Number(id), qty };
        if (model && Array.isArray(model.slots) && model.slots.length) {
          const mounted = mountedByModel.get(String(id)) || {};
          entry.mounted = {};
          model.slots.forEach((slot) => {
            let v = mounted[String(slot.id)];
            if (v === undefined) v = slot.selected;
            entry.mounted[String(slot.id)] = mountValue(v);
          });
        }
        order.push(edits.get(id) || 0);
        out.push(entry);
      });
      proxies.forEach((p) => {
        const qty = Math.max(0, parseInt(p.qty, 10) || 0);
        if (qty > 0) order.push(edits.get(p) || 0);
        if (qty > 0) out.push({ id: null, weapons: p.weapons || {}, abilities: p.abilities || [], qty });
      });
      return out;
    }

    // A canceled HTTP request can still commit. Finish each write before the next
    // snapshot, including when switching units, modes or language.
    async function flushChanges() {
      if (saveTimer) window.clearTimeout(saveTimer);
      saveTimer = null;
      if (!pendingChanges && !saving) return true;
      return doSave();
    }

    async function doSave() {
      if (saving) return saving;
      saving = (async () => {
        do {
          if (!await saveSnapshot()) return false;
        } while (pendingChanges && !saveTimer);
        return !pendingChanges;
      })();
      try {
        return await saving;
      } finally {
        saving = null;
      }
    }

    async function saveSnapshot() {
      if (!rosterUnitId) return false;
      const agg = aggregate();
      if (agg.count <= 0) {
        setStatus(trUI('Wybierz co najmniej jeden model.'));
        return false;
      }
      // Snapshot celu — przełączenie oddziału może zmienić activeItem/rosterUnitId
      // zanim ten (asynchroniczny) zapis się dokończy.
      const targetItem = activeItem;
      const targetUnitId = rosterUnitId;
      // Broń/aktywne/aury liczy serwer z selekcji; wysyłamy tylko pasywne w loadout.
      const baseLoadout = (data && data.current_loadout && typeof data.current_loadout === 'object')
        ? { ...data.current_loadout }
        : {};
      baseLoadout.passive = Object.fromEntries(passiveMap);

      const form = new FormData();
      form.set('count', String(agg.count));
      form.set('loadout_json', JSON.stringify(baseLoadout));
      form.set('custom_name', targetItem ? (targetItem.getAttribute('data-unit-custom-name') || '') : '');
      const order = [];
      form.set('composed_models_json', JSON.stringify(buildSelectionPayload(order)));
      form.set('model_order', JSON.stringify(order));

      pendingChanges = false;
      setStatus(trUI('Zapisywanie…'));
      try {
        const resp = await fetch(`/rosters/${rosterId}/units/${targetUnitId}/update`, {
          method: 'POST',
          body: form,
          headers: { Accept: 'application/json' },
          credentials: 'same-origin',
        });
        if (resp.status === 409) {
          const conflict = await resp.json();
          if (rosterUnitId === targetUnitId) {
            pendingChanges = true;
            setStatus(conflict.detail, true);
          }
          return false;
        }
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const payload = await resp.json();
        root.dispatchEvent(new CustomEvent('roster:models-saved', { detail: payload }));
        if (rosterUnitId === targetUnitId && data) {
          savedSomething = true;
          if (payload.manual) data.manual = payload.manual;
          const list = panel.querySelector('[data-manual-list]');
          if (list) list.innerHTML = manualList();
          if (!pendingChanges) setStatus(trUI('Zapisano'));
        }
        return true;
      } catch (err) {
        pendingChanges = true;
        setStatus(trUI('Błąd zapisu'), true);
        return false;
      }
    }

    toggle.addEventListener('click', (event) => {
      event.preventDefault();
      if (modelsMode) exitModelsMode(); else enterModelsMode();
    });

    // Zmiany ilości (modele owned + proxy) — input.
    panel.addEventListener('input', (event) => {
      const ownedInput = event.target.closest('[data-models-qty]');
      if (ownedInput) {
        let qty = parseInt(ownedInput.value, 10);
        if (!Number.isFinite(qty) || qty < 0) { qty = 0; ownedInput.value = '0'; }
        const row = String(ownedInput.getAttribute('data-models-qty'));
        if (qty > (selections.get(row) || 0)) edits.set(row, ++editNumber);
        selections.set(row, qty);
        refreshAfterChange();
        return;
      }
      const proxyInput = event.target.closest('[data-proxy-qty]');
      if (proxyInput) {
        const i = parseInt(proxyInput.getAttribute('data-proxy-qty'), 10);
        let qty = parseInt(proxyInput.value, 10);
        if (!Number.isFinite(qty) || qty < 0) { qty = 0; proxyInput.value = '0'; }
        if (proxies[i] && qty > proxies[i].qty) edits.set(proxies[i], ++editNumber);
        if (proxies[i]) proxies[i].qty = qty;
        refreshAfterChange();
      }
    });

    // Wybór zamontowanej broni (magnetyzacja) — change na <select>.
    panel.addEventListener('change', (event) => {
      const slotSel = event.target.closest('[data-slot-mounted]');
      if (!slotSel) return;
      const [mid, sid] = slotSel.getAttribute('data-slot-mounted').split(':');
      const cur = mountedByModel.get(String(mid)) || {};
      cur[String(sid)] = mountValue(slotSel.value);
      edits.set(String(mid), ++editNumber);
      mountedByModel.set(String(mid), cur);
      // Re-render: broń i koszt wiersza zależą od zamontowania (żywa magnetyzacja).
      renderPanel();
      scheduleSave();
    });

    // Dodawanie/usuwanie proxy — click.
    panel.addEventListener('click', (event) => {
      const addBtn = event.target.closest('[data-proxy-add]');
      if (addBtn) {
        const sel = panel.querySelector('[data-proxy-weapon]');
        const wid = sel ? sel.value : '';
        proxies.push({ weapons: wid ? { [String(wid)]: 1 } : {}, abilities: [], qty: 1 });
        edits.set(proxies[proxies.length - 1], ++editNumber);
        renderPanel();
        scheduleSave();
        return;
      }
      // Dodaj wybraną broń do OSTATNIEGO proxy (model proxy z wieloma broniami).
      const addWeaponBtn = event.target.closest('[data-proxy-add-weapon]');
      if (addWeaponBtn) {
        const sel = panel.querySelector('[data-proxy-weapon]');
        const wid = sel ? sel.value : '';
        if (!wid) { setStatus(trUI('Wybierz broń do dodania.')); return; }
        if (proxies.length) {
          const last = proxies[proxies.length - 1];
          last.weapons = last.weapons || {};
          last.weapons[String(wid)] = (Number(last.weapons[String(wid)]) || 0) + 1;
        } else {
          proxies.push({ weapons: { [String(wid)]: 1 }, abilities: [], qty: 1 });
        }
        edits.set(proxies[proxies.length - 1], ++editNumber);
        renderPanel();
        scheduleSave();
        return;
      }
      // Dodaj wybraną zdolność do OSTATNIEGO proxy (proxy ze zdolnością).
      const addAbilBtn = event.target.closest('[data-proxy-add-ability]');
      if (addAbilBtn) {
        const sel = panel.querySelector('[data-proxy-ability]');
        const aid = sel && sel.value ? (/^\d+$/.test(sel.value) ? Number(sel.value) : sel.value) : null;
        if (!aid) { setStatus(trUI('Wybierz zdolność do dodania.')); return; }
        if (!proxies.length) proxies.push({ weapons: {}, abilities: [], qty: 1 });
        const last = proxies[proxies.length - 1];
        last.abilities = last.abilities || [];
        if (!last.abilities.some(key => String(key).split(':')[0] === String(aid).split(':')[0])) {
          last.abilities.push(aid);
        }
        edits.set(proxies[proxies.length - 1], ++editNumber);
        renderPanel();
        scheduleSave();
        return;
      }
      const removeBtn = event.target.closest('[data-proxy-remove]');
      if (removeBtn) {
        const i = parseInt(removeBtn.getAttribute('data-proxy-remove'), 10);
        if (i >= 0 && i < proxies.length) {
          proxies.splice(i, 1);
          renderPanel();
          scheduleSave();
        }
      }
    });

    // Aktualizuje podgląd + licznik pasywnych (cost delta) bez pełnego re-renderu
    // listy (zachowuje focus w polach ilości), po czym planuje zapis.
    function refreshAfterChange() {
      updatePreview();
      scheduleSave();
    }

    // Open the new unit only after the current composition is durable.
    root.addEventListener('click', async (event) => {
      if (!modelsMode) return;
      const item = event.target.closest('[data-roster-item]');
      if (!item || item === activeItem) return;
      if (!await flushChanges()) return;
      window.setTimeout(() => {
        if (modelsMode && item === getActiveItem()) enterModelsMode(item);
      }, 0);
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
}());
