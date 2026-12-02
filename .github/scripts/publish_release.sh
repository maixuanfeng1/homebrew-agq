#!/usr/bin/env bash
set -euo pipefail

tag=$GITHUB_REF_NAME
repo=$GITHUB_REPOSITORY
assets=("$1"/*.whl "$1"/*.tar.gz "$1/SHA256SUMS.txt")

release_state() {
    gh api --paginate "repos/$repo/releases" --jq '.[] | [.tag_name, .id, .draft] | @tsv' |
        awk -v tag="$tag" -F '\t' '$1 == tag { print $2 "\t" $3 }'
}

state=$(release_state)
if [[ -z $state ]]; then
    gh release create "$tag" --repo "$repo" --verify-tag --draft --title "agq $tag" --generate-notes
    state=$(release_state)
    # A new draft can take a few seconds to appear in the release list.
    for delay in 1 2 4 8; do
        [[ -z $state ]] || break
        sleep "$delay"
        state=$(release_state)
    done
fi
IFS=$'\t' read -r release_id draft <<< "$state"
if [[ ! $release_id =~ ^[0-9]+$ || $state == *$'\n'* ]]; then
    echo "Expected one release for $tag." >&2
    exit 1
fi
if [[ $draft == false ]]; then
    echo "$tag is already published."
    exit 0
fi
[[ $draft == true ]]

release_assets() {
    gh api --paginate "repos/$repo/releases/$release_id/assets" --jq '.[] | [.name, .digest] | @tsv'
}

asset_digest() {
    awk -v name="$1" -F '\t' '$1 == name { print $2 ? $2 : "unknown" }' <<< "$uploaded"
}

uploaded=$(release_assets)
for asset in "${assets[@]}"; do
    [[ -f $asset ]]
    existing=$(asset_digest "${asset##*/}")
    if [[ -n $existing && $existing != "sha256:$(sha256sum "$asset" | cut -d ' ' -f 1)" ]]; then
        echo "Existing asset digest mismatch for ${asset##*/}. Release remains a draft." >&2
        exit 1
    fi
done
for asset in "${assets[@]}"; do
    if [[ -z $(asset_digest "${asset##*/}") ]]; then
        gh release upload "$tag" "$asset" --repo "$repo"
    fi
done

uploaded=$(release_assets)
for asset in "${assets[@]}"; do
    expected=$(sha256sum "$asset" | cut -d ' ' -f 1)
    if [[ $(asset_digest "${asset##*/}") != "sha256:$expected" ]]; then
        echo "Asset digest mismatch for ${asset##*/}. Release remains a draft." >&2
        exit 1
    fi
done
gh release edit "$tag" --repo "$repo" --verify-tag --draft=false
