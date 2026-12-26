"""Modular provisioning: composable, idempotent "mods".

A **mod** is one idempotent bash script that installs/configures one thing (jj,
dotfiles, Claude Code, a workspace's rust toolchain, ...). A workspace's
effective playbook is the built-in base list plus the workspace's own `mods`
(appended), each resolved by name with precedence
**workspace > global > built-in**:

    devbox/mods/                  # built-in, inside the package
    ~/.config/devbox/mods/        # global user (shared across workspaces)
    <workspace mods dir>/         # workspace-local (can shadow a built-in)

The workspace's own is `.devbox/mods/` or `mods/`, whichever the marker spelling
implies (see config.Marker) - resolved once, at config time.

Mods are *static files* (lintable, shellcheck-able, diffable, directly runnable)
that receive context via the **environment** (DEVBOX_AGENT_USER, DEVBOX_JJ_NAME,
...) rather than `%TOKEN%` substitution, and declare their metadata (`requires`,
`runas`, `packages`) in a fenced `# /// mod` block of TOML - PEP 723's shape, so
a mod stays runnable and shellcheck-able. The GitHub PAT goes in a
mode-0600 env file the driver sources without tracing, so it never lands in a
script on disk or a log.

**Accounts.** A box has one privileged user (the SSH target provisioning runs
through) and one unprivileged `agent_user` per attached workspace, with no sudo,
which that workspace's AI agents and checkouts live under. Every repo in one
workspace shares that account, and so shares its git/jj credentials. The driver runs as
the privileged user and drops to the agent for each mod body, because that is
what a mod almost always configures: a user's home directory. A mod body
therefore CANNOT sudo - system packages are declared with `packages` and
installed by the driver, and the rare mod that genuinely needs privilege says
`runas = ["root"]`.

**Two scopes.** A box playbook runs once per box (at `devbox box create` /
`devbox box sync`) and a workspace playbook runs once per attachment (at `devbox
create` / `devbox sync --mods`). `runas` already says which half of a mod
belongs where, so scoping is a host-side filter over the targets it declares
(see `scoped_runas`) rather than anything the driver has to understand: the
manifest it receives has already been narrowed to the current scope.

This buys containment of *system integrity*, not of *credential exfiltration*:
the agent still has network egress and still holds every `[env]` cred it owns.
What it cannot do is tamper with the provisioner, the system, or the privileged
user's home - nor read a cred an `[env]` entry gives to the admin instead
(`owner = "admin"`, for the creds a privileged mod needs and agents do not).

One driver (`provision-driver.sh`) runs the resolved set in order. Provisioning
is delivered entirely over SSH (single path): devbox tars the payload
(`build_tarball`), pipes it to the box, extracts into a per-run temp dir, and
runs the driver - on `devbox create` (after boot) and on `devbox sync --mods`
alike (see cli.py). The payload carries NO secrets, which is what lets it be
readable by the agent account the driver drops into. The init script only does
base setup for the privileged user (user/hostname/BASH_ENV/packages); it carries
no provisioning payload, and does not create the agent user - the driver does,
so that changing `agent_user` reconverges instead of needing a rebuild.

The workspace's checkouts ride along as a `repos` payload file rather than as
context variables, since there can be any number of them; `repo-bootstrap` reads
it through DEVBOX_PAYLOAD_DIR, which the driver exports into each mod.

**The declarative half.** An attachment's payload also carries a home-manager
flake (`nix/`, from NIX_DIR), which `mods/home-manager.sh` switches the agent
account to. Its modules are not mods and are not named in `mods`: the
workspace's own `nix/default.nix` (beside its config file) imports what it wants
from `devbox.builtinModules` (devbox/modules/) and `devbox.globalModules`
(~/.config/devbox/modules/), and with no `nix/default.nix` the generation is
`devbox.builtinModules.default`. See nix/flake.nix for the conventions.

`nix/workspace.nix` is rendered per attachment (see render_workspace_nix) the
way `manifest` and `repos` are, and carries no creds - /nix/store is
world-readable and shared by every attachment on the box. The flake is
agent-only: a box run ships none of it, and the privileged account stays on
the distro's packages.
"""
from __future__ import annotations

import dataclasses
import io
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tomllib
from pathlib import Path
from typing import Optional

from .config import GLOBAL_CONFIG_PATH, BoxSpec, GlobalConfig, WorkspaceConfig
from .util import die, warn

