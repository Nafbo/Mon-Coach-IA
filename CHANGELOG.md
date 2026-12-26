# Changelog

Toutes les évolutions sont **additives** : aucune clé de réponse existante n'est renommée ni
retirée (vérifié par `tests/test_non_regression.py`, schémas figés le 17/10/2026), sauf
l'exception signalée au 17/10/2026 (matin) pour `garmin_get_training_status`.

## 2026-12-26 — Parcours vélo : création et envoi vers l'Edge 840

### Ajouté (additif : aucun tool existant modifié, `garminconnect` inchangé)
- `garmin_push_course` : GPX ou polyline encodée avec altitudes facultatives, `dry_run` par
  défaut, relecture après création, anti-doublon (même nom, même distance à 1 % près).
- `garmin_list_courses`, `garmin_delete_course` (un seul `course_id`, `dry_run` par défaut).
- `garmin_send_course_to_device` : mise en file d'attente pour l'Edge 840, cherché dans les
  appareils du compte. Ne dit jamais « reçu » (`received: null`).

### Vérifié sur le compte réel (26/12/2026)
- Parcours de 55 km créé en privé puis relu (54,97 km, altitudes recalculées par Garmin).
- Envoi accepté par Garmin et présent dans la file d'attente de l'Edge 840, puis sorti de la file ;
  parcours vu sur l'appareil par l'utilisateur.
- `already_present`, `already_queued` et suppression (parcours de test créé puis supprimé).

## 2026-12-24 (soir) — MyWhoosh : suppression des séances non réalisées

### Ajouté (comportement par défaut et nettoyage du dimanche inchangés)
- `mywhoosh_cleanup_workouts` : `inclure_non_realisees` et `inclure_manuelles` (false par
  défaut) ; `realisee` et `creee_par_coach` sur chaque séance supprimée ou à supprimer.

## 2026-12-24 — Données de récupération (VFC, préparation, stress, respiration…)

### Ajouté (additif : aucun champ existant renommé ni retiré)
- `garmin_get_hrv`, `garmin_get_training_readiness`, `garmin_get_health_status`,
  `garmin_get_stress`, `garmin_get_respiration`, `garmin_get_skin_temperature`,
  `garmin_get_recovery_trends`.
- `garmin_get_daily_snapshot` : blocs `hrv`, `training_readiness`, `health_status`, `stress`,
  `respiration`, repris dans `data_availability`, `blocks_in_error` et `blocks_no_data` ;
  `error_type` sur chaque bloc en erreur.
- `garmin_sync` vide le cache du jour des nouveaux tools.
- Une réponse amputée par une panne partielle n'est jamais mise en cache.

### Vérifié sur le compte réel (24/12/2026)
- Chaque tool sur le jour même et la veille ; tendances identiques à `garmin_get_sleep` et
  `garmin_get_resting_hr` sur ces deux dates.
- Non vérifié en réel : moyenne 7 jours de VFC et plages habituelles, pas encore calculées par
  Garmin (bracelet en calibration).

## 2026-12-13 — Crédits MyWhoosh : erreur explicite et nettoyage du dimanche

### Corrigé
- `mywhoosh_push_workout` échouait avec « You don't have enough credit! » : chaque séance
  perso occupe un slot du Workout Builder et le compte n'en avait plus. L'outil lit désormais
  les slots libres avant l'envoi et renvoie `error_type` `no_credit` avec la cause, les
  séances existantes (`seances_existantes`) et les solutions ; `credits_restants` en sortie.

### Ajouté
- `mywhoosh_push_workout(liberer_credit=true)` : supprime d'abord la plus ancienne séance
  créée par le coach (jamais une séance manuelle ni utilisée par un plan).
- `mywhoosh_cleanup_workouts` : supprime les séances déjà réalisées créées par le coach.
  « Réalisée » = une sortie MyWhoosh porte son nom (`CompletedCount` reste à 0 en réalité).
- Suppressions vérifiées : MyWhoosh supprime de façon asynchrone et perd des DELETE trop
  rapprochés (2 sur 5 appliqués) ; le client attend la disparition de chaque séance.

### Vérifié sur le compte réel (13/12/2026)
- 10 slots gratuits, tous occupés. 5 séances réalisées supprimées : 5 slots libres.
- Séance de test de 10 min créée par le nouveau code, relue, puis supprimée.
- `scripts/mywhoosh_cleanup.py` + minuteur systemd `mywhoosh-cleanup.timer` (dimanche 21h).
- `MyWhooshClient` : `get_credits`, `workout_used_by_plans`, `delete_custom_workout`.

