"""Nettoyage hebdomadaire du dossier « MyWorkout » de MyWhoosh : supprime les séances déjà
réalisées créées par le coach, pour rendre leurs slots du Workout Builder (sinon
`mywhoosh_push_workout` finit par échouer avec « You don't have enough credit! »).

Lancé chaque dimanche soir par le minuteur systemd `mywhoosh-cleanup.timer` sur la VM
(cf. deploy/ et README « Déploiement production »). Même `.env` et même identifiant
d'appareil MyWhoosh que le serveur.

Usage (racine du repo, venv activé) :
    python scripts/mywhoosh_cleanup.py            # supprime
    python scripts/mywhoosh_cleanup.py --dry-run  # liste seulement
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="lister sans supprimer")
    args = parser.parse_args()

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    from src.mywhoosh_client import MyWhooshClient, load_device_id
    from src.tools.mywhoosh_tools import build_mywhoosh_tools

    email, password = os.environ.get("MYWHOOSH_EMAIL"), os.environ.get("MYWHOOSH_PASSWORD")
    if not email or not password:
        print("MYWHOOSH_EMAIL / MYWHOOSH_PASSWORD absents du .env : rien à faire", file=sys.stderr)
        return 2
    data_dir = (ROOT / os.environ.get("DB_PATH", "./data/coach.db")).resolve().parent
    client = MyWhooshClient(email, password, device_id=load_device_id(data_dir / "mywhoosh_device_id"))
    tool = build_mywhoosh_tools(None, client)["mywhoosh_cleanup_workouts"]  # type: ignore[arg-type]
    result = asyncio.run(tool(dry_run=args.dry_run))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
