#!/bin/bash
#
# rebuild_yaml.sh
# ----------------
# Reconstructs the onboarding YAML template from Octopus Deploy project
# variables that were created by the "YAML -> Octopus variables" onboarding
# script.
#
# USAGE:
#   ./rebuild_yaml.sh [csvfile] [outdir]
#
#   csvfile  - default "projects.csv". Each line: spaceName,projectName
#              (lines starting with # are skipped)
#   outdir   - default "." (current directory)
#
# OUTPUT:
#   Writes <projectName>.yaml into outdir for every row in the CSV.
#
# SUPPORTED VARIABLE FORMATS (both handled, even in the same project):
#
#   OLD  : SIT[0].backup[0].sourcePath
#          SIT[0].copy[1].desgPath
#          -> backup: / copy: are plain lists
#
#   NEW  : SIT[0].backup.binary[0].sourcePath
#          SIT[0].copy.config[1].desgPath
#          -> backup: / copy: are maps of lists, keyed by the group name
#             in the middle (binary, config, ... any name works)
#
# GROUPING LOGIC (important):
#   The forward script's index counter is keyed on "${env}_${serverIP}", so
#   the index resets to 0 for EVERY distinct serverIP within an environment.
#   That means the SAME variable name, e.g. "UAT[0].serverHost", can exist
#   more than once -- each occurrence scoped to a DIFFERENT Role (serverHost
#   tag). So we group by (env, idx, role), where role comes from the
#   variable's actual Role scope. That's the real unique key for "one server
#   entry".
#
# SERVER IP RESOLUTION (best effort):
#   serverHost is registered as a Role/tag on an Octopus deployment target.
#   We look up deployment targets per space/environment/role and try to pull
#   an IP or host out of the endpoint URI. This can come back as a hostname
#   instead of a raw IP (or nothing at all) -- always double check serverIP.
#
# OPTIONAL FIELDS:
#   serverCredId, downloadPath, deployScript are emitted ONLY if a matching
#   variable (e.g. SIT[0].downloadPath) exists in Octopus. Otherwise they
#   are omitted. releaseBranch is never recoverable.
#
# REQUIRES: octopus CLI (logged in / API key set), jq (1.6+), mikefarah's yq (v4+)

set -euo pipefail

declare -A TARGETS_CACHE   # spaceName -> deployment-target list JSON (cached)

