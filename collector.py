#!/usr/bin/env python3
"""État de consommation des comptes Claude (OAuth) et ChatGPT/Codex.

Découvre les profils, interroge les API de quota, écrit un JSON compact sur la
sortie standard (et dans ~/.cache/llm-usage/state.json). Aucune dépendance.
"""

import base64
import glob
import json
import os
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HOME = os.path.expanduser("~")
XDG_CACHE = os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache")
XDG_CONFIG = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
CACHE_DIR = os.path.join(XDG_CACHE, "llm-usage")
CONFIG_FILE = os.path.join(XDG_CONFIG, "llm-usage", "config.json")
STATE_FILE = os.path.join(CACHE_DIR, "state.json")
LABELS_FILE = os.path.join(CACHE_DIR, "labels.json")
LASTGOOD_FILE = os.path.join(CACHE_DIR, "last-good.json")
BACKOFF_FILE = os.path.join(CACHE_DIR, "backoff.json")

# L'endpoint de quota répond 429 sans dire combien de temps attendre
# (`retry-after: 0`). On se met donc en retrait de plus en plus longtemps.
BACKOFF_STEPS = [300, 600, 1200, 1800]
BACKOFF = {}

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
CLAUDE_TOKEN_URL = "https://console.anthropic.com/v1/oauth/token"
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"

VSCODE_SETTINGS = os.path.join(HOME, ".config", "Code", "User", "settings.json")

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

TIMEOUT = 12
LABEL_TTL = 24 * 3600

# Seuls les paliers dont le nom veut dire quelque chose pour un humain. Les autres
# (« default_raven », « default_claude_ai »…) sont des identifiants internes : on
# retombe alors sur le type d'abonnement, jamais sur la valeur brute.
PLANS = {
    "default_claude_max_5x": "Max 5×",
    "default_claude_max_20x": "Max 20×",
    "default_pro": "Pro",
}
SUBSCRIPTIONS = {"pro": "Pro", "max": "Max", "team": "", "enterprise": "Entreprise"}


# --------------------------------------------------------------------- outils


