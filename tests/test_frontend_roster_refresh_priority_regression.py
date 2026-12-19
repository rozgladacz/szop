from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

from tests.node_runtime import resolve_node_binary

ROOT_DIR = Path(__file__).resolve().parents[1]
APP_JS_PATH = ROOT_DIR / "app/static/js/app.js"
MODULE_PATHS = [
    ROOT_DIR / "app/static/js/modules/refresh_priority.js",
    ROOT_DIR / "app/static/js/modules/payload_adapters.js",
    ROOT_DIR / "app/static/js/modules/text_parsing.js",
    ROOT_DIR / "app/static/js/modules/ui_pickers.js",
    ROOT_DIR / "app/static/js/modules/spell_weapon_cost_preview.js",
    ROOT_DIR / "app/static/js/modules/spell_ability_forms.js",
    ROOT_DIR / "app/static/js/modules/roster_rendering.js",
    ROOT_DIR / "app/static/js/modules/loadout_state.js",
    ROOT_DIR / "app/static/js/modules/editor_renderers.js",
    ROOT_DIR / "app/static/js/modules/roster_adders.js",
    ROOT_DIR / "app/static/js/modules/ability_picker.js",
    ROOT_DIR / "app/static/js/modules/weapon_picker.js",
    ROOT_DIR / "app/static/js/modules/roster_editor.js",
    ROOT_DIR / "app/static/js/modules/armory_tree.js",
    ROOT_DIR / "app/static/js/modules/weapon_inheritance_panel.js",
]


def test_roster_refresh_priority_prefers_newer_authoritative_updates() -> None:
    script = textwrap.dedent(
        f"""
        const fs = require('fs');
        const vm = require('vm');
        const modulePaths = {json.dumps([str(path) for path in MODULE_PATHS])};
        const code = fs.readFileSync({json.dumps(str(APP_JS_PATH))}, 'utf8');
        const sandbox = {{
          console,
          Map,
          Set,
          JSON,
          window: {{ setTimeout, clearTimeout }},
          document: {{ addEventListener: () => {{}} }},
        }};
        sandbox.window.window = sandbox.window;
        vm.createContext(sandbox);
        modulePaths.forEach((modulePath) => {{
          vm.runInContext(fs.readFileSync(modulePath, 'utf8'), sandbox, {{ filename: modulePath }});
        }});
        vm.runInContext(code, sandbox);

        const unitCosts = [12.5, 8.5, 20.0];
        const expectedTotal = unitCosts.reduce((sum, value) => sum + value, 0);

        const events = [
          {{
            token: {{ dedupeKey: 'local:edit-1', version: 1, authoritative: false }},
            total: 39.0,
          }},
          {{
            token: {{ dedupeKey: 'server:req-2', version: 2, authoritative: true }},
            total: expectedTotal,
          }},
          {{
            token: {{ dedupeKey: 'local:edit-1-replay', version: 1, authoritative: false }},
            total: 39.0,
          }},
        ];

        let state = {{ latestAppliedVersion: 0, latestAuthoritativeVersion: 0 }};
        let total = 0;
        const history = [];
        for (const event of events) {{
          const decision = sandbox.resolveRosterRefreshPriority(state, event.token);
          state = decision.state;
          if (decision.apply) {{
            total = event.total;
          }}
          history.push({{ apply: decision.apply, total }});
        }}

        console.log(JSON.stringify({{ total, expectedTotal, history }}));
        """
    )
    completed = subprocess.run([resolve_node_binary(), "-e", script], check=True, capture_output=True, text=True)
    payload = json.loads(completed.stdout)

    assert payload["expectedTotal"] == 41.0
    assert payload["total"] == payload["expectedTotal"]
    assert payload["history"] == [
        {"apply": True, "total": 39.0},
        {"apply": True, "total": 41.0},
        {"apply": False, "total": 41.0},
    ]


def test_roster_total_uses_current_cards_after_a_models_save() -> None:
    script = r"""
    const fs = require('node:fs');
    const vm = require('node:vm');
    const assert = require('node:assert/strict');

    class Card {
      constructor(id, cost) {
        this.attrs = new Map([['data-roster-unit-id', String(id)], ['data-unit-cost', String(cost)]]);
      }
      getAttribute(key) { return this.attrs.get(key) ?? null; }
      setAttribute(key, value) { this.attrs.set(key, value); }
      querySelector() { return null; }
    }

    const total = {};
    let cards = [];
    const list = {querySelectorAll: selector => selector === '[data-roster-item]' ? cards : []};
    const listeners = new Map();
    const root = {
      dataset: {rosterId: '27'},
      addEventListener: (name, handler) => listeners.set(name, handler),
      querySelectorAll: () => [],
      querySelector: selector => {
        if (selector === '[data-roster-list]') return list;
        if (selector === '[data-roster-total]') return total;
        return cards.find(item => selector.endsWith(`[data-roster-unit-id="${item.getAttribute('data-roster-unit-id')}"]`)) ?? null;
      },
    };
    const sandbox = {console, Element: Card, window: {SZOPI18n: {locale: 'en-US', beforeLanguageChange: []}},
      document: {querySelector: () => root}};
    vm.createContext(sandbox);
    for (const file of MODULE_PATHS) vm.runInContext(fs.readFileSync(file, 'utf8'), sandbox);
    sandbox.initRosterEditor();

    cards = [new Card(300, 170.92), new Card(301, 315.78), new Card(302, 100)];
    const unit = {id: 300, count: 9, cached_cost: 187.28};
    listeners.get('roster:models-saved')({detail: {
      unit, units: [unit, {id: 302, cached_cost: 90}], total_cost: 549.06,
    }});

    assert.deepEqual(cards.map(item => item.getAttribute('data-unit-cost')), ['187.28', '315.78', '90']);
    assert.equal(total.textContent, '593.06');
    """.replace("MODULE_PATHS", json.dumps([str(path) for path in MODULE_PATHS]))
    result = subprocess.run([resolve_node_binary(), "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
