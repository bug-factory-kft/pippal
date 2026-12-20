#!/usr/bin/env bash
# bf-tar: upload/download to the Bug Factory homelab object store (Garage, S3 API) with curl's built-in SigV4.
# upload/download: the bf-linux runner pod provides BF_TAR_ENDPOINT, BF_TAR_REGION, BF_TAR_ACCESS_KEY_ID,
#   BF_TAR_SECRET_ACCESS_KEY (Secret arc-runners/bf-tar-ci-kulcs; ci-artifact and ci-cache only).
# telepito-feltolt: BF_TAR_ENDPOINT, BF_TAR_REGION, BF_TAR_TELEPITO_ACCESS_KEY_ID, BF_TAR_TELEPITO_SECRET_ACCESS_KEY
#   (key teszt-telepito-iro: the teszt-telepitok bucket only). bf-linux: pod env; bf-windows: C:\actions-runner\.env.
# Runs on Linux and on Windows (Git Bash). The secret never reaches argv or the log.
set -euo pipefail

die() { echo "::error title=bf-tar::$*" >&2; exit 1; }
# Anything that fails under set -e without its own die still leaves an ::error line in the log.
trap 'rc=$?; echo "::error title=bf-tar::line $LINENO: \"$BASH_COMMAND\" failed (exit $rc)" >&2' ERR

cmd="${BF_TAR_COMMAND:-}"
case "$cmd" in
  upload|download) ak_var=BF_TAR_ACCESS_KEY_ID; sk_var=BF_TAR_SECRET_ACCESS_KEY; hint="the bf-linux self-hosted runners" ;;
  telepito-feltolt) ak_var=BF_TAR_TELEPITO_ACCESS_KEY_ID; sk_var=BF_TAR_TELEPITO_SECRET_ACCESS_KEY; hint="bf-linux or bf-windows runners that carry the teszt-telepito-iro key" ;;
  *) die "command must be upload, download or telepito-feltolt (got '$cmd')." ;;
esac
for v in BF_TAR_ENDPOINT BF_TAR_REGION "$ak_var" "$sk_var"; do
  [ -n "${!v:-}" ] || die "$v is not set: '$cmd' only works on $hint."
done
# Mask only under GitHub Actions: there the runner swallows this line; anywhere else it would print the secret.
if [ "${GITHUB_ACTIONS:-}" = "true" ]; then echo "::add-mask::${!sk_var}"; fi
command -v curl >/dev/null || die "curl is missing on this runner."
command -v sha256sum >/dev/null || die "sha256sum is missing on this runner."
# Git Bash on Windows: turn the runner's C:\... paths into POSIX ones.
if command -v cygpath >/dev/null 2>&1; then
  for v in RUNNER_TEMP GITHUB_OUTPUT GITHUB_STEP_SUMMARY; do
    [ -n "${!v:-}" ] && printf -v "$v" '%s' "$(cygpath -u "${!v}")"
  done
fi

path="${BF_TAR_PATH:-.}"
name="${BF_TAR_NAME:-}"
bucket="${BF_TAR_BUCKET:-ci-artifact}"
repo="${BF_TAR_REPOSITORY:?}"
run_id="${BF_TAR_RUN_ID:?}"

if [ "$cmd" != telepito-feltolt ]; then
  case "$bucket" in ci-artifact|ci-cache) ;; *) die "bucket must be ci-artifact or ci-cache (got '$bucket')." ;; esac
