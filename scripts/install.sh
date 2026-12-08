#!/bin/bash
PS4='+\[\033[0;33m\](\[\033[0;36m\]${BASH_SOURCE##*/}:${LINENO}\[\033[0;33m\])\[\033[0m\] '

# Function to setup log file with proper permissions
setup_logfile() {
	local log_dir
	if [ -n "$FMX_INSTALL_AS_USER" ]; then
		# Child process runs as the target user — write to their home dir (always writable)
		log_dir="$HOME"
	else
		# Root/non-root process — write next to where the user invoked the script
		log_dir="$PWD"
	fi

	local logname="$log_dir/fm-install-$(date +"%Y%m%d_%H%M%S").log"
	touch "$logname"
	# 600: the log records every command this script runs, which is nobody else's business.
	chmod 600 "$logname"

	echo "$logname"
}

LOGFILE=$(setup_logfile)

exec {BASH_XTRACEFD}>>"$LOGFILE"
set -ex

print_in_color() {
	local color="$1"
	shift
	if [[ -z ${NO_COLOR+x} ]]; then
		printf "$color%b\e[0m\n" "$*"
	else
		printf "%b\n" "$*"
	fi
}

red() { print_in_color "\e[31m" "$*"; }
green() { print_in_color "\e[32m" "$*"; }
yellow() { print_in_color "\e[33m" "$*"; }
blue() { print_in_color "\e[34m" "$*"; }
magenta() { print_in_color "\e[35m" "$*"; }
cyan() { print_in_color "\e[36m" "$*"; }
bold() { print_in_color "\e[1m" "$*"; }

info_blue() {
	echo -e $'\U0001F6A7' "$(blue "$*")"
}

info_green() {
	echo "$(cyan '=>') $(green "$*")"
}

info_yellow() {
	echo "$(cyan '=>') $(yellow "$*")"
}

info_red() {
	echo "$(red 'X') $(red "$*")"
}

# Root runs the command directly; anyone else goes through sudo and answers its own prompt.
# No password is ever held or piped, which is what keeps this script free of a secret to leak.
run_sudo() {
	if [ "$(id -u)" -eq 0 ]; then
		"$@"
	else
		sudo "$@"
	fi
}

# A privileged step the caller cannot complete is refused BEFORE anything is installed, with
# the commands someone who has root can run, rather than failing halfway through.
have_privilege() {
	if [ "$(id -u)" -eq 0 ]; then
		return 0
	fi
	if sudo -n true 2>/dev/null; then
		return 0
	fi
	if [ "$NON_INTERACTIVE" = true ] || ! has_tty; then
		return 1
	fi
	sudo -v 2>/dev/null
}

cleanup() {
	local exit_code=$?
	info_green "Log: $LOGFILE"
	if [ "$OS" == "Linux" ] && [ "$NAME" == "Ubuntu" ]; then
		info_green "Please log out and log back from the current shell for linux group changes to take effect."
	fi
	exit $exit_code
}

trap cleanup EXIT

