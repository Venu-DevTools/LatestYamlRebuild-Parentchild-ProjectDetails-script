#!/bin/bash
set -euo pipefail

##############################################################################
# generate_projects_csv.sh
#
# For each Octopus Space listed below, lists every Project in that space,
# skips any Project whose name exactly matches a Project Group name in the
# SAME space, and writes the rest to a CSV as:
#     spaceName,projectName
#
# Usage:
#   ./generate_projects_csv.sh [outputFile]
#   (outputFile defaults to projectsdetails.csv)
##############################################################################

# ---- EDIT THIS: list of Octopus Spaces to process ----
spaces=("CIAM" "CRS" "CTS" "DIRECT_ACQUIRING" "EFTPOS" "ENETS" "MPORTAL" "NBS" "NETS_ADMIN_PORTAL" "NFP"
"NFPM" "NFS" "OTS" "QR" "REFUND_ENGINE" "STIP" "SVFG" "TIS" "UPOS" "UPOSDA")
# --------------------------------------------------------

outputFile=${1:-projectsdetails.csv}
: > "$outputFile"   # create/truncate fresh

# True if $1 exactly matches one line in the newline-separated list $2
isNameInList() {
    local name=$1
    local list=$2
    printf '%s\n' "$list" | grep -Fxq -- "$name"
}

for space in "${spaces[@]}"; do
    echo "🔍 Processing space: $space"

    groupNames=$(
        octopus project-group list \
            --space "$space" \
            --output-format json |
        jq -r '.[].Name'
    )

    projectNames=$(
        octopus project list \
            --space "$space" \
            --output-format json |
        jq -r '.[].Name'
    )

    if [[ -z "$projectNames" ]]; then
        echo "⚠ No projects found in space '$space'. Skipping..."
        continue
    fi

    while IFS= read -r project; do
        if [[ -z "$project" ]]; then continue; fi

        if [[ -n "$groupNames" ]] && isNameInList "$project" "$groupNames"; then
            echo "⚠ Skipping '$project' — matches a project group name in $space"
            continue
        fi

        echo "${space},${project}" >> "$outputFile"
    done <<< "$projectNames"
done

echo "✅ CSV written to: $outputFile"
