#!/usr/bin/env bash
# Generate the web app's icon set from the single SVG master.
#
#   Master:  web/graphics/icon.svg
#   Output:  web/public/            (committed, Vite serves them at site root)
#
#     bash web/scripts/gen-icons.sh            # regenerate after editing the master
#     bash web/scripts/gen-icons.sh --check    # verify the committed set, write nothing
#
# Requires rsvg-convert (crisp SVG raster) + ImageMagick (.ico packing, padding):
#     brew install librsvg imagemagick
#
# The master is full bleed with rounded corners. The two icons that a
# platform masks itself (Apple's squircle, the launcher's maskable crop) get a
# square copy instead, still full bleed: The platform rounds the corners, and
# our own transparent corners would show as slivers under its mask.
#
# Sources:
#   apple-touch-icon    https://developer.apple.com/library/archive/documentation/AppleApplications/Reference/SafariWebContent/ConfiguringWebApplications/ConfiguringWebApplications.html
#   Apple HIG icons     https://developer.apple.com/design/human-interface-guidelines/app-icons
#   manifest purpose    https://www.w3.org/TR/appmanifest/#purpose-member
#   maskable safe zone  https://web.dev/articles/maskable-icon
#   the modern set      https://evilmartians.com/chronicles/how-to-favicon-in-2021-six-files-that-fit-most-needs

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"   # web/
SRC="${ROOT}/graphics/icon.svg"
OUT="${ROOT}/public"

# Apple applies a squircle mask to this 180px square and nothing else: No
# manifest, no purpose, no dark variant. It fills transparency with black, so
# the square copy keeps the teal out to every edge.
APPLE_PX=180

# Maskable icons are cropped by the launcher to a shape it picks. Only a
# centered circle of 80% diameter is guaranteed visible, and the canvas must be
# opaque. The heart's furthest ink is ~182px from the center at 512px, inside
# the 204px safe radius. The threads run off the edge on purpose.
MASK_PX=512

check_deps() {
    command -v rsvg-convert >/dev/null 2>&1 || {
        echo "gen-icons: needs rsvg-convert (brew install librsvg)" >&2; exit 1; }
    command -v magick >/dev/null 2>&1 || {
        echo "gen-icons: needs ImageMagick (brew install imagemagick)" >&2; exit 1; }
}

generate() {
    [ -f "${SRC}" ] || { echo "gen-icons: missing master ${SRC}" >&2; exit 1; }
    mkdir -p "${OUT}"

    # The crisp vector favicon modern browsers prefer.
    cp "${SRC}" "${OUT}/favicon.svg"

    # Manifest icons, purpose "any": Nothing crops these, so full bleed, and the
    # master's transparency lets them sit on any browser or launcher surface.
    rsvg-convert -w 192 -h 192 "${SRC}" -o "${OUT}/icon-192.png"
    rsvg-convert -w 512 -h 512 "${SRC}" -o "${OUT}/icon-512.png"

    # Square copy for the platforms that apply their own mask.
    sed 's/rx="112"/rx="0"/' "${SRC}" > "${OUT}/.square.svg"
    grep -q 'rx="0"' "${OUT}/.square.svg" || {
        echo "gen-icons: master lost its rx=\"112\" corner" >&2; exit 1; }
    # -strip everywhere magick writes: It stamps a creation date otherwise, so an
    # unchanged master would still produce new bytes and dirty the tree.
    rsvg-convert -w "${APPLE_PX}" -h "${APPLE_PX}" "${OUT}/.square.svg" \
        | magick - -alpha off -strip "${OUT}/apple-touch-icon.png"
    rsvg-convert -w "${MASK_PX}" -h "${MASK_PX}" "${OUT}/.square.svg" \
        | magick - -alpha off -strip "${OUT}/icon-maskable-512.png"
    rm -f "${OUT}/.square.svg"

    # Multi-resolution .ico for tabs/bookmarks/legacy.
    rsvg-convert -w 48 -h 48 "${SRC}" -o "${OUT}/.f48.png"
    magick "${OUT}/.f48.png" -define icon:auto-resize=16,32,48 "${OUT}/favicon.ico"
    rm -f "${OUT}/.f48.png"

    echo "gen-icons: wrote to ${OUT}"
}

fail=0
bad() { echo "  FAIL $*" >&2; fail=1; }
ok()  { echo "  ok   $*"; }

# Geometry of the ink, ignoring transparent margins: W h x y (offsets unsigned).
ink() { magick "$1" -trim -format "%w %h %[fx:page.x] %[fx:page.y]\n" info:; }

check_size() {   # file expected_w expected_h
    local got; got="$(magick "$1" -format "%wx%h" info:)"
    [ "${got}" = "$2x$3" ] && ok "$(basename "$1") is ${got}" \
        || bad "$(basename "$1") is ${got}, want $2x$3"
}

check() {
    echo "gen-icons: checking ${OUT}"
    for f in favicon.svg favicon.ico apple-touch-icon.png icon-192.png \
             icon-512.png icon-maskable-512.png; do
        [ -f "${OUT}/${f}" ] || bad "missing ${f}"
    done
    [ "${fail}" = 0 ] || return

    check_size "${OUT}/apple-touch-icon.png" "${APPLE_PX}" "${APPLE_PX}"
    check_size "${OUT}/icon-192.png" 192 192
    check_size "${OUT}/icon-512.png" 512 512
    check_size "${OUT}/icon-maskable-512.png" "${MASK_PX}" "${MASK_PX}"

    # Full bleed: Ink should reach the edge.
    read -r w h x y < <(ink "${OUT}/icon-512.png")
    [ "${h}" -ge 500 ] && ok "icon-512 is full bleed (${w}x${h})" \
        || bad "icon-512 ink is only ${w}x${h}: purpose \"any\" wants no padding"

    # Masked icons: Opaque to the corner, or the platform mask shows slivers.
    for f in apple-touch-icon.png icon-maskable-512.png; do
        local a; a="$(magick "${OUT}/${f}" -format "%A %[fx:p[0,0].a]" info:)"
        case "${a}" in
            False*|Undefined*|*" 1") ok "${f} is opaque to the corner" ;;
            *) bad "${f} is not opaque (${a})" ;;
        esac
    done

    # The .ico carries the small sizes browsers actually pick from.
    local sizes; sizes="$(magick identify -format "%w " "${OUT}/favicon.ico" | tr -d '\n')"
    case " ${sizes}" in
        *" 16 "*) case " ${sizes}" in *" 32 "*) ok "favicon.ico packs ${sizes}";;
            *) bad "favicon.ico lacks a 32px frame (has ${sizes})";; esac;;
        *) bad "favicon.ico lacks a 16px frame (has ${sizes})";;
    esac

    [ "${fail}" = 0 ] && echo "gen-icons: all checks passed" \
        || echo "gen-icons: FAILED, re-run without --check to regenerate" >&2
}

check_deps
case "${1:-}" in
    --check) check ;;
    "")      generate; check ;;
    *)       echo "usage: gen-icons.sh [--check]" >&2; exit 2 ;;
esac
exit "${fail}"
