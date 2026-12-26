#!/bin/sh

set -eu

ARCH=$(uname -m)
SRC=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)

echo "Installing package dependencies..."
echo "---------------------------------------------------------------"
pacman -Syu --noconfirm \
	base-devel \
	meson \
	python-gobject \
	gtk4 \
	libadwaita \
	git \
	webp-pixbuf-loader \
	desktop-file-utils

echo "Installing debloated packages..."
echo "---------------------------------------------------------------"
get-debloated-pkgs --add-common --prefer-nano

echo "Building gnome-extensions-store from source..."
echo "---------------------------------------------------------------"
meson setup /tmp/build --prefix=/usr "$SRC"
meson install -C /tmp/build

# quick-sharun/appimagetool read the version from ~/version when VERSION is unset.
grep -o "version: '[^']*'" "$SRC/meson.build" | head -n 1 | cut -d"'" -f2 > ~/version
cat ~/version
