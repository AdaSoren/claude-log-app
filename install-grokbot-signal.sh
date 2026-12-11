#!/bin/sh
# Install the grokbot-signal launcher into ~/.local/bin (or the directory given
# as $1). The launcher just runs grokbot_signal.py from this project folder, so
# re-run this if the project folder moves.
set -e
here=$(dirname "$(readlink -f "$0")")
dest=${1:-"$HOME/.local/bin"}
mkdir -p "$dest"
cat > "$dest/grokbot-signal.tmp" <<EOF
#!/bin/sh
# grokbot-signal launcher, installed by $here/install-grokbot-signal.sh
# Usage: grokbot-signal <done|stuck|needs-answer|word> [note] [--session <id>]
exec /usr/bin/env python3 "$here/grokbot_signal.py" "\$@"
EOF
chmod 755 "$dest/grokbot-signal.tmp"
mv "$dest/grokbot-signal.tmp" "$dest/grokbot-signal"
echo "installed $dest/grokbot-signal -> $here/grokbot_signal.py"
