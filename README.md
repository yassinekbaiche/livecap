# LiveCap

<p align="center">
  <img src="app/assets/logo-256.png" alt="LiveCap" width="128">
</p>

Application pour **Linux (PC, KDE)** et **Android** qui surveille une ou
plusieurs chaînes YouTube et télécharge leurs **lives en MP3 ou MP4 dès
leur lancement** — au cas où la rediffusion (VOD) serait supprimée ensuite.

Sur PC, les téléchargements passent par un conteneur **Distrobox** dédié
(`tools`) avec `yt-dlp` et `ffmpeg`, isolés du système hôte. Sur Android,
un service au premier plan avec wake-lock continue le téléchargement
écran éteint.

## Téléchargements

| Plateforme | Fichier | Lien |
|---|---|---|
| **Android** | `LiveCap.apk` | [Télécharger l'APK](https://github.com/yassinekbaiche/livecap/releases/download/v1.0.17/LiveCap.apk) |
| **Linux (PC)** | `LiveCap.AppImage` | [Télécharger l'AppImage](https://github.com/yassinekbaiche/livecap/releases/download/v1.0.0/LiveCap.AppImage) |

Page de présentation : https://yassinekbaiche.github.io/livecap/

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
- **Android** : même surveillance en arrière-plan (service au premier plan +
  wake-lock, écran éteint compris), avatar de la chaîne et miniature du
  live, historique des fichiers téléchargés
- **Android** : reprise automatique si le flux YouTube/yt-dlp s'interrompt
  alors que le live continue (vérification du direct, reprise au dernier
  fragment sans repartir de zéro), journal persistant avec bouton
  **Partager** (raisons d'arrêt, tailles/durées, tentatives et erreurs
  yt-dlp) pour diagnostiquer un prochain live
- **Android** : après un arrêt/redémarrage de l'app, un live encore en cours
  est repris depuis le fichier partiel au lieu d'être marqué comme terminé
  et ignoré

## Prérequis

**Linux (PC)**
- Linux avec KDE Plasma (zone de notification), **Podman** et **Distrobox**
- Pour construire l'AppImage : Python 3.14

**Android**
- Android 10+ — APK prêt à installer ci-dessus, ou à construire depuis
  `android-app/` (JDK 17 + SDK Android 35 + build-tools 36 + Gradle 9.9.4) :
  - `./gradlew assembleDebug` produit `app-debug.apk` (test local) ;
  - `./gradlew assembleRelease` produit un APK release signé
    (`app-release.apk`), avec `android-app/keystore.properties` non versionné
    (`storeFile`, `storePassword`, `keyAlias`, `keyPassword`). La clé release
    est aussi conservée dans les secrets GitHub du dépôt et le workflow
    « Android release » (`workflow_dispatch`) reconstruit un APK signé sans
    clé locale ;
  - `LIVECAP_BUILD_PYTHON` permet de choisir le Python 3.12 de build Chaquopy
    (même version majeure/mineure que Python embarqué dans l'APK ; `yt-dlp`
    est épinglé dans `app/build.gradle`).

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
dans la barre des tâches). `appimagetool` (release 1.9.1, empreinte
SHA-256 vérifiée) est téléchargé automatiquement s'il est absent.

## Utilisation

**Sur PC**
1. Lancer LiveCap (menu des applications ou `~/Applications/LiveCap.AppImage`)
2. Dans l'onglet **Réglages**, ajouter la ou les chaînes à surveiller
   (`@pseudo`, ID `UC…` ou URL de chaîne)
3. Cliquer **REC** (ou activer le démarrage automatique de la surveillance)
4. Les fichiers arrivent dans le dossier choisi (par défaut
   `~/Téléchargements`), nommés par la date de début du live

**Sur Android**
1. Installer `LiveCap.apk` (autoriser l'installation depuis le navigateur/fichiers si demandé).
   Une seule désinstallation est nécessaire si une ancienne version signée
   avec la clé debug (≤ 1.0.10) est installée : depuis la 1.0.11 l'APK utilise
   une clé release dédiée, et les mises à jour suivantes (1.0.17…) s'installent
   directement par-dessus.
2. Dans l'onglet **Réglages**, ajouter vos chaînes (`@pseudo`, ID `UC…` ou URL)
3. Cliquer **REC** (ou activer le démarrage automatique de la surveillance au lancement)
4. Pour un téléchargement long écran éteint : autoriser **Batterie illimitée**
   pour LiveCap dans les réglages Android du téléphone
5. Les fichiers terminés se retrouvent dans **Téléchargements/LiveCap**,
   et dans l'onglet Téléchargements de l'app

Gardez ce dossier du projet à sa place : l'app y trouve `watch_live.py`
(le moteur de surveillance qui tourne dans le conteneur) ainsi que ses
réglages locaux.

## Confidentialité

Aucune chaîne n'est configurée par défaut dans le code : ce sont tes
réglages locaux. `live_settings.json`, `history.jsonl`, `watcher.log`,
les IDs déjà traités, les fichiers téléchargés et l'AppImage elle-même
sont **gitignorés** et ne sont jamais versionnés.

## Structure

- `app/main.py` — interface graphique PC (PySide6)
- `watch_live.py` — surveillance et téléchargement PC (tourne dans le conteneur)
- `app/build_appimage.sh` — packaging AppImage + installation menu/icône
- `app/make_logo.py` — génération du logo (Pillow)
- `android-app/` — application Android (Kotlin/Compose + yt-dlp embarqué via Chaquopy)

## Licence

MIT — voir [LICENSE](LICENSE).