show_help() {
	cat <<EOF
Frappe Manager Installation Script

USAGE:
    As root:     $(basename "$0") [--username <name>] [--ssh-key-from-github <user>] [--with-docker] [--dev] [--branch <name>] [--force] [--non-interactive] [--help]
    As non-root: $(basename "$0") [--ssh-key-from-github <user>] [--with-docker] [--dev] [--branch <name>] [--force] [--non-interactive] [--help]

DESCRIPTION:
    Installs the fmx CLI (and the old 'fm' name, which still works but prints a deprecation
    warning and will be withdrawn in a later release). Docker is NOT installed unless you ask
    for it with --with-docker; without it, a machine that has no Docker is told which options
    it has. Run as root on a fresh server to create the user fmx will run as.

OPTIONS:
    --username <name>      User to create or configure when running as root (default: 'frappe').
                           Only valid when running as the root user.  Env: FMX_INSTALL_USERNAME
    --non-interactive      Skip all prompts and use provided or default values.
                           Implied when stdin is not a terminal (e.g. piped execution).  Env: FMX_INSTALL_NON_INTERACTIVE
    --ssh-key-from-github <user>
                           Append the public keys from https://github.com/<user>.keys to the
                           account's authorized_keys. Existing keys are kept and duplicates
                           skipped. As root this targets the user being created, which is how
                           you reach a server whose new account has no password. This trusts
                           GitHub as the key source over TLS at install time, with no pinning.  Env: FMX_INSTALL_SSH_KEY_FROM_GITHUB
    --dev                  Install from the 'develop' branch instead of PyPI.
                           Re-running with --dev always replaces an existing stable install.  Env: FMX_INSTALL_DEV
    --branch <name>        Install fmx from a specific git branch (implies --dev, default: 'develop').  Env: FMX_INSTALL_BRANCH
    --with-docker          Also install Docker (Docker Desktop on macOS, Docker Engine on Ubuntu).
                           Omitted, the script installs fmx only and names your options.  Env: FMX_INSTALL_WITH_DOCKER
    --force                Force reinstall/update of all components, ignoring current versions.  Env: FMX_INSTALL_FORCE
    --help                 Show this help message.

NOTES:
    - For Ubuntu: log out and back in after install for Docker group changes to take effect.
    - For macOS: complete Docker Desktop setup before using fmx.
    - Installation log: written to the current directory (root/non-root run), or to the user's home directory (child re-run).

EXAMPLES:
    # Interactive install as root (prompts for the username to create)
    $(basename "$0")

    # Non-interactive install as root with defaults
    $(basename "$0") --non-interactive

    # Install fmx and Docker together
    $(basename "$0") --with-docker

    # Install development version (replaces stable if already installed)
    $(basename "$0") --dev

    # Install from a specific branch
    $(basename "$0") --branch my-feature-branch

    # Install development version as root with custom username
    $(basename "$0") --username myuser --dev

    # Force reinstall everything
    $(basename "$0") --force
EOF
	exit 0
}

show_plan() {
	local running_as_root=false
	if [ "$(id -u)" -eq 0 ] && [ -z "$SUDO_USER" ]; then
		running_as_root=true
	fi

	local fm_label
	if [ "$DEVELOPMENT" = true ]; then
		fm_label="frappe-manager $(yellow "@${BRANCH}") via uv tool"
	else
		fm_label="frappe-manager $(yellow 'latest') via uv tool"
	fi

	local mode_label
	if [ "$FORCE" = true ]; then
		mode_label="$(yellow 'force reinstall all')"
	else
		mode_label="$(green 'smart — skip steps already up-to-date')"
	fi

	echo ""
	echo "  $(bold 'Frappe Manager Installer')"
	echo "  $(cyan '━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━')"
	echo ""
	echo "  $(blue 'Mode:')  $mode_label"
	if [ "$running_as_root" = true ]; then
		echo "  $(blue 'User:')  $(yellow "$USERNAME")"
	fi
	echo ""
	echo "  $(bold 'Steps:')"
	if [ "$running_as_root" = true ]; then
		echo "    $(cyan '›') Create user $(yellow "$USERNAME") $(cyan '(or configure if already exists)')"
		echo "    $(cyan '›') Ensure $(yellow "$USERNAME") is in sudo + docker groups"
	fi
	if [ "$WITH_DOCKER" = true ]; then
		echo "    $(cyan '›') Install Docker $(cyan '(sudo required)')"
	fi
	echo "    $(cyan '›') Install uv"
	if [ "$running_as_root" = true ]; then
		echo "    $(cyan '›') Install $fm_label for $(yellow "$USERNAME")"
	else
		echo "    $(cyan '›') Install $fm_label"
	fi
	echo "    $(cyan '›') Configure PATH and shell completion"
	if [ "$WITH_DOCKER" = false ]; then
		echo ""
		echo "  $(cyan 'Docker is not installed by default; pass --with-docker to add it.')"
	fi
	echo ""
}

