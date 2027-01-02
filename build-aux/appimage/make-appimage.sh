#!/bin/sh

set -eu

ARCH=$(uname -m)
export ARCH
export OUTPATH=./dist
export ADD_HOOKS="self-updater.hook"
export UPINFO="gh-releases-zsync|${GITHUB_REPOSITORY%/*}|${GITHUB_REPOSITORY#*/}|latest|*$ARCH.AppImage.zsync"
export ICON=/usr/share/icons/hicolor/scalable/apps/org.tunaos.ExtensionsStore.svg
export DESKTOP=/usr/share/applications/org.tunaos.ExtensionsStore.desktop
export STARTUPWMCLASS=org.tunaos.ExtensionsStore
export DEPLOY_PYTHON=1
export DEPLOY_GTK=1
export GTK_DIR=gtk-4.0
export DEPLOY_GDK=1

# Deploy dependencies
quick-sharun \
	/usr/bin/gnome-extensions-store \
	/usr/share/gnome-extensions-store \
	/usr/lib/libadwaita-1.so* \
	/usr/bin/glib-compile-schemas \
	/usr/bin/git \
	/usr/lib/git-core/git-remote-http \
	/usr/lib/git-core/git-remote-https \
	/usr/lib/gdk-pixbuf-2.0/*/loaders/libpixbufloader-webp.so

# The launcher inserts /usr/share/gnome-extensions-store in sys.path: point
# Python at the bundled package through .env instead of PATH_MAPPING.
echo 'PYTHONPATH=${SHARUN_DIR}/share/gnome-extensions-store' >> ./AppDir/.env

# quick-sharun patches git's compiled /usr/lib/git-core path; git's own
# GIT_EXEC_PATH points it at the deployed helpers in AppDir/bin.
echo 'GIT_EXEC_PATH=${SHARUN_DIR}/bin' >> ./AppDir/.env

# Turn AppDir into AppImage
quick-sharun --make-appimage

# Test the app for 12 seconds; if it fails due to the app having issues running
# in the CI, use --simple-test instead
quick-sharun --test ./dist/*.AppImage