def http_json(url, token, extra_headers=None, payload=None):
    headers = {"Accept": "application/json", "User-Agent": "llm-usage-widget/1"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
        return json.loads(resp.read().decode() or "{}")


def read_json(path, default=None):
    try:
        with open(os.path.expanduser(path), "r") as fh:
            return json.load(fh)
    except Exception:
        return default


def write_json_atomic(path, obj, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(obj, fh)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def jwt_exp(token):
    """Expiration (epoch s) lue dans un JWT, sans vérifier la signature."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0


class FileLock:
    """Verrou coopératif : on ne réécrit jamais un fichier d'identifiants à deux."""

    def __init__(self, path):
        self.path = path
        self.fd = None

    def __enter__(self):
        try:
            if os.path.exists(self.path) and time.time() - os.path.getmtime(self.path) > 60:
                os.unlink(self.path)
        except OSError:
            pass
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            self.fd = None
        return self.fd is not None

    def __exit__(self, *_):
        if self.fd is not None:
            os.close(self.fd)
            try:
                os.unlink(self.path)
            except OSError:
                pass
        return False


def backoff_active(acc_id):
    return (BACKOFF.get(acc_id) or {}).get("until", 0) > time.time()


def note_throttle(acc_id):
    """429 : on double la mise en retrait, jusqu'à une demi-heure."""
    entry = BACKOFF.get(acc_id) or {}
    strikes = entry.get("strikes", 0)
    BACKOFF[acc_id] = {
        "until": time.time() + BACKOFF_STEPS[min(strikes, len(BACKOFF_STEPS) - 1)],
        "strikes": min(strikes + 1, len(BACKOFF_STEPS) - 1),
    }


def clear_throttle(acc_id):
    BACKOFF.pop(acc_id, None)


def severity(percent):
    if percent is None:
        return "unknown"
    if percent >= 90:
        return "crit"
    if percent >= 60:
        return "warn"
    return "ok"


def window_name(seconds):
    if not seconds:
        return "fenêtre"
    if seconds % 604800 == 0:
        n = seconds // 604800
        return "7 j" if n == 1 else "%d sem." % n
    if seconds % 86400 == 0:
        n = seconds // 86400
        return "24 h" if n == 1 else "%d j" % n
    return "%d h" % max(1, seconds // 3600)


# -------------------------------------------------------------------- Claude


def claude_token(config_dir):
    """Jeton d'accès valide pour un profil, renouvelé si nécessaire."""
    cred_path = os.path.join(config_dir, ".credentials.json")
    creds = read_json(cred_path)
    if not creds or "claudeAiOauth" not in creds:
        return None, "absent"
    oauth = creds["claudeAiOauth"]
    token = oauth.get("accessToken")
    expires_at = (oauth.get("expiresAt") or 0) / 1000.0

    if token and time.time() < expires_at - 120:
        return token, None

    refresh = oauth.get("refreshToken")
    if not refresh:
        return (token, None) if token else (None, "reauth")

    with FileLock(os.path.join(config_dir, ".credentials.lock")) as acquired:
        if not acquired:
            # Un autre processus renouvelle : on tente le jeton en place.
            return (token, None) if token else (None, "reauth")
        fresh = read_json(cred_path, {}).get("claudeAiOauth", {})
        if fresh.get("accessToken") and time.time() < (fresh.get("expiresAt") or 0) / 1000.0 - 120:
            return fresh["accessToken"], None
        try:
            got = http_json(
                CLAUDE_TOKEN_URL,
                None,
                payload={
                    "grant_type": "refresh_token",
                    "refresh_token": fresh.get("refreshToken") or refresh,
                    "client_id": CLAUDE_CLIENT_ID,
                },
            )
        except Exception:
            return None, "reauth"
        if not got.get("access_token"):
            return None, "reauth"
        merged = read_json(cred_path, {}) or {}
        block = dict(merged.get("claudeAiOauth", {}))
        block["accessToken"] = got["access_token"]
        block["expiresAt"] = int((time.time() + got.get("expires_in", 3600)) * 1000)
        if got.get("refresh_token"):
            block["refreshToken"] = got["refresh_token"]
        merged["claudeAiOauth"] = block
        write_json_atomic(cred_path, merged)
        return got["access_token"], None


def claude_label(account_id, token, cached, subscription):
    entry = cached.get(account_id)
    if entry and time.time() - entry.get("at", 0) < LABEL_TTL:
        return entry
    try:
        prof = http_json(CLAUDE_PROFILE_URL, token, {"anthropic-beta": "oauth-2025-04-20"})
    except Exception:
        return entry or {"label": account_id, "sub": ""}
    acc = prof.get("account") or {}
    org = prof.get("organization") or {}
    is_team = (org.get("organization_type") or "").startswith("claude_team")
    label = org.get("name") if is_team and org.get("name") else (acc.get("display_name") or account_id)

    plan = PLANS.get(org.get("rate_limit_tier"))
    if not plan:
        if acc.get("has_claude_max"):
            plan = "Max"
        elif acc.get("has_claude_pro"):
            plan = "Pro"
        else:
            plan = SUBSCRIPTIONS.get(subscription or "", "")
    sub = " · ".join(x for x in [("Équipe" if is_team else "Perso"), plan] if x)

    entry = {"label": label, "sub": sub, "email": acc.get("email", ""), "at": time.time()}
    cached[account_id] = entry
    return entry


def probe_claude(account, labels):
    config_dir = os.path.expanduser(account["config_dir"])
    # Le nom vient du cache tant qu'on n'a pas mieux : un compte injoignable doit
    # garder le nom qu'on lui connaît, pas retomber sur son identifiant de dossier.
    known = labels.get(account["id"]) or {}
    out = {"id": account["id"], "kind": "claude",
           "label": account.get("label") or known.get("label") or account["id"],
           "sub": known.get("sub", ""), "email": known.get("email", ""),
           "windows": [], "extra": None}

    if backoff_active(account["id"]):
        out["status"] = "throttled"
        out["message"] = "interrogation en pause"
        return out
    token, err = claude_token(config_dir)
    if err or not token:
        out["status"] = err or "error"
        out["message"] = {"absent": "non connecté", "reauth": "reconnexion requise"}.get(err, "indisponible")
        return out

    creds = read_json(os.path.join(config_dir, ".credentials.json"), {}) or {}
    subscription = (creds.get("claudeAiOauth") or {}).get("subscriptionType")
    meta = claude_label(account["id"], token, labels, subscription)
    if not account.get("label"):
        out["label"] = meta.get("label", account["id"])
    out["sub"] = meta.get("sub", "")
    out["email"] = meta.get("email", "")

    try:
        usage = http_json(CLAUDE_USAGE_URL, token, {"anthropic-beta": "oauth-2025-04-20"})
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            note_throttle(account["id"])
            out["status"] = "throttled"
            out["message"] = "interrogation en pause"
            return out
        out["status"] = "reauth" if exc.code in (401, 403) else "error"
        out["message"] = "reconnexion requise" if exc.code in (401, 403) else "HTTP %d" % exc.code
        return out
    except Exception as exc:
        out["status"] = "error"
        out["message"] = type(exc).__name__
        return out

    for lim in usage.get("limits") or []:
        pct = lim.get("percent")
        resets = lim.get("resets_at")
        if not pct and not resets:
            continue  # fenêtre jamais entamée et sans échéance : rien à dire
        name = {"session": "5 h", "weekly_all": "7 j"}.get(lim.get("kind"), lim.get("kind"))
        scope = (lim.get("scope") or {}).get("model") or {}
        if scope.get("display_name"):
            name = "7 j · %s" % scope["display_name"]
        out["windows"].append({
            "label": name,
            "percent": pct or 0,
            "resets_at": iso_to_epoch(resets),
            "active": bool(lim.get("is_active")),
        })

    if not out["windows"]:
        for key, name in (("five_hour", "5 h"), ("seven_day", "7 j")):
            blk = usage.get(key) or {}
            if blk:
                out["windows"].append({
                    "label": name,
                    "percent": blk.get("utilization") or 0,
                    "resets_at": iso_to_epoch(blk.get("resets_at")),
                    "active": key == "five_hour",
                })

    clear_throttle(account["id"])
    extra = usage.get("extra_usage") or {}
    if extra.get("is_enabled") and (extra.get("monthly_limit") or 0) > 0:
        out["extra"] = {
            "used": extra.get("used_credits") or 0,
            "limit": extra.get("monthly_limit") or 0,
            "currency": extra.get("currency") or "EUR",
        }
    out["status"] = "ok"
    return out


def iso_to_epoch(value):
    if not value:
        return None
    try:
        import datetime

        return int(datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


# --------------------------------------------------------------------- Codex


def codex_token(auth_file):
    auth = read_json(auth_file)
    if not auth:
        return None, None, "absent"
    tokens = auth.get("tokens") or {}
    access = tokens.get("access_token")
    account = tokens.get("account_id")
    if access and time.time() < jwt_exp(access) - 120:
        return access, account, None

    refresh = tokens.get("refresh_token")
    if not refresh:
        return (access, account, None) if access else (None, None, "reauth")

    with FileLock(auth_file + ".lock") as acquired:
        if not acquired:
            return (access, account, None) if access else (None, None, "reauth")
        try:
            got = http_json(
                CODEX_TOKEN_URL,
                None,
                payload={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": CODEX_CLIENT_ID,
                    "scope": "openid profile email",
                },
            )
        except Exception:
            return None, None, "reauth"
        if not got.get("access_token"):
            return None, None, "reauth"
        merged = read_json(auth_file, {}) or {}
        blk = dict(merged.get("tokens", {}))
        blk["access_token"] = got["access_token"]
        if got.get("id_token"):
            blk["id_token"] = got["id_token"]
        if got.get("refresh_token"):
            blk["refresh_token"] = got["refresh_token"]
        merged["tokens"] = blk
        merged["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        write_json_atomic(auth_file, merged)
        return got["access_token"], blk.get("account_id") or account, None


def probe_codex(account, labels):
    auth_file = os.path.expanduser(account["auth_file"])
    known = labels.get(account["id"]) or {}
    out = {"id": account["id"], "kind": "codex",
           "label": account.get("label") or known.get("label") or "ChatGPT",
           "sub": known.get("sub", ""), "email": known.get("email", ""),
           "windows": [], "extra": None}

    if backoff_active(account["id"]):
        out["status"] = "throttled"
        out["message"] = "interrogation en pause"
        return out
    token, acc_id, err = codex_token(auth_file)
    if err or not token:
        out["status"] = err or "error"
        out["message"] = {"absent": "non connecté", "reauth": "reconnexion requise"}.get(err, "indisponible")
        return out

    headers = {"chatgpt-account-id": acc_id} if acc_id else {}
    try:
        usage = http_json(CODEX_USAGE_URL, token, headers)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            note_throttle(account["id"])
            out["status"] = "throttled"
            out["message"] = "interrogation en pause"
            return out
        out["status"] = "reauth" if exc.code in (401, 403) else "error"
        out["message"] = "reconnexion requise" if exc.code in (401, 403) else "HTTP %d" % exc.code
        return out
    except Exception as exc:
        out["status"] = "error"
        out["message"] = type(exc).__name__
        return out

    plan = (usage.get("plan_type") or "").capitalize()
    out["sub"] = " · ".join(x for x in ["Perso", plan] if x)
    out["email"] = usage.get("email", "")
    labels[account["id"]] = {"label": out["label"], "sub": out["sub"],
                             "email": out["email"], "at": time.time()}

    rl = usage.get("rate_limit") or {}
    for key, active in (("primary_window", True), ("secondary_window", False)):
        win = rl.get(key)
        if not win:
            continue
        out["windows"].append({
            "label": window_name(win.get("limit_window_seconds")),
            "percent": win.get("used_percent") or 0,
            "resets_at": win.get("reset_at"),
            "active": active,
        })

    clear_throttle(account["id"])
    credits = usage.get("credits") or {}
    if credits.get("has_credits"):
        out["extra"] = {"used": None, "limit": None, "currency": "",
                        "balance": credits.get("balance")}
    out["status"] = "ok"
    return out


# ------------------------------------------------------------------ comptes


def discover():
    """Profils présents sur le poste, dans un ordre stable."""
    found = []
    main = os.path.join(HOME, ".claude")
    if os.path.exists(os.path.join(main, ".credentials.json")):
        found.append({"id": "claude", "kind": "claude", "config_dir": main})
    for path in sorted(glob.glob(os.path.join(HOME, ".claude-*"))):
        if os.path.isdir(path) and os.path.exists(os.path.join(path, ".credentials.json")):
            found.append({"id": os.path.basename(path).lstrip("."), "kind": "claude",
                          "config_dir": path})
    codex_auth = os.path.join(HOME, ".codex", "auth.json")
    if os.path.exists(codex_auth):
        found.append({"id": "codex", "kind": "codex", "auth_file": codex_auth})
    return found


def vscode_active_dir():
    """Profil que l'extension VSCode utilisera pour la prochaine session Claude."""
    settings = read_json(VSCODE_SETTINGS, {}) or {}
    for entry in settings.get("claudeCode.environmentVariables") or []:
        if entry.get("name") == "CLAUDE_CONFIG_DIR" and entry.get("value"):
            return os.path.realpath(os.path.expanduser(entry["value"]))
    return os.path.realpath(os.path.join(HOME, ".claude"))


def load_accounts():
    cfg = read_json(CONFIG_FILE) or {}
    accounts = cfg.get("accounts")
    if accounts:
        return [a for a in accounts if not a.get("disabled")]
    accounts = discover()
    labels = cfg.get("labels") or {}
    for acc in accounts:
        if acc["id"] in labels:
            acc["label"] = labels[acc["id"]]
    return accounts


def main():
    labels = read_json(LABELS_FILE, {}) or {}
    BACKOFF.update(read_json(BACKOFF_FILE, {}) or {})
    last_good = read_json(LASTGOOD_FILE, {}) or {}
    accounts = load_accounts()
    results = [None] * len(accounts)

    def run(idx, account):
        probe = probe_claude if account.get("kind") == "claude" else probe_codex
        try:
            results[idx] = probe(account, labels)
        except Exception as exc:  # un compte cassé ne doit pas noyer les autres
            results[idx] = {"id": account.get("id", "?"), "kind": account.get("kind", "?"),
                            "label": account.get("label") or account.get("id", "?"),
                            "sub": "", "windows": [], "status": "error",
                            "message": type(exc).__name__}

    threads = [threading.Thread(target=run, args=(i, a), daemon=True) for i, a in enumerate(accounts)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT + 3)

    active = vscode_active_dir()
    dirs = {a.get("id"): a.get("config_dir") for a in accounts}

    out = []
    for res in results:
        if res is None:
            continue
        pcts = [w["percent"] for w in res.get("windows", [])]
        res["headline"] = max(pcts) if pcts else None
        res["severity"] = severity(res["headline"]) if res.get("status") == "ok" else "unknown"
        cfg = dirs.get(res["id"])
        res["switchable"] = res["kind"] == "claude"
        res["active"] = bool(cfg) and os.path.realpath(os.path.expanduser(cfg)) == active

        if res["status"] == "ok":
            last_good[res["id"]] = {
                "at": int(time.time()),
                "windows": res["windows"],
                "extra": res["extra"],
                "headline": res["headline"],
                "severity": res["severity"],
            }
        else:
            # Une requête ratée n'efface pas les chiffres : on réaffiche les
            # derniers connus en les datant.
            kept = last_good.get(res["id"])
            if kept:
                res.update({k: kept[k] for k in
                            ("windows", "extra", "headline", "severity")})
                res["stale_since"] = kept["at"]
        out.append(res)

    state = {"generated_at": int(time.time()), "accounts": out}
    try:
        write_json_atomic(LABELS_FILE, labels, 0o600)
        write_json_atomic(LASTGOOD_FILE, last_good, 0o600)
        write_json_atomic(BACKOFF_FILE, BACKOFF, 0o600)
        write_json_atomic(STATE_FILE, state, 0o600)
    except Exception:
        pass
    json.dump(state, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