prompt_root_config() {
	if [ "$NON_INTERACTIVE" = true ] || ! has_tty; then
		return 0
	fi
	if [ "$(id -u)" -ne 0 ] || [ -n "$SUDO_USER" ]; then
		return 0
	fi

	if [ "$USERNAME_GIVEN" = false ]; then
		printf "  %s [%s]: " "$(blue 'Username')" "$(yellow "$USERNAME")"
		local input
		read -r input || true
		[ -n "$input" ] && USERNAME="$input"
	fi

	echo ""
}

create_user() {
	local username=${1:-frappe}

	if id "$username" >/dev/null 2>&1; then
		info_yellow "User $username already exists — leaving its groups and password alone"
		return
	fi

	info_blue "Creating user $username..."
	useradd -m -s /bin/bash "$username"
	info_green "Created user $username."
}

# The group alone, for the root flow that is NOT installing an engine: the created user still
# needs to reach a socket somebody else's Docker will provide.
ensure_docker_group() {
	local username="$1"
	if ! getent group docker >/dev/null; then
		groupadd docker
	fi
	usermod -aG docker "$username"
	info_green "$username added to the docker group."
}

# Appends the GitHub user's public keys to one account's authorized_keys. APPEND, never
# truncate, and skip a key already present: a re-run must add nothing twice and must never
# cost somebody the key they are currently logged in with.
# `required` ("yes"/"no") decides whether a failed or empty fetch is fatal: in the root flow
# these keys are the ONLY way into a passwordless account, and an empty .keys means a typo'd
# username, which a silently empty authorized_keys would present as success.
install_github_keys() {
	local gh_user="$1" target_user="$2" required="$3"
	local home_dir fetched added=0 total
	home_dir="$(getent passwd "$target_user" | cut -d: -f6)"
	if [ -z "$home_dir" ]; then
		info_red "Cannot place SSH keys: user $target_user has no home directory."
		[ "$required" = yes ] && exit 1
		return 1
	fi

	info_blue "Fetching SSH keys from github.com/${gh_user}..."
	if ! fetched="$(curl --proto '=https' --tlsv1.2 -fsSL "https://github.com/${gh_user}.keys")" || [ -z "$fetched" ]; then
		info_red "No SSH keys found at github.com/${gh_user}.keys (is the username right?)."
		if [ "$required" = yes ]; then
			info_red "Refusing to finish: $target_user has no password, so these keys are its only way in."
			exit 1
		fi
		return 1
	fi

	local ssh_dir="$home_dir/.ssh" keyfile="$home_dir/.ssh/authorized_keys"
	mkdir -p "$ssh_dir"
	touch "$keyfile"
	while IFS= read -r key; do
		[ -z "$key" ] && continue
		# Dedupe on the key MATERIAL (type + base64), never the whole line: the line we write
		# carries a provenance comment that the fetched key does not, so a whole-line compare
		# would miss its own previous run and append a duplicate every time.
		local material
		material="$(printf '%s' "$key" | awk '{print $1, $2}')"
		if ! awk '{print $1, $2}' "$keyfile" | grep -qxF "$material"; then
			# GitHub serves .keys stripped of comments, so an appended key is anonymous unless
			# we say where it came from -- the one thing a reader of this file needs later.
			printf '%s fmx:github.com/%s\n' "$material" "$gh_user" >>"$keyfile"
			added=$((added + 1))
		fi
	done <<<"$fetched"

	# sshd ignores an authorized_keys file that anyone else could write to.
	chmod 700 "$ssh_dir"
	chmod 600 "$keyfile"
	chown -R "$target_user" "$ssh_dir" 2>/dev/null || true

	total="$(grep -c . "$keyfile" || true)"
	info_green "Added $added keys from github.com/${gh_user} (authorized_keys now has $total)"
}

