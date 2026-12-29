#!/bin/sh
# Turns one key frame at a time into a small picture, for quadros.py. Runs in a
# container of its own with no network: what a stranger's video file may do to a
# decoder stays in here. Each line of the pipe is "name hdr".
cd "$1" || exit 1
rm -f ./*.mkv ./*.jpg ./*.fim fila
mkfifo fila && exec 3<>fila
small='scale=w=320:h=trunc(320/dar/2)*2:flags=area,setsar=1'
bright='zscale=t=linear:npl=180,format=gbrpf32le,tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=pc,format=yuv420p'
one() {
  f="$small"
  [ "$2" = 1 ] && f="$small,$bright"
  timeout 15 ffmpeg -nostdin -v error -threads 1 -i "$1.mkv" -map 0:v:0 -frames:v 1 -vf "$f" -q:v 5 -y "$1.jpg" 2>/dev/null ||
    { [ "$2" = 1 ] && timeout 15 ffmpeg -nostdin -v error -threads 1 -i "$1.mkv" -map 0:v:0 -frames:v 1 -vf "$small" -q:v 5 -y "$1.jpg" 2>/dev/null; }
  : > "$1.fim"
}
while read -r name hdr <&3; do
  case "$name" in *[!0-9a-f]* | '') continue ;; esac
  one "$name" "$hdr" &
done