# The built-in mods (bash scripts) and the standalone driver, inside the
# package so that `packages = ["devbox"]` ships them (see pyproject.toml).
BUILTIN_MODS_DIR = Path(__file__).parent / "mods"
DRIVER_PATH = Path(__file__).parent / "provision-driver.sh"
# The home-manager flake SKELETON (`flake.nix`, `options.nix`, `zshenv.nix`).
# It cannot be evaluated as it sits: nix_payload_files adds the rendered
# `workspace.nix` and the module directories. `devbox nix check` assembles one.
NIX_DIR = Path(__file__).parent / "nix"
# Where the flake lands in the payload, next to `mods/`.
NIX_PAYLOAD_DIR = "nix"
# The one file in that directory devbox renders rather than ships.
NIX_WORKSPACE_FILE = "workspace.nix"
# devbox's own home-manager modules (`devbox.builtinModules.<name>` in the flake).
BUILTIN_MODULES_DIR = Path(__file__).parent / "modules"
# Global user mods (bash) and modules (nix), shared across a user's workspaces.
GLOBAL_MODS_DIR = GLOBAL_CONFIG_PATH.parent / "mods"
GLOBAL_MODULES_DIR = GLOBAL_CONFIG_PATH.parent / "modules"
# A workspace's own nix directory, beside its config file (`.devbox/nix/` or
# `<root>/nix/`), and the module in it. The whole directory ships, assets
# included. No module = `devbox.builtinModules.default`.
WORKSPACE_NIX_SUBDIR = "nix"
WORKSPACE_MODULE_FILE = "default.nix"
# Where each module source lands under NIX_PAYLOAD_DIR (flake.nix reads these).
NIX_BUILTIN_SUBDIR = "devbox-modules"
NIX_GLOBAL_SUBDIR = "my-modules"
NIX_WORKSPACE_SUBDIR = "workspace"

# The box playbook: what a machine needs once, regardless of who lives on it -
# the system packages (`box-packages`, a list and no body: the login zsh,
# the privileged account's vim, rsync for `devbox sync`, and the handful a mod
# body or a native build needs before any generation exists) and the nix
# daemon. (`kernel` moves Amazon Linux 2023 boxes to kernel 6.18 and is a no-op
# elsewhere.) The privileged account gets no configuration beyond that and no
# generation of its own: it is the box's
# debugging entry point (`devbox ssh --admin`) and deliberately stays
# independent of anything that could itself need fixing - stock distro bash,
# unconfigured distro vim, no oh-my-zsh, no git credential helper.
# `nvim` and every agent's configured vim/git come from that attachment's
# home-manager generation instead, so they live in that agent's profile and
# nowhere else.
# `nix` is box-scoped because /nix and the nix-daemon are one machine-wide
# store that every attached workspace shares, and only the privileged account
# is a trusted user of it.
# Fixed and built-in: there is no box config file, so a box grows beyond this
# only when an attached workspace contributes a `runas = ["root"]` mod.
BOX_BASE_MODS = ("box-packages", "kernel", "nix")

# The workspace playbook: what one attachment needs inside its own account,
# as scripts. `home-manager` runs first, so a script after it can use what the
# generation put on the PATH (repo-bootstrap clones with the generation's jj
# and github-auth credential helper). A workspace's `mods` are appended.
WORKSPACE_BASE_MODS = ("home-manager", "repo-bootstrap")

# Which playbook a provisioning run is executing. The scope decides which
# `runas` targets of each mod run (see scoped_runas); it is resolved entirely
# host-side, so the driver just runs the manifest it is handed.
SCOPE_BOX = "box"
SCOPE_WORKSPACE = "workspace"

def provision_log(agent_user: str = "") -> str:
    """The combined provisioning log for one run, under the privileged user's
    $HOME - written by the detached driver run, followed by the host, and tailed by
    `devbox status`. Per attachment (the driver keeps its per-mod logs in a
    matching `provision/<agent|box>/` directory), so two workspaces reconverging
    on one box don't overwrite each other's."""
    return f"provision-{agent_user}.log" if agent_user else "provision.log"


@dataclasses.dataclass
class PayloadFile:
    """One file in the provisioning payload, positioned relative to the payload
    root (the per-run temp dir the tarball is extracted into on the box)."""
    path: str          # relative path, e.g. "provision-driver.sh" or "mods/jj.sh"
    content: str       # non-UTF-8 bytes are carried as surrogate escapes (see data)
    mode: int          # unix permission bits (e.g. 0o755, 0o644)
    symlink: bool = False   # if set, `content` is the link's target

    @property
    def data(self) -> bytes:
        return self.content.encode("utf-8", "surrogateescape")


# ---- host identity resolution (jj / GitHub) ---------------------------------
def _jj_config_get(key: str) -> Optional[str]:
    """Best-effort read of the host's own jj config (e.g. user.name/user.email)."""
    if not shutil.which("jj"):
        return None
    r = subprocess.run(["jj", "config", "get", key], capture_output=True, text=True)
    value = r.stdout.strip()
    return value if r.returncode == 0 and value else None


def resolve_jj_identity(gc: GlobalConfig) -> tuple:
    """[jj] name/email from global config, falling back to the host's own
    `jj config get user.name`/`user.email` if unset."""
    name = gc.jj_name or _jj_config_get("user.name")
    email = gc.jj_email or _jj_config_get("user.email")
    if name is None or email is None:
        die("could not determine jj identity: set [jj] name/email in "
            f"{GLOBAL_CONFIG_PATH}, or configure it on this host with "
            "`jj config set --user user.name/user.email` (devbox falls back to that "
            "if [jj] isn't set)")
    return name, email


