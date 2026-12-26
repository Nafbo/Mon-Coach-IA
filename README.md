# mcp-garmin-coach

Serveur MCP distant exposant des données Garmin Connect et un état opérationnel (plan de
semaine, séances du jour, feedback) à un Project claude.ai personnel de coaching triathlon.

Écrit en Python, SDK MCP officiel (transport **Streamable HTTP**), déployé derrière Caddy
(HTTPS) sur une VM Oracle Cloud, protégé par un segment secret dans l'URL (pas d'OAuth — usage
mono-utilisateur assumé).

Ce serveur est le seul composant applicatif du projet : le reste (agents, Skills, calendrier,
Notion) utilise des fonctionnalités natives de claude.ai. Le contexte de coaching (profil,
objectifs de course, contraintes d'emploi du temps) vit séparément dans
[`project-instructions.md`](project-instructions.md) — lu par les Skills/routines, à ne pas
fusionner ici.

## Sommaire

- [Stack technique](#stack-technique)
- [Arborescence](#arborescence-du-repo)
- [Configuration (`.env`)](#configuration-env)
- [Installation locale](#installation-locale)
- [Lancement en local](#lancement-en-local)
- [Tests](#tests)
- [Fuseau horaire](#fuseau-horaire)
- [Sécurité / authentification](#sécurité--authentification)
- [Schéma SQLite](#schéma-sqlite)
- [Tools MCP exposés](#tools-mcp-exposés)
- [Écarts volontaires par rapport à la spec initiale](#écarts-volontaires-par-rapport-à-la-spec-initiale)
- [Limites connues](#limites-connues)
- [Déploiement production](#déploiement-production)
- [Mise à jour en production](#mise-à-jour-en-production)

## Stack technique

- **Langage :** Python 3.11+ (dev local historiquement en 3.10 — cf. [Mise à jour en
  production](#mise-à-jour-en-production) pour les implications)
- **SDK MCP :** [`mcp`](https://github.com/modelcontextprotocol/python-sdk) officiel, transport
  Streamable HTTP
- **Librairie Garmin :** [`garminconnect`](https://github.com/cyberjunky/python-garminconnect)
- **Base de données :** SQLite, fichier local (pas de service DB séparé)
- **Serveur ASGI :** `uvicorn`
- **Reverse proxy HTTPS :** Caddy (hors du code Python — cf. `deploy/Caddyfile.example`), le
  serveur Python écoute en HTTP simple sur un port local (`127.0.0.1:8080` par défaut)

## Arborescence du repo

```
mcp-garmin-coach/
├── pyproject.toml
├── .env.example
├── README.md                    # ce fichier
├── project-instructions.md      # contexte coaching (profil, objectifs course) — lu par les Skills
├── inspect_new_endpoints.py     # script d'inspection ponctuelle d'un nouvel endpoint Garmin
├── src/
│   ├── server.py                 # point d'entrée, création de l'app MCP, montage des tools
│   ├── auth.py                   # segment secret dans l'URL, protection DNS-rebinding
│   ├── garmin_client.py          # wrapper autour de garminconnect (login, cache session, parsing)
│   ├── workout_builder.py        # construction de payloads de séances structurées (course/vélo/natation)
│   ├── course_builder.py         # parcours : lecture GPX/polyline, distance, dénivelé, corps d'enregistrement
│   ├── mywhoosh_client.py        # client MyWhoosh (API interne de l'app mobile : login, sorties, FIT)
│   ├── fit_device.py             # lecture/patch de fichiers FIT sans dépendance (Edge 840, injection FC)
│   ├── mywhoosh_workout.py       # séances home trainer au format JSON du Workout Builder MyWhoosh
│   ├── db.py                     # connexion SQLite, création des tables au démarrage
│   ├── tools/
│   │   ├── garmin_tools.py       # tools garmin_*
│   │   ├── course_tools.py       # tools garmin_*_course(s) : parcours et envoi vers l'Edge 840
│   │   ├── mywhoosh_tools.py     # tools mywhoosh_* (import home trainer vers Garmin)
│   │   └── operational_tools.py  # plan de semaine, séances, feedback
│   └── models.py                 # modèles pydantic, utilitaires de fuseau horaire
├── tests/
└── deploy/
    ├── coach-mcp.service          # unit systemd (template — chemins réels différents, cf. plus bas)
    └── Caddyfile.example          # exemple de config Caddy (référence, vraie config sur la VM)
```

## Configuration (`.env`)

```bash
cp .env.example .env
```

| Variable | Description |
|---|---|
| `GARMIN_EMAIL` | Email du compte Garmin Connect |
| `GARMIN_PASSWORD` | Mot de passe du compte Garmin Connect |
| `MYWHOOSH_EMAIL` | Optionnel : e-mail du compte MyWhoosh (tools `mywhoosh_*`). Sans lui, ces tools répondent « non configuré » |
| `MYWHOOSH_PASSWORD` | Optionnel : mot de passe du compte MyWhoosh |
| `MCP_SECRET_PATH` | Segment secret du chemin de montage (`/mcp/<secret>`) — générer avec la commande ci-dessous |
| `DB_PATH` | Chemin du fichier SQLite (défaut `./data/coach.db`) |
| `LOG_LEVEL` | Niveau de log (défaut `INFO`) |
| `PORT` | Port d'écoute HTTP local (défaut `8080`) |
| `PUBLIC_DOMAIN` | Domaine public derrière Caddy (ex. `coach-ia.duckdns.org`, sans schéma ni port). Optionnel en local ; **requis en production** (cf. [Sécurité](#sécurité--authentification)) |

Génération du secret :

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

`.env` contient des identifiants réels : ne doit **jamais** être committé (déjà dans
`.gitignore`). Ne jamais non plus créer de copie sous un autre nom (`.env.save`, `.env.bak`...)
dans le dossier du repo — seul `.env` exact est ignoré, une copie mal nommée est à un
`git add -A` malencontreux de fuiter sur le repo public.

## Installation locale

```bash
python -m venv .venv
# Windows
.venv\Scripts\pip install -e ".[dev]"
# macOS/Linux
.venv/bin/pip install -e ".[dev]"
```

## Lancement en local

Depuis la racine du repo :

```bash
uvicorn src.server:app --host 127.0.0.1 --port 8080 --no-access-log
```

`--no-access-log` est important : le log d'accès par défaut d'uvicorn loggue le chemin complet
de chaque requête (donc le secret). Le logging HTTP applicatif (méthode + code retour, sans le
chemin) est assuré par `AccessLogMiddleware` (`src/auth.py`).

Le serveur crée automatiquement les tables SQLite et le dossier `data/` si absents, puis répond
sur `http://127.0.0.1:8080/mcp/<MCP_SECRET_PATH>`. Toute autre URL renvoie 404.

Le premier appel à un tool `garmin_*` déclenche la connexion à Garmin Connect (identifiants +
MFA si activé) ; le token de session est ensuite mis en cache localement (dossier
`<dossier de DB_PATH>/garmin_tokens/`) pour éviter de se reconnecter à chaque appel.

## Tests

```bash
pytest
```

Les tests mockent entièrement `garminconnect` et utilisent une base SQLite temporaire (en
mémoire) : aucun test n'appelle le vrai compte Garmin. La correction (côté serveur applicatif)
est ainsi vérifiée sans dépendre d'un compte réel — mais ne garantit pas que la version de
`garminconnect` réellement installée expose l'API supposée : cf. [Mise à jour en
production](#mise-à-jour-en-production), incident `TargetType`.

L'analyse (`src/analysis/`) est testée hors ligne de deux façons :

- **séries synthétiques** (`tests/synthetic.py`) calquées sur les activités de référence —
  course 24725112038 (3306 s, pauses 2558→2692 s et 2832→2921 s) et nage 24748453127
  (72 × 25 m, longueurs 21 et 59 aberrantes) ; toujours exécutées ;
- **séries réelles anonymisées** (`tests/fixtures/<activity_id>.json.gz`, GPS et identité
  retirés) des deux activités de référence et du footing 24737274389 (sortie facile avec
  9 arrêts, qui sert de garde-fou contre les faux blocs), utilisées par
  `tests/test_reference_fixtures.py`. Ces fichiers contiennent des données de santé réelles :
  ils sont **ignorés par git** (`tests/fixtures/` dans `.gitignore`) et restent sur le poste
  local ; sans eux, ces tests sont simplement ignorés (`skipped`). Pour les (re)générer, avec un
  token Garmin valide (lecture seule) :

```bash
python scripts/capture_fixtures.py 24725112038 24748453127
```

Si le token local est refusé (erreur 401 "Failed to retrieve social profile"), le renouveler
(identifiants du `.env`, code MFA demandé dans le terminal si besoin ; l'ancien token est mis
de côté, pas supprimé) :

```bash
python scripts/garmin_login.py
```

Vérification en direct sur le vrai compte (lecture seule) des corrections sur les deux
activités de référence :

```bash
python scripts/verify_reference.py 177
```

## Fuseau horaire

Toutes les dates/heures générées côté serveur — dates métier (`today`, `week_start_date`, dates
par défaut des tools) **et** timestamps (`synced_at` de `garmin_sync`, `created_at` de
`sessions`/`activity_feedback`, `fetched_at` de `garmin_cache`) — sont en **Europe/Paris**,
indépendamment du fuseau du serveur. Point d'entrée unique : `now_paris()` / `today_paris()`
dans `src/models.py` — aucun `datetime.now()` naïf ni `datetime.now(timezone.utc)` ailleurs dans
le code. Seules les dates fournies en entrée par l'utilisateur (paramètre `date` des tools)
restent au format `YYYY-MM-DD` tel quel, sans conversion.

En production, `TZ=Europe/Paris` est aussi fixé au niveau du service systemd (`deploy/coach-mcp.service`)
pour que les logs et l'horloge système soient cohérents avec le code applicatif.

## Sécurité / authentification

- Le serveur MCP est monté sous `/mcp/{MCP_SECRET_PATH}`. Toute requête sur un chemin ne
  correspondant pas exactement au secret configuré renvoie **404** (jamais 401/403, pour ne pas
  révéler l'existence du endpoint) — comparaison en temps constant (`hmac.compare_digest`,
  `src/auth.py:SecretPathMiddleware`).
- Pas d'OAuth : compromis assumé pour un usage personnel mono-utilisateur.
- Le secret n'apparaît jamais dans les logs (`AccessLogMiddleware` ne logge que méthode + code
  retour, jamais le chemin).
- **`PUBLIC_DOMAIN` requis en production.** Le SDK `mcp` protège par défaut les endpoints
  Streamable HTTP contre le DNS rebinding en validant les en-têtes `Host`/`Origin`, et n'autorise
  que `localhost`/`127.0.0.1` si aucun domaine n'est configuré explicitement
  (`src/auth.py:build_transport_security`). Sans `PUBLIC_DOMAIN` renseigné une fois déployé
  derrière Caddy sur un vrai domaine, toute requête légitime reçoit **421 "Invalid Host
  header"**. `localhost`/`127.0.0.1` restent autorisés en parallèle, donc les tests locaux
  fonctionnent sans configurer cette variable.

## Schéma SQLite

Tables créées automatiquement par `db.py` au démarrage si absentes :

```sql
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  creneau TEXT NOT NULL,          -- 'matin' | 'soir'
  discipline TEXT NOT NULL,
  objectif TEXT NOT NULL,
  description TEXT NOT NULL,
  duree_minutes INTEGER,
  distance_km REAL,
  nutrition_avant TEXT,
  nutrition_apres TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_date ON sessions(date);

CREATE TABLE IF NOT EXISTS activity_feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  discipline TEXT NOT NULL,
  ressenti TEXT NOT NULL,         -- stocke `smiley` (cf. log_activity_feedback)
  note TEXT,                      -- stocke `note` (int) converti en texte
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS garmin_cache (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  fetched_at TEXT NOT NULL
);
```

`garmin_cache` évite de sur-solliciter l'API Garmin : les tools `garmin_get_*` vérifient d'abord
qu'une donnée fraîche (< 1h, `CACHE_FRESHNESS`) existe en cache avant d'appeler `garminconnect` —
sauf `garmin_sync` qui force toujours un appel réel, `force_refresh=True` qui contourne le cache,
et les tools d'activité (`garmin_get_activity_weather`, `garmin_get_activity_details`,
`garmin_get_swim_splits`, `garmin_analyse_activity`) dont le cache n'expire jamais (une activité
terminée est immuable). Une réponse `no_data` n'est **jamais** mise en cache : une donnée
synchronisée en retard apparaît dès l'appel suivant. Quand le format d'un payload en cache
permanent change, sa clé est versionnée (ex. `activity_weather_v2`).

## Tools MCP exposés

41 tools au total. La description détaillée de chaque tool (entrées, sorties, unités, états
d'erreur) est sa docstring dans `src/tools/garmin_tools.py` / `src/tools/mywhoosh_tools.py` /
`src/tools/operational_tools.py` :
c'est elle que le client MCP reçoit comme description du tool.

### Conventions communes (tools `garmin_*`)

- **`status`** sur chaque réponse : `"ok"` (donnée présente), `"no_data"` (appel réussi, Garmin
  n'a rien pour cette date / activité : nuit non synchronisée, aucune activité sur la
  période…), `"error"` (appel en échec). Une erreur ne ressemble jamais à une liste vide.
- **En erreur** : `error: true` (historique), `message` (message exact de Garmin, préfixé
  "Identifiants Garmin invalides : " / "Garmin Connect injoignable : "), `error_type` et
  `error_detail: {type, message}`. `error_type` : `auth` (jeton expiré, compte verrouillé,
  HTTP 401/403), `network` (coupure, timeout, erreur HTTP), `rate_limit` (HTTP 429, Garmin
  limite les appels), `unknown` ; `invalid_input` pour un paramètre refusé avant tout appel.
  `garmin_health_check` expose directement `error: {type, message}` ou `null`.
  Les tools d'écriture gardent leurs statuts métier (`dry_run`, `already_scheduled`).
  Parcours : aussi `not_found`, `not_ready` et `device_not_found`.
- **Absence de donnée = `null`, jamais `0`.** Sommeil, Body Battery et FC de repos portent en
  plus `availability` : `ok`, `zero` (Garmin a renvoyé 0 : montre non portée, valeur non
  exploitable), `empty` (aucune donnée) — `error` dans `data_availability` en cas d'échec.
- **`last_sync`** (`garmin_health_check`, `garmin_sync`, `garmin_get_recent_activities`,
  `garmin_get_daily_snapshot`) : heure de la dernière synchro de la **montre** vers Garmin
  Connect (`at`, `age_minutes`, `source`, `device`), pas l'heure de l'appel. Une liste
  d'activités vide avec un `last_sync.at` antérieur à la séance = « pas encore synchronisé ».
- **Unités** : durées en secondes (`*_s`) ou minutes (`*_minutes`), distances en km (`*_km`) ou m
  (`*_m`), FC en bpm, températures en °C, vent en km/h (`wind_speed_unit`), allures en
  **minutes décimales** (`4.43` = 4 min 26 s/km) doublées d'une chaîne "M:SS" (`*_mmss`,
  alias `pace_min_per_km` + `pace_mmss`), horodatages ISO 8601 en Europe/Paris. Les séries
  point par point de `garmin_get_activity_details` restent en minutes décimales seules (un
  champ texte par point doublerait la taille de la réponse).

### Garmin — données quotidiennes (cache 1h)

| Tool | Rôle |
|---|---|
| `garmin_get_daily_snapshot` | **Point d'entrée de l'analyse quotidienne** : sommeil, Body Battery, FC repos, statut/charge d'entraînement (aiguë, chronique, ratio), charge par filière, seuil lactique, VO2max, VFC, préparation à l'entraînement, Health Status, stress et respiration en un appel, chaque bloc avec son `status` et son `availability` (ok/zero/empty/error), `last_sync` |
| `garmin_health_check` | **À appeler avant toute analyse** (aucun argument, ne lève jamais, jamais mis en cache) : vrais appels authentifiés, `status` + `error {type, message}`, `last_sync` (dernière synchro montre), `latest_activity`, `data_availability` (activities ok/empty/error ; sommeil, Body Battery, FC repos ok/zero/empty/error) |
| `garmin_sync` | Rafraîchit les données du jour en une fois, écrit dans `garmin_cache` ; vide le cache du jour des tools de récupération (relus à leur prochain appel) ; renvoie `last_sync` |
| `garmin_get_training_status` | Libellé Garmin (`training_status`) + charge aiguë/chronique |
| `garmin_get_body_battery` | Niveau au réveil (`at_wake`), `min`/`max` du jour, dernier niveau (`latest`, `latest_at`), cumuls `charged`/`drained` ; `value` = `latest` (compat.) |
| `garmin_get_vo2max` | VO2max course/vélo, date réelle de la valeur |
| `garmin_get_resting_hr` | FC repos, `measured_on`, `last_sync_at`, `provisoire` (jour en cours, valeur encore recalculée) |
| `garmin_get_sleep` | Détail du sommeil (durée, phases, score) |
| `garmin_get_recent_activities` | Activités récentes normalisées (`course`/`velo`/`nage`/`renfo`) ; vélo : `vitesse_moyenne_kmh`, `vitesse_max_kmh` ; `last_sync` ; `force_refresh=true` relit Garmin sans cache |
| `garmin_get_training_load` | Charge aiguë/chronique détaillée, ratio, statut, cibles ACWR |
| `garmin_get_training_load_balance` | Répartition mensuelle de charge (aérobie faible/élevée/anaérobique) |
| `garmin_get_lactate_threshold` | Seuil lactique course (FC + allure + puissance) et FTP vélo : `cycling.ftp_watts`, `ftp_date`, `ftp_source` et `cycling.status` (`ok` / `no_data` = aucune FTP vélo chez Garmin / `error`). La FTP vient de `latestFunctionalThresholdPower/CYCLING` : `get_lactate_threshold` de garminconnect ne renvoie que la puissance course |
| `garmin_get_intensity_minutes` | Minutes d'intensité modérée/vigoureuse vs objectif hebdo |

### Garmin — récupération (cache 1h)

Lecture seule, valeurs Garmin brutes : aucun score calculé par le serveur, aucun conseil.
Paramètres `date` et `force_refresh` (sauf `garmin_get_recovery_trends`), `measured_on` = jour
réel de la mesure, `provisoire` = jour en cours.

| Tool | Rôle |
|---|---|
| `garmin_get_hrv` | VFC de la nuit (`last_night_avg_ms`), moyenne 7 jours (`weekly_avg_ms`), plage personnelle (`baseline_low_ms` / `baseline_high_ms`), `garmin_status` |
| `garmin_get_training_readiness` | `morning` (score calculé au réveil) et `latest` (dernier score) de l'appareil principal, `latest_other_device` ; `score`, `level`, `factors`, `calculated_at`, `recovery_time_minutes` (**minutes**, à l'heure du calcul) |
| `garmin_get_health_status` | `metrics` : `hrv`, `sleep_heart_rate` (FC moyenne de la nuit, pas la FC de repos), `respiration`, `spo2`, `skin_temp_deviation` ; chacune avec `value`, `usual_low` / `usual_high`, `vs_usual_range` (`below` / `within` / `above`), `garmin_status` |
| `garmin_get_stress` | `average`, `max`, `latest` + `latest_at`, durées en minutes (`rest`, `low`, `medium`, `high`, `activity`, `uncategorized`) ; codes négatifs exclus ; `durations_status` signale une panne sur les seules durées |
| `garmin_get_respiration` | `avg_sleep`, `avg_waking`, `min` / `max` de la journée (nuit comprise) |
| `garmin_get_skin_temperature` | `deviation_c` : écart nocturne à la normale (Garmin ne fournit pas de température absolue) |
| `garmin_get_recovery_trends` | `end_date`, `days` (1 à 90) : `daily` (VFC, FC de repos, durée et score de sommeil) et `averages` 7 / 28 jours avec `valid_days` ; `metrics_in_error` signale une source en panne. 3 appels Garmin pour 28 jours |

Particularités relevées sur un compte réel le 24/12/2026 (bracelet CIRQA + Forerunner 265) :

- **Calibration** : les premières semaines, Garmin ne fournit ni moyenne 7 jours de VFC ni
  plages habituelles (VFC à `NONE` / `ONBOARDING_1`, Health Status à `ONBOARDING` avec des
  bornes à `0.0`, converties en `null`). Les noms des bornes de VFC (`balancedLow`,
  `balancedUpper`, `lowUpper`) viennent du modèle typé de `garminconnect` : **à confirmer sur le
  compte réel** à la fin de la calibration.
- **Préparation** : une entrée par recalcul et par appareil. Une seconde montre synchronisée le
  soir produit aussi un `AFTER_WAKEUP_RESET` : seul l'appareil principal compte, et un réveil
  calculé après 14h n'est pas un score du matin. `hrvWeeklyAverage` y vaut `511` sans moyenne
  réelle (sentinelle) : non exposé.
- **Stress** : le maximum officiel peut dépasser celui de la série (un point toutes les 3 min).
  Un niveau jamais atteint a une durée `null` mais un pourcentage à `0.0` : rendu comme `0`.
- **Endpoints par plage et Health Status** : absents de `garminconnect` 0.3.2 (local) et 0.3.9
  (prod), donc appelés par `connectapi`, commun aux deux. Le sommeil est limité à 28 jours par
  appel (HTTP 400 au-delà), d'où une lecture par tranches.
- **FC de repos avant le port continu du bracelet** : elle vient de jours où la montre n'était
  pas portée la nuit et peut être nettement plus haute ; les moyennes 28 jours qui couvrent un
  changement d'appareil mélangent les deux.

### Garmin — activité individuelle (cache sans expiration)

| Tool | Rôle |
|---|---|
| `garmin_analyse_activity` | **Course et vélo.** **Vélo avec puissance** (capteur, home trainer, sortie MyWhoosh importée) : `ftp_w` et `puissance_cible_w` optionnels (FTP jamais devinée), puissance moyenne / NP / VI / IF / TSS dans `vue_ensemble`, `zones_puissance` (Z1 ≤ 55 % … Z7 > 150 % FTP), `meilleurs_efforts_w` (1/5/10/20 min), blocs détectés sur la puissance avec % FTP et verdict, `derive_cardiaque` en Pw:FC (+ `derive_cardiaque_raison`), FC absente signalée (`fc_disponible`, `message_fc`) ; sans puissance, sortie vélo inchangée. Champ `sport` déduit du type Garmin. Vélo (sans puissance ni cadence) : vitesses en km/h, distance officielle Garmin (+ `distance_integree_km`), découplage FC/vitesse à travers les pauses ≤ `pause_merge_s` (défaut 120 s), blocs en km/h et `vitesse_cible_kmh`. `type_applique` décrit l'effet réel de `type`, `fc_seuil_utilisee` la FC seuil reçue (FC seuil vélo à passer pour le vélo). **Analyse chiffrée côté serveur** (logique de `analyse_series.py`) : vue d'ensemble (temps en mouvement vs écoulé, pauses, distance), zones FC Friel, blocs d'effort (allure brute et corrigée de la pente, écart à la cible), récupérations (variation de FC signée, « −12 bpm »), `elapsed_s` / `moving_s` / `pauses`, découplage cardiaque sur effort continu ≥ 40 min. Paramètres `fc_seuil`, `allure_cible`, `type` (`auto`/`fractionne`/`seuil`/`endurance`). JSON de quelques centaines de tokens |
| `garmin_get_activity_feedback` | Auto-évaluation saisie sur la montre en fin d'activité : `sensations` (Très faible → Très fort) et `effort_percu_sur_10` (RPE) avec son libellé ; `no_data` si rien n'a été saisi (cache 1h, `no_data` jamais mis en cache) |
| `garmin_get_activity_weather` | Météo d'une activité : °C, vent en km/h, distance station ↔ départ (`station_far` au-delà de 15 km) |
| `garmin_get_activity_details` | Séries FC / allure / dénivelé / distance alignées sur le temps, `elapsed_s`, `moving_s`, `pauses`, `sport` ; vélo : série `speed_kmh` (l'allure min/km n'y a pas de sens). `resolution_s` optionnel (ex. 5 = 1 point / 5 s, médiane) ; `power_w` et `cadence_rpm` quand l'activité en contient (jamais de série de 0) |
| `garmin_analyse_swim` | **Analyse de natation côté serveur, à utiliser à la place de la lecture manuelle des longueurs** : `overview` (temps nagé vs écoulé, repos, allure sur le temps nagé), `blocks` (allure, 1re/2e moitié, dérive, FC informative, SWOLF, repos), `suspect_lengths` (écart à la médiane du bloc > max(3 × 1,4826 × MAD, 30 %)), `css` (test de vitesse critique 400 m + 200 m détecté automatiquement ou `css_blocks` imposés, sensibilité, contrôle, écart à `target_css_min_per_100m`). Agrégats uniquement |
| `garmin_get_swim_splits` | Longueurs de piscine (allure/FC/SWOLF) + `blocks` délimités par les repos (rôle échauffement / série / retour au calme, repos avant/après) + `totaux` (nage hors repos, repos) ; longueurs aberrantes marquées `suspect: true` (conservées) |

### Garmin — séances structurées (écriture)

| Tool | Rôle |
|---|---|
| `garmin_push_workout` | Construit et programme une séance structurée (course/vélo/natation en piscine) sur la montre. Natation (`discipline: "nage"`) : longueur de bassin, nage, matériel, éducatifs, intensité, allure min/100m, repos fixe ou au bouton Lap. `dry_run=True` par défaut — ne fait jamais d'appel d'écriture réel sans `dry_run=False` explicite. Anti-doublon + retry à la programmation |
| `garmin_list_workouts` | Liste les séances programmées sur le calendrier (créées via `garmin_push_workout`), avec `workout_id`/`name`/`date`/`discipline`. Filtres `start_date`/`end_date` optionnels (sans filtre : fenêtre J-30/J+60) |
| `garmin_delete_workout` | Supprime un workout (nettoyage, ex. séance de test) — supprime le *template*, pas seulement son occurrence de calendrier (cf. "Écarts volontaires" ci-dessous) |

### Garmin — parcours (écriture)

| Tool | Rôle |
|---|---|
| `garmin_push_course` | Crée un parcours privé à partir d'une `polyline` encodée (compact, à préférer ; `elevations_m` facultatif, `polyline_precision` 5 ou 6) ou d'un `gpx` texte. `sport` : `road_biking` par défaut. `dry_run=True` par défaut : distance, dénivelé, points, départ et arrivée, sans aucun appel à Garmin. `dry_run=False` : crée, relit (`verified`), renvoie `course_id` et `url`. Même nom et même distance à 1 % près : `already_present` |
| `garmin_list_courses` | Liste les parcours du compte : `course_id`, nom, sport, distance, dénivelé, confidentialité, lien |
| `garmin_delete_course` | Supprime **définitivement** un seul parcours. `dry_run=True` par défaut : montre le parcours visé |
| `garmin_send_course_to_device` | Met un parcours en file d'attente pour l'Edge 840, trouvé dans les appareils du compte (`device_id` s'il y en a plusieurs). `dry_run=True` par défaut. `queued` = mis en attente par Garmin ; `received` vaut toujours `null`, la réception n'est pas vérifiable |

- **Sans mise à jour de `garminconnect`** : les méthodes parcours n'y existent que depuis la
  0.3.19 (Python 3.12 minimum). `GarminClient` appelle directement les mêmes endpoints.
- **Création en deux requêtes** : `/course-service/course/import` analyse le GPX sans rien
  enregistrer, `/course-service/course` enregistre. Garmin refuse les champs à `null`.
- **Envoi vers l'appareil** : même endpoint que `push_workout_to_device`, avec les champs
  « parcours » relevés dans trois clients publics (`PatrykPodworski/garmin-cli`,
  `bpauli/gccli`, `harrybrwn/go-garmin`). Non documenté par Garmin.
- **Validé sur le compte réel (26/12/2026)** : liste, création, relecture, suppression,
  `already_present`, `already_queued`, mise en file d'attente, puis parcours vu sur l'Edge 840
  par l'utilisateur. **Pas encore validé** : lien `url`.
- **Garmin rééchantillonne les points et remplace les altitudes par les siennes** (100 → 110 m
  envoyés, 82 → 95 m relus) : `elevations_m` ne sert qu'au dénivelé estimé avant création.
- **`already_queued` ne protège que tant que le parcours est dans la file** : une fois sorti,
  un nouvel envoi repart.
- Création, suppression et envoi ne sont jamais rejoués automatiquement (risque de doublon).

### MyWhoosh — home trainer vers Garmin (écriture)

MyWhoosh n'a pas de synchro Garmin Connect officielle (Garmin n'accepte plus de nouvelles
intégrations tierces). Ces tools téléchargent le FIT de la sortie via l'API interne de l'app
MyWhoosh et l'importent dans Garmin, en le présentant comme enregistré par un **Edge 840**
(fabricant/produit de l'appareil créateur réécrits, home trainer et capteurs intacts) pour que
Garmin le compte dans la charge et le statut d'entraînement.

| Tool | Rôle |
|---|---|
| `mywhoosh_sync` | Importe les `count` dernières sorties MyWhoosh (1 à 10). Une sortie déjà couverte par une activité Garmin qui la **chevauche dans le temps** (± 5 min, sans tenir compte du nom) est sautée : `deja_present`, sauf `force=true`. `dry_run=true` ne fait que lister. Statut par sortie : `importe` (+ `activity_id`), `deja_present`, `a_importer`, `erreur` |
| `mywhoosh_merge_hr` | **Séance enregistrée en double** (« Vélo d'intérieur » sur la montre + MyWhoosh) : injecte la FC de l'activité montre `garmin_activity_id` dans le FIT MyWhoosh qui la chevauche (FC par seconde à ± 5 s, FC moy/max des tours et de la session ; les 0 bpm écrits par MyWhoosh sans capteur deviennent « pas de valeur »), puis importe une seule activité avec puissance **et** FC. Le ressenti de l'activité montre (sensations, effort perçu) est lu avant toute suppression (`ressenti_original`) et recopié sur l'activité fusionnée si Garmin le garde (`copie_ressenti`). `delete_original=true` supprime ensuite **définitivement** l'activité montre — sinon la séance compte deux fois dans la charge ; à ne passer qu'après accord explicite |

| `mywhoosh_get_ftp` | FTP vélo **recalculée** depuis le dernier Ramp Test MyWhoosh (parmi les `scan` dernières sorties) : 75 % de la meilleure minute de puissance du FIT ; `activity_id` Garmin du test, `puissance_moyenne_test_w`, `duree_test_s`. Estimation à quelques watts près de la valeur de l'app (208 W calculés pour 206 W affichés le 18/11/2026) ; ne voit pas une FTP modifiée à la main dans l'app. `no_data` sans Ramp Test récent |
| `mywhoosh_push_workout` | Crée une séance vélo dans le dossier **« MyWorkout »** de l'app MyWhoosh (même appel que le bouton d'export du Workout Builder, `coaching.mywhoosh.com`, même jeton que l'app). Blocs `warmup`/`cooldown`/`ramp` (`start_pct`→`end_pct`), `steady` (`power_pct`), `intervals` (`repeat`, `on_s`/`on_pct`, `off_s`/`off_pct`), `free` ; `cadence`, `off_cadence`, `message`/`messages` optionnels. Intensités en **% de FTP** (la séance suit la FTP réglée dans MyWhoosh), IF et TSS estimés. `dry_run=True` par défaut ; une séance du même nom déjà présente n'est pas recréée (`already_present`). Chaque séance occupe un **slot** (crédit du Workout Builder) : sans slot libre, `error_type` `no_credit` avec la cause, les séances existantes et les solutions ; `liberer_credit=true` supprime d'abord la plus ancienne séance créée par le coach ; `credits_restants` |
| `mywhoosh_cleanup_workouts` | Supprime les séances **déjà réalisées** (une sortie MyWhoosh porte leur nom — titre « MyWhoosh - <nom> », accents supprimés par MyWhoosh ; `CompletedCount` reste à 0) créées par le coach et non utilisées par un plan, pour rendre leurs slots. `inclure_non_realisees=true` y ajoute les séances pas encore faites, `inclure_manuelles=true` celles créées à la main (les deux = vider le dossier) ; une séance utilisée par un plan est toujours gardée. Suppression **définitive** : `dry_run=True` par défaut, à relancer avec `dry_run=false` après accord explicite. Lancé automatiquement chaque dimanche à 21h sur la VM, sans ces options |

Usage recommandé : lancer « Vélo d'intérieur » sur la montre en même temps que MyWhoosh, puis
`mywhoosh_merge_hr`. Sans la montre, `mywhoosh_sync` (pas de FC : Garmin ne calcule alors ni
charge ni effet d'entraînement).

### Opérationnel (plan de semaine, séances, feedback)

| Tool | Rôle |
|---|---|
| `get_week_plan` / `set_week_plan` | Lecture/écriture du plan de la semaine (vue calculée sur `sessions`) |
| `get_sessions` / `set_sessions` | Lecture/remplacement intégral des séances d'un jour |
| `add_session` | Ajoute une séance sans toucher aux autres séances du jour |
| `delete_session` | Supprime une séance par id |
| `log_activity_feedback` | Enregistre un feedback (`smiley` + `note` 0-10) |

## Écarts volontaires par rapport à la spec initiale

Plusieurs tools s'écartent du schéma initialement envisagé, validés en conditions réelles :

- **`garmin_get_training_status`** (seul changement non rétrocompatible des corrections
  d'octobre 2026) : le libellé Garmin (ex. `PRODUCTIVE_1`) est désormais sous
  `training_status` ; `status` porte l'état de la donnée (`ok`/`no_data`/`error`), commun à
  tous les tools. Les métriques absentes valent `null` au lieu de `0`.
- **`garmin_sync`** : `synced_at` est en **Europe/Paris**, pas en UTC — cohérent avec la
  contrainte générale de fuseau horaire (cf. [Fuseau horaire](#fuseau-horaire)).
- **`garmin_get_recent_activities`** : chaque activité expose des champs supplémentaires.
  - **`activity_id`** (`null` si absent du payload Garmin) — ajouté après coup : sans ce
    champ, impossible d'enchaîner vers `garmin_get_activity_weather`/
    `garmin_get_activity_details` (qui exigent un `activity_id`) sans que l'utilisateur aille
    le chercher manuellement dans l'URL d'une activité sur connect.garmin.com. Trouvé en
    testant les nouveaux tools en conditions réelles.
  - Général : `garmin_type` (type brut Garmin, ex. `trail_running` vs `running`),
    `effet_entrainement` (`trainingEffectLabel`, ex. `TEMPO`, `LACTATE_THRESHOLD`,
    `AEROBIC_BASE`, `RECOVERY`), `effet_aerobie`/`effet_aerobie_message` et
    `effet_anaerobie`/`effet_anaerobie_message` (scores 0-5 Garmin + message qualitatif).
    `null` si absent.
  - Course (`type == "course"`) : `denivele_m`, `allure_moyenne_min_km`,
    `allure_rapide_min_km` (dérivée de `maxSpeed` ; pas d'allure "la plus lente" exposée par
    Garmin au niveau résumé). `null` pour les autres disciplines.
  - Nage (`type == "nage"`) : `piscine_longueur_m`, `nb_longueurs`, `swolf_moyen`,
    `cadence_moyenne_brasses_min`, `brasses_moyenne_longueur`, `brasses_total`,
    `meilleur_100m_sec`, `allure_moyenne_min_100m` (convention natation en min/100m). `null`
    pour les autres disciplines.
- **`log_activity_feedback`** : `ressenti: str` devient `smiley: str` (emoji, non vide) et
  `note` un entier obligatoire 0-10 (converti en texte pour la colonne SQLite existante).
- **`garmin_get_training_load`** : ajout de `cible_charge_chronique_min`/
  `cible_charge_chronique_max` et `acwr_pourcentage`/`acwr_statut` (calculés par Garmin
  lui-même, distincts de `load_status` calculé par ce serveur). `null` si absent.
- **`garmin_get_lactate_threshold`** : forme réelle corrigée après validation contre un vrai
  compte.
  - `speed_and_heart_rate.speed` est à une échelle 10x inférieure au m/s standard (brut
    `0.369` → ×10 → `3.69 m/s` → `4:31/km`).
  - `power` ne concerne qu'un seul sport à la fois (`RUNNING` ou `CYCLING`, jamais les deux) —
    routé vers `running` ou `cycling` selon le champ `sport`.
  - `running.power_watts`/`running.power_watts_per_kg` ajoutés (`functionalThresholdPower` et
    `powerToWeight` quand `sport == "RUNNING"`).
- **`garmin_get_training_load_balance`** : répartition mensuelle de charge ("Training Load
  Focus" Garmin), basé sur `mostRecentTrainingLoadBalance` — donnée nichée dans la même réponse
  que `get_training_status`.
- **Repli sur les derniers jours avec données** pour `garmin_get_training_status`,
  `garmin_get_training_load`, `garmin_get_training_load_balance` et `garmin_get_vo2max` :
  Garmin ne recalcule ces métriques qu'après une activité synchronisée, donc "aujourd'hui" est
  souvent vide. Ces tools remontent jusqu'à 7 jours en arrière et renvoient la **date réelle des
  données** (champ `date`) plutôt que de mélanger silencieusement une donnée ancienne avec la
  date du jour.
- **`garmin_get_activity_weather`** : `temp`/`apparentTemp`/`dewPoint` sont exposés par
  `garminconnect` en **°F**, pas en °C — repéré car `66` pour une soirée d'août pluvieuse à
  Paris serait absurde en Celsius mais cohérent en Fahrenheit (`18.9°C`). Convertis en Celsius
  (`temp_celsius`, `apparent_temp_celsius`, `dew_point_celsius`). `windSpeed`/`windGust`
  sont en revanche déjà en **km/h** (confirmé contre l'app Garmin Connect) : exposés tels quels
  dans `wind_speed_kmh`/`wind_gust_kmh` (`wind_speed_raw`/`wind_gust_raw` conservés pour
  compatibilité).
- **`garmin_get_activity_details`** : confirme le couple `metricDescriptors`/
  `activityDetailMetrics`, avec un piège non anticipé — **l'ordre de la liste
  `metricDescriptors` ne correspond pas à l'ordre réel des valeurs dans le tableau `metrics` de
  chaque point** ; seul le champ `metricsIndex` de chaque descripteur fait foi (ex.
  `directRunCadence` est listé en premier mais son `metricsIndex` réel est `4`). Le parsing
  construit une table `clé -> metricsIndex` avant d'indexer. `directSpeed` (vitesse brute) est
  absent sur l'activité utilisée pour valider ce parsing — repli sur `directGradeAdjustedSpeed`
  (vitesse ajustée au dénivelé), à surveiller si `directSpeed` s'avère présent sur d'autres
  types d'activité.
- **`garmin_push_workout`** : validé en écriture réelle (`dry_run=False`) — `upload_workout` et
  `schedule_workout` ont fonctionné du premier coup, `delete_workout` a bien nettoyé la séance
  de test ensuite. La forme réelle de `get_scheduled_workouts` est `{"calendarItems": [...]}`,
  chaque item ayant un champ `title` (pas `workoutName`) et `date`.
  - **Piège confirmé** : `calendarItems` mélange les activités déjà réalisées
    (`itemType: "activity"`) et les séances programmées — sans filtrage, une activité passée
    portant par coïncidence le même nom/date qu'une séance à programmer serait prise à tort
    pour un doublon. `_find_duplicate_scheduled_workout` (`src/tools/garmin_tools.py`) ignore
    désormais les entrées `itemType == "activity"`. Point non exercé : le vrai chemin "doublon
    détecté" n'a pas été déclenché en conditions réelles — son comportement exact reste une
    hypothèse raisonnable plutôt qu'une certitude.
  - Hypothèse non tranchée : la numérotation `stepOrder` (`src/workout_builder.py`) est
    **séquentielle globale** sur tout le workout, y compris à l'intérieur d'un bloc répété (pas
    de redémarrage à 1 par groupe). Le vrai push a été accepté par Garmin avec ce choix, mais
    rien ne garantit que ce soit la convention exacte attendue plutôt qu'une simple tolérance
    de l'API à l'upload.
  - **Piège trouvé au déploiement** : `garminconnect.workout.TargetType` a renommé ses
    attributs entre 0.3.2 (poste local, Python 3.10) et 0.3.9 (VM prod, Python 3.12+) —
    `POWER`→`POWER_ZONE`, `HEART_RATE`→`HEART_RATE_ZONE`, `SPEED`→`SPEED_ZONE` — un changement
    cassant dans une simple mise à jour de patch. Les identifiants numériques sous-jacents
    (`workoutTargetTypeId`), eux, sont stables entre les deux versions (ce sont ceux du
    protocole Garmin, pas un choix de `garminconnect`). `src/workout_builder.py` n'importe donc
    plus `TargetType` et utilise directement ces entiers. Détails de l'incident et procédure
    pour l'éviter à l'avenir : cf. [Mise à jour en production](#mise-à-jour-en-production).
  - **Bug trouvé en usage réel** : le bloc de fractionné (`blocks`) était silencieusement
    ignoré si la clé fournie ne s'appelait pas exactement `blocks` — `intervals`, `repeats`,
    `repeat`, `steps` (racine), `main`... disparaissaient sans la moindre erreur, laissant un
    payload à 2 steps (warmup + cooldown) au lieu de 3. Cause : `structure.get("blocks", [])`
    avec un défaut silencieux, sans validation des clés inconnues. `build_workout` refuse
    désormais toute clé racine hors de `{"discipline", "warmup", "blocks", "cooldown"}` avec
    une erreur explicite listant les clés attendues. Root cause plus profonde : le tool
    `garmin_push_workout` n'exposait aucun schéma pour `structure` (`dict[str, Any]` opaque),
    obligeant à deviner à l'aveugle — corrigé en documentant le schéma complet dans le
    docstring du tool (visible par le modèle appelant avant même d'essayer).
  - **Limite corrigée dans la foulée** : les steps `interval`/`recovery` d'un bloc ne
    supportaient que `duration_sec` (bornage en temps), pas `distance_m` — un fractionné du
    type "8x400m" n'était donc pas exprimable du tout, même avec la bonne clé `blocks`.
    `garminconnect.workout` n'a pas de `create_distance_interval_step` dans la version locale
    (0.3.2) ; construction manuelle de l'`ExecutableStep` plutôt que d'utiliser ce helper.
    `warmup`/`cooldown` restent bornés en temps uniquement (les helpers correspondants ne
    supportent que ça).
    - **Bug confirmé sur un vrai compte** : le `conditionTypeId` distance utilisé initialement
      (`1`, recopié de `garminconnect.workout.ConditionType.DISTANCE`) n'est **pas** stable
      côté protocole Garmin réel malgré la remarque ci-dessus sur `workoutTargetTypeId` — `1`
      y désigne `lap.button` (fin manuelle) ; un step de distance envoyé avec cet id s'affichait
      comme "Appui sur touche Lap" sur l'app/montre. Valeur correcte : `3`. `TargetType`
      (bullet précédent) et `ConditionType` de `garminconnect` ne sont donc pas dignes de
      confiance de la même façon — seul le premier a été vérifié stable, pas le second.
    - **Fonctionnalité manquante confirmée après-coup** : la cible d'allure (`target.type ==
      "pace_min_per_km"`) utilisait `workoutTargetTypeId=5`/`"speed.zone"`, qui affiche le
      résultat en km/h sur l'app/montre. La valeur attendue pour un affichage en min/km est
      `6`/`"pace.zone"` — absente de `garminconnect.workout.TargetType` (qui n'a que
      `OPEN=6`), confirmée par recoupement externe plutôt que par la lib. Les bornes m/s et le
      sens de l'inversion low/high restent identiques, seul le type de cible change.
- **`garmin_delete_workout`** : wrapper fin de `GarminClient.delete_workout`, ajouté pour le
  nettoyage de séances de test. Validé en conditions réelles (suppression confirmée via une
  relecture de `get_scheduled_workouts`). Supprime le *workout* (le template/la définition,
  identifié par `workoutId`) — pas une occurrence de calendrier isolée (son propre id, exposé
  par `garmin_list_workouts` comme `id` côté API mais jamais renvoyé par ce tool). Supprimer le
  template retire aussi son occurrence programmée ; `garminconnect` expose séparément
  `unschedule_workout` pour retirer une occurrence sans toucher au template, non wrappé ici
  faute de besoin identifié.
- **`garmin_list_workouts`** (ajouté après-coup) : construit sur `get_scheduled_workouts`
  (même endpoint que l'anti-doublon de `garmin_push_workout`), pas sur `get_workouts`
  (bibliothèque d'exercices générale, hors sujet ici). `calendarItems` contient en réalité
  plusieurs `itemType` au-delà de `"activity"`/`"workout"` déjà connus : `"event"` (échéance/
  course objectif, ex. "Odyssea") et `"nap"` (repère de calendrier sans rapport) ont été
  observés sur un vrai compte — filtrage en liste blanche (`itemType == "workout"` uniquement)
  plutôt qu'en liste noire, appliqué aussi rétroactivement à `_find_duplicate_scheduled_workout`
  (même risque latent, jamais déclenché en pratique). `sportTypeKey` sur ces entrées
  (`"running"`/`"cycling"`, confirmé) reprend exactement les clés que `build_workout` écrit
  lui-même — mappé vers `course`/`velo` avec repli sur la valeur brute si clé inconnue (nage,
  renfo : jamais poussés via `garmin_push_workout` à ce jour, non vérifiés).
- **`garmin_get_swim_splits`** (ajouté après-coup, hors des tools ci-dessus) : `pace_min_per_km`
  de `garmin_get_activity_details` est toujours `null` sur une activité de piscine
  (`lap_swimming`) — normal, ce endpoint s'appuie sur le flux GPS/vitesse continue, absent en
  piscine (Garmin calcule l'allure natation par longueur, pas en continu). Validé contre un
  vrai compte :
  - Deux méthodes `garminconnect` candidates testées : `get_activity_typed_splits` renvoie une
    liste vide pour la nage (`"splits": []`) — c'est **`get_activity_splits`** qui contient les
    données par longueur (`lapDTOs[].lengthDTOs[]`).
  - `lengthIndex` est déjà **global sur toute l'activité** (pas remis à 1 à chaque lap/groupe de
    longueurs) — réutilisé tel quel comme `length_idx`. Vérifié sur une activité de 72
    longueurs réparties sur 4 laps (index 1-21, 22-40, 41-60, 61-72).
  - Somme des `distance_m` de toutes les longueurs = distance totale de l'activité à l'exacte
    (1800.0 m testés) — cohérence confirmée.
  - `start_s` (secondes écoulées depuis le début de l'activité) dérivé de `startTimeGMT` de
    chaque longueur par différence avec la première ; strictement croissant sur l'activité de
    test, y compris à travers les pauses entre laps.
  - `pace_min_per_100m` est en **minutes décimales** (ex. `1.74` = 1,74 min, pas "1 min 74"),
    convention déjà utilisée ailleurs dans le code (`allure_moyenne_min_km`) mais peu lisible
    telle quelle pour un affichage. Ajout de `pace_min_sec_per_100m` (`_format_pace_mm_ss`,
    ex. `"1:44"`) en complément — le champ décimal reste disponible pour tout calcul/tri.
  - **Non vérifié** : le comportement pour une activité en eau libre
    (`open_water_swimming`, pas de mur pour marquer les longueurs) — aucune activité de ce
    type disponible au moment de l'implémentation. Le code retourne une liste vide plutôt
    qu'une exception dès que `lapDTOs`/`lengthDTOs` est absent ou vide, ce qui devrait couvrir
    ce cas, mais reste une hypothèse à confirmer contre une vraie activité eau libre.

## Limites connues

Les endpoints Garmin Connect utilisés pour la charge d'entraînement détaillée, le seuil
lactique, les minutes d'intensité, la météo et les détails d'activité reposent sur l'API privée
non documentée de Garmin Connect. Le parsing dans `src/garmin_client.py` est basé sur la
structure connue de cette API à la date d'écriture, mais Garmin peut la faire évoluer sans
préavis. Après un `garmin_sync` en conditions réelles, il est recommandé d'inspecter le contenu
de `garmin_cache` (table SQLite) pour confirmer que les champs sont bien peuplés, et d'ajuster le
parsing si nécessaire.

**MyWhoosh** n'a pas d'API publique : `src/mywhoosh_client.py` reprend les trois appels de
l'app mobile (login, liste des sorties, lien de téléchargement du FIT), relevés dans le projet
communautaire `marcelorodrigo/mywhoosh-to-garmin`. Ils peuvent changer sans préavis et les
conditions d'utilisation de MyWhoosh n'autorisent probablement pas cet usage. Points connus :

- **Validation d'appareil** : MyWhoosh exige de valider chaque nouvel appareil (réponse
  `LoginType` 6, « Device trust verification required »), par un lien reçu par e-mail.
  L'identifiant d'appareil est donc stable, stocké dans `data/mywhoosh_device_id` (créé au
  premier appel, ignoré par git) ; le tool renvoie une erreur `auth` explicite avec cet
  identifiant tant que le lien n'est pas validé. Chaque machine (poste local, VM) a son propre
  fichier, donc sa propre validation ; supprimer le fichier en redemande une.
- **Import différé** : Garmin ne renvoie souvent pas encore l'id de l'activité importée ; il
  est retrouvé par chevauchement horaire (jusqu'à 4 essais espacés de 3 s), sinon `null`.
- **Doublon exact** : Garmin répond HTTP 409 à un fichier déjà importé, remonté en
  `deja_present`.
- **FTP** : aucun appel accessible avec le jeton de l'app ne renvoie la FTP réglée dans
  MyWhoosh (vérifié le 18/11/2026 : réponse de connexion, liste et FIT des sorties, API du
  Workout Builder). Le tableau de bord web l'affiche, mais sa connexion est protégée par
  reCAPTCHA : pas de lecture automatique. `mywhoosh_get_ftp` la recalcule depuis le dernier
  Ramp Test à la place. Côté Garmin, ni garminconnect 0.3.2 ni 0.3.9
  n'exposent d'écriture de FTP : elle se saisit dans Garmin Connect.
- **Crédits du Workout Builder** : chaque séance perso occupe un « credit slot » (`CurrentCredits`
  de `coaching.mywhoosh.com/api/v2/client/my-credits`) ; supprimer une séance
  (`DELETE …/client/custom-workout-upload/{sport}/{id}`) rend son slot. La suppression est
  asynchrone (« Custom workout is being deleted. ») et des DELETE rapprochés sont perdus : le
  client attend que la séance ait disparu de la liste avant de passer à la suivante. Sans slot libre,
  MyWhoosh répond « You don't have enough credit! » (constaté le 12/12/2026). Des slots
  supplémentaires s'achètent via l'abonnement du Workout Builder.
- **Une session à la fois** : le 12/12/2026, une connexion depuis un autre appareil a été
  refusée (« You are already logged in from another device ») pendant que la VM avait la
  sienne. Le script du dimanche utilise donc le même identifiant d'appareil que le serveur.
- **Séances (`mywhoosh_push_workout`)** : format JSON et appel relevés dans le code du Workout
  Builder (`workout.mywhoosh.com`, export JSON et bouton d'enregistrement) le 18/11/2026 ;
  puissance en fraction de FTP (0.75 = 75 %), répétitions aplaties en étapes partageant un
  `IntervalId`. Suppression d'une séance non exposée : à faire dans l'app ou sur
  workout.mywhoosh.com.

## Déploiement production

Le serveur tourne en systemd sur une VM Oracle Cloud, derrière Caddy (reverse proxy HTTPS).
`deploy/coach-mcp.service` et `deploy/Caddyfile.example` sont des **templates** — les chemins
réels sur la VM actuelle diffèrent (cf. tableau ci-dessous), gardés génériques dans le repo pour
rester réutilisables si l'hébergement change.

### Accès à la VM

- Connexion : `ssh -i ~/.ssh/coach-ia-oracle.key ubuntu@coach-ia.duckdns.org`
  - Utilisateur **`ubuntu`** (pas `coach`, malgré ce que suggère le nom de domaine).
  - Clé privée : `~/.ssh/coach-ia-oracle.key` sur la machine de dev (hors du repo — jamais
    committée, jamais dans le dossier du projet).
  - `sudo` fonctionne sans mot de passe pour `ubuntu`.
- **Si la connexion SSH time-out** (port 22 injoignable) : la Security List Oracle Cloud
  n'autorise le port 22 entrant que depuis une IP explicitement whitelistée, qui devient
  périmée si l'IP publique change. À corriger dans la console OCI :
  `cloud.oracle.com` → **Networking** → **Virtual Cloud Networks** → `coach-mcp-vcn` →
  **Security Lists** → **Default Security List for coach-mcp-vcn** → **Ingress Rules** →
  ajouter/mettre à jour la règle TCP port 22 avec l'IP publique actuelle (`/32`). Les ports 80
  et 443 sont ouverts à `0.0.0.0/0` (nécessaire pour Caddy/HTTPS public), seul le 22 est
  restreint par IP.

### Chemins réels sur la VM

| | |
|---|---|
| Repo | `/home/ubuntu/Mon-Coach-IA` |
| venv | `/home/ubuntu/Mon-Coach-IA/venv` (⚠️ pas `.venv` comme en local) |
| Service systemd | `coach-mcp.service` (`sudo systemctl {start,stop,restart,status} coach-mcp`) |
| `.env` réel | `/home/ubuntu/Mon-Coach-IA/.env` |
| Domaine public | `coach-ia.duckdns.org`, HTTPS géré par Caddy |
| Nettoyage MyWhoosh du dimanche | `mywhoosh-cleanup.timer` + `.service` (templates dans `deploy/`, copies adaptées dans `/etc/systemd/system/`) : `scripts/mywhoosh_cleanup.py` chaque dimanche à 21h (Paris), `Persistent=true`. Logs : `journalctl -u mywhoosh-cleanup` |
| Appareil MyWhoosh | `/home/ubuntu/Mon-Coach-IA/data/mywhoosh_device_id` (validé le 18/11/2026) |

`deploy/coach-mcp.service` local reflète ces chemins réels une fois adapté sur la VM — le fichier
qui compte est `/etc/systemd/system/coach-mcp.service` sur la VM elle-même, pas le template du
repo (un `git pull` ne le met pas à jour automatiquement).

Depuis le 17/10/2026, le service de la VM est en **`Restart=always`** (au lieu de
`Restart=on-failure` dans le template) : il redémarre aussi après un arrêt propre inattendu.
Sauvegarde de l'ancienne version : `/etc/systemd/system/coach-mcp.service.bak-20261017`. Le
template du repo n'est volontairement pas modifié : la copie de la VM est adaptée sur place et un
changement côté repo ferait échouer le prochain `git pull`.

## Mise à jour en production

Procédure pour synchroniser la VM avec `main` après ajout, modification ou suppression d'un
tool (ou tout autre changement de code). Écrite pour être suivie de façon autonome.

### Procédure standard

```bash
ssh -i ~/.ssh/coach-ia-oracle.key ubuntu@coach-ia.duckdns.org
cd /home/ubuntu/Mon-Coach-IA

git status                          # vérifier l'absence de modifs locales inattendues avant de pull
git pull origin main

source venv/bin/activate
pip install -e ".[dev]"             # capte tout changement de dépendances (pyproject.toml)

pytest -q                           # NE PAS redémarrer le service si un test échoue — investiguer d'abord

sudo systemctl restart coach-mcp
sudo systemctl status coach-mcp --no-pager
journalctl -u coach-mcp -n 30 --no-pager   # vérifier l'absence d'erreur au démarrage
```

Si `git status` révèle des modifications locales inattendues sur la VM (ex. un fichier de
config adapté sur place comme `deploy/coach-mcp.service`), ne pas les écraser à l'aveugle — les
examiner avant de continuer. Vérifier aussi qu'aucun fichier sensible non prévu ne traîne dans
le dossier (cf. incident `.env.save` : une sauvegarde de `.env` sous un autre nom, non
gitignorée, à un `git add -A` de fuiter sur le repo public — supprimer ce genre de fichier dès
qu'il est repéré).

### Vérification post-déploiement

Tester en conditions réelles contre l'endpoint public plutôt que de se fier aux seuls tests
unitaires — les deux environnements (dev local vs VM prod) peuvent avoir des versions de
dépendances différentes (cf. incident `TargetType` ci-dessous), donc un test qui passe en local
ne garantit pas un comportement identique en prod.

```python
# Client MCP réel (SDK mcp, transport streamable HTTP) :
#   from mcp import ClientSession
#   from mcp.client.streamable_http import streamable_http_client
# URL = f"https://coach-ia.duckdns.org/mcp/{secret}"
#   où `secret` est le MCP_SECRET_PATH RÉEL de la VM — récupéré via SSH
#   (grep '^MCP_SECRET_PATH=' .env | cut -d= -f2 sur la VM), jamais celui du .env local
#   (les deux diffèrent), et jamais affiché en clair dans une conversation.
```

Appeler `list_tools()` pour confirmer que les tools attendus sont exposés (compter, vérifier la
présence des nouveaux/absence des supprimés), puis un appel `dry_run=True` (pour
`garmin_push_workout`) ou en lecture pure (`garmin_get_*`) avant tout test impliquant une
écriture réelle sur le compte Garmin.

### Recharger le catalogue d'outils côté client

Le serveur expose ses outils à l'ouverture de chaque session MCP : après un redéploiement, un
client resté connecté peut continuer à utiliser l'ancien catalogue (outil absent, ancienne
description). Pour le recharger :

- **Claude (claude.ai, app de bureau, Cowork)** : ouvrir une nouvelle conversation ; si
  l'outil manque encore, déconnecter puis reconnecter le connecteur dans
  *Paramètres → Connecteurs*. Les tâches planifiées démarrent une nouvelle session à chaque
  exécution : elles voient le nouveau catalogue dès le run suivant.
- **Claude Code** : relancer la session, ou `/mcp` puis *Reconnect* sur le serveur.
- **Vérifier** : demander la liste des outils et contrôler la présence de
  `garmin_health_check` (et des autres outils ajoutés, cf. `CHANGELOG.md`).

### Piège connu : dérive de version entre environnements

Le poste de dev local (Python 3.10) et la VM de prod (Python 3.12+) peuvent installer des
versions différentes des dépendances : `garminconnect>=0.3.2` autorise aussi bien 0.3.2 en local
(plafonné par la contrainte Python de versions plus récentes de la lib) que 0.3.9 en prod. Un
changement d'API mineur côté lib tierce entre ces versions peut casser silencieusement en prod
sans qu'aucun test local ne le détecte — c'est exactement ce qui s'est produit avec
`garminconnect.workout.TargetType` (renommage d'attributs entre 0.3.2 et 0.3.9, cf. [Écarts
volontaires](#écarts-volontaires-par-rapport-à-la-spec-initiale)).

**Toujours lancer `pytest` sur la VM elle-même après `pip install`, avant de redémarrer le
service** — c'est ce qui a permis de trouver ce bug avant tout impact utilisateur plutôt
qu'après un redémarrage à l'aveugle.

### Ajouter/modifier/supprimer un tool — checklist

1. Implémenter/modifier le tool dans `src/tools/garmin_tools.py` ou `operational_tools.py`
   (et `src/garmin_client.py`/`src/workout_builder.py` si de la logique de parsing/construction
   est impliquée), l'enregistrer (ou le retirer) dans le dict retourné par
   `build_garmin_tools`/`build_operational_tools`.
2. Ajouter/mettre à jour les tests correspondants (`tests/test_garmin_tools.py` ou
   `tests/test_workout_builder.py`), avec mock de `GarminClient` — jamais `garminconnect` en
   direct.
3. `pytest` en local — tout doit passer.
4. Si le tool touche un endpoint Garmin dont la forme réelle n'est pas encore connue, valider
   contre un vrai compte avant de figer le parsing (via un script ponctuel type
   `inspect_new_endpoints.py`, ou en conditions réelles sur le serveur de dev local).
5. Mettre à jour ce README : la table des [tools exposés](#tools-mcp-exposés), et la section
   [Écarts volontaires](#écarts-volontaires-par-rapport-à-la-spec-initiale) si le comportement
   réel diffère de ce qui était supposé.
6. `git add`, commit, push sur `main` (ou via une branche + PR pour un changement plus large).
7. Suivre la [procédure standard](#procédure-standard) ci-dessus pour déployer sur la VM —
   `pytest` sur la VM avant redémarrage, jamais après à l'aveugle.
8. Test de fumée sur l'endpoint public (cf. [Vérification post-déploiement](#vérification-post-déploiement)).
