#!/usr/bin/env bash
#
# /// mod
# requires = ["nix"]
# ///
#
# mod: home-manager - switch this account to the generation the payload's flake
# describes: the workspace's nix/default.nix and what it imports, assembled by
# devbox into the payload's flake. One `home-manager switch` reconciles it.
#
# AGENT-SCOPED (the default runas), deliberately. The box's privileged account
# is not managed by home-manager: it is the machine's debugging entry point
# (`devbox box ssh`) and keeps the system zsh/vim the init script installed, so it
# works whatever state an attachment's generation is in. `nix` itself is the
# box mod that owns /nix and the daemon; this mod only uses them, which is what
# `requires = ["nix"]` says - satisfied across the playbook boundary, since the
# box playbook always runs first.
#
# THE FLAKE IS THE PAYLOAD'S. `$DEVBOX_PAYLOAD_DIR/nix` is unpacked per run and
# deleted afterwards, so there is no copy on the box to edit; the way to
# re-switch is `devbox sync --mods`, which ships it again. It is
# named with a `path:` prefix because a flake inside a git work tree ignores
# untracked files and the payload is not a repo - a bare path would silently
# evaluate the wrong thing on a box where /tmp happened to sit in one. The
# directory belongs to the privileged account and this mod only reads it, so
# the switch writes nothing back into it (see --no-write-lock-file below);
# everything it produces lands in the store, in home-manager's own temp
# directory, and under $HOME.
#
# THE SYSTEM IS PART OF THE ATTRIBUTE NAME. devbox cannot know the box's
# architecture from the host, so the flake builds the configuration for
# x86_64-linux and aarch64-linux both, and the name is resolved here, where
# `uname -m` is the answer.
#
# `-b devbox-backup` moves a file the generation wants to own but did not write
# aside to `<file>.devbox-backup`, rather than aborting the switch. An account
# a bash mod has written into has such files, and a failed activation would
# leave it with no generation at all. Only the first switch meets one: after
# it, every file the generation owns is its own symlink and no mod writes
# there.
#
# `--refresh` re-resolves the flake's mutable inputs instead of reusing nix's
# cached answer for up to `tarball-ttl` (an hour by default). `configenv` is
# the one input named by branch rather than by rev (see nix/flake.nix), and
# without this a shared-configs edit would reach the box an hour late, with no
# way to hurry it from here. It also re-resolves nixpkgs and home-manager when
# they track a branch. home-manager passes the flag
# through to the `nix build` that evaluates `--flake`, which is why it sits
# after the `--`.
#
# Idempotency: `home-manager switch` is a reconcile - an unchanged flake
# produces the same generation and touches nothing.
#
# Context (from the environment): DEVBOX_PAYLOAD_DIR.
set -euo pipefail

# The home-manager CLI and the flake's `home-manager` input are one version: both
# come from DEVBOX_HOME_MANAGER_REV (a git ref), or home-manager's default branch
# when it is empty, and the flake's input is overridden below to match. Named by
# its full flake URL rather than the `home-manager/...` registry shorthand, so
# the switch does not depend on the global flake registry resolving.
HM_FLAKE="github:nix-community/home-manager"
[ -z "${DEVBOX_HOME_MANAGER_REV:-}" ] || HM_FLAKE="$HM_FLAKE/$DEVBOX_HOME_MANAGER_REV"

# A configured ref reaches the flake as --override-input: flake inputs must be
# literals, so a config value cannot be written into flake.nix.
overrides=()
if [ -n "${DEVBOX_NIXPKGS_REV:-}" ]; then
  overrides+=(--override-input nixpkgs "github:NixOS/nixpkgs/$DEVBOX_NIXPKGS_REV")
fi
if [ -n "${DEVBOX_HOME_MANAGER_REV:-}" ]; then
  overrides+=(--override-input home-manager "$HM_FLAKE")
fi

flake="${DEVBOX_PAYLOAD_DIR:?home-manager mod: DEVBOX_PAYLOAD_DIR is not set}/nix"
[ -f "$flake/flake.nix" ] || {
  echo "home-manager: the payload has no flake at $flake" >&2
  exit 1
}

# Fedora's RPM puts nix in /usr/bin; the upstream multi-user install (AL2023)
# puts it here. ~/.bash_env sources the installer's /etc/profile.d script, which
# normally has done this already; fall back so this mod does not depend on that.
if ! command -v nix >/dev/null 2>&1; then
  export PATH="/nix/var/nix/profiles/default/bin:$PATH"
fi
command -v nix >/dev/null 2>&1 || {
  echo "home-manager: nix is not on PATH and /nix/var/nix/profiles/default/bin" >&2
  echo "  has no nix either - the box's \`nix\` mod has not run." >&2
  exit 1
}

case "$(uname -m)" in
  x86_64)          system="x86_64-linux" ;;
  aarch64 | arm64) system="aarch64-linux" ;;
  *) echo "home-manager mod: unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac

# `--no-write-lock-file`: the payload directory is read-only here and carries no
# lock (see nix/flake.nix), so nix resolves the inputs fresh on each run and
# records nothing. It sits AFTER the `--` because it is home-manager's flag, not
# `nix run`'s - home-manager recognizes it by name and passes it through to the
# `nix build` that evaluates the `--flake` argument, as it does --override-input.
# Before the `--` it would apply to resolving $HM_FLAKE, a different flake.
echo "==> home-manager switch (agent-$system)"
nix run "$HM_FLAKE" -- switch -b devbox-backup --no-write-lock-file --refresh \
  --flake "path:$flake#agent-$system" "${overrides[@]}"
