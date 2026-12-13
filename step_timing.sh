# step_timing.sh: Sourced by the pipeline scripts. `step NAME CMD...` runs CMD
# and prints `step NAME <ms>ms rc=<rc>`. api/ingest.py collects these lines into
# one journal line per run, so `ut logs` shows where a background run's time went.
# Returns CMD's exit code, so `set -e` and `|| log WARN` behave as without it.

_step_now_us() {
  if [ -n "${EPOCHREALTIME:-}" ]; then echo "${EPOCHREALTIME//[.,]/}"
  else echo "$(date +%s)000000"; fi
}

step() {
  local name="$1" t0 rc=0
  shift
  t0="$(_step_now_us)"
  "$@" || rc=$?
  echo "step $name $(( ($(_step_now_us) - t0) / 1000 ))ms rc=$rc"
  return "$rc"
}