report_root_next_steps() {
	local username="$1"
	echo ""
	if [ -n "$SSH_KEY_FROM_GITHUB" ]; then
		info_green "Created user $username (docker group), reachable with your GitHub keys: ssh $username@<host>"
		echo "   $(blue 'Make it admin:')  usermod -aG sudo $username"
	else
		info_green "Created user $username (docker group). No password is set, so password login is disabled."
		echo "   $(blue 'Set one:')        passwd $username"
		echo "   $(blue 'Add your keys:')  re-run with --ssh-key-from-github <your-github-user>"
		echo "   $(blue 'Make it admin:')  usermod -aG sudo $username"
		echo "   $(blue 'Work as them:')   su - $username"
	fi
}

handle_root() {
	if [ -n "$FMX_INSTALL_AS_USER" ]; then
		return 0
	fi

	# Real root, not sudo: SUDO_USER means a user who already exists is driving this.
	if [ "$(id -u)" -eq 0 ] && [ -z "$SUDO_USER" ]; then
		local username=${1:-frappe}

		create_user "$username"

		if [ -n "$SSH_KEY_FROM_GITHUB" ]; then
			install_github_keys "$SSH_KEY_FROM_GITHUB" "$username" yes
		fi

		# Root does every privileged step ITSELF, before dropping: the re-exec'd half runs
		# with no way back to root, which is the point -- it holds no password and the user
		# it runs as is not in sudo.
		if [ "$WITH_DOCKER" = true ]; then
			install_docker_ubuntu "$username"
		else
			ensure_docker_group "$username"
		fi

		local timestamp
		timestamp=$(date +"%Y%m%d_%H%M%S")
		local script_path="/tmp/fm-install-${timestamp}.sh"

		if [[ -f "$0" ]]; then
			cp -f "$0" "$script_path"
		else
			info_yellow "Pipe/process-substitution execution detected. Downloading fresh install script..."
			curl -fsSL "https://raw.githubusercontent.com/rtCamp/Frappe-Manager/${BRANCH:-develop}/scripts/install.sh" \
				-o "$script_path" || {
				info_red "Failed to download install script."
				exit 1
			}
		fi
		chmod +x "$script_path"
		chown "$username" "$script_path"

		export DEBIAN_FRONTEND=noninteractive

		local flags=(--non-interactive)
		[ "$DEVELOPMENT" = true ] && flags+=(--dev)
		[ "$BRANCH_GIVEN" = true ] && flags+=(--branch "$BRANCH")
		[ "$FORCE" = true ] && flags+=(--force)

		info_blue "Installing fmx as $username..."
		# No --with-docker in the forwarded flags: the engine is already in, and the
		# unprivileged half must never try a privileged step it cannot complete.
		FMX_INSTALL_AS_USER=1 setpriv --reuid="$username" --regid="$username" --init-groups \
			env HOME="/home/$username" \
			USER="$username" \
			FMX_INSTALL_AS_USER=1 \
			FMX_INSTALL_USERNAME="" \
			FMX_INSTALL_DEV="" \
			FMX_INSTALL_BRANCH="" \
			FMX_INSTALL_FORCE="" \
			FMX_INSTALL_WITH_DOCKER="" \
			FMX_INSTALL_NON_INTERACTIVE="" \
			bash "$script_path" "${flags[@]}"
		local rc=$?

		rm -f "$script_path"
		report_root_next_steps "$username"
		exit $rc
	fi
}

install_fm_dev() {
	info_blue "Installing frappe-manager from branch '${BRANCH}'..."
	uv tool install --python "$PYTHON_VERSION" --force "git+https://github.com/rtCamp/Frappe-Manager.git@${BRANCH}"
	local version
	version=$(uv tool list 2>/dev/null | grep "^frappe-manager" | awk '{print $2}')
	info_green "$(bold "fmx $version") (branch: ${BRANCH}) installed. The old 'fm' name still works but is deprecated and will be withdrawn in a later release."
}