# Build a lookup map: "ENV|ROLE" -> best-effort IP/host string, for a space.
get_ip_map() {
    local spaceName=$1

    if [[ -z "${TARGETS_CACHE[$spaceName]:-}" ]]; then
        echo "Fetching deployment targets for space '$spaceName'..." >&2
        TARGETS_CACHE[$spaceName]=$(octopus deployment-target list \
            --space "$spaceName" \
            --output-format json)
    fi

    echo "${TARGETS_CACHE[$spaceName]}" | jq '
        reduce .[] as $t (
            {};
            reduce (($t.Environments // []))[] as $env (
                .;
                reduce (($t.Roles // []))[] as $role (
                    .;
                    .["\($env)|\($role)"] = (
                        $t.EndpointDetails.URI // null
                    )
                )
            )
        )
    '
}

process_project() {
    local spaceName=$1
    local projectName=$2
    local outdir=$3

    echo ""
    echo "=== Rebuilding YAML for project '$projectName' (space: $spaceName) ==="

    echo "Fetching project variables from Octopus..."
    raw_json=$(octopus project variables list \
        --space "$spaceName" \
        --project "$projectName" \
        --output-format json)

    if [[ -z "$raw_json" || "$raw_json" == "null" ]]; then
        echo "No variables returned for '$projectName'. Skipping."
        return 1
    fi

    # ---- Step 1: flatten ---------------------------------------------
    # Turn each Octopus variable into {env, idx, role, field, value}.
    # 'field' is everything after "ENV[n]." e.g.
    #   serverHost | backup[0].sourcePath | backup.binary[0].sourcePath
    flat_json=$(echo "$raw_json" | jq '
        [
          .[]
          | select(.Name != null)
          | (.Name | capture("^(?<env>[A-Za-z0-9]+)\\[(?<idx>[0-9]+)\\]\\.(?<field>.+)$")) as $m
          | select($m != null)
          | {
              env: $m.env,
              idx: ($m.idx | tonumber),
              role: ((.Scope.Roles // []) | if length > 0 then .[0].Name else "" end),
              field: $m.field,
              value: (.Value // "")
            }
        ]
    ')

    matched_count=$(echo "$flat_json" | jq 'length')
    if [[ "$matched_count" -eq 0 ]]; then
        echo "No variables matched the onboarding naming pattern for '$projectName'."
        return 0
    fi
    echo "Matched $matched_count onboarding-pattern variable(s)."

    # ---- Step 2: group + rebuild ---------------------------------------
    doc_json=$(echo "$flat_json" | jq '
        # Matches BOTH:
        #   backup[0].sourcePath          (old: no group  -> grp = null)
        #   backup.binary[0].sourcePath   (new: group     -> grp = "binary")
        def arrmatch(f):
          f | capture("^(?<arr>backup|copy)(?:\\.(?<grp>[A-Za-z0-9_]+))?\\[(?<aidx>[0-9]+)\\]\\.(?<sub>sourcePath|desgPath)$");

        # {"0": {...}, "1": {...}} -> [ {sourcePath, desgPath}, ... ] ordered by index
        def build_list:
          to_entries
          | sort_by(.key | tonumber)
          | map(.value | {sourcePath: (.sourcePath // ""), desgPath: (.desgPath // "")});

        # Input: {"<grp or empty string>": {"<idx>": {...}}}
        #   only "" group      -> old format -> plain list
        #   named group(s)     -> new format -> map: {binary: [...], config: [...]}
        #   nothing            -> []
        def finalize:
          (. // {}) as $a
          | ($a | keys) as $k
          | if ($k | length) == 0 then []
            elif $k == [""] then ($a[""] | build_list)
            else (
              $a
              | with_entries(select(.key != ""))
              | to_entries
              | sort_by(.key)
              | map({key: .key, value: (.value | build_list)})
              | from_entries
            )
            end;

        # include an optional simple field only if it exists in Octopus
        def opt($s; $k):
          if $s[$k] != null then {($k): $s[$k]} else {} end;

        {
          onboarding: {
            servers: (
              group_by([.env, .idx, .role])
              | map(
                  (.[0].env) as $env
                  | (reduce .[] as $item (
                      {simple: {}, arrays: {}};
                      (arrmatch($item.field) // null) as $am
                      | if $am == null then
                          .simple[$item.field] = $item.value
                        else
                          .arrays[$am.arr][($am.grp // "")][($am.aidx | tostring)][$am.sub] = $item.value
                        end
                    )
                  ) as $grouped
                  | $grouped.simple as $s
                  | {
                      env: $env,
                      serverHost: ($s.serverHost // ""),
                      serverIP: null,
                      userId: ($s.userId // "")
                    }
                  + opt($s; "serverCredId")
                  + opt($s; "downloadPath")
                  + {
                      serviceName: ($s.serviceName // ""),
                      stop: ($s.stop // ""),
                      start: ($s.start // "")
                    }
                  + opt($s; "deployScript")
                  + {
                      backup: ($grouped.arrays.backup | finalize),
                      copy:   ($grouped.arrays.copy   | finalize)
                    }
                )
              | sort_by([.env, .serverHost])
            )
          }
        }
    ')

    # ---- Step 3: best-effort serverIP fill from deployment targets -----
    ip_map_json=$(get_ip_map "$spaceName")

    doc_json=$(echo "$doc_json" | jq --argjson ipmap "$ip_map_json" '
        .onboarding.servers |= map(
            . as $s
            | ($ipmap["\($s.env)|\($s.serverHost)"] // null) as $raw
            | (
                if $raw == null then null
                elif ($raw | test("^\\w+://")) then
                  ($raw | capture("^\\w+://(?<host>[^:/]+)").host)
                else
                  $raw
                end
              ) as $ip
            | .serverIP = $ip
        )
    ')

    # ---- Step 4: JSON -> YAML -------------------------------------------
    mkdir -p "$outdir"
    outfile="${outdir%/}/${projectName}.yaml"

    echo "$doc_json" | yq -p json -o yaml '.' > "$outfile"

    server_count=$(echo "$doc_json" | jq '.onboarding.servers | length')
    resolved_count=$(echo "$doc_json" | jq '[.onboarding.servers[] | select(.serverIP != null)] | length')
    echo "Wrote $outfile ($server_count server entries)"
    echo "serverIP resolved for $resolved_count / $server_count entries from deployment targets (verify these -- may be hostnames, not raw IPs)."
    echo "NOTE: serverCredId / downloadPath / deployScript are only written if present as Octopus variables; releaseBranch is never recoverable."
}

# ---- Main: read CSV of spaceName,projectName --------------------------
csvfile="${1:-projects.csv}"
outdir="${2:-.}"

if [[ ! -f "$csvfile" ]]; then
    echo "CSV file '$csvfile' not found."
    exit 1
fi

while IFS=, read -r spaceName projectName; do
    [[ -z "$spaceName" || "$spaceName" =~ ^# ]] && continue
    spaceName=$(echo "$spaceName" | xargs)
    projectName=$(echo "$projectName" | xargs)
    process_project "$spaceName" "$projectName" "$outdir"
done < "$csvfile"