fi
[[ "$repo" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || die "repository must look like owner/repo (got '$repo')."
[[ "$run_id" =~ ^[A-Za-z0-9._-]+$ ]] || die "run-id may only contain letters, digits, '.', '_', '-'."

tmp="$(mktemp -d "${RUNNER_TEMP:-/tmp}/bf-tar.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
# Credentials go to curl through a private config file, not the command line.
umask 077
printf 'user = "%s:%s"\n' "${!ak_var}" "${!sk_var}" > "$tmp/auth"

# Time limits: connect 10 s; a whole transfer 120 s + 1 s per 2 MB (so a stuck request cannot hang until the
# job timeout). BF_TAR_MAX_TIME overrides the limit of a download, whose size is not known in advance.
tmax() { echo $(( 120 + ${1:-0} / 2000000 )); }
s3() { # s3 <max-time-s> <curl args...>; 3 retries (5 s apart) also cover a fresh pod whose network policy is not synced yet
  local mt="$1"; shift
  curl --silent --show-error --fail-with-body -K "$tmp/auth" --aws-sigv4 "aws:amz:${BF_TAR_REGION}:s3" \
    --connect-timeout 10 --max-time "$mt" --retry 3 --retry-delay 5 --retry-connrefused --retry-all-errors "$@"
}
out() { [ -n "${GITHUB_OUTPUT:-}" ] && echo "$1=$2" >> "$GITHUB_OUTPUT" || true; }
status() { # HTTP status of a HEAD request (no --fail: 404 is an answer here)
  curl --silent --show-error -K "$tmp/auth" --aws-sigv4 "aws:amz:${BF_TAR_REGION}:s3" --retry 3 --retry-delay 5 \
    --retry-connrefused --connect-timeout 10 --max-time 30 -I -o /dev/null -w '%{http_code}' "$1"
}
fsize() { stat -c %s "$1"; }

case "$cmd" in
  upload)
    [ -e "$path" ] || die "path '$path' does not exist."
    [ -n "$name" ] || name="$(basename "$(realpath "$path")")"
    [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || die "name may only contain letters, digits, '.', '_', '-' (got '$name')."
    key="$repo/$run_id/$name"
    if [ -d "$path" ]; then
      kind=tar
      tar -C "$path" -cf "$tmp/payload" .
      src="$tmp/payload"
    else
      kind=file
      src="$path"
    fi
    sha="$(sha256sum "$src" | cut -d' ' -f1)"
    size="$(fsize "$src")"
    echo "bf-tar: upload $path ($kind, $size bytes) -> $bucket/$key"
    s3 "$(tmax "$size")" -X PUT -T "$src" \
      -H "x-amz-content-sha256: $sha" \
      -H "x-amz-meta-bf-kind: $kind" \
      -H "x-amz-meta-sha256: $sha" \
      -H "Content-Type: application/octet-stream" \
      -o "$tmp/resp" "$BF_TAR_ENDPOINT/$bucket/$key" || { rc=$?; cat "$tmp/resp" >&2 2>/dev/null || true; die "upload of $bucket/$key failed (curl exit $rc)."; }
    ;;
  download)
    [ -n "$name" ] || die "name is required for download."
    [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || die "name may only contain letters, digits, '.', '_', '-' (got '$name')."
    key="$repo/$run_id/$name"
    echo "bf-tar: download $bucket/$key -> $path"
    s3 "${BF_TAR_MAX_TIME:-3600}" -D "$tmp/headers" -o "$tmp/payload" "$BF_TAR_ENDPOINT/$bucket/$key" \
      || { rc=$?; cat "$tmp/payload" >&2 2>/dev/null || true; die "download of $bucket/$key failed (curl exit $rc; does it exist? ci-artifact keeps 14 days, ci-cache 7)."; }
    hdr() { tr -d '\r' < "$tmp/headers" | awk -v k="$1" 'BEGIN{IGNORECASE=1} tolower($1)==tolower(k)":" {print $2}' | tail -1; }
    kind="$(hdr x-amz-meta-bf-kind)"; want="$(hdr x-amz-meta-sha256)"
    sha="$(sha256sum "$tmp/payload" | cut -d' ' -f1)"
    size="$(fsize "$tmp/payload")"
    if [ -n "$want" ] && [ "$want" != "$sha" ]; then die "SHA-256 mismatch for $key: expected $want, got $sha."; fi
    mkdir -p "$path"
    if [ "$kind" = "tar" ]; then
      tar -C "$path" -xf "$tmp/payload"
      echo "bf-tar: unpacked $size bytes into $path (sha256 $sha)"
    else
      mv "$tmp/payload" "$path/$name"
      echo "bf-tar: saved $path/$name ($size bytes, sha256 $sha)"
    fi
    ;;
  telepito-feltolt)
    # Test installer -> teszt-telepitok/<projekt>/<verzio>/<file>, plus <projekt>/<verzio>/manifest.json and
    # <projekt>/legujabb.json (written last, so it only ever points at a complete upload). Versions are immutable.
    bucket=teszt-telepitok
    projekt="${BF_TAR_PROJEKT:-}"
    [ -n "$projekt" ] || projekt="$(printf '%s' "${repo#*/}" | tr 'A-Z' 'a-z')"
    [[ "$projekt" =~ ^[a-z0-9][a-z0-9._-]{0,62}$ ]] || die "projekt: lowercase letters, digits, '.', '_', '-' (got '$projekt')."
    commit="${GITHUB_SHA:-}"
    [[ -z "$commit" || "$commit" =~ ^[0-9a-f]{7,64}$ ]] || die "GITHUB_SHA looks wrong."
    verzio="${BF_TAR_VERZIO:-}"
    [ -n "$verzio" ] || verzio="$(date -u +%Y%m%d-%H%M%S)-${commit:0:8}"
    verzio="${verzio%-}"
    [[ "$verzio" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]{0,79}$ ]] || die "verzio: letters, digits, '.', '_', '+', '-' (got '$verzio')."
    [ -e "$path" ] || die "path '$path' does not exist."
    files=()
    if [ -d "$path" ]; then
      while IFS= read -r -d '' f; do files+=("$f"); done < <(find "$path" -maxdepth 1 -type f -print0 | sort -z)
      [ "${#files[@]}" -gt 0 ] || die "directory '$path' has no files (only its top-level files are uploaded)."
    else
      files=("$path")
    fi
    [ "${#files[@]}" -le 20 ] || die "at most 20 files per version (got ${#files[@]})."
    for f in "${files[@]}"; do
      n="$(basename "$f")"
      [[ "$n" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]{0,119}$ ]] || die "file name '$n': letters, digits, '.', '_', '+', '-' only."
      case "$n" in manifest.json|legujabb.json) die "'$n' is reserved." ;; esac
    done
    fo="${BF_TAR_FO_FAJL:-}"
    if [ -z "$fo" ]; then
      for ext in exe msi msixbundle msix appinstaller ps1 apk aab zip; do
        for f in "${files[@]}"; do n="$(basename "$f")"; [ "${n##*.}" = "$ext" ] && { fo="$n"; break 2; }; done
      done
      [ -n "$fo" ] || fo="$(basename "${files[0]}")"
    fi
    found=0; for f in "${files[@]}"; do [ "$(basename "$f")" = "$fo" ] && found=1; done
    [ "$found" = 1 ] || die "fo-fajl '$fo' is not among the uploaded files."
    base="$BF_TAR_ENDPOINT/$bucket/$projekt"
    st="$(status "$base/$verzio/manifest.json")" || die "the store is not reachable (curl exit $?, $BF_TAR_ENDPOINT)."
    [ "$st" = 404 ] || die "$projekt/$verzio already exists (HTTP $st); versions are immutable, pick another verzio."
    lista=""; fo_sha=""; fo_size=""
    for f in "${files[@]}"; do
      n="$(basename "$f")"; sha="$(sha256sum "$f" | cut -d' ' -f1)"; size="$(fsize "$f")"
      echo "bf-tar: telepito $projekt/$verzio/$n ($size bytes) sha256 $sha"
      s3 "$(tmax "$size")" -X PUT -T "$f" -H "x-amz-content-sha256: $sha" -H "x-amz-meta-sha256: $sha" \
        -H "Content-Type: application/octet-stream" -o "$tmp/resp" "$base/$verzio/$n" \
        || { rc=$?; cat "$tmp/resp" >&2 2>/dev/null || true; die "upload of $projekt/$verzio/$n failed (curl exit $rc)."; }
      lista="$lista${lista:+,}{\"nev\":\"$n\",\"sha256\":\"$sha\",\"meret\":$size}"
      [ "$n" = "$fo" ] && { fo_sha="$sha"; fo_size="$size"; }
    done
    ido="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    run_url="${GITHUB_SERVER_URL:-https://github.com}/$repo/actions/runs/$run_id"
    ref="${GITHUB_REF_NAME:-}"; [[ "$ref" =~ ^[A-Za-z0-9._/+-]{0,200}$ ]] || ref=""
    printf '{"projekt":"%s","verzio":"%s","fajl":"%s","sha256":"%s","meret":%s,"commit":"%s","ido":"%s","repo":"%s","run_id":"%s","run_url":"%s","ref":"%s","fajlok":[%s]}\n' \
      "$projekt" "$verzio" "$fo" "$fo_sha" "$fo_size" "$commit" "$ido" "$repo" "$run_id" "$run_url" "$ref" "$lista" > "$tmp/manifest.json"
    for k in "$verzio/manifest.json" "legujabb.json"; do
      msha="$(sha256sum "$tmp/manifest.json" | cut -d' ' -f1)"
      s3 60 -X PUT -T "$tmp/manifest.json" -H "x-amz-content-sha256: $msha" -H "x-amz-meta-sha256: $msha" \
        -H "Content-Type: application/json" -o "$tmp/resp" "$base/$k" \
        || { rc=$?; cat "$tmp/resp" >&2 2>/dev/null || true; die "writing $projekt/$k failed (curl exit $rc)."; }
    done
    echo "bf-tar: telepito kesz: $projekt/$verzio (fo fajl $fo, sha256 $fo_sha); legujabb.json frissitve"
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
      {
        echo "### Teszttelepítő: $projekt $verzio"
        echo
        echo "Telepítés János gépén: \`bf-telepit $projekt\` (vagy \`bf-telepit $projekt -Verzio $verzio\`). Csak letöltés: \`-CsakLetolt\`."
        echo
        echo "| Fájl | Méret | SHA-256 |"
        echo "| --- | ---: | --- |"
        for f in "${files[@]}"; do
          n="$(basename "$f")"; echo "| \`$n\`$([ "$n" = "$fo" ] && echo ' (fő)') | $(fsize "$f") | \`$(sha256sum "$f" | cut -d' ' -f1)\` |"
        done
        echo
        echo "Hely: saját tár (\`teszt-telepitok/$projekt/$verzio/\`), nem a GitHub. Forrás: \`$commit\`. Teszt-build, nem bolti kiadás."
        echo "Megtartás: projektenként az utolsó 10 build; a régebbiek 60 nap után törlődnek, a legújabb mindig megmarad."
      } >> "$GITHUB_STEP_SUMMARY"
    fi
    key="$projekt/$verzio"; sha="$fo_sha"; size="$fo_size"
    out projekt "$projekt"; out verzio "$verzio"
    ;;
esac

out key "$key"; out sha256 "$sha"; out size "$size"
