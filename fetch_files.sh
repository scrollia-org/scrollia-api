#!/usr/bin/env bash
# Fetch EPUBs and covers for every book in catalog.json from Project
# Gutenberg into ./books and ./covers. Sequential and gentle: one request
# at a time, 1.5s pause between requests. Safe to re-run: existing files
# are skipped, and anything missing/invalid at the end is reported.
set -euo pipefail
cd "$(dirname "$0")"

mkdir -p books covers
IDS=$(python3 -c "import json; print(' '.join(str(b['id']) for b in json.load(open('editions.json'))))")
PAUSE=1.5
MIN_EPUB_BYTES=51200
MIN_COVER_BYTES=4096

fetch() { # url dest min_bytes
    local url=$1 dest=$2 min=$3
    local code
    code=$(curl -sL --max-time 120 -w "%{http_code}" -o "$dest.tmp" "$url" || echo 000)
    if [ "$code" = 200 ] && [ "$(stat -c%s "$dest.tmp" 2>/dev/null || echo 0)" -ge "$min" ]; then
        mv "$dest.tmp" "$dest"
        return 0
    fi
    rm -f "$dest.tmp"
    return 1
}

for id in $IDS; do
    if [ ! -s "books/$id.epub" ]; then
        ok=0
        for suffix in epub3.images epub.images; do
            if fetch "https://www.gutenberg.org/ebooks/$id.$suffix" "books/$id.epub" "$MIN_EPUB_BYTES"; then
                ok=1; break
            fi
            sleep "$PAUSE"
        done
        [ "$ok" = 1 ] || echo "EPUB FAILED: $id"
        sleep "$PAUSE"
    fi
    if [ ! -s "covers/$id.jpg" ]; then
        if ! fetch "https://www.gutenberg.org/cache/epub/$id/pg$id.cover.medium.jpg" "covers/$id.jpg" "$MIN_COVER_BYTES"; then
            echo "COVER FAILED: $id"
        fi
        sleep "$PAUSE"
    fi
done

echo "== verification =="
fail=0
for id in $IDS; do
    for f in "books/$id.epub" "covers/$id.jpg"; do
        if [ ! -s "$f" ]; then
            echo "MISSING: $f"; fail=1
        else
            t=$(file -b "$f")
            case "$t" in
                *EPUB*|*"Zip archive"*|*JPEG*) ;;
                *) echo "BAD TYPE: $f -> $t"; fail=1 ;;
            esac
        fi
    done
done
[ "$fail" = 0 ] && echo "ALL OK: $(ls books | wc -l) epubs, $(ls covers | wc -l) covers"
