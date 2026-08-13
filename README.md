# Consommation IA — widget GNOME

Où en sont tes quotas Claude et ChatGPT, sans quitter la barre du haut. Une jauge par
compte, un panneau détaillé au clic, et de quoi changer le compte Claude actif dans
VSCode sans toucher à un fichier de configuration.

<p align="center">
  <img src="docs/barre.png" alt="Deux comptes Claude et un compte ChatGPT dans la barre GNOME" width="360">
</p>

Pas de dépendance : GJS pour le widget, Python 3 de la bibliothèque standard pour la
collecte. Aucune donnée ne sort de la machine — le collecteur parle aux API d'Anthropic
et d'OpenAI avec **les jetons OAuth déjà présents sur le poste** (ceux de Claude Code et
de Codex), et rien d'autre.

## Ce que ça affiche

**Dans la barre** — une jauge par compte, remplie par sa fenêtre de quota la plus
consommée. Vert sous 60 %, ambre à partir de 60 %, rouge à partir de 90 %. Le trait sous
une jauge désigne le compte Claude actif dans VSCode ; le pourcentage affiché à droite
est le sien. Une jauge atténuée montre des valeurs datées (dernière collecte réussie),
un tiret ambre un compte dont on ne connaît encore aucune valeur.

**Au clic** — le détail par compte : nom, formule, chaque fenêtre de quota avec son
pourcentage et le temps restant avant remise à zéro (« 5 h », « 7 j »), le solde de
crédit à l'usage s'il y en a un, l'heure de la dernière collecte et un bouton pour
rafraîchir tout de suite. Cliquer sur un compte Claude en fait le compte actif de VSCode.

## Installation

Le dépôt **est** le dossier de l'extension :

```bash
git clone https://github.com/bcaillabet/gnome-llm-usage.git \
  ~/.local/share/gnome-shell/extensions/llm-usage@local
gnome-extensions enable llm-usage@local
```

Puis recharger le shell pour qu'il découvre l'extension : **Alt+F2**, `r`, Entrée sous
X11 ; sous Wayland il faut fermer et rouvrir la session.

> Une extension qui vient d'être posée n'existe pas encore pour le shell : si
> `gnome-extensions enable` répond « n'existe pas », recharge d'abord, active ensuite.

Le sélecteur de compte en ligne de commande est facultatif :

```bash
ln -s ~/.local/share/gnome-shell/extensions/llm-usage@local/bin/claude-account ~/.local/bin/
```

**Prérequis** : GNOME Shell 45 à 48, Python 3, et au moins un compte connecté — Claude
Code (`claude`) ou Codex (`codex`). Le widget ne se connecte à rien lui-même : il lit les
identifiants que ces outils ont déjà écrits.

## Les comptes

Ils sont découverts tout seuls, aucune configuration nécessaire :

| Compte | Détecté par | Source de la conso |
| --- | --- | --- |
| Claude (principal) | `~/.claude/.credentials.json` | `GET api.anthropic.com/api/oauth/usage` |
| Claude (autres profils) | `~/.claude-<nom>/.credentials.json` | idem |
| ChatGPT / Codex | `~/.codex/auth.json` | `GET chatgpt.com/backend-api/wham/usage` |

L'ordre des jauges suit l'ordre de découverte : `~/.claude` d'abord, puis les
`~/.claude-*` par ordre alphabétique, ChatGPT en dernier.

Pour suivre plusieurs abonnements distincts, il suffit de connecter chacun dans son
propre dossier de configuration — la jauge apparaît à la collecte suivante :

```bash
CLAUDE_CONFIG_DIR=~/.claude-b claude   # puis /login dans la session
```

**Historique partagé** — `claude-account` fait pointer `projects/` et `file-history/` de
chaque profil vers ceux de `~/.claude`, pour que `/resume` propose les mêmes sessions quel
que soit le compte actif. Le reste du profil reste cloisonné : réglages, agents,
compétences et identifiants. Un dossier déjà présent n'est jamais remplacé — si un profil a
déjà son propre historique, fusionne-le à la main avant que le partage puisse s'installer.

Un jeton expiré est renouvelé automatiquement (verrou + écriture atomique, comme le fait
Claude Code lui-même). Si le renouvellement échoue, le compte affiche « reconnexion
requise » et **rien n'est écrasé**.

## Réglages

Tout est facultatif — sans fichier de configuration, les libellés viennent de l'API (nom
d'organisation pour une équipe, nom d'affichage sinon). Pour renommer :

`~/.config/llm-usage/config.json`