install_fm() {
	local dev=${1:-false}

	if check_fm_version; then
		local version
		version=$(uv tool list 2>/dev/null | grep "^frappe-manager" | awk '{print $2}')
		info_green "Frappe Manager $(bold "$version") is already at latest version."
		return 0
	fi

	if [ "$dev" = true ]; then
		install_fm_dev
	else
		info_blue "Installing frappe-manager..."
		if [ "$FORCE" = true ]; then
			uv tool install --python "$PYTHON_VERSION" --force frappe-manager
		else
			uv tool install --python "$PYTHON_VERSION" frappe-manager
		fi
		local version
		version=$(uv tool list 2>/dev/null | grep "^frappe-manager" | awk '{print $2}')
		info_green "$(bold "fmx $version") installed. The old 'fm' name still works but is deprecated and will be withdrawn in a later release."
	fi
}

has_docker_compose() {
	if command -v docker &>/dev/null; then
		if docker compose version &>/dev/null; then
			return 0
		fi
	fi
	return 1
}

check_docker_version() {
	if [ "$FORCE" = true ]; then
		return 1
	fi

	local required_version="20.10.0"
	if command -v docker >/dev/null 2>&1; then
		# Use 'docker --version' (client-only) — 'docker version' requires daemon
		# access via the docker socket, which the target user may not have yet
		# (group membership doesn't take effect until a new login session).
		local current_version
		current_version=$(docker --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
		if [ -n "$current_version" ] && [ "$(printf '%s\n' "$required_version" "$current_version" | sort -V | head -n1)" = "$required_version" ]; then
			return 0
		fi
	fi
	return 1
}

check_fm_version() {
	if [ "$FORCE" = true ]; then
		return 1
	fi

	if [ "$DEVELOPMENT" = true ]; then
		return 1
	fi

	local current_version
	current_version=$(uv tool list 2>/dev/null | grep "^frappe-manager" | awk '{print $2}' | tr -d 'v')
	if [ -n "$current_version" ]; then
		local latest_version
		latest_version=$(uv pip index versions frappe-manager 2>/dev/null | head -1 | awk -F'[()]' '{print $2}')
		if [ "$current_version" = "$latest_version" ]; then
			return 0
		fi
		return 1
	fi
	return 1
}

check_path_entry() {
	local entry="$1"
	local shellrc="$2"
	if grep -q "^export PATH=.*$entry" "$shellrc" 2>/dev/null; then
		return 0
	fi
	return 1
}

check_shell_completion() {
	local name="$1"
	local shell_type="${SHELL##*/}"
	local completion_file
	case "$shell_type" in
	bash)
		completion_file="$HOME/.bash_completion.d/$name.completion"
		;;
	zsh)
		completion_file="$HOME/.zsh/completion/_$name"
		;;
	esac

	if [ -f "$completion_file" ]; then
		return 0
	fi
	return 1
}

has_tty() {
	if [[ "$(/usr/bin/tty || true)" == "not a tty" ]]; then
		return 1
	else
		return 0
	fi
}

install_homebrew() {
	if ! type brew >/dev/null 2>&1; then
		NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
	else
		info_green "brew is already installed."
	fi
}

# What fmx needs Docker FOR is a daemon it can reach; which implementation provides it is the
# operator's call, so the default run names the choices and installs none of them.
docker_choices_macos() {
	info_yellow "fmx needs Docker and this machine has none. Install one, then re-run this script:"
	echo "     $(bold 'Docker Desktop')   brew install --cask docker"
	echo "     $(bold 'OrbStack')         brew install --cask orbstack   $(cyan '(free for personal use only; a')"
	echo "                       $(cyan "company or freelance seat is \$8/user/month)")"
	echo "     $(bold 'Colima')           brew install colima            $(cyan '(MIT, free for any use)')"
	echo "   Or re-run with $(yellow '--with-docker') to install Docker Desktop now."
}

