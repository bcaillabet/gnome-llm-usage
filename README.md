# Consommation IA — widget barre du haut

Une jauge par compte dans la barre GNOME, panneau détaillé au clic.
Local à ce poste, aucune dépendance hors Python 3.

## Installation

Le dépôt **est** le dossier de l'extension. Sur une autre machine :

```bash
git clone <url> ~/.local/share/gnome-shell/extensions/llm-usage@local
ln -s ~/.local/share/gnome-shell/extensions/llm-usage@local/bin/claude-account ~/.local/bin/
gnome-extensions enable llm-usage@local   # puis Alt+F2, r
```

GNOME 46+, Python 3, aucune dépendance. Les logos de `icons/` proviennent des
extensions VSCode d'Anthropic et d'OpenAI — marques de leurs propriétaires
respectifs, reprises ici pour un usage personnel.

## Comment ça marche

`extension.js` lance `collector.py` toutes les 5 minutes (et à l'ouverture du panneau).
Le collecteur découvre les comptes présents, interroge leur API de quota et écrit
`~/.cache/llm-usage/state.json`.

| Compte | Source | Jeton lu dans |
| --- | --- | --- |
| Claude | `GET api.anthropic.com/api/oauth/usage` | `<profil>/.credentials.json` |
| ChatGPT / Codex | `GET chatgpt.com/backend-api/wham/usage` | `~/.codex/auth.json` |

Un jeton expiré est renouvelé automatiquement (verrou + écriture atomique, comme le fait
Claude Code). Si le renouvellement échoue, le compte affiche « reconnexion requise »
et rien n'est écrasé.

## Ajouter un compte Claude

Les profils sont découverts tout seuls : tout dossier `~/.claude-<nom>` contenant des
identifiants devient une jauge.

```bash
CLAUDE_CONFIG_DIR=~/.claude-b claude   # puis /login dans la session
```

L'ordre des jauges suit l'ordre de découverte : `~/.claude` d'abord, puis les
`~/.claude-*` par ordre alphabétique, ChatGPT en dernier.

## Renommer / masquer un compte

`~/.config/llm-usage/config.json`, entièrement facultatif :

```json
{
  "labels": {"claude": "Compte A", "claude-b": "Compte B"}
}
```

Sans ce fichier, le libellé vient de l'API (nom d'organisation pour une équipe, nom
d'affichage sinon).

Pour un contrôle total de la liste et de l'ordre, remplacer `labels` par `accounts` :

```json
{
  "accounts": [
    {"id": "b",   "kind": "claude", "config_dir": "~/.claude-b", "label": "Compte B"},
    {"id": "gpt", "kind": "codex", "auth_file": "~/.codex/auth.json", "label": "ChatGPT"}
  ]
}
```

## Changer de compte dans VSCode

Clic sur un compte dans le panneau : il devient le compte actif, coché. Ou en ligne
de commande :

```bash
claude-account                 # liste, → marque l'actif
claude-account b              # bascule
```

Le sélecteur écrit `CLAUDE_CONFIG_DIR` dans `claudeCode.environmentVariables` des
réglages utilisateur VSCode (`~/.config/Code/User/settings.json`, sauvegarde en
`.claude-account.bak`). **Les sessions Claude ouvertes gardent leur compte** — la
bascule ne vaut que pour les suivantes.

Pourquoi ce réglage et pas un `.vscode/settings.json` par projet : `claudeCode.*` est
déclaré `scope: "machine"`, VSCode ignore ces clés au niveau d'un espace de travail.

### Ce que les profils partagent

`settings.json`, `CLAUDE.md`, `agents/`, `hooks/`, `plugins/` et `skills/` sont des
liens symboliques vers `~/.claude/` : un seul environnement, trois jeux d'identifiants.
Les serveurs MCP sont **recopiés** dans le `.claude.json` de chaque profil, parce que
Claude Code réécrit ce fichier. Ce que la connexion initiale avait créé est conservé en
`*.avant-partage`.

Deux limites à connaître : ajouter un serveur MCP demande de le recopier dans les autres
profils (`claude-account` ne le fait pas), et si Claude Code réécrit `settings.json`
par remplacement de fichier, le lien symbolique peut se transformer en copie — dans ce
cas le profil décroche silencieusement du partage. Vérifier avec
`ls -l ~/.claude-*/settings.json`.

## Lecture des jauges

Remplissage = fenêtre la plus consommée du compte. Vert < 60 %, ambre ≥ 60 %,
rouge ≥ 90 %. Le trait sous une jauge désigne le compte actif dans VSCode : le
pourcentage affiché à droite est le sien. Une jauge atténuée montre des valeurs
datées (dernière collecte réussie), un tiret ambre un compte sans aucune valeur
connue.

## Dépannage

```bash
python3 ~/.local/share/gnome-shell/extensions/llm-usage@local/collector.py | jq .
journalctl --user -b -o cat /usr/bin/gnome-shell | grep -i llm-usage
```

Après modification de `extension.js` ou du CSS : `Alt+F2`, `r`, Entrée (X11).
