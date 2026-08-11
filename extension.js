/* Consommation IA — jauges de quota Claude / ChatGPT dans la barre du haut. */

import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import Clutter from 'gi://Clutter';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const REFRESH_SECONDS = 300;
/* Ouvrir le panneau ne relance une collecte que passé ce délai… */
const STALE_SECONDS = 180;
/* …et rien, pas même un clic répété, ne descend sous ce plancher.
   L'endpoint de quota répond 429 si on l'interroge trop souvent. */
const MIN_INTERVAL = 60;

const PANEL_BAR_W = 34;
const BAR_H = 8;
const PANEL_H = 16;
const PANEL_ICON = 14;
const MENU_ICON = 16;

const COLORS = {
    ok: [0.20, 0.82, 0.48],
    warn: [0.96, 0.76, 0.07],
    crit: [0.96, 0.38, 0.32],
    unknown: [0.60, 0.60, 0.62],
};

/* Logos posés dans icons/ : le Claude garde son terracotta, la blossom OpenAI est
   symbolique et suit donc la couleur du thème (blanche dans la barre, sombre dans
   un menu clair). */
const LOGOS = {
    claude: 'claude-logo.svg',
    codex: 'openai-symbolic.svg',
};

function severityOf(percent) {
    if (percent === null || percent === undefined)
        return 'unknown';
    if (percent >= 90)
        return 'crit';
    if (percent >= 60)
        return 'warn';
    return 'ok';
}

function roundRect(cr, x, y, w, h, r) {
    r = Math.min(r, w / 2, h / 2);
    cr.newPath();
    cr.arc(x + w - r, y + r, r, -Math.PI / 2, 0);
    cr.arc(x + w - r, y + h - r, r, 0, Math.PI / 2);
    cr.arc(x + r, y + h - r, r, Math.PI / 2, Math.PI);
    cr.arc(x + r, y + r, r, Math.PI, 1.5 * Math.PI);
    cr.closePath();
}

/* Une jauge : piste arrondie, remplissage coloré à la largeur exacte. */
function drawGauge(cr, x, y, w, h, percent, sev, trackAlpha, fillAlpha = 1) {
    roundRect(cr, x, y, w, h, h / 2);
    cr.setSourceRGBA(0.55, 0.55, 0.58, trackAlpha);
    cr.fill();

    const pct = Math.max(0, Math.min(100, percent || 0));
    if (pct > 0) {
        /* Remplissage à la largeur exacte : on découpe la piste arrondie plutôt que
           d'imposer un minimum d'une hauteur de barre, qui faisait lire 13 % comme 25 %. */
        const fw = Math.max(2, (w * pct) / 100);
        const c = COLORS[sev] || COLORS.unknown;
        cr.save();
        cr.rectangle(x, y, fw, h);
        cr.clip();
        roundRect(cr, x, y, w, h, h / 2);
        cr.setSourceRGBA(c[0], c[1], c[2], fillAlpha);
        cr.fill();
        cr.restore();
    }
}

/* Trait sous la jauge du compte actif : le pourcentage de la barre est le sien. */
function underline(cr, x, y, w) {
    roundRect(cr, x, y, w, 2, 1);
    cr.setSourceRGBA(1, 1, 1, 0.55);
    cr.fill();
}

/* « il reste tant » puis l'heure exacte. Le jour de la semaine serait
   redondant : le compteur dit déjà à quelle distance on est. */
function formatReset(epoch) {
    if (!epoch)
        return '';
    const left = Math.floor(epoch - GLib.DateTime.new_now_local().to_unix());
    if (left <= 0)
        return 'imminent';

    let remaining;
    if (left < 3600) {
        remaining = `${Math.max(1, Math.round(left / 60))} min`;
    } else if (left < 86400) {
        const h = Math.floor(left / 3600);
        remaining = `${h} h ${String(Math.floor((left % 3600) / 60)).padStart(2, '0')}`;
    } else {
        const d = Math.floor(left / 86400);
        remaining = `${d} j ${Math.floor((left % 86400) / 3600)} h`;
    }
    return `${remaining} · ${GLib.DateTime.new_from_unix_local(epoch).format('%H:%M')}`;
}

