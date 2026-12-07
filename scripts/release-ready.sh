#!/usr/bin/env bash
# Before Nick merges a CI branch of the publish folder into main and tags it:
# is the branch pushed as it is here, and did CI pass for exactly that commit?
#
#   scripts/release-ready.sh            # ci-windows
#   scripts/release-ready.sh ci-windows v0.3.3
#
# Green means the last run of each gating workflow for the branch's head
# commit finished with success on its first attempt: CI, Terminal window,
# Weekly, Agents, full Machine, User profiles and the recent Pipeline self-test,
# with their required jobs and steps. A run for an earlier commit, or one that
# passed only when re-run, does not count for those checks. The Windows
# Get-Content terminal benchmark must also show complete output for this SHA.
# On green it prints the merge and tag commands; it runs none of them.
set -euo pipefail
branch=${1:-ci-windows}
version=${2:-vX.Y.Z}
repo=${SP_PUBLISH_REPO:-NMar33/slightly-parallel}
here="$(cd "$(dirname "$0")/.." && pwd)"
publish="${SP_PUBLISH:-$(dirname "$(dirname "$here")")/slightly_parallel}"
[[ -d $publish/.git ]] || { echo "no publish folder at $publish" >&2; exit 1; }
command -v gh >/dev/null || { echo "gh (the GitHub CLI) is needed to read the CI runs" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is needed to verify the completed jobs" >&2; exit 1; }

cd "$publish"
sha=$(git rev-parse -q --verify "refs/heads/$branch") || { echo "no branch $branch in $publish" >&2; exit 1; }
remote=$(git ls-remote github "refs/heads/$branch" | cut -f1)
[[ $remote == "$sha" ]] || { echo "$branch here is ${sha:0:7}, on GitHub ${remote:0:7}: push it (or pull) first" >&2; exit 1; }

# passed WORKFLOW NAME: the last run of WORKFLOW for $sha completed with
# success on its first attempt; otherwise say why and stop. Sets $id.
passed() {
  local workflow=$1 name=$2 extra=${3:-} profile="" run status conclusion attempt
  case "$workflow" in
    ci.yml) profile='CI (full)' ;;
    # The twelve weekly jobs, not a run titled «Store series» (the series
    # alone, by hand or nightly), «Batch …» or «Coverage map» (by hand), or
    # another run of this file.
    weekly.yml) profile='Weekly' ;;
    agents.yml) profile='Agents (core, pinned)' ;;
    machine.yml) profile='Machine (full)' ;;
  esac
  local format='"\(.databaseId) \(.status) \(.conclusion)"'
  if [[ -n $profile ]]; then
    run=$(gh run list --repo "$repo" --workflow "$workflow" --branch "$branch" --commit "$sha" --limit 40 \
      --json databaseId,status,conclusion,displayTitle --jq ".[] | select(.displayTitle == \"$profile\") | $format" | sed -n '1p')
  else
    run=$(gh run list --repo "$repo" --workflow "$workflow" --branch "$branch" --commit "$sha" --limit 40 \
      --json databaseId,status,conclusion,displayTitle \
      --jq ".[] | select(.displayTitle | startswith(\"Pipeline probe \") | not) | $format" | sed -n '1p')
  fi
  # (.[] and not .[0]: no run at all prints nothing, where .[0] printed
  # "null null null" and the script said the run was "still null".)
  [[ -n $run ]] || { echo "no $name run for ${sha:0:7}: gh workflow run $workflow --repo $repo --ref $branch$extra" >&2; exit 1; }
  read -r id status conclusion <<<"$run"
  if [[ $status != completed ]]; then
    echo "$name run $id for ${sha:0:7} is still $status" >&2; exit 1
  fi
  if [[ $conclusion != success ]]; then
    echo "$name run $id for ${sha:0:7} ended: $conclusion — see gh run view $id --repo $repo" >&2; exit 1
  fi
  # A run that passed only on a re-run ("Re-run failed jobs") hides a failure:
  # a flaky test or a flaky system. It does not count; push again for a clean run.
  attempt=$(gh api "repos/$repo/actions/runs/$id" --jq .run_attempt)
  if [[ $attempt != 1 ]]; then
    echo "$name run $id for ${sha:0:7} passed on attempt $attempt: a re-run does not count. Find what failed the first attempt (gh run view $id --attempt 1 --repo $repo), fix it, and push again" >&2; exit 1
  fi
}

