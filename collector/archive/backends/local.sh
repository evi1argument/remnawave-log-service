# Local archive. Only expire complete, uploader-owned segment names.
backend_prepare(){
  : "${LOCAL_DIR:?LOCAL_DIR is required}"
  local spool store
  [[ "${LOCAL_RETENTION_DAYS:-0}" =~ ^(0|[1-9][0-9]{0,5})$ ]] || {
    echo 'Invalid LOCAL_RETENTION_DAYS' >&2; return 1
  }
  spool="$(realpath -e -- "$SPOOL")" || return 1
  store="$(realpath -m -- "$LOCAL_DIR")" || return 1
  if [[ "$store" == / || "$store/" == "$spool/"* || "$spool/" == "$store/"* ]]; then
    echo 'Archive and spool paths must be separate' >&2; return 1
  fi
  LOCAL_DIR="$store"
  mkdir -p -- "$LOCAL_DIR" || return 1
  [[ ! -L "$LOCAL_DIR/raw" ]] || { echo 'Symlinked raw archive' >&2; return 1; }
}

backend_put(){
  local file="$1" key="$2" dst tmp parent
  dst="$LOCAL_DIR/$key"
  parent="$(dirname -- "$dst")" || return 1
  [[ "$(realpath -m -- "$parent")" == "$parent" ]] || return 1
  mkdir -p -- "$parent" || return 1
  tmp="$(mktemp "${dst}.XXXXXXXX.part")" || return 1
  # The caller runs this function in an if statement. Check every exit code.
  if cp -- "$file" "$tmp" && cmp -s -- "$file" "$tmp" && mv -fT -- "$tmp" "$dst" && cmp -s -- "$file" "$dst"; then
    return 0
  fi
  rm -f -- "$tmp"
  return 1
}

backend_retention(){
  local days="${LOCAL_RETENTION_DAYS:-0}"
  [[ "$days" != 0 && -d "$LOCAL_DIR/raw" ]] || return 0
  # Use a relative path so metacharacters in LOCAL_DIR never change the regex.
  (
    cd -- "$LOCAL_DIR/raw" || exit 1
    find . -regextype posix-extended -type f -links 1 \
      -regex './[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]{2}\.segment\.[A-Za-z0-9]{8}\.[0-9a-f]{64}\.log(\.age)?' \
      ! -newermt "$days days ago" -delete
  )
}
