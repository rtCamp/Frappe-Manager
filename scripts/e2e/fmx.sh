#!/bin/bash

CreateSite() {
	local siteName="$1"
	local envN="$2"
	info_blue "Creating site: $siteName (Environment: ${envN:-default})"

	if [ ! "${envN:-}" ]; then
		fmx --non-interactive create "$siteName" || {
			info_red "Failed to create site $siteName"
			exit 1
		}
	else
		fmx --non-interactive create "$siteName" --environment "$envN" || {
			info_red "Failed to create site $siteName with environment $envN"
			exit 1
		}
	fi

	info_green "Site created successfully"
	TestSiteReachability "$siteName"
}

TestSiteReachability() {
	local siteName="$1"
	info_blue "Testing reachability for $siteName..."

	if curl -f --retry 20 --retry-max-time 120 --retry-delay 5 --head \
		-H "Host: $siteName" \
		-H "Cache-Control: no-cache,no-store" \
		http://localhost:80; then
		info_green "Site $siteName is reachable"
	else
		info_red "Site $siteName is not reachable"
		exit 1
	fi
}

DeleteSite() {
	local siteName="$1"
	echo "Delete SiteName: $siteName"
	fmx --non-interactive delete "$siteName" --yes
}

GetInfoSite() {
	local siteName="$1"
	echo "Info SiteName: $siteName"
	fmx --non-interactive info "$siteName"
}

ListSites() {
	echo "List Sites"
	fmx --non-interactive list
}

StartSite() {
	local siteName="$1"
	echo "Start SiteName: $siteName"
	fmx --non-interactive start "$siteName"
}

StopSite() {
	local siteName="$1"
	echo "Stop SiteName: $siteName"
	fmx --non-interactive stop "$siteName"
}
