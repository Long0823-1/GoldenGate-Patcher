#!/bin/sh
# Build the USB installer image (ESP + Tahoe Recovery + kit) by reusing
# ARM-Support's pack-installer-image.py. Dry-run by default: it prints the
# exact command and writes nothing. Writing the image to a USB stick is a
# separate, explicitly confirmed step -- this script never picks a device.
#
#   scripts/make-usb.sh --kit /path/to/kit --esp /path/to/EFI-dir \
#       --basesystem /path/to/BaseSystem.dmg [--out installer.img]
set -eu

KIT="" ESP="" BASESYSTEM="" OUT="installer.img" ARM_SUPPORT=""
while [ $# -gt 0 ]; do
    case "$1" in
        --kit) KIT="$2"; shift 2 ;;
        --esp) ESP="$2"; shift 2 ;;
        --basesystem) BASESYSTEM="$2"; shift 2 ;;
        --out) OUT="$2"; shift 2 ;;
        --arm-support) ARM_SUPPORT="$2"; shift 2 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$KIT" ] && [ -n "$ESP" ] || {
    echo "usage: $0 --kit KIT --esp EFI_DIR --basesystem BaseSystem.dmg" >&2
    exit 2
}
ARM_SUPPORT="${ARM_SUPPORT:-vendor/Linux-Subsystem-for-macOS-ARM-Support}"
PACK="$ARM_SUPPORT/scripts/pack-installer-image.py"
if [ ! -f "$PACK" ]; then
    echo "ARM-Support checkout not found at $ARM_SUPPORT" >&2
    echo "Clone it first:" >&2
    echo "  git clone https://github.com/Long0823-1/Linux-Subsystem-for-macOS-ARM-Support $ARM_SUPPORT" >&2
    exit 3
fi
echo "Would run:"
echo "  python3 $PACK --kit $KIT --esp $ESP --basesystem ${BASESYSTEM:-<missing>} --split-oversize --out $OUT"
echo "Dry run only. After building, write $OUT to a USB stick you have"
echo "identified yourself (diskutil list), e.g. with dd -- this script"
echo "will not choose the device for you."
