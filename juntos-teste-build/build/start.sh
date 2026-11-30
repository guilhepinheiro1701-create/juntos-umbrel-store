#!/bin/sh
# Temporary test: shows the built version, and a marker written only once, to
# prove that the data survives an app update.
set -e
[ -f /data/primeira-execucao ] || date -u +%Y-%m-%dT%H:%M:%SZ > /data/primeira-execucao
mkdir -p /www
echo "versao=$(cat /versao.txt) dados=$(cat /data/primeira-execucao)" > /www/index.html
exec httpd -f -p 8080 -h /www