workflows=(ci.yml terminal.yml weekly.yml agents.yml machine.yml user-profiles.yml pipeline-self-test.yml)
labels=(CI 'Terminal window' Weekly Agents 'Machine full' 'User profiles' 'Pipeline self-test')
ids=()
for i in "${!workflows[@]}"; do
  extra=""
  [[ ${workflows[i]} != machine.yml ]] || extra=" -f full=true"
  passed "${workflows[i]}" "${labels[i]}" "$extra"
  if [[ ${workflows[i]} == pipeline-self-test.yml ]]; then
    created=$(gh api "repos/$repo/actions/runs/$id" --jq .created_at)
    if ! python3 -c 'from datetime import UTC, datetime, timedelta
import sys
created = datetime.fromisoformat(sys.argv[1])
sys.exit(not timedelta() <= datetime.now(UTC) - created <= timedelta(days=8))' "$created"; then
      echo "Pipeline self-test run $id is outside the last eight days. Run it again for ${sha:0:7}." >&2
      exit 1
    fi
  fi
  ids+=("$id")
done
for i in "${!workflows[@]}"; do
  jobs=$(gh api "repos/$repo/actions/runs/${ids[i]}/attempts/1/jobs?per_page=100")
  if ! python3 "$here/scripts/ci/release_jobs.py" "${workflows[i]}" "$sha" <<<"$jobs"; then
    echo "${labels[i]} run ${ids[i]} for ${sha:0:7} did not prove the required checks" >&2
    exit 1
  fi
  # A train counts a test that passed on Playwright's own retry as green; a
  # release does not: only the first attempt of a test counts here too.
  if [[ ${workflows[i]} == ci.yml || ${workflows[i]} == terminal.yml ]]; then
    listed=$(python3 "$here/scripts/ci/release_jobs.py" --job-ids <<<"$jobs") || exit 1
    flaky=""
    while IFS=$'\t' read -r job name; do
      [[ -n $job ]] || continue
      notes=$(gh api "repos/$repo/check-runs/$job/annotations") || {
        echo "${labels[i]} run ${ids[i]}: the annotations of job $name could not be read, so flaky tests cannot be ruled out" >&2; exit 1; }
      found=$(python3 "$here/scripts/ci/release_jobs.py" --flaky "$name" <<<"$notes") || exit 1
      [[ -z $found ]] || flaky+="$found"$'\n'
    done <<<"$listed"
    if [[ -n $flaky ]]; then
      echo "${labels[i]} run ${ids[i]} for ${sha:0:7} had tests that failed and passed only on Playwright's retry. For a release only the first attempt counts: fix them and push again." >&2
      printf '%s' "$flaky" | sed 's/^/  /' >&2
      exit 1
    fi
  fi
  echo "${labels[i]} run ${ids[i]} passed the required checks on the first attempt."
done

check_terminal_bench() (
  local workflow=terminal-bench.yml bench_id scratch
  bench_id=$(gh run list --repo "$repo" --workflow "$workflow" --branch "$branch" \
    --event workflow_dispatch --limit 40 --json databaseId,status,conclusion,displayTitle,headSha,event \
    | python3 "$here/scripts/ci/release_bench.py" select "$sha") || return 1
  if ! gh api "repos/$repo/actions/runs/$bench_id/jobs?per_page=100" \
    | python3 "$here/scripts/ci/release_jobs.py" "$workflow" "$sha"; then
    echo "run $bench_id did not prove the required jobs" >&2
    return 1
  fi
  scratch=$(mktemp -d) || return 1
  trap 'rm -rf -- "$scratch"' EXIT
  if ! gh run download "$bench_id" --repo "$repo" --name output-trials-windows --dir "$scratch" \
    || ! python3 "$here/scripts/ci/release_bench.py" trials "$scratch/output-trials.json"; then
    echo "run $bench_id did not prove the required output paths" >&2
    return 1
  fi
  echo "$bench_id"
)

if ! bench=$(check_terminal_bench 2>&1); then
  echo "Terminal bench for ${sha:0:7}: ${bench//$'\n'/ }; gh workflow run terminal-bench.yml --repo $repo --ref $branch -f output_ladder=true -f output_content=true" >&2
  exit 1
fi
echo "Terminal bench run ${bench##*$'\n'} passed the Windows Get-Content checks."
echo "Compare the visible Get-Content median with the last release as a manual check. More than 20% slower blocks release."

echo "$branch ${sha:0:7}: ready to release."
cat <<EOF
cd "$publish"
git checkout master
git merge --ff-only $branch
git tag -a $version -m "Slightly Parallel $version"
git push github master:main
git push github $version
EOF