## 2026-11-19 — Analyse vélo en puissance (home trainer, MyWhoosh)

### Ajouté (additif : aucun champ existant renommé ni retiré)
- `garmin_get_activity_details` : séries `power_w` et `cadence_rpm` quand l'activité en
  contient (jamais de série de 0), même échantillonnage et même `resolution_s`. Cache des
  séries versionné (`activity_details_v2`) : les entrées mises en cache avant la puissance
  sont relues une fois, toujours sans expiration ensuite.
- `garmin_analyse_activity`, vélo avec puissance : paramètres `ftp_w`, `puissance_cible_w` ;
  `vue_ensemble` + `puissance_moy_w`, `puissance_normalisee_w`, `vi`, `puissance_max_w`,
  `cadence_moy_rpm`, `travail_kj`, `ftp_utilisee_w`, `if`, `tss`, `puissance_moy_pct_ftp`,
  `message_ftp` (sans FTP), `fc_disponible`, `message_fc` (FC absente),
  `vitesse_virtuelle_possible` ; `zones_puissance` (Z1-Z7), `meilleurs_efforts_w`,
  `puissance_disponible`, `derive_cardiaque_raison` ; blocs détectés sur la puissance
  (`type_applique.base_detection`, `puissance_bimodale`, `centre_effort_w`,
  `centre_recup_w`) avec `puissance_moy_w`, `puissance_max_w`, `pct_ftp`, `cadence_moy_rpm`,
  `ecart_cible_w`, `ecart_cible_pct`, `verdict_puissance` ; `derive_cardiaque` en Pw:FC.
