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
# Each variant lands in a different frame, so each gets its own padding. The
# master is full bleed (its artwork touches the viewBox edge), so the padding
# has to be added HERE: An earlier master carried ~22% of its own, and when it
# was replaced by a full-bleed one the iOS home-screen icon went edge to edge.
# That is what --check exists to catch: The arithmetic below was never wrong,
# nothing verified its output.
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
# manifest, no purpose, no dark variant. Apple documents no background rule for
# web clips, so the master's transparency is kept (iOS composites it on the home
# screen's own icon plate, which is what already looks right in dark mode).
# Apple's HIG asks for padding ("you don't need to fill the entire icon canvas
# with content") without giving a number, so this one is by eye on a real home
# screen: 80% read slightly large against neighbouring app icons, 72% sits right.
APPLE_PX=180
APPLE_CONTENT=130        # 72%

# Maskable icons are cropped by the launcher to a shape it picks, so only a
# centred circle of 80% diameter is guaranteed visible, and the canvas must be
# opaque or the crop shows through. Our artwork's furthest ink is the rounded
# square's corner, near the bbox diagonal: 288 keeps it inside that circle,
# where a naive "80% of the canvas" (410) would cut the corners off.
MASK_PX=512
MASK_CONTENT=288
MASK_SAFE_R=204          # 80% diameter / 2, rounded down
BG="#ffffff"             # the opaque plate under the maskable icon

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

    # -strip everywhere magick writes: It stamps a creation date otherwise, so an
    # unchanged master would still produce new bytes and dirty the tree.
    rsvg-convert -w "${APPLE_CONTENT}" -h "${APPLE_CONTENT}" "${SRC}" -o "${OUT}/.apple.png"
    magick "${OUT}/.apple.png" -background none -gravity center \
        -extent "${APPLE_PX}x${APPLE_PX}" -strip "${OUT}/apple-touch-icon.png"
    rm -f "${OUT}/.apple.png"

    rsvg-convert -w "${MASK_CONTENT}" -h "${MASK_CONTENT}" "${SRC}" -o "${OUT}/.mask.png"
    magick "${OUT}/.mask.png" -background "${BG}" -gravity center \
        -extent "${MASK_PX}x${MASK_PX}" -alpha remove -alpha off -strip \
        "${OUT}/icon-maskable-512.png"
    rm -f "${OUT}/.mask.png"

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

    # Apple: The ink must sit inside the padded box, centred. The master is
    # narrower than it is tall, so only the height is held to APPLE_CONTENT.
    read -r w h x y < <(ink "${OUT}/apple-touch-icon.png")
    local pad=$(( (APPLE_PX - APPLE_CONTENT) / 2 ))
    if [ "${h}" -le "${APPLE_CONTENT}" ] && [ "${w}" -le "${APPLE_CONTENT}" ] \
       && [ "${x}" -ge "$((pad - 1))" ] && [ "${y}" -ge "$((pad - 1))" ]; then
        ok "apple-touch-icon ink ${w}x${h} at +${x}+${y} (>=${pad}px padding)"
    else
        bad "apple-touch-icon ink ${w}x${h} at +${x}+${y}: wants <=${APPLE_CONTENT}px" \
            "with >=${pad}px on every side. iOS renders this edge to edge."
    fi

    # Full bleed is the point of the "any" icons: Ink should reach the edge.
    read -r w h x y < <(ink "${OUT}/icon-512.png")
    [ "${h}" -ge 500 ] && ok "icon-512 is full bleed (${w}x${h})" \
        || bad "icon-512 ink is only ${w}x${h}: purpose \"any\" wants no padding"

    # Maskable: Opaque, and no ink outside the guaranteed circle. Painting the
    # safe circle over in BG must leave a uniform canvas: Anything left is ink
    # a circular launcher mask would cut off.
    local alpha; alpha="$(magick "${OUT}/icon-maskable-512.png" -format "%A" info:)"
    [ "${alpha}" = "False" ] || [ "${alpha}" = "Undefined" ] \
        && ok "maskable is opaque" || bad "maskable has an alpha channel (${alpha})"
    local c=$((MASK_PX / 2)) spill
    spill="$(magick "${OUT}/icon-maskable-512.png" +antialias -fill "${BG}" \
        -draw "circle ${c},${c} ${c},$((c - MASK_SAFE_R))" \
        -fuzz 2% -format "%[fx:(1-mean)*w*h]" info:)"
    spill="${spill%%.*}"
    [ "${spill:-0}" -le 40 ] \
        && ok "maskable ink is inside the ${MASK_SAFE_R}px safe radius" \
        || bad "maskable has ~${spill}px of ink outside the safe circle"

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