```json
{
  "labels": {"claude": "Compte A", "claude-b": "Compte B"}
}
```

Pour maîtriser complètement la liste et l'ordre, remplacer `labels` par `accounts` — la
découverte automatique est alors désactivée :

```json
{
  "accounts": [
    {"id": "b",   "kind": "claude", "config_dir": "~/.claude-b", "label": "Compte B"},
    {"id": "gpt", "kind": "codex",  "auth_file": "~/.codex/auth.json", "label": "ChatGPT"}
  ]
}
```

Une entrée `"disabled": true` masque un compte sans le supprimer de la liste.

## Changer de compte Claude dans VSCode

Clic sur un compte dans le panneau : il devient le compte actif, coché. Ou en ligne de
commande :

```bash
claude-account            # liste les comptes, → marque l'actif
claude-account b          # bascule
claude-account claude     # revient au compte principal
```

Le sélecteur écrit `CLAUDE_CONFIG_DIR` dans `claudeCode.environmentVariables` des
réglages utilisateur VSCode (`~/.config/Code/User/settings.json`, sauvegarde en
`.claude-account.bak`). L'extension Claude Code relit ce réglage **à chaque lancement**,
donc une nouvelle session prend le nouveau compte sans redémarrer VSCode — mais **les
sessions déjà ouvertes gardent le leur**.

Pourquoi les réglages utilisateur et pas un `.vscode/settings.json` par projet : les clés
`claudeCode.*` sont déclarées `scope: "machine"`, VSCode les ignore au niveau d'un espace
de travail. Épingler un compte par projet n'est pas possible par ce biais.

L'historique des conversations est propre à chaque profil : après bascule, la liste des
sessions à reprendre change. Rien n'est perdu, c'est réversible.

### Partager sa configuration entre profils

Rien n'est fait automatiquement, mais des liens symboliques vers `~/.claude/` permettent
de n'avoir qu'un seul environnement pour plusieurs jeux d'identifiants — typiquement
`settings.json`, `CLAUDE.md`, `agents/`, `hooks/`, `plugins/`, `skills/`.

Deux limites connues : les serveurs MCP ne se partagent pas ainsi (Claude Code réécrit
`.claude.json`, il faut les recopier dans chaque profil), et si un outil réécrit un
fichier **par remplacement** plutôt qu'en place, le lien symbolique se transforme en copie
et le profil décroche du partage en silence. Vérifier de temps en temps :

```bash
ls -l ~/.claude-*/settings.json
```

## Comment ça marche

`extension.js` lance `collector.py` toutes les 5 minutes, et à l'ouverture du panneau. Le
collecteur découvre les comptes, interroge leur API de quota et écrit
`~/.cache/llm-usage/state.json` ; le widget ne fait que lire ce fichier. Les deux moitiés
sont donc indépendantes — le collecteur se teste seul, en ligne de commande.

Trois précautions parce que ces API ne sont pas documentées :

- **La dernière valeur connue est conservée.** Une collecte qui échoue n'efface pas les
  chiffres à l'écran, elle les marque comme datés.
- **Le 429 ne dit pas combien attendre** (`retry-after: 0`). Le collecteur se met en
  retrait de plus en plus longtemps (5, 10, 20, 30 min) au lieu d'insister.
- **Les quotas se lisent à la source.** Les fichiers de session locaux contiennent bien
  un `rate_limits`, mais figé à la dernière requête : il annonce parfois 100 % alors que
  la fenêtre a été remise à zéro depuis. Il n'est jamais utilisé.

## Dépannage

```bash
# le collecteur seul, sans le shell — c'est ici que se voient les erreurs d'API
python3 ~/.local/share/gnome-shell/extensions/llm-usage@local/collector.py | jq .

# les erreurs côté widget
journalctl --user -b -o cat /usr/bin/gnome-shell | grep -i llm-usage
```

Après modification de `extension.js` ou du CSS : **Alt+F2**, `r`, Entrée (X11 uniquement).

## Avertissement

Ce widget s'appuie sur des **endpoints internes** d'Anthropic et d'OpenAI, qui ne sont
couverts par aucune promesse de compatibilité et peuvent changer ou disparaître sans
préavis. Il ne fait que lire des quotas, avec des jetons déjà présents sur la machine, et
n'envoie rien à personne d'autre.

Les logos de `icons/` sont les marques de leurs propriétaires respectifs et ne servent
qu'à identifier les comptes. Ce projet n'est affilié ni à Anthropic, ni à OpenAI, ni à
GNOME.

## Licence

MIT — voir [LICENSE](LICENSE).
