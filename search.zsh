# source this file in an interactive zsh to enable the ! action.
typeset -g _search_cli_executable="${${(%):-%x}:A:h}/search"
function search() {
  local out rc
  out=$(mktemp "${TMPDIR:-/tmp}/search-zle.XXXXXXXX") || return 1
  {
    SEARCH_ZLE_OUT="$out" "$_search_cli_executable" "$@"
    rc=$?
    if [[ -s $out ]]; then
      print -rz -- "$(<"$out")"
    fi
  } always {
    command rm -f -- "$out"
  }
  return $rc
}