def resolve_env(workspace: WorkspaceConfig, gc: GlobalConfig) -> dict:
    """The effective `{KEY: EnvVar}` map for a box: the global creds/vars, with
    the workspace's `[env]` overriding per-key (whole entry, owner included). Split
    by owner into one shell-env file per account (see sync.run_envvars), which is
    also what a mod sources at provision time - so a mod that needs a cred then
    (e.g. repo-bootstrap's private `jj git clone`) sees the ones its own account
    owns."""
    return {**gc.env, **workspace.env}


def env_for_owner(env: dict, owner: str) -> dict:
    """The `{KEY: value}` slice of an effective `[env]` map belonging to one
    account - what actually goes into that account's env file."""
    return {key: var.value for key, var in env.items() if var.owner == owner}


# ---- mod resolution ---------------------------------------------------------
# A playbook name resolves to a `<name>.sh` script, workspace > global >
# built-in. Home-manager modules are not mods: a workspace imports them from its
# `default.nix` (see nix/flake.nix).
#
# The BOX playbook never consults a workspace's mods directory.
def box_playbook() -> list:
    """The ordered playbook for a box itself. Fixed: a box takes no config."""
    return list(BOX_BASE_MODS)


def workspace_playbook(workspace: WorkspaceConfig) -> list:
    """The ordered playbook for one attachment: the built-in workspace base plus
    the workspace's own `mods`, appended (the 95% case: "just add rust")."""
    return [*WORKSPACE_BASE_MODS, *workspace.mods]


def mods_dirs(mods_dir: Optional[Path], global_mods_dir: Optional[Path] = None,
              builtin_mods_dir: Optional[Path] = None) -> tuple:
    """The three directories a mod script can come from, in precedence order:
    workspace > global > built-in. The global/built-in defaults resolve at call
    time, so tests can monkeypatch the constants; `mods_dir` is None for a
    box-scope run, which has no workspace to shadow from."""
    return (mods_dir,
            global_mods_dir or GLOBAL_MODS_DIR,
            builtin_mods_dir or BUILTIN_MODS_DIR)


def _reject_nix_in_mods_dirs(mods_dir: Optional[Path]) -> None:
    """A `.nix` left in a mods directory from before modules moved out would
    otherwise be silently ignored."""
    workspace_module = f"{WORKSPACE_NIX_SUBDIR}/{WORKSPACE_MODULE_FILE}"
    for base, dest in ((mods_dir, f"{WORKSPACE_NIX_SUBDIR}/ beside the config file"),
                       (GLOBAL_MODS_DIR, str(GLOBAL_MODULES_DIR))):
        stray = sorted(base.glob("*.nix")) if base is not None and base.is_dir() else []
        if stray:
            die(f"{stray[0]}: home-manager modules no longer live in a mods "
                f"directory. Move it to {dest} and import it from the "
                f"workspace's {workspace_module}.")


