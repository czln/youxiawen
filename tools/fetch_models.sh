#!/bin/zsh
# Download the GGUF models listed in eval/config.json into models/ (resumable),
# verify sha256, and record size/hash in eval/models.lock.json.
set -eu
cd "${0:A:h}/.."
mkdir -p models
python3 - <<'EOF' > /tmp/ai_ime_models.tsv
import json
for m in json.load(open("eval/config.json"))["models"]:
    print("\t".join([m["name"], m["repo"], m["file"], m["sha256"]]))
EOF
lock_entries=()
while IFS=$'\t' read -r name repo file sha; do
  dest="models/$file"
  if [[ -f "$dest" ]] && [[ "$(shasum -a 256 "$dest" | cut -d' ' -f1)" == "$sha" ]]; then
    print "skip $name (verified)"
  else
    print "download $name"
    curl -L --fail --retry 5 --retry-delay 3 -C - -o "$dest" "https://huggingface.co/$repo/resolve/main/$file"
    got="$(shasum -a 256 "$dest" | cut -d' ' -f1)"
    [[ "$got" == "$sha" ]] || { print -u2 "sha256 mismatch for $file: $got"; exit 1; }
  fi
  size=$(stat -f %z "$dest")
  lock_entries+=("{\"name\": \"$name\", \"file\": \"$file\", \"size\": $size, \"sha256\": \"$sha\"}")
done < /tmp/ai_ime_models.tsv
print "[\n  ${(j:,\n  :)lock_entries}\n]" > eval/models.lock.json
print "wrote eval/models.lock.json"
