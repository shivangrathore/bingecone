#!/bin/sh
# Install bingecone for the current user (Linux).  ./install.sh [--uninstall]
set -eu
src=$(cd "$(dirname "$0")" && pwd)/bingecone.py
bin="$HOME/.local/bin/bingecone"
apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mime="inode/directory;video/x-matroska;video/mp4;video/x-msvideo;video/quicktime;video/webm;video/mp2t;video/x-ms-wmv;video/x-flv;video/mpeg;"

if [ "${1:-}" = "--uninstall" ]; then
    rm -f "$bin" "$apps/bingecone.desktop" "$apps/bingecone-skip.desktop"
    echo "bingecone removed (cache kept in ~/.cache/bingecone)"
    exit 0
fi

mkdir -p "$(dirname "$bin")" "$apps"
chmod +x "$src"
ln -sf "$src" "$bin"

entry() {   # file, name, options
    cat > "$apps/$1" <<DESKTOP
[Desktop Entry]
Type=Application
Name=$2
Exec="$bin" $3%f
Icon=vlc
Terminal=false
MimeType=$mime
Categories=AudioVideo;Video;Player;
DESKTOP
}
entry bingecone.desktop "Bingecone (continue series)" ""
entry bingecone-skip.desktop "Bingecone + skip intro/credits" "--skip "

echo "installed: $bin -> $src"
for tool in vlc ffmpeg playerctl; do
    command -v "$tool" >/dev/null || echo "missing: $tool"
done
python3 -c "import numpy" 2>/dev/null || echo "missing: numpy (needed to skip intros)"
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) echo "add ~/.local/bin to your PATH" ;;
esac