def _entry_exists(path: Path) -> bool:
    """os.path.lexists, except that "not allowed to look" is an error rather
    than "no", which would silently drop the workspace's module."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        die(f"cannot read {path}: {error.strerror}")
    return True


def reject_repos_in_nix_dir(workspace: WorkspaceConfig) -> None:
    """A checkout inside `nix/` would take its ignored files into the store."""
    nix_dir = (workspace.marker.config_path.parent / WORKSPACE_NIX_SUBDIR).resolve()
    if not _entry_exists(nix_dir / WORKSPACE_MODULE_FILE):
        return      # nothing is staged
    for repo in workspace.repos:
        # A checkout, not just a path: a guest-only clone's default host path
        # may be nix/ itself.
        if (repo.host.is_relative_to(nix_dir)
                and any((repo.host / vcs).exists() for vcs in (".git", ".jj"))):
            die(f"repo '{repo.name}' is checked out in {nix_dir}, which is copied "
                f"whole into the world-readable nix store. Move the checkout.")


def find_mod_script(name: str, mods_dir: Optional[Path],
                    global_mods_dir: Optional[Path] = None,
                    builtin_mods_dir: Optional[Path] = None) -> Optional[Path]:
    """Where a mod's bash script is, by precedence workspace > global >
    built-in - so a workspace can shadow a built-in - or None if no directory
    has one."""
    for base in mods_dirs(mods_dir, global_mods_dir, builtin_mods_dir):
        if base is None:
            continue
        candidate = base / f"{name}.sh"
        if candidate.is_file():
            return candidate
    return None


# Mods that a conversion folded into another one, and so answer to no file
# anywhere. A workspace naming a retired mod is told where it went instead of
# being sent to look for a script that is never coming back. It is still a hard
# error, and it is the last thing consulted: a `<name>.sh` in any mods directory
# answers to the name first and wins, exactly as it does for any other name.
RETIRED_MODS = {
    "dotfiles-packages":
        "`box-packages`, the box's system package list, now that the shared configs "
        "and the packages they expect are the agent's `dotfiles` module",
    "cloudflared-tunnel":
        "`cloudflared`, which now installs the binary and runs the tunnel as a "
        "systemd user service",
}


def resolve_mod(name: str, mods_dir: Optional[Path],
                global_mods_dir: Optional[Path] = None,
                builtin_mods_dir: Optional[Path] = None) -> Path:
    """Locate a mod's script by name (see find_mod_script), or die naming every
    place a `<name>.sh` could have been - or, for a name that is a
    home-manager module, saying how to import it instead."""
    path = find_mod_script(name, mods_dir, global_mods_dir, builtin_mods_dir)
    if path is not None:
        return path
    if name in RETIRED_MODS:
        die(f"mod '{name}' no longer exists on its own: it is part of "
            f"{RETIRED_MODS[name]}. Drop '{name}' from the `mods` list in the "
            f"config.")
    for base, attr in ((GLOBAL_MODULES_DIR, "devbox.globalModules"),
                       (BUILTIN_MODULES_DIR, "devbox.builtinModules")):
        if (base / f"{name}.nix").is_file() or (base / name / "default.nix").is_file():
            die(f"'{name}' is a home-manager module, not a mod: drop it from "
                f"`mods` and add `{attr}.{name}` to the imports of the "
                f"workspace's {WORKSPACE_NIX_SUBDIR}/{WORKSPACE_MODULE_FILE}.")
    dirs = ", ".join(str(d) for d in
                     mods_dirs(mods_dir, global_mods_dir, builtin_mods_dir)
                     if d is not None)
    die(f"mod '{name}' not found: looked for {name}.sh in {dirs}. "
        f"Add it to one of them, or fix the `mods` list in the config.")


# ---- mod metadata (the `# /// mod` block) ------------------------------------
# A mod declares its metadata in ONE fenced block of comments holding TOML:
#
#   # /// mod
#   # requires = ["jj", "github-auth"]
#   # runas = ["admin", "agent"]
#   # packages = ["jq", "unzip"]
#   # ///
#
# The shape is PEP 723's (Python's inline script metadata, what `uv run` reads),
# which is also LSB init scripts' `### BEGIN INIT INFO` and mise's `#MISE` - the
# settled answer for "executable script that also carries metadata". Two
# properties earn it:
#
#   Fenced, so the boundary is explicit. The previous format matched
#   `^# <key>:` anywhere in the file, which made any prose comment that happened
#   to start that way silently become metadata - several mods discuss
#   `# packages:` in their header prose and were saved only by not starting a
#   line with it.
#
#   Comment-prefixed, so a mod stays a plain script: shebang on line 1,
#   `shellcheck mods/*.sh` clean, `./mods/jj.sh` still runs. The payload ships
#   the file verbatim and the driver just executes it.
#
# TOML rather than YAML because `tomllib` is stdlib on our floor (3.11), so it
# costs no dependency, and because it is already the language of devbox's own
# config files. Parsed statically; a mod is never executed to read its metadata.
MOD_METADATA_TYPE = "mod"
MOD_METADATA_KEYS = ("requires", "runas", "packages")

# PEP 723's reference regex, with the type left general so a mislabeled fence
# (`# /// script`) is found and reported rather than silently ignored.
_MOD_BLOCK_RE = re.compile(
    r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$")

# The header format this replaced, recognized only to reject it (see below).
_LEGACY_HEADER_RE = re.compile(
    rf"^#\s*(?P<key>{'|'.join(MOD_METADATA_KEYS)}):.*$", re.MULTILINE)


def _unprefix(content: str) -> str:
    """Strip the comment prefix from a fenced block's lines, per PEP 723: drop
    two characters when the second is a space, otherwise one (a bare `#`)."""
    return "".join(line[2:] if line[1:2] == " " else line[1:]
                   for line in content.splitlines(keepends=True))


def parse_mod_metadata(script_text: str, path=None) -> dict:
    """The `{key: [value, ...]}` a mod's `# /// mod` block declares, validated.
    No block -> {} (every key defaults). Static parse only - never runs the mod.

    Validating here rather than at use sites means a typo (`require`, a bare
    string instead of an array) fails at playbook-resolution time with the file
    named, before any boot or SSH."""
    where = f" ({path})" if path else ""
    blocks = list(_MOD_BLOCK_RE.finditer(script_text))
    mine = [m for m in blocks if m.group("type") == MOD_METADATA_TYPE]
    if not mine:
        # A fence of the wrong type is a typo, not "no metadata": failing here
        # beats silently running the mod with every default.
        if blocks:
            die(f"mod metadata{where}: found a `# /// {blocks[0].group('type')}` "
                f"block, but devbox reads `# /// {MOD_METADATA_TYPE}`.")
        # Same reasoning for the format this replaced: an unfenced `# runas: root`
        # would now parse as no metadata at all and quietly run the mod as the
        # agent, which is the one failure mode a silent default must not have.
        legacy = _LEGACY_HEADER_RE.search(script_text)
        if legacy:
            die(f"mod metadata{where}: `{legacy.group(0).strip()}` is the old "
                f"header format, which devbox no longer reads. Move it into a "
                f"block:\n\n    # /// {MOD_METADATA_TYPE}\n"
                f'    # {legacy.group("key")} = ["..."]\n    # ///')
        return {}
    if len(mine) > 1:
        die(f"mod metadata{where}: more than one `# /// {MOD_METADATA_TYPE}` "
            f"block; a mod declares its metadata once.")

    try:
        data = tomllib.loads(_unprefix(mine[0].group("content")))
    except tomllib.TOMLDecodeError as exc:
        # The line/column in `exc` is relative to the block, not the file, so
        # name the block rather than letting it read as a file position.
        die(f"the `# /// {MOD_METADATA_TYPE}` block{where} is not valid TOML: {exc}")

    unknown = [k for k in data if k not in MOD_METADATA_KEYS]
    if unknown:
        die(f"mod metadata{where} has unknown key(s) "
            f"{', '.join(repr(k) for k in unknown)}; "
            f"valid keys are {', '.join(MOD_METADATA_KEYS)}.")
    for key, value in data.items():
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            die(f"mod metadata{where}: `{key}` must be an array of strings, "
                f'e.g. `{key} = ["a", "b"]`.')
    return data


# Who a mod's body runs as. `agent` (the default) is the unprivileged account
# that AI agents and the repo checkout live under - the right target for the
# overwhelming majority of mods, which configure a user's home directory.
# `admin` is the privileged account, `root` is for the rare mod that genuinely
# needs privilege for something `packages` can't express. A mod may name more
# than one, and then runs once per target (e.g. dotfiles, for both humans' sake).
RUNAS_AGENT = "agent"
RUNAS_ADMIN = "admin"
RUNAS_ROOT = "root"
RUNAS_TARGETS = (RUNAS_AGENT, RUNAS_ADMIN, RUNAS_ROOT)
DEFAULT_RUNAS = (RUNAS_AGENT,)


@dataclasses.dataclass
class ModSpec:
    """One resolved mod: where its script is and what its metadata declared."""
    name: str
    path: Path
    requires: list
    runas: list
    packages: list


def load_mod_specs(names: list, mods_dir: Optional[Path]) -> list:
    """Resolve every named mod to its bash script and parse its metadata, in
    playbook order. One read per mod, shared by validation and payload assembly."""
    specs = []
    for name in names:
        path = resolve_mod(name, mods_dir)
        meta = parse_mod_metadata(path.read_text(), path)
        runas = meta.get("runas") or list(DEFAULT_RUNAS)
        unknown = [r for r in runas if r not in RUNAS_TARGETS]
        if unknown:
            die(f"mod '{name}' has an unknown `runas` target "
                f"{', '.join(repr(u) for u in unknown)} ({path}); "
                f"valid targets are {', '.join(RUNAS_TARGETS)}.")
        specs.append(ModSpec(name=name, path=path,
                             requires=meta.get("requires", []), runas=runas,
                             packages=meta.get("packages", [])))
    return specs


def scoped_runas(runas: list, scope: str) -> list:
    """The `runas` targets of a mod that actually run in `scope`.

    A mod that names the agent has an agent half, and that half belongs to a
    workspace: at box scope it runs everything *except* the agent (so `dotfiles`
    sets up the privileged account once per box), and at workspace scope it runs
    *only* the agent (so attaching a second workspace doesn't reinstall the
    admin's oh-my-zsh). A mod that never mentions the agent is pure system work
    and runs whole in whichever playbook lists it - which is what lets a
    workspace ship a `runas = ["root"]` mod (docker, a driver) onto its box.

    An empty result means the mod has nothing to do in this scope; the caller
    leaves it out of the manifest entirely."""
    if scope == SCOPE_BOX:
        return [t for t in runas if t != RUNAS_AGENT]
    if RUNAS_AGENT in runas:
        return [RUNAS_AGENT]
    return list(runas)


def _validate_ordering(specs: list, config_path, prior: Optional[dict] = None) -> None:
    """Fail fast if a mod is in the playbook without its declared dependencies
    (`requires`) ordered ahead of it. Deliberately NOT a resolver: no
    topo-sort, no auto-insert - just check the parsed headers against order.

    `prior` names mods an earlier playbook already ran (the box's, for a
    workspace run), which satisfy a dependency wherever they sit."""
    # First index wins on a duplicate; base always precedes workspace mods, so
    # this doesn't affect the ordering guarantee.
    index = {}
    for i, spec in enumerate(specs):
        index.setdefault(spec.name, i)
    for i, spec in enumerate(specs):
        for dep in spec.requires:
            if prior and dep in prior:
                continue
            if dep not in index:
                die(f"mod '{spec.name}' requires '{dep}', which isn't in the playbook: "
                    f"add '{dep}' to `mods` in {config_path}.")
            if index[dep] > i:
                die(f"mod '{spec.name}' requires '{dep}', but '{dep}' is listed after it "
                    f"in the playbook: move '{dep}' earlier in `mods`.")


def validate_playbooks(workspace: WorkspaceConfig) -> None:
    """Validate both playbooks' metadata: `runas` targets (in load_mod_specs)
    and `requires` ordering. Runs at playbook-resolution time (static,
    instant, before any boot/SSH).

    The box playbook is indexed first, so a workspace mod's `requires =
    ["box-packages"]` is satisfied by the box having run it - box mods are
    always "earlier" than any attachment. Validates the FULL configured
    playbooks: callers must pass the configured workspace, since deps are about
    the box's cumulative state."""
    config_path = workspace.marker.config_path
    box = load_mod_specs(box_playbook(), None)
    _validate_ordering(box, config_path)
    _validate_ordering(load_mod_specs(workspace_playbook(workspace),
                                      workspace.marker.mods_dir),
                       config_path, prior={s.name for s in box})


# ---- environment context (not %TOKEN% substitution) -------------------------
def _box_context(admin_user: str, gc: GlobalConfig) -> dict:
    """The DEVBOX_* context for a box-scope run. No agent account (the driver
    reads an empty DEVBOX_AGENT_USER as "this run has no attachment") and no jj
    identity or repo, which are an attachment's business, not a machine's."""
    return {
        "DEVBOX_ADMIN_USER": admin_user,
        "DEVBOX_AGENT_USER": "",
        # The public keys, so the driver can authorize them for the agent
        # accounts it creates. Public by definition - safe in the payload,
        # which carries no secrets.
        "DEVBOX_SSH_AUTHORIZED_KEYS": gc.read_ssh_authorized_keys(),
    }


def _workspace_context(workspace: WorkspaceConfig, gc: GlobalConfig, admin_user: str) -> dict:
    """The DEVBOX_* provisioning context the driver exposes to every mod
    (non-secret, safe to trace). User credentials/vars are delivered separately
    as the account's [env] file (see sync.run_envvars), not in the payload.

    The checkouts themselves are NOT here - there can be any number of them, and
    a shell environment is a poor list. They travel as the `repos` payload file
    (see render_repos); this carries only their guest directories, which the
    driver needs as a set to spot a pre-split box."""
    jj_name, jj_email = resolve_jj_identity(gc)
    return {
        # Both accounts, named explicitly: a bare DEVBOX_USER would be ambiguous
        # now that a box has a privileged user and one agent per attachment.
        "DEVBOX_ADMIN_USER": admin_user,
        "DEVBOX_AGENT_USER": workspace.agent_user,
        # Which workspace owns that account. The driver records it on the box, so
        # a second workspace can be refused the account rather than silently
        # sharing a home with the first.
        "DEVBOX_WORKSPACE": workspace.workspace,
        # Which workstation attached it. Only used to note that the same
        # workspace is now being driven from somewhere else - a warning, never a
        # refusal.
        "DEVBOX_ATTACH_HOST": platform.node(),
        "DEVBOX_SSH_AUTHORIZED_KEYS": gc.read_ssh_authorized_keys(),
        "DEVBOX_JJ_NAME": jj_name,
        "DEVBOX_JJ_EMAIL": jj_email,
        "DEVBOX_REPO_DIRS": ",".join(r.dir for r in workspace.repos),
        # Git refs pinning the flake's inputs; empty = the flake's rolling default.
        "DEVBOX_NIXPKGS_REV": workspace.nixpkgs_rev,
        "DEVBOX_HOME_MANAGER_REV": workspace.home_manager_rev,
    }


def render_manifest(specs: list, scope: str) -> str:
    """The payload's `manifest`: one tab-separated record per mod, in playbook
    order - `<name>\\t<runas,...>\\t<packages,...>`. Tab-separated with
    comma-joined lists so the driver can read it with plain `IFS` splitting; it
    has no YAML/JSON parser and should not grow one.

    The runas column is already narrowed to `scope` (see scoped_runas), and a mod
    with nothing to do in this scope is left out entirely - so the driver never
    has to know that scopes exist."""
    lines = []
    for spec in specs:
        runas = scoped_runas(spec.runas, scope)
        if not runas:
            continue
        lines.append(f"{spec.name}\t{','.join(runas)}\t{','.join(spec.packages)}\n")
    return "".join(lines)


def render_repos(repos: list) -> str:
    """The payload's `repos`: one tab-separated record per checkout, in config
    order - `<name>\\t<mode>\\t<dir>\\t<url>`. Same shape as the manifest, and for
    the same reason: `repo-bootstrap` reads it with plain `IFS` splitting and has
    no parser to spare.

    A file rather than a context variable because the count is unbounded. Tabs
    are safe as the separator - none of the four fields can contain one (a name
    and a directory are path components, a mode is a keyword, and a URL that
    contained a tab would not be a URL)."""
    return "".join(f"{r.name}\t{r.mode}\t{r.dir}\t{r.url or ''}\n" for r in repos)


def render_env_file(env: dict) -> str:
    """A sourceable env file: `export KEY=<shell-quoted value>` per entry. Proper
    quoting (unlike %TOKEN% text substitution) means values with spaces/quotes/%
    survive intact."""
    return "".join(f"export {key}={shlex.quote(value)}\n" for key, value in env.items())


# ---- the home-manager flake (the agent's declarative half) -------------------
# `workspace.nix` is to the flake what `manifest`/`repos` are to the driver: the
# rendered file that turns a shipped, static program into this attachment's -
# NEVER a cred, because /nix/store is world-readable and shared by every
# attachment on the box.

# Nix's own escapes for a double-quoted string. `$` is escaped everywhere rather
# than only before `{`, which is legal (`\$` is `$`) and leaves no way for a
# value to open an antiquotation.
_NIX_ESCAPES = {"\\": "\\\\", '"': '\\"', "$": "\\$",
                "\n": "\\n", "\r": "\\r", "\t": "\\t"}
def nix_string(value: str) -> str:
    """One nix string literal, escaped. The nix equivalent of shlex.quote for
    the env file: a jj name with a quote, a backslash or a `${` in it survives
    as itself instead of becoming syntax."""
    return '"' + "".join(_NIX_ESCAPES.get(ch, ch) for ch in value) + '"'


def render_workspace_nix(context: dict, check_all: bool = False) -> str:
    """The payload's `nix/workspace.nix`: this attachment's values as a plain
    nix attribute set. `checkAll` makes the flake import every module it ships
    (see nix_check_files)."""
    agent = context["DEVBOX_AGENT_USER"]
    return (
        "# Generated by devbox (provision.render_workspace_nix) for one\n"
        "# attachment. Data only, and no credentials - /nix/store is\n"
        "# world-readable.\n"
        "{\n"
        f"  agentUser = {nix_string(agent)};\n"
        # The same home the driver creates and run_sync/run_envvars write into.
        f"  homeDirectory = {nix_string(f'/home/{agent}')};\n"
        f"  jjName = {nix_string(context['DEVBOX_JJ_NAME'])};\n"
        f"  jjEmail = {nix_string(context['DEVBOX_JJ_EMAIL'])};\n"
        f"  checkAll = {'true' if check_all else 'false'};\n"
        "}\n")


def _payload_file(path: Path, dest: str) -> PayloadFile:
    """A host file as-is: its exact bytes, and whether it is executable."""
    return PayloadFile(dest, path.read_bytes().decode("utf-8", "surrogateescape"),
                       0o755 if path.stat().st_mode & 0o111 else 0o644)


def _tree_files(src: Path, dest: str, pattern: str) -> list:
    """Every file under `src` matching `pattern`, as payload files under `dest`."""
    if not src.is_dir():
        return []
    return [_payload_file(p, f"{dest}/{p.relative_to(src).as_posix()}")
            for p in sorted(src.glob(pattern)) if p.is_file()]


def _workspace_nix_files(src: Path, dest: str) -> list:
    """A workspace's whole nix directory, minus `.git`. Symlinks stay symlinks,
    and one that leaves the directory is an error: it would dangle on the box,
    and following it could copy a secret into the world-readable store."""
    def unreadable(error: OSError):
        die(f"cannot read {error.filename}: {error.strerror}")

    paths = []
    # os.walk, not rglob: rglob silently skips what it cannot read. A link to a
    # directory is listed in `dirs` and not descended into.
    for root, dirs, names in os.walk(src, onerror=unreadable):
        paths += [Path(root, n) for n in dirs + names if n != ".git"]
        dirs[:] = [d for d in dirs if d != ".git"]
    files = []
    for path in sorted(paths):
        rel = path.relative_to(src)
        name = f"{dest}/{rel.as_posix()}"
        # lstat and not is_symlink/is_file: those answer False for what may not
        # be looked at, which would drop it from the payload without a word.
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                target = os.readlink(path)
                # Both readings must stay inside: as written (what survives the
                # move to the box) and as followed (through any link on the way).
                written = os.path.normpath(os.path.join(rel.parent, target))
                if (os.path.isabs(target) or written.split(os.sep)[0] == ".."
                        or not Path(os.path.realpath(path)).is_relative_to(
                            src.resolve())):
                    die(f"{path}: symlink to {target} leaves {src}. Only what "
                        f"is inside that directory travels to the box; copy the "
                        f"target into it.")
                files.append(PayloadFile(name, target, 0o777, symlink=True))
            elif stat.S_ISREG(mode):
                files.append(_payload_file(path, name))
        except OSError as error:
            unreadable(error)
    return files


def nix_payload_files(context: dict, config_dir: Optional[Path] = None,
                      check_all: bool = False) -> list:
    """The flake directory as payload files: the skeleton, the rendered
    `workspace.nix`, devbox's modules, the user's global modules (the whole
    tree, so `<name>/default.nix` and its assets work), and the whole of
    `<config_dir>/nix/` when it holds a `default.nix`. Nothing else in
    `config_dir` travels: beside `devbox.toml` sit the repos, and beside either
    config file the secrets."""
    if not (NIX_DIR / "flake.nix").is_file():
        die(f"devbox internal error: the home-manager flake is not at "
            f"{NIX_DIR} (broken install?)")
    files = [PayloadFile(f"{NIX_PAYLOAD_DIR}/{NIX_WORKSPACE_FILE}",
                         render_workspace_nix(context, check_all), 0o644)]
    files += [f for f in _tree_files(NIX_DIR, NIX_PAYLOAD_DIR, "*.nix")
              if f.path != f"{NIX_PAYLOAD_DIR}/{NIX_WORKSPACE_FILE}"]
    files += _tree_files(BUILTIN_MODULES_DIR, f"{NIX_PAYLOAD_DIR}/{NIX_BUILTIN_SUBDIR}", "*.nix")
    files += _tree_files(GLOBAL_MODULES_DIR, f"{NIX_PAYLOAD_DIR}/{NIX_GLOBAL_SUBDIR}", "**/*")
    if config_dir is not None:
        nix_dir = config_dir / WORKSPACE_NIX_SUBDIR
        module = nix_dir / WORKSPACE_MODULE_FILE
        # A link here could take in secrets.env, this workspace's or another's.
        if nix_dir.is_symlink():
            die(f"{nix_dir} is a symlink. Make it a real directory.")
        if _entry_exists(module):
            files += _workspace_nix_files(
                nix_dir, f"{NIX_PAYLOAD_DIR}/{NIX_WORKSPACE_SUBDIR}")
            # A link can dangle once staged, and the flake would then silently
            # fall back to the base profile.
            # (The walk above has already refused a link that leaves nix/.)
            if (not module.is_file() or ".git" in
                    Path(os.path.realpath(module)).relative_to(nix_dir.resolve()).parts):
                die(f"{module} does not resolve to a file that is staged.")
        elif (config_dir / WORKSPACE_MODULE_FILE).is_file():
            warn(f"ignoring {config_dir / WORKSPACE_MODULE_FILE}: the "
                 f"workspace's module is {module}.")
    return files


# The placeholder attachment `devbox nix check` evaluates against. A check has
# no workspace to take these from, and nothing in the flake may depend on their
# values anyway: a module reads `config.devbox.workspace.*` as opaque strings.
CHECK_CONTEXT = {
    "DEVBOX_AGENT_USER": "agent",
    "DEVBOX_JJ_NAME": "Nix Check",
    "DEVBOX_JJ_EMAIL": "nix-check@example.invalid",
}


def nix_check_files(config_dir: Optional[Path] = None,
                    context: Optional[dict] = None) -> list:
    """The payload flake as `devbox nix check` evaluates it: the workspace's
    own module (if any) plus EVERY devbox and global module, so a typo in a
    module no workspace imports still fails the check."""
    return nix_payload_files(context or CHECK_CONTEXT, config_dir, check_all=True)


# ---- payload assembly -------------------------------------------------------
def _assemble(specs: list, context: dict, scope: str, repos: list = ()) -> list:
    """The payload files for one run: the driver, the scope-narrowed manifest,
    the context, the workspace's checkouts, and every mod that has something to
    do in this scope."""
    if not DRIVER_PATH.is_file():
        die(f"devbox internal error: provisioning driver not found at "
            f"{DRIVER_PATH} (broken install?)")
    manifest = render_manifest(specs, scope)
    payload = [
        PayloadFile("provision-driver.sh", DRIVER_PATH.read_text(), 0o755),
        PayloadFile("manifest", manifest, 0o644),
        PayloadFile("context.env", render_env_file(context), 0o644),
        PayloadFile("repos", render_repos(repos), 0o644),
    ]
    for spec in specs:
        if scoped_runas(spec.runas, scope):
            payload.append(PayloadFile(f"mods/{spec.name}.sh", spec.path.read_text(), 0o755))
    return payload


def build_box_payload(admin_user: str, gc: GlobalConfig) -> list:
    """The provisioning payload for a box itself: the fixed box playbook, run as
    the privileged account (and root). No workspace is involved, so no agent
    account is created and no jj identity is required. Takes just the account
    rather than a whole BoxSpec, because that is all a box run needs - the rest
    of a box's shape only matters at launch."""
    return _assemble(load_mod_specs(box_playbook(), None),
                     _box_context(admin_user, gc), SCOPE_BOX)


def build_payload(workspace: WorkspaceConfig, gc: GlobalConfig, admin_user: str) -> list:
    """The full provisioning payload for one attachment (driver + manifest +
    context + repos + resolved mods + the home-manager flake), as PayloadFiles.
    Tarred and run over SSH by both `devbox create` and `devbox sync --mods` -
    the identical set either way.

    The flake travels with an attachment and not with a box, because
    home-manager describes one account's home: a box run has no account to
    switch, and the privileged one is deliberately left on the distro's packages.

    Validates BOTH configured playbooks' metadata (`runas` targets and
    `requires` ordering) first. This is the single choke point: build_payload
    always builds the whole manifest, so deps are checked against the box's
    cumulative state."""
    _reject_nix_in_mods_dirs(workspace.marker.mods_dir)
    validate_playbooks(workspace)
    specs = load_mod_specs(workspace_playbook(workspace), workspace.marker.mods_dir)
    reject_repos_in_nix_dir(workspace)
    context = _workspace_context(workspace, gc, admin_user)
    payload = _assemble(specs, context, SCOPE_WORKSPACE, workspace.repos)
    payload.extend(nix_payload_files(context, workspace.marker.config_path.parent))
    return payload


def build_tarball(payload: list) -> bytes:
    """A gzip tar of the payload, piped over SSH and extracted as the SSH user
    into a per-run temp dir the driver then makes agent-readable (the payload
    carries no secrets - see the module docstring). Deterministic (mtime=0) so
    identical inputs produce identical bytes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for pf in payload:
            info = tarfile.TarInfo(pf.path)
            info.mode = pf.mode
            info.mtime = 0
            if pf.symlink:
                info.type, info.linkname = tarfile.SYMTYPE, pf.content
                tar.addfile(info)
            else:
                info.size = len(pf.data)
                tar.addfile(info, io.BytesIO(pf.data))
    return buf.getvalue()
