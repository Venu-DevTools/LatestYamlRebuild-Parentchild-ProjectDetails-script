#!/bin/bash

set -euo pipefail

###############################################################################
# OCTOPUS DEPLOY CONFIGURATION
###############################################################################

OCTOPUS_URL=""
OCTOPUS_API_KEY=""

###############################################################################
# SPACES TO PROCESS
#
# Add as many spaces as required.
###############################################################################

SPACES=(
  "CIAM" "CRS" "CTS" "DIRECT_ACQUIRING" "EFTPOS" "ENETS" "MPORTAL" "NBS" "NETS_ADMIN_PORTAL" "NFP" "NFPM" "NFS" "OTS" "QR" "REFUND_ENGINE" "STIP" "SVFG" "TIS" "UPOS" "UPOSDA" )




###############################################################################
# OCTOPUS API GET FUNCTION
###############################################################################

api_get() {
    local endpoint="$1"

    curl -kfsS \
        -H "X-Octopus-ApiKey: ${OCTOPUS_API_KEY}" \
        -H "Accept: application/json" \
        "${OCTOPUS_URL}${endpoint}"
}

###############################################################################
# GET ALL OCTOPUS SPACES
###############################################################################

echo "Fetching Octopus spaces..."

SPACES_JSON=$(api_get "/api/spaces/all")

###############################################################################
# INITIALIZE GRAND TOTALS
###############################################################################

SN=1

TOTAL_PARENT_COUNT=0
TOTAL_CHILD_COUNT=0
TOTAL_PROJECT_COUNT=0

###############################################################################
# TABLE HEADER
###############################################################################

printf "\n"

printf "%-4s | %-15s | %-14s | %-13s | %-13s\n" \
    "S/N" \
    "Space" \
    "Parent[System]" \
    "Child[Modules]" \
    "Total"

printf '%*s\n' 70 '' | tr ' ' '-'

###############################################################################
# PROCESS EACH SPACE
###############################################################################

for SPACE_NAME in "${SPACES[@]}"; do

    ###########################################################################
    # FIND SPACE ID
    ###########################################################################

    SPACE_ID=$(
        echo "${SPACES_JSON}" |
        jq -r --arg SPACE_NAME "${SPACE_NAME}" '
            .[]
            | select(.Name == $SPACE_NAME)
            | .Id
        '
    )

    ###########################################################################
    # SPACE NOT FOUND
    ###########################################################################

    if [[ -z "${SPACE_ID}" || "${SPACE_ID}" == "null" ]]; then

        printf "%-4s | %-15s | %-14s | %-13s | %-13s\n" \
            "${SN}" \
            "${SPACE_NAME}" \
            "NOT FOUND" \
            "-" \
            "-"

        ((SN+=1))

        continue
    fi

    ###########################################################################
    # GET ALL PROJECTS FOR THIS SPACE
    ###########################################################################

    PROJECTS_JSON=$(
        api_get "/api/${SPACE_ID}/projects/all"
    )

    ###########################################################################
    # GET ALL PROJECT GROUPS FOR THIS SPACE
    ###########################################################################

    PROJECT_GROUPS_JSON=$(
        api_get "/api/${SPACE_ID}/projectgroups/all"
    )

    ###########################################################################
    # INITIALIZE COUNTERS FOR CURRENT SPACE
    ###########################################################################

    PARENT_COUNT=0
    CHILD_COUNT=0

    ###########################################################################
    # LOOP THROUGH ALL PROJECTS
    #
    # If Project.Name == ProjectGroup.Name
    #       -> Parent Project
    #
    # If Project.Name != ProjectGroup.Name
    #       -> Child Project
    ###########################################################################

    while IFS= read -r PROJECT_NAME; do

        # Ignore empty project names
        [[ -z "${PROJECT_NAME}" ]] && continue

        #######################################################################
        # CHECK IF PROJECT NAME MATCHES A PROJECT GROUP NAME
        #######################################################################

        if echo "${PROJECT_GROUPS_JSON}" |
            jq -e --arg PROJECT_NAME "${PROJECT_NAME}" '
                any(.[]; .Name == $PROJECT_NAME)
            ' >/dev/null; then

            ((PARENT_COUNT+=1))

        else

            ((CHILD_COUNT+=1))

        fi

    done < <(
        echo "${PROJECTS_JSON}" |
        jq -r '.[].Name'
    )

    ###########################################################################
    # CALCULATE TOTAL PROJECTS FOR CURRENT SPACE
    ###########################################################################

    TOTAL_PROJECTS=$((PARENT_COUNT + CHILD_COUNT))

    ###########################################################################
    # ADD CURRENT SPACE COUNTS TO GRAND TOTAL
    ###########################################################################

    TOTAL_PARENT_COUNT=$((TOTAL_PARENT_COUNT + PARENT_COUNT))
    TOTAL_CHILD_COUNT=$((TOTAL_CHILD_COUNT + CHILD_COUNT))
    TOTAL_PROJECT_COUNT=$((TOTAL_PROJECT_COUNT + TOTAL_PROJECTS))

    ###########################################################################
    # PRINT CURRENT SPACE RESULT
    ###########################################################################

    printf "%-4s | %-15s | %-14s | %-13s | %-13s\n" \
        "${SN}" \
        "${SPACE_NAME}" \
        "${PARENT_COUNT}" \
        "${CHILD_COUNT}" \
        "${TOTAL_PROJECTS}"

    ((SN+=1))

done

###############################################################################
# GRAND TOTAL
###############################################################################

printf '%*s\n' 70 '' | tr ' ' '-'

printf "%-4s | %-15s | %-14s | %-13s | %-13s\n" \
    "" \
    "Total" \
    "${TOTAL_PARENT_COUNT}" \
    "${TOTAL_CHILD_COUNT}" \
    "${TOTAL_PROJECT_COUNT}"

printf '%*s\n' 70 '' | tr ' ' '-'

###############################################################################
# COMPLETED
###############################################################################

echo "Completed."
