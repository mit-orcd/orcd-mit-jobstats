#!/bin/bash
# Install the ROCm Validation Suite (RVS) from AMD's tarball into a shared
# directory, so every AMD node that mounts it can run it without a local
# package install.
#
#   install_rvs_shared.sh [--prefix DIR] [--version VER] [--tarball FILE]
#
# Result:
#   DIR/rvs-VER/        unpacked tarball (bin/rvs, lib/rvs/*.so, share/...)
#   DIR/rvs-VER/env.sh  sets EXTRAS_PATH, ROCM_PATH, PATH, LD_LIBRARY_PATH
#   DIR/current         symlink to the newest install
#
# RVS uses the ROCm Core SDK (HIP runtime, hipBLASLt, rocBLAS, amd-smi
# library) of the node it runs on, so each node still needs ROCm Core 10.x
# in /opt/rocm and the RPMs pciutils-libs and numactl-libs. The tarball is
# built for ROCm 10 (amdrocm10-*); for another ROCm major version use the
# matching tarball.
#
# Run as a user that can write DIR, on a host with internet access (the
# download honours http_proxy/https_proxy) or with --tarball.

set -euo pipefail

PREFIX=/db/rocm/rvs
VERSION=1.7.112-1077
TARBALL=""
URL_BASE=https://stable.repo.amd.com/rocm/extras/rvs/tarball

usage() { sed -n '2,/^$/s/^# \{0,1\}//p' "$0"; exit "${1:-0}"; }
while (($#)); do
    case $1 in
        --prefix)  PREFIX=$2; shift 2 ;;
        --version) VERSION=$2; shift 2 ;;
        --tarball) TARBALL=$2; shift 2 ;;
        -h|--help) usage ;;
        *) echo "unknown option: $1" >&2; usage 2 ;;
    esac
done

NAME=amdrocm10-rvs-$VERSION-Linux.tar.gz
DEST=$PREFIX/rvs-$VERSION
if [[ -e $DEST/bin/rvs ]]; then
    echo "$DEST already installed; remove it first to reinstall" >&2
    exit 1
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

if [[ -z $TARBALL ]]; then
    echo "Downloading $URL_BASE/$NAME"
    curl -fL --retry 3 -o "$WORK/$NAME" "$URL_BASE/$NAME"
    curl -fsSL -o "$WORK/$NAME.sha256" "$URL_BASE/$NAME.sha256"
    # the .sha256 file may hold just the hash, or "hash  filename"
    want=$(awk '{print $1; exit}' "$WORK/$NAME.sha256")
    have=$(sha256sum "$WORK/$NAME" | awk '{print $1}')
    [[ $want == "$have" ]] || { echo "SHA256 mismatch: $have != $want" >&2; exit 1; }
    echo "SHA256 ok"
    TARBALL=$WORK/$NAME
fi

mkdir -p "$DEST.tmp"
tar -xzf "$TARBALL" -C "$DEST.tmp"
# some tarballs wrap everything in one top-level directory
top=("$DEST.tmp"/*)
if [[ ${#top[@]} == 1 && -d ${top[0]} && ! -e $DEST.tmp/bin ]]; then
    mv "${top[0]}"/* "$DEST.tmp"/ && rmdir "${top[0]}"
fi
[[ -x $DEST.tmp/bin/rvs ]] || { echo "bin/rvs not found in $TARBALL" >&2; ls "$DEST.tmp" >&2; exit 1; }

cat > "$DEST.tmp/env.sh" <<'EOF'
# source this file to use this RVS install
EXTRAS_PATH=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
if [[ -z ${ROCM_PATH:-} ]]; then
    for d in /opt/rocm/core-10.* /opt/rocm; do
        if [[ -d $d/lib ]]; then ROCM_PATH=$d; break; fi
    done
fi
export EXTRAS_PATH ROCM_PATH
export PATH=$EXTRAS_PATH/bin:$ROCM_PATH/bin:$PATH
export LD_LIBRARY_PATH=$EXTRAS_PATH/lib:$ROCM_PATH/lib:$ROCM_PATH/lib/llvm/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
EOF

chmod -R a+rX "$DEST.tmp"
mv "$DEST.tmp" "$DEST"
ln -sfn "rvs-$VERSION" "$PREFIX/current"

echo "Installed $DEST ($PREFIX/current)"
ls -d "$DEST"/share/rocm-validation-suite/conf/MI355X 2>/dev/null \
    || echo "WARNING: no MI355X configuration in this RVS version"
cat <<EOF

On an AMD node:
  source $PREFIX/current/env.sh
  ldd \$EXTRAS_PATH/bin/rvs \$EXTRAS_PATH/lib/rvs/*.so | grep 'not found'   # should print nothing
  rvs --version && rvs -g
EOF
