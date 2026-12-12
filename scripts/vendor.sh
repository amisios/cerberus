#!/bin/sh
# Download the two browser libraries into the web page's static folder, and check their hashes.
# They are kept in git, so the server never needs internet. Run this only to update them
# (then put the new hashes below).
set -eu
cd "$(dirname "$0")/../src/cerberus/web/static/vendor"

fetch() { # url file sha256
  curl -fsSL -o "$2" "$1"
  echo "$3  $2" | shasum -a 256 -c -
}

fetch https://cdn.jsdelivr.net/npm/htmx.org@2.0.4/dist/htmx.min.js htmx.min.js \
  e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447
fetch https://cdn.jsdelivr.net/npm/fullcalendar@6.1.15/index.global.min.js fullcalendar.min.js \
  673b42b6c0032ca6d414afd7ea73989c9af479e9665765f77612c307f24ae9f3
