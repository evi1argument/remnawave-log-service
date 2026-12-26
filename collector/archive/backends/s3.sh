# S3 uploads and remote receipts are handled together by ledger.py.
backend_prepare(){
  : "${S3_ENDPOINT:?}" "${S3_BUCKET:?}" "${S3_REGION:?}" "${S3_ENV:?}"
  test -r "$S3_ENV" && curl --help all | grep -- '--aws-sigv4' >/dev/null || {
    echo 'S3 requires a readable env file and curl with --aws-sigv4' >&2
    return 1
  }
  export S3_ENV S3_BUCKET S3_REGION S3_ENDPOINT
}
backend_retention(){ :; }