- `mywhoosh_get_ftp` : `activity_id`, `puissance_moyenne_test_w`, `duree_test_s`.
- `mywhoosh_merge_hr` : `ressenti_original` (lu avant toute suppression) et
  `copie_ressenti` (écriture sur l'activité fusionnée, vérifiée par relecture).
  Logique de suppression inchangée.

### Vérifié sur le compte réel
- Ramp Test 25124678915 : 138 W moy., NP 177 W (Garmin : 137 / 177), meilleure minute
  277 W ; `mywhoosh_get_ftp` = 208 W, `activity_id` 25124678915.
- Tour de Corse 25124112994 (sans FC) : NP 191 W (Garmin 191), FC absente signalée.
- Trois sorties route sans puissance : sortie strictement identique à la version précédente.
- Non vérifié en réel : la copie du ressenti (aucune activité montre avec ressenti à fusionner).

## 2026-11-18 (nuit) — FTP vélo dans `garmin_get_lactate_threshold`

### Corrigé
- `cycling.ftp_watts` restait toujours `null` : `get_lactate_threshold` de garminconnect
  n'interroge que `powerToWeight?sport=Running` (puissance course). La FTP vélo est
  maintenant lue sur `latestFunctionalThresholdPower/CYCLING` (`get_cycling_ftp`).

### Ajouté (additif, mêmes clés existantes)
- `cycling.ftp_date`, `cycling.ftp_source`, `cycling.status` (`ok` / `no_data` / `error`,
  + `cycling.error` en cas d'échec de ce seul appel), aussi dans
  `garmin_get_daily_snapshot.lactate_threshold`.

- `mywhoosh_get_ftp` : FTP recalculée depuis le dernier Ramp Test MyWhoosh (75 % de la
  meilleure minute du FIT) ; sur le compte réel, 208 W pour 206 W affichés dans l'app.

### Constaté sur le compte réel
- Aucune FTP vélo chez Garmin (endpoint aux champs tous `null`, historique vide sur deux
  ans) : `cycling.status` = `no_data`.
- Pas d'outil d'écriture de FTP (aucun endpoint exposé par garminconnect) ; pas de lecture
  de la FTP MyWhoosh (aucun appel accessible, cf. README « Limites connues »).

## 2026-11-18 (soir) — Séances home trainer vers MyWhoosh (`mywhoosh_push_workout`)

### Ajouté
- `mywhoosh_push_workout` : crée une séance vélo dans « MyWorkout » à partir de blocs en %
  de FTP (échauffement, paliers, intervalles, rampes, retour au calme, roue libre), avec
  cadence et messages ; `dry_run` par défaut, pas de doublon par nom.
- `MyWhooshClient` : `list_custom_workouts`, `upload_custom_workout` (API du Workout
  Builder, même jeton que l'app mobile).

### Vérifié sur le compte réel
- 18/11 : « 21/11 - Reprise cadence » (séance 241 du plan, 69 min, 14 étapes, IF 0,60,
  TSS 41,8) créée et relue dans la liste des séances perso MyWhoosh.

## 2026-11-18 — Import MyWhoosh vers Garmin (`mywhoosh_sync`, `mywhoosh_merge_hr`)

### Ajouté
- `mywhoosh_sync` : importe les dernières sorties MyWhoosh dans Garmin Connect, réécrites
  en Edge 840 ; saute une sortie déjà couverte par une activité Garmin qui la chevauche dans
  le temps (`force`, `dry_run`).
- `mywhoosh_merge_hr` : fusionne une séance enregistrée en double (FC de la montre injectée
  dans le FIT MyWhoosh), suppression de l'activité montre seulement avec
  `delete_original=true`.
- Variables optionnelles `MYWHOOSH_EMAIL` / `MYWHOOSH_PASSWORD` ; identifiant d'appareil
  MyWhoosh stable dans `data/mywhoosh_device_id`.
- `GarminClient` : `get_activities_by_date`, `upload_activity_file`,
  `download_activity_fit`, `delete_activity`. Aucun tool existant modifié.

### Vérifié sur les comptes réels
- 17/11 : sortie « Tour de Corse » importée (16,04 km, NP 191 W ; ni charge ni effet
  d'entraînement, faute de FC).
- 18/11 : Ramp Test fusionné avec l'activité montre (FC sur 1689/1806 s, NP 177 W, charge
  34,4), activité montre supprimée ensuite. Déployé sur la VM, appareil validé, `dry_run`
  OK sur l'endpoint public.

## 2026-11-11 — Séances de natation sur la montre (`garmin_push_workout`)

### Ajouté
- `garmin_push_workout` accepte `"discipline": "nage"` (piscine) avec un schéma propre :
  `pool_length_m` (défaut 25), `warmup`/`cooldown`/`blocks` dont chaque step porte
  `distance_m` (multiple de la longueur du bassin) ou `duration_sec`, `stroke`, `equipment`,
  `drill`, `intensity`, `target` (`pace_min_per_100m` ou `hr_bpm`), `description`. Step
  `"rest"` : repos fixe (`duration_sec`) ou libre jusqu'à l'appui sur Lap. `skip_last_rest`
  par bloc.
- `garmin_list_workouts` : `sportTypeKey` `swimming` mappé vers `nage`.

### Format vérifié sur le compte réel (lecture seule)
- Payload calqué sur une séance natation créée dans Garmin Connect et relue via
  `/workout-service/workout/{id}`, identifiants pris dans `/workout-service/workout/types`.
- Écart avec `garminconnect` 0.3.2 : natation = `sportTypeId` 4 côté API réelle (la lib dit
  3, qui est `other`), donc `SwimmingWorkout` n'est pas utilisé ; intensité = cible
  secondaire `swim.instruction` ; repos = condition `fixed.rest` (8) ou `lap.button` (1).
- Validé en écriture réelle le 11/11/2026 : séance construite par le serveur uploadée
  (sans programmation), relue puis supprimée. Tout est conservé par Garmin : sport 4,
  bassin 25 m, distances, nages, pull-buoy, éducatif + description, intensité
  `swim.instruction`, cible `pace.zone` (bornes en m/s), repos `fixed.rest` et `lap.button`,
  répétitions et `skipLastRestStep`, estimations de distance/durée.
- Non vérifié : l'affichage de la cible d'allure min/100m sur la montre elle-même.

## 2026-10-17 (soir, suite) — Fiabilité du découplage cardiaque vélo

### Ajouté (vélo uniquement ; `derive_cardiaque` de la course inchangé)
- `fiable`, `raisons_fiabilite`, `couverture_pct`, `moities` (vitesse moyenne, D+, altitude
  moyenne et temps en mouvement de chaque moitié), `pause_merge_mode`, `fusion_elargie`.
- Non fiable (lecture « non interprétable », `decouplage_pct` conservé) si : |découplage| >
  10 % ; écart de vitesse moyenne > 15 % entre les moitiés ; D+ d'une moitié > 2 × l'autre
  avec un écart ≥ 50 m ; fenêtre couvrant moins des 2/3 (66,7 %) du temps en mouvement.
- `pause_merge_s` non fourni : mode auto (120 s, puis 300 s et 600 s si la couverture est
  < 2/3 sur une sortie de plus de 60 min). Valeur explicite : appliquée telle quelle.
  `parametres.pause_merge_s` donne la valeur réellement appliquée.

### Sur les sorties réelles
- 20/09 (24435612737) : non fiable (−19,6 %, vitesse 21,8 puis 29,6 km/h), couverture 68,5 %.
- 13/09 (24343455443) : la fenêtre par défaut (0–2721 s) ne couvre que 51,3 % du temps en
  mouvement ; le mode auto élargit à 600 s (pauses de 408 s et 175 s absorbées), couverture
  100 %, −4,5 %, fiable. Seuil de couverture choisi à 2/3 plutôt que 50 % pour qu'une sortie
  ne soit pas jugée sur sa seule moitié.

## 2026-10-17 (soir) — Vélo route sans capteur de puissance

### Ajouté
- `GarminClient.get_activity_summary` : sport (`course` | `velo` | `nage` | ...), distance
  officielle, temps chronométré / en mouvement / écoulé, vitesses moyenne et max (km/h) ;
  mis en cache sans expiration (`activity_summary`). Types vélo reconnus en plus :
  `track_cycling`, `recumbent_cycling`, `bmx`, `e_bike_fitness`, `e_bike_mountain`.
- `garmin_get_recent_activities` (vélo uniquement) : `vitesse_moyenne_kmh` (distance
  officielle / temps chronométré) et `vitesse_max_kmh` (null si absente).
- `garmin_get_activity_details` : `sport` ; vélo : série `speed_kmh`.
- `garmin_analyse_activity` : `sport`, `fc_seuil_utilisee`, `type_applique` ; paramètres
  `pause_merge_s` et `vitesse_cible_kmh`. Vélo : vue d'ensemble en km/h (`vitesse_moy_kmh`,
  `vitesse_max_kmh`, `centre_rapide_kmh`, `centre_lent_kmh`, `bascule_effort_recup_kmh`),
  distance officielle (`distance_officielle_km`, `distance_integree_km`,
  `source_distance: "garmin_officielle"`), blocs en `vitesse_kmh` (+ `ecart_cible_kmh`,
  `verdict`), découplage FC/vitesse à travers les pauses ≤ 120 s (fenêtre `debut_s`,
  `fin_s`, `duree_s`, `duree_mouvement_s`, `pauses_fusionnees`, `methode`). Course :
  `distance_officielle_km` ajouté à côté de l'existant.

### Décisions
- `type` ne règle que la détection des blocs. Sur une sortie régulière, `auto` ne trouve
  aucun bloc et donne donc le même résultat que `endurance` : ce n'était pas un paramètre
  ignoré, mais un effet invisible. Il est désormais explicite (`type_applique`).
- Pas de correction de pente pour le vélo (ni dans les blocs ni dans le découplage) : le
  modèle de coût énergétique utilisé pour la course ne s'applique pas au vélo. Un
  découplage ≤ −5 % est lu « négatif marqué » (relief ou vent différents entre les moitiés).
- Vélo : les champs en min/km de `vue_ensemble` et des blocs ne sont pas renvoyés.
- Écart de distance « 39,42 km contre 40,0 » : il venait d'une copie des séries mise en
  cache avant l'ajout de `sumDistance` ; le vélo utilise désormais la distance officielle.
  Pour la course, aucun champ existant n'est remplacé.

## 2026-10-17 (fin d'après-midi) — Analyse de natation côté serveur

### Ajouté
- **`garmin_analyse_swim(activity_id, css_blocks=None, target_css_min_per_100m=None)`** :
  agrégats uniquement (aucune liste de longueurs). `overview` (distance, longueurs, temps
  nagé, temps écoulé de la 1re longueur au dernier mur, repos, allure sur le temps nagé),
  `blocks` (temps nagé, allure, allures 1re/2e moitié, `drift_pct`, FC moyenne/max à titre
  informatif, SWOLF, repos après), `suspect_lengths` (écart à la médiane du bloc supérieur à
  max(3 × 1,4826 × MAD, 30 % de la médiane), blocs de 4 longueurs et plus), `css` (premier
  400 m puis premier 200 m qui le suit, ou `css_blocks` imposés ; sensibilité au court 5 s
  plus rapide ; `control.short_not_faster` ; écart à la cible sur 100 m et sur 1900 m) ou
  `null` avec `css_null_reason`. Erreurs au format `error: {type, message}`.
- **`garmin_get_swim_splits`** : par bloc, `swim_time_s`, `rest_after_s`,
  `first_half_pace_mmss`, `second_half_pace_mmss` (champs existants conservés).

### Validé sur données réelles
- Test CSS du 17/10 (24752973255) : 400 m en 6:45, 200 m en 3:20, CSS 1:42/100 m,
  sensibilité 1:45, `short_not_faster = true`, aucune longueur suspecte.
- 24748453127 : la règle MAD signale les longueurs 21 (18,0 s) et 22 (36,1 s, sa jumelle :
  virage mal détecté). La longueur 59 (20,3 s) reste sous le seuil de la règle dans son bloc
  (écart 8,45 s pour un seuil de 9,12 s) ; l'ancienne règle de `garmin_get_swim_splits`
  (`suspect`, −20 %/+40 %) continue de la signaler.

## 2026-10-17 (après-midi) — Fiabilisation de l'accès Garmin

### Ajouté
- **`garmin_health_check`** au format complet, quelle que soit l'issue (ne lève jamais) :
  `status`, `error` (`{type, message}` ou `null`), `checked_at`, `last_sync`
  (`at`, `age_minutes`, `source`, `device`), `latest_activity` (`{id, start, type}` ou `null`),
  `data_availability` (`activities` : ok/empty/error ; `sleep`, `body_battery`, `resting_hr` :
  ok/zero/empty/error).
- **Erreurs typées** sur toutes les réponses d'erreur : `error_type` (`auth`, `network`,
  `rate_limit`, `unknown`, `invalid_input`) et `error_detail: {type, message}`.
- **`last_sync`** (dernière synchro de la montre vers Garmin Connect) dans `garmin_sync`,
  `garmin_get_recent_activities` et `garmin_get_daily_snapshot`.
- **`availability`** (ok/zero/empty) sur sommeil, Body Battery et FC de repos ; dans le
  snapshot, `availability` par bloc et récapitulatif `data_availability`.
- **Body Battery** : `min_at`, `max_at`, `at_wake_at`.
- **`garmin_analyse_activity`** : `elapsed_s`, `moving_s`, `pauses` en tête de réponse ;
  `variation_fc_60s_bpm` (signée) et `variation_fc_60s` (« −12 bpm », « +3 bpm ») ; alias
  `pace_min_per_km` / `pace_mmss`.
- **Pauses** : clés `start_s`, `end_s`, `duration_s` (en plus de `debut_s`, `fin_s`, `duree_s`).
- **`garmin_get_swim_splits`** : `role` de chaque bloc (échauffement / série / retour au calme),
  `repos_avant_s`, `pace_min_per_100m` / `pace_mmss`, `pace_mmss` par longueur, `totaux`
  (temps de nage hors repos, temps de repos, total, distance).
- **Météo** : `wind_speed_unit` (« km/h »). **Activités course** : alias `pace_min_per_km` /
  `pace_mmss`.

### Modifié
- Une valeur à 0 pour le sommeil, la Body Battery (tous les points à 0) ou la FC de repos est
  traitée comme une absence de donnée : `status: "no_data"`, valeurs `null`,
  `availability: "zero"` (auparavant, une FC de repos ou une Body Battery à 0 sortait en `ok`).
- Erreurs HTTP 401/403 de garminconnect classées `auth` (et non plus « injoignable »).

### Écart volontaire à la demande
- La demande prévoyait `error.type` / `error.message` dans tous les outils. Or `error` y est
  déjà un booléen (`true`), lu par les clients et par le serveur : le transformer en objet
  aurait été un renommage de type. Le détail est donc dans `error_type` et
  `error_detail: {type, message}` ; seul `garmin_health_check`, qui n'avait pas de clé
  `error`, expose `error: {type, message}`.
- La FC de repos n'a pas d'heure de mesure chez Garmin (valeur journalière, `calendarDate`
  seul) : l'horodatage disponible est `measured_on` + `last_sync_at`.

## 2026-10-17 (matin)

- `garmin_get_activity_feedback` : sensations et effort perçu saisis sur la montre.
- `garmin_analyse_activity`, `garmin_get_daily_snapshot`, `garmin_health_check` (première
  version), `status` ok/no_data/error, `null` au lieu de 0, allures « M:SS », météo en km/h
  avec distance de la station, blocs et longueurs suspectes en natation.
- Seul changement non rétrocompatible : dans `garmin_get_training_status`, le libellé Garmin
  est passé de `status` à `training_status`.