docker_choices_ubuntu() {
	info_yellow "fmx needs Docker and this machine has none. Install it, then re-run this script:"
	echo "     $(bold 'Docker Engine')    curl -fsSL https://get.docker.com | sh"
	echo "   Or re-run with $(yellow '--with-docker') to install it now (adds Docker's apt repository)."
}

# Asks once, defaults to No, and only where an answer can actually arrive. Returns 0 when the
# caller should go on to install Docker.
offer_docker() {
	if [ "$WITH_DOCKER" = true ]; then
		return 0
	fi
	if [ "$NON_INTERACTIVE" = true ] || ! has_tty; then
		return 1
	fi
	printf "  %s " "$(blue 'Install Docker Desktop now? [y/N]:')"
	local answer
	read -r answer || true
	case "$answer" in
	y | Y | yes | YES) return 0 ;;
	*) return 1 ;;
	esac
}

install_docker_macos() {
	if ! type docker >/dev/null 2>&1; then
		info_blue "Installing Docker Desktop for macOS..."
		install_homebrew
		brew install --cask docker
		INSTALLED_DOCKER_DESKTOP=true
		info_green "Docker Desktop installed."
	else
		info_green "Docker is already provided on this machine."
	fi
}

# Everything an EXISTING engine still needs checked: the group that decides whether this user
# can reach the socket at all, the compose plugin, and the service being up. Separate from the
# install so a machine that already has Docker is repaired without the engine being touched.
ensure_docker_access() {
	# Defaults to the caller, but the root flow names the user it just created: as root,
	# $USER is root, and adding root to the docker group grants nothing and means nothing.
	local target="${1:-$USER}"
	if ! getent group docker >/dev/null; then
		info_green "Docker group does not exist. Creating docker group..."
		run_sudo groupadd docker
	fi

	if id -nG "$target" | grep -qw docker; then
		info_green "$target is already a member of the docker group."
	else
		info_blue "$target is not a member of the docker group. Adding $target to the docker group..."
		run_sudo usermod -aG docker "$target"
		info_green "$target has been added to the docker group."
	fi

	if ! has_docker_compose; then
		info_blue "Installing Docker Compose..."
		run_sudo DEBIAN_FRONTEND=noninteractive apt-get install -y docker-compose-plugin
		info_green "Docker Compose installed."
	else
		info_green "Docker Compose is already installed."
	fi

	if ! systemctl is-active --quiet docker.service; then
		info_blue "Docker service is not running. Starting docker service..."
		run_sudo systemctl enable docker.service
		run_sudo systemctl start docker.service
		info_green "Docker service started and enabled."
	else
		info_green "Docker service is already running."
	fi
}

install_docker_ubuntu() {
	if check_docker_version; then
		info_green "Docker $(docker --version | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1) is already installed."
	else
		info_blue "Installing Docker Engine for Ubuntu..."

		run_sudo apt-get update
		run_sudo apt-get install -y ca-certificates curl
		run_sudo install -m 0755 -d /etc/apt/keyrings
		run_sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
		run_sudo chmod a+r /etc/apt/keyrings/docker.asc

		REPO_CONTENT="deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable"
		run_sudo bash -c "echo \"$REPO_CONTENT\" > /etc/apt/sources.list.d/docker.list"
		run_sudo apt-get update
		run_sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin
		info_green "Docker Engine installed"
	fi

	ensure_docker_access "$1"
}

install_uv() {
	local uv_bin="${HOME}/.local/bin/uv"
	if command -v uv &>/dev/null || [[ -x "$uv_bin" ]]; then
		export PATH="$HOME/.local/bin:$PATH"
		info_green "uv $(uv --version) is already installed."
		return 0
	fi
	info_blue "Installing uv..."
	curl -LsSf https://astral.sh/uv/install.sh | sh
	export PATH="$HOME/.local/bin:$PATH"
	if ! command -v uv &>/dev/null; then
		info_red "Failed to install uv. Please install manually: https://docs.astral.sh/uv/"
		exit 1
	fi
	info_green "uv $(uv --version) installed."
}

