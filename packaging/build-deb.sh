#!/bin/bash
# Build dist/fotoflux_VERSION_amd64.deb.
#
#   packaging/build-deb.sh          build in Docker (Ubuntu 22.04), for release
#   packaging/build-deb.sh --local  build on this system, without Docker; the
#                                   package needs this glibc version or newer
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
ROOT=$PWD
IMAGE=fotoflux-build

die() { echo "Error: $*" >&2; exit 1; }

VERSION=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' fotoflux.py)
[ -n "$VERSION" ] || die "VERSION not found in fotoflux.py"

head -1 packaging/debian/changelog | grep -qF "fotoflux ($VERSION)" ||
    die "add version $VERSION to the top of packaging/debian/changelog"

case "${1:-}" in
    "")
        command -v docker >/dev/null ||
            die "Docker is not installed (sudo apt install docker.io), or use --local"
        docker info >/dev/null 2>&1 ||
            die "Docker is not running, or you may not use it (try: sudo $0)"
        docker build -t "$IMAGE" - < Dockerfile
        # Files in dist/ must belong to the user, also when run with sudo.
        OWNER=${SUDO_UID:-$(id -u)}
        GROUP=${SUDO_GID:-$(id -g)}
        install -d -o "$OWNER" -g "$GROUP" dist
        exec docker run --rm --user "$OWNER:$GROUP" \
            -e HOME=/tmp -v "$ROOT:/src" "$IMAGE" \
            bash /src/packaging/build-deb.sh --local
        ;;
    --local) ;;
    *) die "unknown option: $1" ;;
esac

if [ -z "${PYTHON:-}" ]; then
    PYTHON=python3
    command -v python3.11 >/dev/null && PYTHON=python3.11
fi
"$PYTHON" -c 'import tkinter, ensurepip' 2>/dev/null ||
    die "$PYTHON lacks tkinter or venv (sudo apt install python3-tk python3-venv)"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
STAGE=$WORK/root
DOC=$STAGE/usr/share/doc/fotoflux

echo "== Building FotoFlux $VERSION with $("$PYTHON" --version)"
"$PYTHON" -m venv "$WORK/venv"
"$WORK/venv/bin/pip" install --quiet --no-cache-dir -r requirements-build.txt
"$WORK/venv/bin/pyinstaller" --noconfirm --log-level WARN \
    --distpath "$WORK/dist" --workpath "$WORK/build" FotoFlux.spec

echo "== Assembling the package"
install -d "$STAGE/DEBIAN" "$STAGE/usr/lib"
cp -a "$WORK/dist/FotoFlux" "$STAGE/usr/lib/fotoflux"
install -Dm755 packaging/debian/fotoflux.sh "$STAGE/usr/bin/fotoflux"
install -Dm644 packaging/applications/fotoflux.desktop \
    "$STAGE/usr/share/applications/fotoflux.desktop"
install -Dm644 packaging/icons/fotoflux.svg \
    "$STAGE/usr/share/icons/hicolor/scalable/apps/fotoflux.svg"
install -Dm644 LICENSE "$DOC/LICENSE"
install -Dm644 packaging/debian/copyright "$DOC/copyright"
gzip -9n < packaging/debian/changelog > "$DOC/changelog.gz"
install -d "$STAGE/usr/share/man/man1"
sed "s/@VERSION@/$VERSION/" packaging/debian/fotoflux.1 | gzip -9n \
    > "$STAGE/usr/share/man/man1/fotoflux.1.gz"

# License texts of the bundled Python packages.
SITE=$("$WORK/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
(
    cd "$SITE"
    find . -type f \( -iname 'LICEN[CS]E*' -o -iname 'COPYING*' \) \
        ! -name '*.py' ! -name '*.pyc' ! -path './pip*' ! -path './pyinstaller*' \
        ! -path './PyInstaller*' ! -path './altgraph*' ! -path './numba*' \
        ! -path './llvmlite*' ! -path './pymatting*' \
        -exec cp --parents -t "$DOC" {} +
)
mkdir "$WORK/licenses"
find "$DOC" -mindepth 1 -maxdepth 1 -type d -exec mv -t "$WORK/licenses" {} +
mv "$WORK/licenses" "$DOC/third-party-licenses"

find "$STAGE" -type d -exec chmod 755 {} +
find "$STAGE" -type f -exec chmod u+rw,go+r,go-w {} +

GLIBC=$(getconf GNU_LIBC_VERSION | cut -d' ' -f2)
SIZE=$(du -sk --exclude=DEBIAN "$STAGE" | cut -f1)
sed -e "s/@VERSION@/$VERSION/" -e "s/@SIZE@/$SIZE/" -e "s/@GLIBC@/$GLIBC/" \
    packaging/debian/control > "$STAGE/DEBIAN/control"

mkdir -p dist
OUTPUT=dist/fotoflux_${VERSION}_amd64.deb
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "$OUTPUT"
echo "== Done: $OUTPUT ($(du -h "$OUTPUT" | cut -f1), needs glibc $GLIBC or newer)"