const LlmIndicator = GObject.registerClass(
class LlmIndicator extends PanelMenu.Button {
    _init(extension) {
        super._init(0.5, 'Consommation IA', false);
        this._extension = extension;
        this._state = null;
        this._busy = false;
        this._timer = null;
        this._signature = '';
        this._areas = [];
        this._cancellable = new Gio.Cancellable();

        const box = new St.BoxLayout({
            style_class: 'llm-panel',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._gaugeBox = new St.BoxLayout({
            style_class: 'llm-gauges',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._label = new St.Label({
            style_class: 'llm-panel-pct llm-dim',
            y_align: Clutter.ActorAlign.CENTER,
            text: '—',
        });
        box.add_child(this._gaugeBox);
        box.add_child(this._label);
        this.add_child(box);

        this._section = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._section);
        this._buildMenu();

        this.menu.connect('open-state-changed', (_m, open) => {
            if (!open)
                return;
            /* Les compteurs se recalculent à l'ouverture : sans ça ils
               afficheraient l'écart figé à la dernière collecte. */
            this._buildMenu();
            if (this._isStale())
                this._collect();
        });

        this._loadCache();
        this._collect();
        this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_LOW, REFRESH_SECONDS, () => {
            this._collect();
            return GLib.SOURCE_CONTINUE;
        });
    }

    _brandIcon(kind, size) {
        const file = LOGOS[kind] || LOGOS.claude;
        const path = GLib.build_filenamev([this._extension.path, 'icons', file]);
        return new St.Icon({
            gicon: Gio.icon_new_for_string(path),
            icon_size: size,
            y_align: Clutter.ActorAlign.CENTER,
            style_class: 'llm-logo',
        });
    }

    _isStale() {
        return !this._state || (Date.now() / 1000 - this._state.generated_at) > STALE_SECONDS;
    }

    /* Le cache évite une barre vide pendant la première seconde. */
    _loadCache() {
        try {
            const path = GLib.build_filenamev([GLib.get_user_cache_dir(), 'llm-usage', 'state.json']);
            const [ok, bytes] = GLib.file_get_contents(path);
            if (ok)
                this._apply(JSON.parse(new TextDecoder().decode(bytes)));
        } catch (_e) {
            // pas de cache : on attend la première collecte
        }
    }

    _collect(force = false) {
        if (this._busy)
            return;
        const now = Date.now() / 1000;
        if (!force && this._lastCollect && now - this._lastCollect < MIN_INTERVAL)
            return;
        this._lastCollect = now;
        this._busy = true;
        let proc;
        try {
            proc = Gio.Subprocess.new(
                ['python3', GLib.build_filenamev([this._extension.path, 'collector.py'])],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
        } catch (e) {
            this._busy = false;
            logError(e, 'llm-usage: lancement du collecteur');
            return;
        }
        proc.communicate_utf8_async(null, this._cancellable, (p, res) => {
            this._busy = false;
            try {
                const [, stdout, stderr] = p.communicate_utf8_finish(res);
                if (!stdout || !stdout.trim())
                    throw new Error(stderr || 'sortie vide');
                this._apply(JSON.parse(stdout));
            } catch (e) {
                if (!e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                    logError(e, 'llm-usage: collecte');
            }
        });
    }

    _apply(state) {
        if (!state || !Array.isArray(state.accounts))
            return;
        this._state = state;

        /* On ne reconstruit les acteurs que si la liste des comptes a changé. */
        const signature = state.accounts.map(a => `${a.id}:${a.kind}`).join('|');
        if (signature !== this._signature) {
            this._signature = signature;
            this._rebuildGauges(state.accounts);
        }
        this._areas.forEach((area, i) => {
            area._account = state.accounts[i];
            area.queue_repaint();
        });

        /* Le chiffre est celui du compte actif — le même que la coche du panneau,
           et sa jauge porte un trait. À défaut, le plus consommé.
           Les valeurs périmées comptent : un chiffre daté vaut mieux qu'un tiret. */
        const known = state.accounts.filter(a => typeof a.headline === 'number');
        const shown = known.find(a => a.active)
            ?? known.reduce((a, b) => (b.headline > (a?.headline ?? -1) ? b : a), null);
        this._label.text = shown ? `${Math.round(shown.headline)}%` : '—';
        this._label.style_class = (shown && shown.status === 'ok')
            ? 'llm-panel-pct' : 'llm-panel-pct llm-dim';

        this._buildMenu();
    }

    _rebuildGauges(accounts) {
        this._gaugeBox.destroy_all_children();
        this._areas = [];

        for (const account of accounts) {
            const unit = new St.BoxLayout({
                style_class: 'llm-unit',
                y_align: Clutter.ActorAlign.CENTER,
            });
            unit.add_child(this._brandIcon(account.kind, PANEL_ICON));

            const area = new St.DrawingArea({
                y_align: Clutter.ActorAlign.CENTER,
                width: PANEL_BAR_W,
                height: PANEL_H,
            });
            area._account = account;
            area.connect('repaint', a => this._drawUnit(a));
            unit.add_child(area);

            this._gaugeBox.add_child(unit);
            this._areas.push(area);
        }
    }

    _drawUnit(area) {
        const [width, height] = area.get_surface_size();
        const cr = area.get_context();
        const acc = area._account;
        const y = Math.floor((height - BAR_H) / 2);

        /* Sans aucune valeur connue : un tiret. Avec des valeurs périmées :
           la vraie jauge, atténuée — mieux vaut un chiffre daté que rien. */
        if (!acc || !(acc.windows || []).length) {
            drawGauge(cr, 0, y, width, BAR_H, 0, 'unknown', 0.2);
            cr.rectangle(width / 2 - 4, y + BAR_H / 2 - 0.75, 8, 1.5);
            cr.setSourceRGBA(0.96, 0.76, 0.07, 0.9);
            cr.fill();
            if (acc?.active)
                underline(cr, 0, height - 2, width);
            cr.$dispose();
            return;
        }

        const head = acc.headline ?? 0;
        const alpha = acc.status === 'ok' ? 1 : 0.45;
        drawGauge(cr, 0, y, width, BAR_H, head, acc.severity || severityOf(head), 0.25, alpha);
        if (acc.active)
            underline(cr, 0, height - 2, width);
        cr.$dispose();
    }

    _buildMenu() {
        this._section.removeAll();
        const accounts = this._state?.accounts ?? [];

        if (!accounts.length) {
            const item = new PopupMenu.PopupMenuItem('Aucun compte détecté', {reactive: false});
            this._section.addMenuItem(item);
        }

        accounts.forEach((acc, idx) => {
            if (idx > 0)
                this._section.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
            this._section.addMenuItem(this._accountItem(acc));
        });

        this._section.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        if (accounts.filter(a => a.switchable).length > 1) {
            const hint = new PopupMenu.PopupBaseMenuItem({
                reactive: false,
                can_focus: false,
                style_class: 'llm-hint',
            });
            hint.add_child(new St.Label({
                text: 'Cliquer un compte le rend actif dans VSCode',
                style_class: 'llm-foot-label',
            }));
            this._section.addMenuItem(hint);
        }
        this._section.addMenuItem(this._footerItem());
    }

    /* Bascule le compte utilisé par l'extension VSCode pour ses prochaines sessions. */
    _switchTo(id) {
        const script = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'claude-account']);
        try {
            const proc = Gio.Subprocess.new([script, id],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
            proc.communicate_utf8_async(null, this._cancellable, (p, res) => {
                try {
                    const [, , stderr] = p.communicate_utf8_finish(res);
                    if (p.get_exit_status() !== 0)
                        throw new Error(stderr?.trim() || 'échec de la bascule');
                    /* Déplacer une coche ne vaut pas 4 requêtes réseau. */
                    for (const a of this._state?.accounts ?? []) {
                        if (a.switchable)
                            a.active = a.id === id;
                    }
                    this._buildMenu();
                } catch (e) {
                    if (!e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                        logError(e, 'llm-usage: bascule de compte');
                }
            });
        } catch (e) {
            logError(e, 'llm-usage: bascule de compte');
        }
    }

    _accountItem(acc) {
        const canSwitch = !!acc.switchable && !acc.active;
        const item = new PopupMenu.PopupBaseMenuItem({
            reactive: canSwitch,
            can_focus: canSwitch,
            style_class: 'popup-menu-item llm-menu-item',
        });
        if (canSwitch)
            item.connect('activate', () => this._switchTo(acc.id));
        const col = new St.BoxLayout({
            vertical: true,
            style_class: 'llm-account',
            x_expand: true,
        });

        const head = new St.BoxLayout({style_class: 'llm-account-head', x_expand: true});
        head.add_child(this._brandIcon(acc.kind, MENU_ICON));
        head.add_child(new St.Label({
            text: acc.label || acc.id,
            style_class: 'llm-name',
            y_align: Clutter.ActorAlign.CENTER,
        }));
        if (acc.sub) {
            head.add_child(new St.Label({
                text: acc.sub,
                style_class: 'llm-sub',
                y_align: Clutter.ActorAlign.CENTER,
            }));
        }
        head.add_child(new St.Widget({x_expand: true}));
        if (acc.active) {
            head.add_child(new St.Icon({
                icon_name: 'object-select-symbolic',
                style_class: 'llm-active',
                y_align: Clutter.ActorAlign.CENTER,
            }));
        }
        col.add_child(head);

        const hasData = (acc.windows || []).length > 0;
        if (acc.status !== 'ok' && !hasData) {
            col.add_child(new St.Label({
                text: acc.message || 'indisponible',
                style_class: 'llm-warn',
            }));
            item.add_child(col);
            return item;
        }

        for (const win of acc.windows || []) {
            const row = new St.BoxLayout({style_class: 'llm-row', x_expand: true});
            row.add_child(new St.Label({
                text: win.label,
                style_class: 'llm-row-label',
                y_align: Clutter.ActorAlign.CENTER,
            }));

            const bar = new St.DrawingArea({
                x_expand: true,
                height: 8,
                y_align: Clutter.ActorAlign.CENTER,
            });
            const pct = win.percent;
            bar.connect('repaint', area => {
                const [w, h] = area.get_surface_size();
                const cr = area.get_context();
                drawGauge(cr, 0, 0, w, h, pct, severityOf(pct), 0.3);
                cr.$dispose();
            });
            row.add_child(bar);

            row.add_child(new St.Label({
                text: `${Math.round(pct)}%`,
                style_class: 'llm-row-pct',
                y_align: Clutter.ActorAlign.CENTER,
            }));
            row.add_child(new St.Label({
                text: formatReset(win.resets_at),
                style_class: 'llm-row-reset',
                y_align: Clutter.ActorAlign.CENTER,
            }));
            col.add_child(row);
        }

        if (acc.status !== 'ok') {
            const seen = acc.stale_since
                ? GLib.DateTime.new_from_unix_local(acc.stale_since).format('%H:%M')
                : null;
            col.add_child(new St.Label({
                text: seen
                    ? `${acc.message || 'indisponible'} · valeurs de ${seen}`
                    : (acc.message || 'indisponible'),
                style_class: 'llm-note',
            }));
        }

        if (acc.extra) {
            const e = acc.extra;
            const text = e.limit
                ? `Crédit à l'usage ${e.used.toFixed(2)} / ${e.limit} ${e.currency}`
                : `Crédit disponible ${e.balance}`;
            col.add_child(new St.Label({text, style_class: 'llm-note'}));
        }

        item.add_child(col);
        return item;
    }

    _footerItem() {
        const item = new PopupMenu.PopupBaseMenuItem({
            reactive: false,
            can_focus: false,
            style_class: 'llm-foot',
        });
        const stamp = this._state?.generated_at
            ? GLib.DateTime.new_from_unix_local(this._state.generated_at).format('%H:%M')
            : '—';
        item.add_child(new St.Label({
            text: `mis à jour à ${stamp}`,
            style_class: 'llm-foot-label',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        }));

        const button = new St.Button({
            style_class: 'llm-refresh',
            child: new St.Icon({icon_name: 'view-refresh-symbolic'}),
            can_focus: true,
        });
        button.connect('clicked', () => this._collect(true));
        item.add_child(button);
        return item;
    }

    destroy() {
        if (this._timer) {
            GLib.source_remove(this._timer);
            this._timer = null;
        }
        this._cancellable.cancel();
        super.destroy();
    }
});

export default class LlmUsageExtension extends Extension {
    enable() {
        this._indicator = new LlmIndicator(this);
        Main.panel.addToStatusArea(this.uuid, this._indicator, 0, 'right');
    }

    disable() {
        this._indicator?.destroy();
        this._indicator = null;
    }
}