handle_shell() {
	local shellrc
	# Pick by the user's login shell. $BASH_VERSION is useless here: it is always
	# set inside this #!/bin/bash script, even when the user lives in zsh.
	case "${SHELL##*/}" in
	zsh)
		shellrc="${HOME}/.zshrc"
		;;
	*)
		shellrc="${HOME}/.bashrc"
		;;
	esac

	info_blue "Checking default tools dir in PATH"
	if ! check_path_entry "$HOME/.local/bin" "$shellrc"; then
		echo 'export PATH="$HOME/.local/bin:$PATH"' >>"$shellrc"
		export PATH="$HOME/.local/bin:$PATH"
		info_green "Added $HOME/.local/bin to PATH using $shellrc file."
	else
		info_green "$HOME/.local/bin already in PATH."
	fi

	local name
	for name in fmx fm; do
		if [ -x "$HOME/.local/bin/$name" ] && ! check_shell_completion "$name"; then
			info_blue "Installing $name shell completion."
			# 2>/dev/null: running as fm prints the rename warning, which is noise mid-install.
			if [ "$name" = fm ]; then
				"$HOME/.local/bin/$name" --install-completion 2>/dev/null || true
			else
				"$HOME/.local/bin/$name" --install-completion || true
			fi
		else
			info_green "$name shell completion already installed."
		fi
	done
}

USERNAME="${FMX_INSTALL_USERNAME:-frappe}"
# fm supports 3.13 and 3.14; install on the newest by default. uv fetches it if the host has no
# such interpreter, so this never depends on what the distro ships. Override to pin an older one.
PYTHON_VERSION="${FMX_INSTALL_PYTHON_VERSION:-3.14}"
DEVELOPMENT=false
# Docker is opt-in: the default run installs fmx and nothing else.
WITH_DOCKER=false
SSH_KEY_FROM_GITHUB="${FMX_INSTALL_SSH_KEY_FROM_GITHUB:-}"
DOCKER_GUIDANCE=""
FORCE=false
NON_INTERACTIVE=false
USERNAME_GIVEN=false
BRANCH="${FMX_INSTALL_BRANCH:-develop}"
BRANCH_GIVEN=false

[[ -n "${FMX_INSTALL_USERNAME:-}" ]] && USERNAME_GIVEN=true
[[ -n "${FMX_INSTALL_DEV:-}" ]] && DEVELOPMENT=true
[[ -n "${FMX_INSTALL_BRANCH:-}" ]] && BRANCH_GIVEN=true && DEVELOPMENT=true
[[ -n "${FMX_INSTALL_FORCE:-}" ]] && FORCE=true
[[ -n "${FMX_INSTALL_WITH_DOCKER:-}" ]] && WITH_DOCKER=true
[[ -n "${FMX_INSTALL_NON_INTERACTIVE:-}" ]] && NON_INTERACTIVE=true
[[ -n "${FMX_INSTALL_SSH_KEY_FROM_GITHUB:-}" ]] && SSH_KEY_FROM_GITHUB="$FMX_INSTALL_SSH_KEY_FROM_GITHUB"

# Parse arguments
while [[ $# -gt 0 ]]; do
	key="$1"
	case $key in
	--help | -h)
		show_help
		;;
	--dev)
		DEVELOPMENT=true
		shift
		;;
	--branch)
		if [[ -z "$2" || "$2" == --* ]]; then
			info_red "Error: --branch requires a value."
			exit 1
		fi
		BRANCH="$2"
		BRANCH_GIVEN=true
		DEVELOPMENT=true
		shift
		shift
		;;
	--force | -f)
		FORCE=true
		shift
		;;
	--with-docker)
		WITH_DOCKER=true
		shift
		;;
	--non-interactive)
		NON_INTERACTIVE=true
		shift
		;;
	--ssh-key-from-github)
		if [[ -z "$2" || "$2" == --* ]]; then
			info_red "Error: --ssh-key-from-github requires a GitHub username."
			exit 1
		fi
		SSH_KEY_FROM_GITHUB="$2"
		shift
		shift
		;;
	--username)
		if [[ -z "$2" || "$2" == --* ]]; then
			info_red "Error: --username requires a value."
			exit 1
		fi
		USERNAME="$2"
		USERNAME_GIVEN=true
		shift
		shift
		;;
	*)
		info_red "Unknown option: $1"
		exit 1
		;;
	esac
