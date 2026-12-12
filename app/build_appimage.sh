#!/bin/bash
# Construit LiveCap.AppImage (Qt/PySide6 via PyInstaller),
# l'installe dans ~/Applications et ajoute l'entree de menu + icone
# pour pouvoir epingler l'app dans la barre des taches (KDE).
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$APP_DIR/.." && pwd)"
BUILD_DIR="${LIVEAPP_BUILD:-/tmp/opencode/liveapp-build}"
VENV="${LIVEAPP_VENV:-/tmp/opencode/liveapp-venv}"
APPDIMAGETOOL_CACHE="/tmp/opencode/appimagetool-x86_64.AppImage"
APPDIR="$BUILD_DIR/AppDir"
OUTPUT="$PROJECT_DIR/LiveCap.AppImage"

cd "$APP_DIR"
"$VENV/bin/python" make_logo.py

rm -rf "$BUILD_DIR/dist" "$BUILD_DIR/work" "$APPDIR"
mkdir -p "$APPDIR/usr/bin" \
         "$APPDIR/usr/share/icons/hicolor/256x256/apps" \
         "$APPDIR/usr/share/icons/hicolor/512x512/apps"

"$VENV/bin/pyinstaller" --noconfirm --clean --onefile \
    --name LiveCap \
    --distpath "$BUILD_DIR/dist" \
    --workpath "$BUILD_DIR/work" \
    --specpath "$BUILD_DIR" \
    --icon "$APP_DIR/assets/logo-256.png" \
    --add-data "$APP_DIR/assets/logo-256.png:assets" \
    --add-data "$APP_DIR/assets/logo-512.png:assets" \
    --exclude-module PySide6.QtWebEngine \
    --exclude-module PySide6.QtWebEngineCore \
    --exclude-module PySide6.QtPdf \
    --exclude-module PySide6.QtPdfWidgets \
    "$APP_DIR/main.py"

cp "$BUILD_DIR/dist/LiveCap" "$APPDIR/usr/bin/LiveCap"
chmod +x "$APPDIR/usr/bin/LiveCap"

cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
exec "$(dirname "$0")/usr/bin/LiveCap" "$@"
EOF
chmod +x "$APPDIR/AppRun"

cat > "$APPDIR/livecap.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=LiveCap
Exec=LiveCap
Icon=livecap
Categories=AudioVideo;Recorder;
Terminal=false
StartupWMClass=livecap
Comment=Surveille une chaine YouTube et telecharge ses lives en MP3
EOF

cp "$APP_DIR/assets/logo-256.png" "$APPDIR/livecap.png"
ln -sf livecap.png "$APPDIR/.DirIcon"
cp "$APP_DIR/assets/logo-256.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/livecap.png"
cp "$APP_DIR/assets/logo-512.png" "$APPDIR/usr/share/icons/hicolor/512x512/apps/livecap.png"

# --- appimagetool : systeme, ou telecharge puis extrait (sans FUSE) ---
TOOL="${APPIMAGETOOL:-}"
if [ -z "$TOOL" ] && command -v appimagetool >/dev/null 2>&1; then
    TOOL="$(command -v appimagetool)"
fi
if [ -z "$TOOL" ]; then
    if [ ! -x "$APPDIMAGETOOL_CACHE" ]; then
        echo "Telechargement d'appimagetool…"
        curl -fL -o "$APPDIMAGETOOL_CACHE" \
            "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"
        chmod +x "$APPDIMAGETOOL_CACHE"
    fi
    EXTRACT_DIR="/tmp/opencode/appimagetool-extract"
    if [ ! -x "$EXTRACT_DIR/squashfs-root/AppRun" ]; then
        mkdir -p "$EXTRACT_DIR"
        (cd "$EXTRACT_DIR" && "$APPDIMAGETOOL_CACHE" --appimage-extract >/dev/null)
    fi
    TOOL="$EXTRACT_DIR/squashfs-root/AppRun"
fi

ARCH=x86_64 "$TOOL" "$APPDIR" "$OUTPUT"
chmod +x "$OUTPUT"
echo "AppImage cree : $OUTPUT"

# --- installation : ~/Applications + entree de menu + icone (pour l'epinglage) ---
mkdir -p "$HOME/Applications" \
         "$HOME/.local/share/applications" \
         "$HOME/.local/share/icons/hicolor/256x256/apps" \
         "$HOME/.local/share/icons/hicolor/512x512/apps"
cp "$OUTPUT" "$HOME/Applications/LiveCap.AppImage"
chmod +x "$HOME/Applications/LiveCap.AppImage"

cat > "$HOME/.local/share/applications/livecap.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LiveCap
Exec="$HOME/Applications/LiveCap.AppImage"
Icon=livecap
Categories=AudioVideo;Recorder;
Terminal=false
StartupWMClass=livecap
Comment=Surveille une chaîne YouTube et télécharge ses lives en MP3
EOF
cp "$APP_DIR/assets/logo-256.png" "$HOME/.local/share/icons/hicolor/256x256/apps/livecap.png"
cp "$APP_DIR/assets/logo-512.png" "$HOME/.local/share/icons/hicolor/512x512/apps/livecap.png"

command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q "$HOME/.local/share/icons/hicolor" || true
command -v kbuildsycoca6 >/dev/null 2>&1 && kbuildsycoca6 >/dev/null 2>&1 || true

echo "Installe : $HOME/Applications/LiveCap.AppImage"
echo "Entree de menu installee : lancement puis clic droit sur l'icone de la barre des taches → « Épingler »."
