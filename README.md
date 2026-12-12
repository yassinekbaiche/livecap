# LiveCap

<p align="center">
  <img src="app/assets/logo-256.png" alt="LiveCap" width="128">
</p>

Application Linux (KDE) qui surveille une ou plusieurs chaînes YouTube et
télécharge leurs **lives en MP3 ou MP4 dès leur lancement** — au cas où la
rediffusion (VOD) serait supprimée ensuite.

Les téléchargements passent par un conteneur **Distrobox** dédié (`tools`)
avec `yt-dlp` et `ffmpeg`, isolés du système hôte.

## Fonctionnalités

- Surveillance automatique des chaînes (intervalle réglable : 30 s à 10 min),
  démarrage auto au lancement de l'app ou manuel via le bouton REC
- Format MP3 (bitrate réglable : 128 / 192 / 320 kbps / VBR) ou
  MP4 (qualité max de 144p à 1080p)
- Notification bureau quand une chaîne passe en live (pour cliquer REC),
  et quand un téléchargement est terminé
- Pause / reprise sans repartir de zéro, progression détaillée
  (vitesse, durée téléchargée / durée du live, %)
- Miniature du live et avatar de la chaîne, historique des téléchargements
- Réduction dans la zone de notification : la croix réduit l'app dans la
  zone de notification ; le vrai arrêt passe par le menu clic-droit de
  l'icône (arrête alors la surveillance et le conteneur)
- Thème sombre (défaut) / clair, raccourcis clavier (`Espace`, `P`, `Ctrl+O`)

## Prérequis

- Linux avec KDE Plasma (zone de notification), **Podman** et **Distrobox**
- Pour construire l'AppImage : Python 3.14

Créer le conteneur d'outils (une seule fois) :

```bash
distrobox create --name tools \
  --image registry.fedoraproject.org/fedora:latest \
  --additional-packages "yt-dlp ffmpeg" --no-entry --yes
distrobox enter tools -- yt-dlp --version
```

## Construire l'AppImage

```bash
python3.14 -m venv /tmp/livecap-venv
/tmp/livecap-venv/bin/pip install PySide6 PyInstaller Pillow
LIVEAPP_VENV=/tmp/livecap-venv bash app/build_appimage.sh
```

Le script produit `LiveCap.AppImage` à la racine du dépôt, l'installe dans
`~/Applications`, et ajoute l'entrée de menu correspondante (épinglable
dans la barre des tâches). `appimagetool` est téléchargé automatiquement
s'il est absent.

## Utilisation

1. Lancer LiveCap (menu des applications ou `~/Applications/LiveCap.AppImage`)
2. Dans l'onglet **Réglages**, ajouter la ou les chaînes à surveiller
   (`@pseudo`, ID `UC…` ou URL de chaîne)
3. Cliquer **REC** (ou activer le démarrage automatique de la surveillance)
4. Les fichiers arrivent dans le dossier choisi (par défaut
   `~/Téléchargements`), nommés par la date de début du live

Gardez ce dossier du projet à sa place : l'app y trouve `watch_live.py`
(le moteur de surveillance qui tourne dans le conteneur) ainsi que ses
réglages locaux.

## Confidentialité

Aucune chaîne n'est configurée par défaut dans le code : ce sont tes
réglages locaux. `live_settings.json`, `history.jsonl`, `watcher.log`,
les IDs déjà traités, les fichiers téléchargés et l'AppImage elle-même
sont **gitignorés** et ne sont jamais versionnés.

## Structure

- `app/main.py` — interface graphique (PySide6)
- `watch_live.py` — surveillance et téléchargement (tourne dans le conteneur)
- `app/build_appimage.sh` — packaging AppImage + installation menu/icône
- `app/make_logo.py` — génération du logo (Pillow)

## Licence

MIT — voir [LICENSE](LICENSE).