done

if [ "$USERNAME_GIVEN" = true ] && { [ "$(id -u)" -ne 0 ] || [ -n "$SUDO_USER" ]; }; then
	info_red "Error: --username is only valid when running as the root user."
	exit 1
fi

if [ "$WITH_DOCKER" = true ] && ! have_privilege; then
	info_red "--with-docker needs root, and this user cannot get it."
	echo "   Ask someone who can, then re-run this script without --with-docker:"
	echo "     $(bold 'Ubuntu')   curl -fsSL https://get.docker.com | sh"
	echo "     $(bold 'then')     sudo usermod -aG docker $USER   $(cyan '(log out and back in)')"
	exit 1
fi

OS="$(uname)"

if [ -z "${FMX_INSTALL_AS_USER:-}" ]; then
	show_plan
	prompt_root_config
fi

handle_root "$USERNAME"

# Not required here (unlike the root flow): this user is already logged in, so a bad GitHub
# username costs a warning, not the only way into the account.
if [ -n "$SSH_KEY_FROM_GITHUB" ] && [ -z "${FMX_INSTALL_AS_USER:-}" ] && [ "$(id -u)" -ne 0 ]; then
	install_github_keys "$SSH_KEY_FROM_GITHUB" "$USER" no || true
fi

if [ "$OS" == "Darwin" ]; then
	INSTALLED_DOCKER_DESKTOP=false
	if type docker >/dev/null 2>&1; then
		info_green "Docker is already provided on this machine."
	elif offer_docker; then
		install_docker_macos
	else
		DOCKER_GUIDANCE=macos
	fi
	install_uv
	install_fm "$DEVELOPMENT"
	handle_shell
	if [ "$INSTALLED_DOCKER_DESKTOP" = true ]; then
		info_yellow "🔴 Please complete docker desktop setup before using fmx."
		osascript -e 'display notification "Please complete docker desktop setup before using fmx." with title "🔴 fmx - complete docker desktop setup."'
		open -na /Applications/Docker.app
	elif [ -n "$DOCKER_GUIDANCE" ]; then
		docker_choices_macos
	elif [ -d /Applications/OrbStack.app ]; then
		info_green "Docker provided by OrbStack — nothing to set up."
	else
		info_green "Docker already present — nothing to set up."
	fi
	info_green "Script execution completed."

elif [ "$OS" == "Linux" ]; then
	. /etc/os-release
	if [ "$NAME" == "Ubuntu" ]; then
		if check_docker_version; then
			info_green "Docker $(docker --version | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1) is already installed."
			# Group membership and the compose plugin still get checked for an existing engine:
			# a machine WITH docker that cannot reach it is the common first-run failure (B251).
			ensure_docker_access
		elif offer_docker; then
			install_docker_ubuntu "$USER"
		else
			DOCKER_GUIDANCE=ubuntu
		fi
		install_uv
		install_fm "$DEVELOPMENT"
		handle_shell
		# An `if`, not `[ … ] && …`: under `set -e` a false test as the last command of an
		# AND-list is an error, and "no guidance needed" is the normal case here.
		if [ -n "$DOCKER_GUIDANCE" ]; then
			docker_choices_ubuntu
		fi
		info_green "Script execution completed."
	else
		info_red "Unsupported Linux distribution. This script supports macOS and Ubuntu."
		exit 1
	fi
else
	info_red "Unsupported operating system. This script supports macOS and Ubuntu."
	exit 1
fi
