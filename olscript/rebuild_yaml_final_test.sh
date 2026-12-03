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
# GROUPING LOGIC (important):
#   The forward script's index counter is keyed on "${env}_${serverIP}", so
#   the index resets to 0 for EVERY distinct serverIP within an environment.
#   That means the SAME variable name, e.g. "UAT[0].serverHost", can exist
#   more than once -- each occurrence scoped to a DIFFERENT Role (serverHost
#   tag). So we cannot group purely by the parsed (env, idx) from the Name --
#   we must group by (env, idx, role), where role comes from the variable's
#   actual Role scope. That's the real unique key for "one server entry".
#
# SERVER IP RESOLUTION (best effort):
#   serverHost is registered as a Role/tag on an Octopus deployment target
#   (confirmed by the forward script's is_valid_role check). We look up
#   deployment targets per space/environment/role and try to pull an IP or
#   host out of Endpoint.Uri / Endpoint.Host. This can come back as a
#   hostname instead of a raw IP (or nothing at all, for cloud targets) --
#   always double check what lands in serverIP.
#
# UNRECOVERABLE FIELDS:
#   releaseBranch, serverCredId, downloadPath, deployScript are never
#   pushed to Octopus by the forward script at all -- they always come
#   back as null, with no possible lookup.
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
    # 'role' comes from the variable's actual Scope.Roles (the serverHost
    # tag) -- NOT from the name -- because idx alone can collide across
    # different physical servers (see header comment above).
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
    # Group by (env, idx, role) -- one group = one real server entry.
    # Split plain fields from backup[j]/copy[k] array fields and
    # reassemble the nested structure matching the original YAML shape.
    doc_json=$(echo "$flat_json" | jq '
        def arrmatch(f):
          f | capture("^(?<arr>backup|copy)\\[(?<aidx>[0-9]+)\\]\\.(?<sub>sourcePath|desgPath)$");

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
                          .arrays[$am.arr][($am.aidx | tostring)][$am.sub] = $item.value
                        end
                    )
                  ) as $grouped
                  | {
                      env: $env,
                      serverHost: ($grouped.simple.serverHost // ""),
                      serverIP: null,
                      userId: ($grouped.simple.userId // ""),
                      serviceName: ($grouped.simple.serviceName // ""),
                      stop: ($grouped.simple.stop // ""),
                      start: ($grouped.simple.start // ""),
                      backup: (
                        ($grouped.arrays.backup // {})
                        | to_entries | sort_by(.key | tonumber)
                        | map(.value | {sourcePath: (.sourcePath // ""), desgPath: (.desgPath // "")})
                      ),
                      copy: (
                        ($grouped.arrays.copy // {})
                        | to_entries | sort_by(.key | tonumber)
                        | map(.value | {sourcePath: (.sourcePath // ""), desgPath: (.desgPath // "")})
                      )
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
    echo "NOTE: releaseBranch, serverCredId, downloadPath, deployScript are omitted"
    echo "      from the output entirely (never stored in Octopus by the forward script)."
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
