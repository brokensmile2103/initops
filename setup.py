#!/usr/bin/env python3
import os
import sys
import subprocess
import secrets
import re
import datetime
import json
import urllib.request
import urllib.error
import ast
import glob
import tempfile
import time
import shutil
import hashlib

VERSION = "2.1.0"
LOCK_FILE            = "/etc/.initops_deployed.lock"
WEBSITES_CONFIG_FILE = "/etc/.initops_websites.conf"
PULSE_CONFIG_FILE    = "/etc/.initops_pulse.conf"
PULSE_SCRIPT_PATH    = "/usr/local/bin/init-server-pulse.sh"
PULSE_CRON_D_PATH    = "/etc/cron.d/initops-server-pulse"
# Alert/recovery state. Was /tmp (wiped on reboot, so a reboot during an incident lost the
# "recovered" message and re-fired the alert). /var/lib survives reboots.
PULSE_STATE_DIR      = "/var/lib/initops/pulse"
PULSE_DISK_THRESHOLD = 85   # % disk used
PULSE_RAM_THRESHOLD  = 90   # % RAM used
PULSE_CPU_THRESHOLD  = 90   # % per-core load avg (1m)

# Same source install.sh fetches from, so `initops update` always pulls
# from the one canonical location.
INITOPS_INSTALL_URL = "https://raw.githubusercontent.com/brokensmile2103/initops/main/setup.py"
INITOPS_BIN_PATH     = "/usr/local/bin/initops"

if os.geteuid() != 0:
    print("\033[1;31m[ERROR]\033[0m Root privileges required.")
    sys.exit(1)

# =============================================================================
# OS SUPPORT MATRIX (v2.1.0) — Ubuntu 24.04 LTS (noble) + Ubuntu 26.04 LTS (resolute)
# =============================================================================
# php_source:
#   "sury"    PHP comes from packages.sury.org/php (Ondřej Surý's repository; it replaces
#             the frozen ppa:ondrej/php). Used on BOTH releases since 2.1.0:
#               24.04 — its own repositories only carry PHP 8.3, so 8.4+ need Sury.
#               26.04 — Ubuntu ships PHP 8.5 itself, but Sury carries newer 8.5 point
#                       releases and is the only source of PHP 8.6.
#   "archive" PHP comes straight from Ubuntu's OWN repositories — no third-party repo.
# archive_php_versions:
#   Branches the OS's OWN repositories carry. When packages.sury.org cannot be reached /
#   has no build / its packages fail to install, InitOps falls back to these (26.04 ->
#   PHP 8.5 from the `resolute` archive). Empty = no fallback (24.04 behaves as in 2.0.x).
# f2b_banaction:
#   Fail2Ban ban backend. 24.04 keeps iptables (unchanged from 1.9.x); 26.04 uses
#   nftables, which is both Ubuntu's and fail2ban 1.1's own default.
SUPPORTED_UBUNTU = {
    "24.04": {
        "codename": "noble",
        "php_source": "sury",
        "php_versions": ("8.3", "8.4", "8.5", "8.6"),
        "archive_php_versions": (),
        "default_php": "8.5",
        "f2b_banaction": "iptables-multiport",
    },
    "26.04": {
        "codename": "resolute",
        "php_source": "sury",
        "php_versions": ("8.5", "8.6"),
        "archive_php_versions": ("8.5",),
        "default_php": "8.5",
        "f2b_banaction": "nftables",
    },
}

# Every PHP branch InitOps can DETECT on a running server (lock file / sockets / pool
# dirs). Which of them may be freshly INSTALLED depends on the OS (see above): a server
# upgraded from 24.04 to 26.04 may still be running PHP 8.4 from the Sury repo and must keep
# working, even though 26.04 itself only offers PHP 8.5 / 8.6 for new installs.
KNOWN_PHP_VERS = ("8.3", "8.4", "8.5", "8.6")

# Wait up to 5 minutes for the dpkg lock instead of failing at once. On a freshly
# provisioned VPS, unattended-upgrades / cloud-init often hold the lock for the first
# minutes, which made a bare `apt-get` die instantly with "Could not get lock".
APT_GET = "apt-get -o DPkg::Lock::Timeout=300"

# PHP packages for Ubuntu 24.04 come from Ondřej Surý's own repository. The Launchpad
# PPA (ppa:ondrej/php) is frozen / being retired ("Use https://packages.sury.org/php/
# instead") — the same repository that has always served Debian is used for Ubuntu now.
SURY_REPO_URL     = "https://packages.sury.org/php/"
SURY_KEYRING_DEB  = "https://packages.sury.org/debsuryorg-archive-keyring.deb"
SURY_APT_GPG_URL  = "https://packages.sury.org/php/apt.gpg"
SURY_KEYRING_PATH = "/usr/share/keyrings/debsuryorg-archive-keyring.gpg"
SURY_SOURCES_FILE = "/etc/apt/sources.list.d/php.sources"
# 26.04 only: Ubuntu's archive ALSO ships php8.5-*, so without a pin apt would pick
# whichever version string happens to be higher, possibly mixing both sources inside one
# PHP branch. Pinning Sury's PHP packages above the archive keeps the stack on one source.
SURY_PIN_FILE     = "/etc/apt/preferences.d/initops-php-sury.pref"

# wp-cli lives here. cron runs with PATH=/usr/bin:/bin, so crontab lines MUST use the full
# path (InitOps < 2.1.0 wrote a bare `wp`, which cron never found — see repair_wp_cron_paths).
WP_CLI_BIN = "/usr/local/bin/wp"


def _read_os_release():
    """Parses /etc/os-release into a dict (values unquoted). {} if it can't be read."""
    data = {}
    try:
        with open('/etc/os-release', 'r') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, _, value = line.partition('=')
                data[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        return {}
    return data


def get_os_info():
    """Support profile of the running OS (a copy of its SUPPORTED_UBUNTU entry plus
    'version' and 'pretty'), or None when the OS is not a supported Ubuntu LTS."""
    data = _read_os_release()
    if data.get("ID") != "ubuntu":
        return None
    profile = SUPPORTED_UBUNTU.get(data.get("VERSION_ID", ""))
    if profile is None:
        return None
    info = dict(profile)
    info["version"] = data["VERSION_ID"]
    info["pretty"] = data.get("PRETTY_NAME") or f"Ubuntu {data['VERSION_ID']} LTS"
    return info


def current_os():
    """OS profile of the running system. Falls back to the 24.04 profile ONLY if called
    on an unsupported OS — check_os() aborts long before that in every real code path."""
    return get_os_info() or dict(SUPPORTED_UBUNTU["24.04"], version="24.04", pretty="Ubuntu 24.04 LTS")


def supported_php_versions():
    """PHP branches that may be freshly installed on this OS."""
    return current_os()["php_versions"]


def php_uses_sury():
    """True when PHP has to come from packages.sury.org/php, False when Ubuntu's own repos carry it."""
    return current_os()["php_source"] == "sury"


def check_os():
    """Aborts unless running on a supported Ubuntu LTS. Returns its profile (see get_os_info)."""
    data = _read_os_release()
    if not data:
        print("\033[1;31m[ERROR]\033[0m Cannot detect OS. /etc/os-release not found.")
        sys.exit(1)

    info = get_os_info()
    if info is None:
        detected = data.get("PRETTY_NAME") or data.get("NAME") or "unknown"
        supported = " / ".join(f"Ubuntu {v} LTS" for v in SUPPORTED_UBUNTU)
        print(f"\033[1;31m[ERROR]\033[0m Unsupported operating system: {detected}")
        print(f"       InitOps {VERSION} supports {supported}. Aborting.")
        sys.exit(1)
    return info


def run_cmd(cmd, ignore_error=False):
    """Executes a system shell process silently."""
    try:
        subprocess.run(cmd, shell=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except subprocess.CalledProcessError:
        if not ignore_error:
            print(f"\033[1;31m[ERROR]\033[0m Command failed: {cmd}")
        return False


def ipv6_listen_line(port=80, extra=""):
    """`listen [::]:PORT;` line for a vhost — or a comment when the kernel has no IPv6 at all
    (booted with ipv6.disable=1, some minimal VPS images / containers). nginx refuses to
    start on a [::] listener there ("Address family not supported"), which aborted the
    deploy at `nginx -t`. /proc/net/if_inet6 exists exactly when the kernel supports IPv6."""
    if os.path.exists("/proc/net/if_inet6"):
        return f"listen [::]:{port}{extra};"
    return f"# listen [::]:{port}{extra};  (IPv6 is disabled in this kernel)"


def db_cli():
    """Name of the MariaDB client binary. MariaDB 11.x (Ubuntu 26.04) prints a
    'Deprecated program name' warning whenever the legacy `mysql` name is used, so prefer
    `mariadb` (present since 10.5 — i.e. on 24.04 too) and fall back to `mysql`."""
    return "mariadb" if shutil.which("mariadb") else "mysql"

def get_system_resources():
    """Scans hardware assets and assigns the ideal hardware profile."""
    ram_mb = 0
    try:
        with open('/proc/meminfo', 'r') as f:
            for line in f:
                if 'MemTotal' in line:
                    ram_mb = int(line.split()[1]) // 1024
                    break
    except Exception:
        ram_mb = 1024

    cpu_cores = os.cpu_count() or 1

    # 6-tier profile aligned to real VPS RAM sizes
    if ram_mb < 1500:
        profile     = "micro"
        profile_txt = "Micro (< 1.5 GB)"
    elif ram_mb < 3500:
        profile     = "small"
        profile_txt = "Small (1.5 – 3.5 GB)"
    elif ram_mb < 6000:
        profile     = "standard"
        profile_txt = "Standard (3.5 – 6 GB  |  e.g. 4 GB VPS)"
    elif ram_mb < 14000:
        profile     = "medium"
        profile_txt = "Medium (6 – 14 GB  |  e.g. 8/12 GB VPS)"
    elif ram_mb < 24000:
        profile     = "large"
        profile_txt = "Large (14 – 24 GB  |  e.g. 16 GB VPS)"
    else:
        profile     = "xlarge"
        profile_txt = "XLarge (24 GB+  |  e.g. 32 GB+ Dedicated)"

    return cpu_cores, ram_mb, profile, profile_txt

def validate_input(prompt, default_value, pattern=r'^[a-zA-Z0-9_]+$'):
    """Sanitizes user parameters to safeguard internal system files."""
    while True:
        user_input = input(prompt).strip()
        if not user_input:
            return default_value
        if re.match(pattern, user_input):
            return user_input
        print("\033[1;31m[Error]\033[0m Invalid input pattern. Use alphanumeric characters and underscores only.")

def validate_domain(prompt, default_value="_"):
    """Validates domain name input to prevent config injection."""
    domain_pattern = r'^[a-zA-Z0-9._-]+$'
    while True:
        user_input = input(prompt).strip()
        if not user_input:
            return default_value
        if user_input == "_" or re.match(domain_pattern, user_input):
            return user_input
        print("\033[1;31m[Error]\033[0m Invalid domain format. Use alphanumeric characters, dots, and hyphens only.")

def _apt_has_candidate(pkg):
    """True when apt knows an INSTALLABLE candidate for `pkg`. Purely virtual package
    names (e.g. php8.5-exif on Ubuntu 26.04, which php8.5-common provides) return False."""
    check = subprocess.run(
        f"apt-cache policy {pkg}", shell=True,
        capture_output=True, text=True
    )
    return (
        check.returncode == 0
        and "Candidate:" in check.stdout
        and "Candidate: (none)" not in check.stdout
    )

def _remove_legacy_ondrej_ppa():
    """Drops the frozen ppa:ondrej/php source (and its key) plus any hand-made
    packages.sury.org entry from an older setup, so apt never sees the same repository
    twice and stops complaining that the PPA changed its Label. Safe to call on a
    machine that never had the PPA."""
    for pattern in ("/etc/apt/sources.list.d/ondrej-ubuntu-php*",
                    "/etc/apt/trusted.gpg.d/ondrej-ubuntu-php*"):
        for path in glob.glob(pattern):
            try:
                os.remove(path)
            except OSError:
                pass
    for path in ("/etc/apt/sources.list.d/php.list", "/etc/apt/sources.list.d/php-sury.list"):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                if "packages.sury.org" not in f.read():
                    continue
            os.remove(path)
        except OSError:
            pass


def setup_sury_repo(codename):
    """Configures packages.sury.org/php for `codename` (the replacement for
    ppa:ondrej/php): migrates away from the old PPA, installs the signing keyring and
    writes a deb822 source. Idempotent — safe on a fresh box, on a re-run, and on a
    server that is still on the PPA. Returns True on success. Does NOT run apt update."""
    tmp_dir = tempfile.mkdtemp(prefix="sury-")
    try:
        deb_path = os.path.join(tmp_dir, "debsuryorg-archive-keyring.deb")
        keyring_ok = (
            run_cmd(f"curl -fsSLo {deb_path} {SURY_KEYRING_DEB}", ignore_error=True)
            and run_cmd(f"dpkg -i {deb_path}", ignore_error=True)
            and os.path.exists(SURY_KEYRING_PATH)
        )
        if not keyring_ok:
            # Fallback: fetch the raw repository key into the very same path.
            keyring_ok = (
                run_cmd(f"curl -fsSLo {SURY_KEYRING_PATH} {SURY_APT_GPG_URL}", ignore_error=True)
                and os.path.exists(SURY_KEYRING_PATH)
            )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not keyring_ok:
        print(f"\033[1;31m[ERROR]\033[0m Could not install the packages.sury.org signing key.")
        print(f"       Check that this server can reach {SURY_REPO_URL}")
        return False

    # Key is in place — only now retire the frozen PPA (never leave the box with no PHP source).
    _remove_legacy_ondrej_ppa()

    try:
        with open(SURY_SOURCES_FILE, "w", encoding="utf-8") as f:
            f.write(
                "Types: deb\n"
                f"URIs: {SURY_REPO_URL}\n"
                f"Suites: {codename}\n"
                "Components: main\n"
                f"Signed-By: {SURY_KEYRING_PATH}\n"
            )
    except OSError as e:
        print(f"\033[1;31m[ERROR]\033[0m Could not write {SURY_SOURCES_FILE}: {e}")
        return False
    return True


def _sury_configured():
    """True when this machine already has the packages.sury.org/php apt source."""
    return os.path.exists(SURY_SOURCES_FILE)


def _apt_in_sury(pkg):
    """True when packages.sury.org actually publishes `pkg` for this release/arch (checked
    against the downloaded index, so an unreachable repo or a missing build both read False)."""
    res = subprocess.run(f"apt-cache madison {pkg}", shell=True, capture_output=True, text=True)
    return res.returncode == 0 and "packages.sury.org" in res.stdout


def _write_sury_pin():
    """Prefers packages.sury.org over the Ubuntu archive for PHP packages (26.04 only, where
    both carry php8.5-*). Priority 700 < 1000: never forces a downgrade of anything."""
    try:
        with open(SURY_PIN_FILE, "w", encoding="utf-8") as f:
            f.write(
                "# Managed by InitOps: PHP packages come from packages.sury.org/php.\n"
                "# Delete this file (and /etc/apt/sources.list.d/php.sources) to go back to\n"
                "# Ubuntu's own PHP packages.\n"
                "Package: php* libphp* libapache2-mod-php*\n"
                "Pin: origin packages.sury.org\n"
                "Pin-Priority: 700\n"
            )
    except OSError as e:
        print(f"\033[1;33m[WARN]\033[0m Could not write {SURY_PIN_FILE}: {e}")


def _drop_sury_repo():
    """Removes the Sury source + pin InitOps wrote (used when falling back to the archive)."""
    for path in (SURY_SOURCES_FILE, SURY_PIN_FILE):
        try:
            os.remove(path)
        except OSError:
            pass


def prepare_php_repo(php_ver, allow_sury=True):
    """Makes apt able to install php{php_ver}-fpm. Never exits. Returns the source that will
    be used — "sury" or "archive" — or None when no source can provide this branch.

    Sury first (packages.sury.org/php). If it cannot be set up, is unreachable, or has no
    build of this branch, fall back to the OS's own repositories when they carry the branch
    (26.04 -> PHP 8.5). A Sury source added by THIS call is removed again on fallback, so a
    broken third-party repo is never left behind; a pre-existing one is left untouched.
    Does NOT run the package installation itself."""
    os_info = current_os()
    archive_vers = os_info.get("archive_php_versions", ())
    fpm = f"php{php_ver}-fpm"
    had_sury = _sury_configured()

    if os_info["php_source"] != "sury":
        return "archive" if _apt_has_candidate(fpm) else None

    if allow_sury:
        print(f" -> {os_info['pretty']}: PHP {php_ver} from packages.sury.org/php.")
        if setup_sury_repo(os_info["codename"]):
            if archive_vers:
                _write_sury_pin()
            if not run_cmd(f"{APT_GET} update", ignore_error=True):
                print("\033[1;33m[WARN]\033[0m 'apt-get update' reported errors (one of the sources is failing).")
            if _apt_in_sury(fpm):
                return "sury"
            print(f"\033[1;33m[WARN]\033[0m packages.sury.org/php has no {fpm} for "
                  f"{os_info['codename']} on this architecture (or could not be reached).")
        if not archive_vers and _apt_has_candidate(fpm):
            # 24.04 + an older, still-working Sury/PPA setup: keep the 2.0.x behaviour.
            return "sury"

    if php_ver in archive_vers:
        print(f"\033[1;33m -> Falling back to PHP {php_ver} from Ubuntu's own repositories.\033[0m")
        if not had_sury and _sury_configured():
            _drop_sury_repo()
        run_cmd(f"{APT_GET} update", ignore_error=True)
        if _apt_has_candidate(fpm):
            return "archive"
        print(f"\033[1;31m[ERROR]\033[0m {fpm} has no installable candidate in the Ubuntu repositories either.")
        print("       Check your network / apt sources (the 'universe' component must be enabled).")
    return None


def _legacy_ondrej_ppa_present():
    """True when this machine still has an apt source for the frozen ppa:ondrej/php."""
    if glob.glob("/etc/apt/sources.list.d/ondrej-ubuntu-php*"):
        return True
    for path in glob.glob("/etc/apt/sources.list.d/*.list") + ["/etc/apt/sources.list"]:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s.startswith("#") and "ppa.launchpad" in s and "/ondrej/php/" in s:
                        return True
        except OSError:
            pass
    return False


def migrate_php_repo(force=False):
    """Moves an already-deployed Ubuntu 24.04 server from the frozen ppa:ondrej/php to
    packages.sury.org/php. Runs on every launch (including `initops update`) and does
    nothing unless the old PPA is still configured on a deployed server, so it is cheap
    and safe to call repeatedly. `force` skips the 'deployed' check (manual command).
    Never raises and never aborts the caller. Returns True when a migration ran."""
    try:
        os_info = get_os_info()
        if not os_info or os_info["php_source"] != "sury":
            return False
        if not force and not os.path.exists(LOCK_FILE):
            return False   # fresh box: install_packages() sets the repo up itself
        if not _legacy_ondrej_ppa_present():
            return False

        print("\033[1;33m[*] This server still uses the frozen ppa:ondrej/php source. "
              "Migrating to packages.sury.org/php...\033[0m")
        if not setup_sury_repo(os_info["codename"]):
            print("\033[1;33m[WARN]\033[0m PHP repository migration failed — nothing was "
                  "changed in your PHP install. Retry with: initops migrate-php-repo\033[0m")
            return False
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        if not run_cmd(f"{APT_GET} update", ignore_error=True):
            print("\033[1;33m[WARN]\033[0m 'apt-get update' reported errors after the migration. "
                  "Run it manually to see which source is failing.\033[0m")
            return True
        print("\033[1;32m -> PHP packages now come from packages.sury.org/php.\033[0m")
        return True
    except Exception as e:
        print(f"\033[1;33m[WARN]\033[0m PHP repository migration skipped: {e}")
        return False


def _php_package_list(v):
    """Builds the full apt package string for one PHP branch.

    Two package sources (see SUPPORTED_UBUNTU):

    * sury (packages.sury.org/php — 24.04: PHP 8.3 / 8.4 / 8.5 / 8.6, 26.04: 8.5 / 8.6)
    * archive (fallback, Ubuntu 26.04's own repositories, PHP 8.5 only)

    Core PHP packages must exist for every supported branch — if one is missing,
    something is genuinely wrong (bad repo / missing `universe` / wrong arch).

    Shared by the initial deploy (install_packages) and the post-deploy
    PHP Version Manager.

    2.1.0: every package outside the bundled core extensions is availability-checked, so
    one missing build never aborts the whole deploy. This matters for brand-new branches
    (PHP 8.6): PECL modules such as redis / imagick are rebuilt by the repository some
    time after a PHP release. Purely virtual names (exif provided by php-common, opcache
    built into core since 8.5) are skipped quietly.
    """
    php_core = (
        f"php{v}-fpm php{v}-cli php{v}-mysql php{v}-bcmath "
        f"php{v}-mbstring php{v}-intl "
        f"php{v}-gd "
        f"php{v}-xml "
        f"php{v}-curl "
        f"php{v}-zip php{v}-soap"
    )

    # (package, warn_loudly, why it may be missing)
    optional_extensions = [
        (f"php{v}-opcache", False, "OPcache is built into PHP core since 8.5"),
        (f"php{v}-exif",    False, f"exif is provided by php{v}-common"),
        (f"php{v}-xmlrpc",  False, "PECL xmlrpc is not built for this branch (xmlrpc.php is blocked anyway)"),
        (f"php{v}-redis",   True,  "PECL redis not built for this branch yet — the Redis object cache "
                                   "cannot connect until it is installed"),
        (f"php{v}-imagick", True,  "PECL imagick not built for this branch yet — WordPress falls back to GD"),
    ]

    available_optional = []
    for pkg, loud, why in optional_extensions:
        if _apt_has_candidate(pkg):
            available_optional.append(pkg)
        elif loud:
            print(f"\033[1;33m[WARN] Skipping {pkg}: {why}.\033[0m")
            print(f"\033[1;33m       Install it later with: {APT_GET} install -y {pkg}\033[0m")
        else:
            print(f" -> Skipping {pkg}: {why}.")

    if available_optional:
        return php_core + " " + " ".join(available_optional)
    return php_core

def _ensure_universe():
    """php-fpm, redis-server, fail2ban, certbot, iptables-persistent and imagemagick all
    live in Ubuntu's `universe` component. Practically every Ubuntu image has it enabled,
    but minimal / custom images may not — enable it instead of failing later."""
    if _apt_has_candidate("redis-server"):
        return
    print(" -> 'universe' repository component is not enabled; enabling it...")
    run_cmd("add-apt-repository -y universe", ignore_error=True)
    run_cmd(f"{APT_GET} update")

def install_packages(php_ver=None):
    """Installs the LEMP stack. Returns (php_ver, php_source) actually installed — php_ver
    can differ from the request when 26.04 had to fall back from PHP 8.6 (Sury only) to
    PHP 8.5 from Ubuntu's own repositories."""
    os_info = current_os()
    if php_ver is None:
        php_ver = os_info["default_php"]
    if php_ver not in os_info["php_versions"]:
        print(f"\033[1;31m[ERROR]\033[0m PHP {php_ver} is not available on {os_info['pretty']}. "
              f"Supported here: {', '.join(os_info['php_versions'])}.")
        sys.exit(1)
    archive_vers = os_info.get("archive_php_versions", ())
    had_sury = _sury_configured()

    print(f"\n\033[1;32m[*] Installing LEMP stack (PHP {php_ver}), Certbot & Firewall...\033[0m")
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    os.environ["NEEDRESTART_MODE"] = "a"   # never stop at the needrestart prompt on an unattended install

    run_cmd(f"{APT_GET} update")
    # `cron` is normally preinstalled, but minimal cloud images omit it — WP-Cron and the
    # Server Monitor both depend on it, so make it explicit.
    run_cmd(f"{APT_GET} install -y software-properties-common curl unzip ghostscript gnupg2 ca-certificates lsb-release cron")
    _ensure_universe()

    # Bypass interactive prompts for iptables-persistent
    run_cmd("echo iptables-persistent iptables-persistent/autosave_v4 boolean true | debconf-set-selections")
    run_cmd("echo iptables-persistent iptables-persistent/autosave_v6 boolean true | debconf-set-selections")

    src = prepare_php_repo(php_ver)
    if src is None and archive_vers and php_ver not in archive_vers:
        # e.g. PHP 8.6 on 26.04 while packages.sury.org is unreachable: the distro branch
        # is a working site today, which beats an aborted deploy.
        fallback = archive_vers[-1]
        print(f"\033[1;33m[WARN]\033[0m PHP {php_ver} is only available from packages.sury.org/php, "
              f"which failed. Falling back to PHP {fallback}.\033[0m")
        php_ver = fallback
        src = prepare_php_repo(php_ver, allow_sury=False)
    if src is None:
        print(f"\033[1;31m[ERROR]\033[0m php{php_ver}-fpm has no installable candidate.")
        print(f"       Run '{APT_GET} update' and 'apt-cache policy php{php_ver}-fpm' to see why.")
        sys.exit(1)

    base_packages = (
        "nginx mariadb-server redis-server "
        "imagemagick "
        "certbot python3-certbot-nginx "
        "iptables iptables-persistent"
    )

    packages = base_packages + " " + _php_package_list(php_ver)
    ok = run_cmd(f"{APT_GET} install -y {packages}", ignore_error=True)

    if not ok and src == "sury" and archive_vers and not had_sury:
        # Sury's packages did not install (half-published build, dependency clash ...).
        # Retry once with the distro's own PHP before giving up.
        fallback = php_ver if php_ver in archive_vers else archive_vers[-1]
        print(f"\033[1;33m[WARN]\033[0m Installing PHP {php_ver} from packages.sury.org/php failed. "
              f"Retrying with PHP {fallback} from Ubuntu's own repositories...\033[0m")
        _drop_sury_repo()
        php_ver = fallback
        src = prepare_php_repo(php_ver, allow_sury=False)
        if src:
            packages = base_packages + " " + _php_package_list(php_ver)
            ok = run_cmd(f"{APT_GET} install -y {packages}", ignore_error=True)

    if not ok:
        print(f"\033[1;31m[ERROR]\033[0m Failed to install PHP {php_ver} packages.")
        if src == "sury":
            print(f"       packages.sury.org/php may not have fully built all PHP {php_ver} extensions yet")
            print(f"       for this Ubuntu release/architecture. Try 'apt-cache policy php{php_ver}-fpm'")
            print(f"       to check package availability, or pick a different PHP version.")
        else:
            print(f"       Ubuntu's repositories could not satisfy the package set for PHP {php_ver}.")
            print("       Make sure the 'universe' component is enabled and run 'apt-get update'.")
        print(f"       To see the exact apt error, run:  {APT_GET} install -y {packages}")
        sys.exit(1)
    src_txt = "packages.sury.org/php" if src == "sury" else "Ubuntu's own repositories"
    print(f"\033[1;32m -> System packages deployed successfully (PHP {php_ver} from {src_txt}).\033[0m")
    return php_ver, src

def setup_firewall():
    print("\033[1;32m[*] Configuring Iptables Firewall...\033[0m")
    run_cmd("iptables -I INPUT -p tcp --dport 22 -j ACCEPT")  # SSH
    run_cmd("iptables -I INPUT -p tcp --dport 80 -j ACCEPT")  # HTTP
    run_cmd("iptables -I INPUT -p tcp --dport 443 -j ACCEPT") # HTTPS

    run_cmd("netfilter-persistent save")
    run_cmd("systemctl enable netfilter-persistent")
    print("\033[1;32m -> Firewall ports (22, 80, 443) secured and saved.\033[0m")

def build_fail2ban_conf(os_info=None):
    """Content of /etc/fail2ban/jail.local for the given OS.

    24.04 -> byte-for-byte the 1.9.x configuration (iptables action, distro-provided
             %(sshd_backend)s).
    26.04 -> nftables action + the systemd/journald backend. Ubuntu 26.04 logs sshd to
             the journal only (there is no /var/log/auth.log), and fail2ban 1.1.0's
             Debian defaults (jail.d/defaults-debian.conf) already use exactly these two
             settings — they are repeated here so this file stays self-contained.
    """
    os_info = os_info or current_os()
    if os_info["f2b_banaction"] == "nftables":
        return (
            "[DEFAULT]\n"
            "bantime = 3600\n"
            "findtime = 600\n"
            "maxretry = 5\n"
            "banaction = nftables\n"
            "banaction_allports = nftables[type=allports]\n\n"
            "[sshd]\n"
            "enabled = true\n"
            "port = ssh\n"
            "backend = systemd\n"
        )
    return (
        "[DEFAULT]\n"
        "bantime = 3600\n"
        "findtime = 600\n"
        "maxretry = 5\n"
        f"banaction = {os_info['f2b_banaction']}\n\n"
        "[sshd]\n"
        "enabled = true\n"
        "port = ssh\n"
        "logpath = %(sshd_log)s\n"
        "backend = %(sshd_backend)s\n"
    )

def setup_fail2ban():
    print("\033[1;32m[*] Installing and configuring Fail2Ban...\033[0m")

    os_info = current_os()
    pkgs = "fail2ban"
    if os_info["f2b_banaction"] == "nftables":
        pkgs += " nftables"   # the ban action shells out to `nft`
    run_cmd(f"{APT_GET} install -y {pkgs}")

    with open('/etc/fail2ban/jail.local', 'w') as f:
        f.write(build_fail2ban_conf(os_info))

    run_cmd("systemctl enable fail2ban")
    run_cmd("systemctl restart fail2ban")

    # Jails are started asynchronously after the service is up — poll for a few seconds
    # before deciding whether the sshd jail really came alive.
    jail_ok = False
    for _ in range(10):
        chk = subprocess.run("fail2ban-client status sshd", shell=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if chk.returncode == 0:
            jail_ok = True
            break
        time.sleep(1)

    if jail_ok:
        print("\033[1;32m -> Fail2Ban active: SSH brute-force protection enabled.\033[0m")
    else:
        print("\033[1;33m[WARNING]\033[0m Fail2Ban is installed, but the 'sshd' jail did not come up.")
        print("          Check:  journalctl -u fail2ban -n 30   and   fail2ban-client status")

def setup_kernel_tuning():
    print("\033[1;32m[*] Applying OS Network & Kernel Tuning (TCP BBR & Limits)...\033[0m")
    
    sysctl_conf = """
# 1. Optimize File and Monitor Limits
fs.file-max = 2000000
fs.inotify.max_user_watches = 524288

# 2. Optimize TCP/IP Stack & Connection Drop Prevention (Spike/Light DDoS)
net.core.somaxconn = 65535
net.ipv4.tcp_max_syn_backlog = 65535
net.core.netdev_max_backlog = 65535
net.ipv4.tcp_syncookies = 1

# 3. Optimize Connection Lifecycle (Clean up dead sockets)
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_fin_timeout = 15
net.ipv4.tcp_keepalive_time = 600
net.ipv4.tcp_keepalive_intvl = 30
net.ipv4.tcp_keepalive_probes = 5
net.ipv4.ip_local_port_range = 1024 65000

# 4. Enable TCP BBR (Increase page load speed, reduce latency)
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr

# 5. Optimize Memory Allocation (Crucial for Redis Background Save)
vm.overcommit_memory = 1
"""
    
    with open('/etc/sysctl.d/99-initops-kernel.conf', 'w') as f:
        f.write(sysctl_conf.strip() + "\n")
    
    run_cmd("sysctl --system")
    print("\033[1;32m -> Kernel TCP/BBR and limits optimized successfully.\033[0m")


def setup_swap(profile):
    print("\033[1;32m[*] Configuring Swap Space & Storage Optimization...\033[0m")
    
    swap_size_gb = 0
    if profile == "micro":
        swap_size_gb = 2
    elif profile == "small":
        swap_size_gb = 2
    elif profile == "standard":
        swap_size_gb = 1
    else:
        swap_size_gb = 0
        
    if swap_size_gb == 0:
        print(" -> Profile has sufficient RAM. Skipping Swap allocation to save disk space.")
        return

    # Check if ANY swap is already active (Partition or File)
    swap_check = subprocess.run("swapon --show", shell=True, capture_output=True, text=True)
    if swap_check.stdout.strip():
        print(" -> System already has an active Swap. Skipping creation to avoid conflicts.")
    else:
        swap_file = "/swapfile"
        print(f" -> Allocating {swap_size_gb}GB Swap space...")
        run_cmd(f"fallocate -l {swap_size_gb}G {swap_file} || dd if=/dev/zero of={swap_file} bs=1M count={swap_size_gb * 1024}")
        run_cmd(f"chmod 600 {swap_file}")
        run_cmd(f"mkswap {swap_file}")
        run_cmd(f"swapon {swap_file}")
        
        # Safely persist Swap via fstab (Avoid duplicates)
        try:
            with open("/etc/fstab", "r") as f:
                fstab_content = f.read()
            if swap_file not in fstab_content:
                with open("/etc/fstab", "a") as fstab:
                    fstab.write(f"\n{swap_file} none swap sw 0 0\n")
        except Exception as e:
            print(f"\033[1;33m[WARNING]\033[0m Could not update /etc/fstab: {e}")
            
        print(f" -> Created {swap_size_gb}GB Swap file successfully.")

    print(" -> Optimizing Kernel Swappiness & Cache Pressure...")
    swap_sysctl = """
# Force OS to prioritize RAM. Only use Swap when RAM is critically low (< 10%)
vm.swappiness = 10
# Keep Filesystem Cache (Inodes/Dentries) in RAM longer to accelerate Nginx/Log I/O
vm.vfs_cache_pressure = 50
"""
    kernel_conf_path = '/etc/sysctl.d/99-initops-kernel.conf'
    mode = 'a' if os.path.exists(kernel_conf_path) else 'w'
    with open(kernel_conf_path, mode) as f:
        f.write("\n" + swap_sysctl.strip() + "\n")
        
    run_cmd("sysctl --system")
    print("\033[1;32m -> Swap memory optimized (Swappiness set to 10).\033[0m")

def _write_php_fpm_tuning(profile, ram_mb, cpu_cores, php_ver):
    """Generates all InitOps PHP drop-ins for one PHP branch:
      - pool.d/z_custom_pm.conf        (worker sizing from real memory budget)
      - conf.d/99-initops-runtime.ini  (limits + realpath cache)
      - conf.d/98-initops-opcache.ini  (OPcache sized per hardware profile)

    Shared by apply_tuning() (deploy / re-optimize) and the PHP Version
    Manager (switching branches), so a switched-to branch always gets the
    exact same tuning as a fresh deploy. Returns buffer_pool_mb so MariaDB
    sizing in apply_tuning() stays in sync with the same budget.
    """
    # Fixed per-tier worker counts overcommit RAM on machines at the low end
    # of a tier (e.g. old "medium" gave 24 workers on an 8 GB box that also
    # runs a 4 GB buffer pool + 2 GB Redis). Instead, compute how much RAM is
    # actually left for PHP after OS + MariaDB + Redis + OPcache shm, then
    # divide by a realistic worker size for a heavy WP theme/plugin stack.
    #
    # These maps mirror the EXACT values applied in apply_tuning() sections
    # 3 (Redis) and 4 (MariaDB), so the services never overcommit RAM
    # together. If you change a value there, change it here too.
    REDIS_MB       = {"micro": 128, "small": 384, "standard": 512,
                      "medium": 2048, "large": 4096, "xlarge": 8192}
    BP_CAP_MB      = {"micro": 256, "small": 512, "standard": 1536,
                      "medium": 4096, "large": 7168, "xlarge": 10**9}
    OS_RESERVED_MB = {"micro": 300, "small": 400, "standard": 512,
                      "medium": 512, "large": 768, "xlarge": 1024}

    # OPcache shared memory (allocated once, not per worker) — see section 2b.
    # micro stays at 96M: WP core + a heavy theme compile to well under that,
    # and the 1 GB tier leans on its 2 GB swap for absolute worst-case peaks.
    OPC_MEM_MB     = {"micro": 96,  "small": 192, "standard": 256,
                      "medium": 384, "large": 512, "xlarge": 512}

    buffer_pool_mb = min(int(ram_mb * 0.45), BP_CAP_MB[profile])

    # 1.1x: the buffer pool is not MariaDB's only allocation (per-connection
    # buffers, dictionary cache, log buffer all live outside it).
    php_avail_mb = max(
        256,
        ram_mb
        - OS_RESERVED_MB[profile]
        - int(buffer_pool_mb * 1.1)
        - REDIS_MB[profile]
        - OPC_MEM_MB[profile]
    )

    # Average worker RSS for a heavy WordPress theme/plugin stack.
    # Real-world values sit around 60–120 MB; 90 is a safe planning figure.
    AVG_WORKER_MB = 90
    MC_FLOOR = {"micro": 3,  "small": 5,  "standard": 10,
                "medium": 12, "large": 24, "xlarge": 48}
    MC_CAP   = {"micro": 4,  "small": 8,  "standard": 16,
                "medium": 36, "large": 64, "xlarge": 128}

    max_children  = max(MC_FLOOR[profile],
                        min(php_avail_mb // AVG_WORKER_MB, MC_CAP[profile]))
    start_servers = 1 if profile == "micro" else max(2, max_children // 4)
    min_spare     = start_servers
    max_spare     = max(start_servers + 1, max_children // 2)

    # Recycle workers more aggressively on RAM-starved tiers (leaky plugins).
    pm_max_requests = 300 if profile in ("micro", "small") else 500

    fpm_pool_conf = f"/etc/php/{php_ver}/fpm/pool.d/z_custom_pm.conf"
    fpm_conf = (
        "[www]\npm = dynamic\n"
        f"pm.max_children = {max_children}\n"
        f"pm.start_servers = {start_servers}\n"
        f"pm.min_spare_servers = {min_spare}\n"
        f"pm.max_spare_servers = {max_spare}\n"
        f"pm.max_requests = {pm_max_requests}\n"
        "pm.process_idle_timeout = 10s\n"
        "; Kill a worker stuck for > 150s (hung DB/API call) instead of letting it hold RAM\n"
        "request_terminate_timeout = 150s\n"
        "; Send PHP fatal errors / stderr to the PHP-FPM log — without this a 500 leaves no trace\n"
        "catch_workers_output = yes\n"
    )
    if profile not in ("micro", "small"):
        # Match the kernel's raised somaxconn — default backlog of 511 can
        # drop connections during short bursts on busy servers.
        fpm_conf += "listen.backlog = 1024\n"

    with open(fpm_pool_conf, 'w') as f:
        f.write(fpm_conf)

    # Named explicitly so it never collides with user-managed opcache config files
    php_ini_dropin = f"/etc/php/{php_ver}/fpm/conf.d/99-initops-runtime.ini"

    if profile == "micro":
        mem_limit = "128M"
    elif profile in ("small", "standard"):
        mem_limit = "256M"
    elif profile in ("medium", "large"):
        mem_limit = "512M"
    else:  # xlarge
        mem_limit = "1024M"

    php_tuning = (
        f"memory_limit = {mem_limit}\n"
        "post_max_size = 128M\n"
        "upload_max_filesize = 128M\n"
        "max_file_uploads = 120\n"
        "max_execution_time = 120\n"
        "max_input_time = 120\n"
        "max_input_vars = 3000\n"
        "default_socket_timeout = 60\n"
        "expose_php = Off\n"
        "; Cache resolved file paths — themes with many includes hammer stat()\n"
        "; syscalls without this. Cheap RAM, big win for heavy PHP codebases.\n"
        "realpath_cache_size = 4096k\n"
        "realpath_cache_ttl = 600\n"
    )

    with open(php_ini_dropin, 'w') as f:
        f.write(php_tuning)

    # -------------------------------------------------------------------------
    # 2b. OPcache — the single most important knob for heavy PHP themes
    # -------------------------------------------------------------------------
    # PHP defaults (128 MB shm, 10k files) overflow quickly on a full
    # WordPress stack (core + heavy theme + plugins easily exceed 10k files).
    # When OPcache overflows it hard-resets the whole cache repeatedly,
    # causing recompile storms and CPU spikes under load.
    opc_mem = OPC_MEM_MB[profile]
    if profile == "micro":
        opc_strings, opc_files = 16, 30000
    elif profile == "small":
        opc_strings, opc_files = 24, 50000
    elif profile == "standard":
        opc_strings, opc_files = 32, 65000
    elif profile == "medium":
        opc_strings, opc_files = 48, 100000
    else:  # large / xlarge
        opc_strings, opc_files = 64, 130000

    opcache_ini_dropin = f"/etc/php/{php_ver}/fpm/conf.d/98-initops-opcache.ini"
    opcache_tuning = (
        "; InitOps OPcache tuning (per hardware profile)\n"
        "opcache.enable = 1\n"
        f"opcache.memory_consumption = {opc_mem}\n"
        f"opcache.interned_strings_buffer = {opc_strings}\n"
        f"opcache.max_accelerated_files = {opc_files}\n"
        "opcache.max_wasted_percentage = 10\n"
        "; Revalidate changed files at most once per minute: near-zero stat()\n"
        "; overhead in production, while theme/plugin updates still apply\n"
        "; automatically within 60s (no manual FPM reload needed).\n"
        "opcache.validate_timestamps = 1\n"
        "opcache.revalidate_freq = 60\n"
        "; Some plugins read docblock annotations at runtime — keep comments.\n"
        "opcache.save_comments = 1\n"
        "; JIT stays OFF: WordPress-style workloads measure neutral-to-negative\n"
        "; with JIT while it still costs RAM. Safe default for a public tool.\n"
        "opcache.jit = off\n"
        "opcache.jit_buffer_size = 0\n"
    )

    with open(opcache_ini_dropin, 'w') as f:
        f.write(opcache_tuning)

    return buffer_pool_mb

def apply_tuning(profile, ram_mb, cpu_cores, php_ver=None):
    print(f"\033[1;32m[*] Applying performance optimizations for: {profile.upper()}...\033[0m")
    if php_ver is None:
        php_ver = _detect_php_ver()

    # -------------------------------------------------------------------------
    # 1. Nginx
    # -------------------------------------------------------------------------
    nginx_base = (
        "user www-data;\n"
        "worker_processes auto;\n"
        "worker_cpu_affinity auto;\n"
        "pid /run/nginx.pid;\n"
        "error_log /var/log/nginx/error.log crit;\n"
        "include /etc/nginx/modules-enabled/*.conf;\n"
    )

    # fastcgi buffers are sized for heavy pages: WordPress themes with long
    # archive/list pages easily emit 300 KB – 1 MB of HTML per request. If the
    # response doesn't fit in fastcgi_buffers, nginx spills it to a temp file
    # on disk for EVERY request — silent I/O tax. Buffers are allocated
    # per-connection only as needed, so generous sizes are safe.
    if profile == "micro":
        nginx_events   = "worker_rlimit_nofile 16384;\nevents { worker_connections 1024; use epoll; multi_accept on; }\n"
        nginx_buffers  = (
            "    client_body_buffer_size 64k; client_header_buffer_size 16k;\n"
            "    large_client_header_buffers 4 32k; client_max_body_size 128m;\n"
            "    fastcgi_buffering on; fastcgi_buffers 16 16k; fastcgi_buffer_size 32k; fastcgi_busy_buffers_size 64k;\n"
            "    fastcgi_connect_timeout 60; fastcgi_send_timeout 120; fastcgi_read_timeout 120;\n"
        )
        nginx_keepalive   = "    keepalive_timeout 15; keepalive_requests 10000;\n"
        nginx_file_cache  = "    open_file_cache max=10000 inactive=30s; open_file_cache_valid 60s; open_file_cache_min_uses 2; open_file_cache_errors on;\n"
    elif profile == "small":
        nginx_events   = "worker_rlimit_nofile 65535;\nevents { worker_connections 4096; use epoll; multi_accept on; }\n"
        nginx_buffers  = (
            "    client_body_buffer_size 128k; client_header_buffer_size 32k;\n"
            "    large_client_header_buffers 4 64k; client_max_body_size 128m;\n"
            "    fastcgi_buffering on; fastcgi_buffers 32 16k; fastcgi_buffer_size 32k; fastcgi_busy_buffers_size 64k;\n"
            "    fastcgi_connect_timeout 60; fastcgi_send_timeout 120; fastcgi_read_timeout 120;\n"
        )
        nginx_keepalive   = "    keepalive_timeout 20; keepalive_requests 20000;\n"
        nginx_file_cache  = "    open_file_cache max=50000 inactive=30s; open_file_cache_valid 60s; open_file_cache_min_uses 2; open_file_cache_errors on;\n"
    elif profile == "standard":
        nginx_events   = "worker_rlimit_nofile 65535;\nevents { worker_connections 4096; use epoll; multi_accept on; }\n"
        nginx_buffers  = (
            "    client_body_buffer_size 256k; client_header_buffer_size 64k;\n"
            "    large_client_header_buffers 4 128k; client_max_body_size 128m;\n"
            "    fastcgi_buffering on; fastcgi_buffers 32 32k; fastcgi_buffer_size 64k; fastcgi_busy_buffers_size 128k;\n"
            "    fastcgi_connect_timeout 60; fastcgi_send_timeout 120; fastcgi_read_timeout 120;\n"
        )
        nginx_keepalive   = "    keepalive_timeout 25; keepalive_requests 50000;\n"
        nginx_file_cache  = "    open_file_cache max=100000 inactive=30s; open_file_cache_valid 60s; open_file_cache_min_uses 2; open_file_cache_errors on;\n"
    elif profile == "medium":
        nginx_events   = "worker_rlimit_nofile 100000;\nevents { worker_connections 8192; use epoll; multi_accept on; }\n"
        nginx_buffers  = (
            "    client_body_buffer_size 256k; client_header_buffer_size 64k;\n"
            "    large_client_header_buffers 4 256k; client_max_body_size 128m;\n"
            "    fastcgi_buffering on; fastcgi_buffers 64 32k; fastcgi_buffer_size 64k; fastcgi_busy_buffers_size 256k;\n"
            "    fastcgi_connect_timeout 60; fastcgi_send_timeout 120; fastcgi_read_timeout 120;\n"
        )
        nginx_keepalive   = "    keepalive_timeout 30; keepalive_requests 100000;\n"
        nginx_file_cache  = "    open_file_cache max=200000 inactive=20s; open_file_cache_valid 30s; open_file_cache_min_uses 2; open_file_cache_errors on;\n"
    elif profile == "large":
        nginx_events   = "worker_rlimit_nofile 200000;\nevents { worker_connections 16384; use epoll; multi_accept on; }\n"
        nginx_buffers  = (
            "    client_body_buffer_size 512k; client_header_buffer_size 128k;\n"
            "    large_client_header_buffers 4 512k; client_max_body_size 128m;\n"
            "    fastcgi_buffering on; fastcgi_buffers 64 64k; fastcgi_buffer_size 128k; fastcgi_busy_buffers_size 512k;\n"
            "    fastcgi_connect_timeout 60; fastcgi_send_timeout 120; fastcgi_read_timeout 120;\n"
        )
        nginx_keepalive   = "    keepalive_timeout 30; keepalive_requests 200000;\n"
        nginx_file_cache  = "    open_file_cache max=350000 inactive=20s; open_file_cache_valid 30s; open_file_cache_min_uses 2; open_file_cache_errors on;\n"
    else:  # xlarge
        nginx_events   = "worker_rlimit_nofile 300000;\nevents { worker_connections 16384; use epoll; multi_accept on; }\n"
        nginx_buffers  = (
            "    client_body_buffer_size 512k; client_header_buffer_size 128k;\n"
            "    large_client_header_buffers 4 512k; client_max_body_size 128m;\n"
            "    fastcgi_buffering on; fastcgi_buffers 64 64k; fastcgi_buffer_size 128k; fastcgi_busy_buffers_size 512k;\n"
            "    fastcgi_connect_timeout 60; fastcgi_send_timeout 120; fastcgi_read_timeout 120;\n"
        )
        nginx_keepalive   = "    keepalive_timeout 30; keepalive_requests 200000;\n"
        nginx_file_cache  = "    open_file_cache max=500000 inactive=30s; open_file_cache_valid 60s; open_file_cache_min_uses 2; open_file_cache_errors on;\n"

    nginx_http = (
        "http {\n"
        "    limit_conn_zone $binary_remote_addr zone=conn_limit_per_ip:10m;\n"
        "    limit_req_zone $binary_remote_addr zone=req_limit_per_ip:10m rate=30r/s;\n"
        "    sendfile on; tcp_nopush on; tcp_nodelay on;\n"
        "    types_hash_max_size 2048; server_tokens off;\n"
        "    reset_timedout_connection on;\n"
        "    include /etc/nginx/mime.types; default_type application/octet-stream;\n"
        "    access_log off;\n"
        "    ssl_protocols TLSv1.2 TLSv1.3; ssl_prefer_server_ciphers on;\n"
        "    ssl_session_cache shared:SSL:10m; ssl_session_timeout 10m;\n"
        + nginx_keepalive
        + nginx_file_cache
        + "    gzip on; gzip_static on; gzip_vary on; gzip_proxied any;\n"
        "    gzip_comp_level 5; gzip_min_length 1024; gzip_http_version 1.1;\n"
        "    gzip_types text/plain text/css application/json application/javascript\n"
        "               application/xml image/svg+xml font/ttf font/otf application/font-woff2;\n"
        + nginx_buffers
        + "    include /etc/nginx/conf.d/*.conf;\n"
        "    include /etc/nginx/sites-enabled/*;\n"
        "}\n"
    )

    with open('/etc/nginx/nginx.conf', 'w') as f:
        f.write(nginx_base + nginx_events + nginx_http)

    # -------------------------------------------------------------------------
    # 2. PHP-FPM pool + runtime ini + OPcache (see _write_php_fpm_tuning)
    # -------------------------------------------------------------------------
    buffer_pool_mb = _write_php_fpm_tuning(profile, ram_mb, cpu_cores, php_ver)

    # -------------------------------------------------------------------------
    # 3. Redis
    # -------------------------------------------------------------------------
    redis_conf_path = "/etc/redis/redis.conf"

    # Previously this whole section was gated behind `if os.path.exists(...)`,
    # which meant a missing/relocated file caused every Redis directive
    # (including tcp-backlog/timeout/maxmemory/etc.) to be silently skipped
    # on that run — no warning, no error, script just moved on to MariaDB.
    # Redis tuning is not optional: self-heal once, then hard-fail loudly
    # rather than silently proceeding with a half-tuned (or untuned) instance.
    if not os.path.exists(redis_conf_path):
        print("\033[1;33m[WARN]\033[0m /etc/redis/redis.conf missing — "
              "reinstalling redis-server to restore it...")
        run_cmd(f"{APT_GET} install --reinstall -y redis-server", ignore_error=True)

    if not os.path.exists(redis_conf_path):
        print("\033[1;31m[ERROR]\033[0m /etc/redis/redis.conf still missing after "
              "reinstall attempt. Redis tuning CANNOT be applied — aborting instead "
              "of silently continuing.")
        sys.exit(1)

    with open(redis_conf_path, 'r') as f:
        r = f.read()

    r = r.replace("# unixsocket /run/redis/redis-server.sock", "unixsocket /var/run/redis/redis.sock")
    r = r.replace("# unixsocketperm 700", "unixsocketperm 770")

    # Defensive only: neutralizes an ACTIVE save line if the stock file ever
    # ships with one uncommented. Ubuntu 24.04's redis-server package ships
    # `save` pre-commented by default, so this regex alone never fires there —
    # that's exactly why `save ""` is now also written explicitly inside the
    # InitOps block below (guaranteed last, guaranteed applied, every time).
    r = re.sub(r'^save\s+\d+\s+\d+.*$', '# save ""', r, flags=re.MULTILINE)
    r = re.sub(r'^(dbfilename\s+dump\.rdb)', '# \\1', r, flags=re.MULTILINE)
    r = re.sub(r'^appendonly\s+yes', 'appendonly no', r, flags=re.MULTILINE)

    # Explicit BEGIN/END markers instead of "everything from the marker to
    # EOF" — a DOTALL match to end-of-string is fragile: if anything is ever
    # appended after this block on a future run, the old greedy strip would
    # silently eat it too. Bounded markers only ever remove exactly our own
    # block, every single re-apply, full stop.
    r = re.sub(
        r'\n# --- InitOps tuning BEGIN ---\n.*?\n# --- InitOps tuning END ---\n?',
        '', r, flags=re.DOTALL
    )
    r = r.rstrip("\n") + "\n"

    # The two replacements above only fire when the stock file still carries the commented
    # default socket lines (true for Redis 7.0 on 24.04 and Redis 8.0 on 26.04). If a future
    # package drops/rewords them, enable the socket explicitly inside the InitOps block
    # instead of silently ending up with no socket (WordPress talks to Redis through it).
    socket_lines = ""
    if not re.search(r'^unixsocket\s', r, flags=re.MULTILINE):
        socket_lines += "unixsocket /var/run/redis/redis.sock\n"
    if not re.search(r'^unixsocketperm\s', r, flags=re.MULTILINE):
        socket_lines += "unixsocketperm 770\n"

    _redis_tiers = {
        "micro":    dict(backlog=128,   maxmemory="128mb", samples=5,  maxclients=None,   hz=10),
        "small":    dict(backlog=511,   maxmemory="384mb", samples=10, maxclients=None,   hz=15),
        "standard": dict(backlog=511,   maxmemory="512mb", samples=10, maxclients=None,   hz=15),
        "medium":   dict(backlog=65536, maxmemory="2gb",   samples=10, maxclients=50000,  hz=15),
        "large":    dict(backlog=65536, maxmemory="4gb",   samples=10, maxclients=100000, hz=15),
        "xlarge":   dict(backlog=65536, maxmemory="8gb",   samples=10, maxclients=100000, hz=15),
    }
    tier = _redis_tiers.get(profile, _redis_tiers["standard"])

    maxclients_line = f"maxclients {tier['maxclients']}\n" if tier["maxclients"] else ""
    redis_extra = (
        "\n# --- InitOps tuning BEGIN ---\n"
        f"{socket_lines}"
        f"tcp-backlog {tier['backlog']}\ntimeout 300\ntcp-keepalive 300\nloglevel warning\n"
        "save \"\"\n"
        f"maxmemory {tier['maxmemory']}\nmaxmemory-policy allkeys-lru\nmaxmemory-samples {tier['samples']}\n"
        f"{maxclients_line}"
        "lazyfree-lazy-eviction yes\nlazyfree-lazy-expire yes\nlazyfree-lazy-server-del yes\n"
        f"activerehashing yes\nhz {tier['hz']}\n"
        "# --- InitOps tuning END ---\n"
    )

    with open(redis_conf_path, 'w') as f:
        f.write(r + redis_extra)

    run_cmd("usermod -aG redis www-data")
    os.makedirs("/var/run/redis", exist_ok=True)
    run_cmd("chown redis:redis /var/run/redis && chmod 775 /var/run/redis")

    # Force a restart HERE (don't just trust the later generic service loop,
    # which only checks the process is alive — not that our directives were
    # actually loaded) and verify the live value matches what we just wrote.
    run_cmd("systemctl restart redis-server")

    def _live_config(key):
        res = subprocess.run(
            f"redis-cli -s /var/run/redis/redis.sock CONFIG GET {key}",
            shell=True, capture_output=True, text=True
        )
        if res.returncode != 0:
            return None
        # redis-cli in raw/piped mode prints exactly "key\nvalue\n" for a
        # single CONFIG GET. Do NOT .strip() the whole stdout first — an
        # empty value (e.g. save "") legitimately renders as a blank second
        # line, and a blind strip() collapses "key\n\n" down to just "key",
        # making an empty value look identical to the key name itself.
        lines = res.stdout.split("\n")
        if len(lines) < 2:
            return None
        return lines[1].rstrip("\r")

    live_maxmemory = _live_config("maxmemory")
    live_save      = _live_config("save")

    if live_maxmemory is None or live_save is None:
        print("\033[1;31m[ERROR]\033[0m Could not verify live Redis config via "
              "the unix socket after restart. Redis tuning may not be active — "
              "check 'systemctl status redis-server' and 'journalctl -u redis-server'.")
        sys.exit(1)
    elif live_maxmemory == "0":
        print(f"\033[1;31m[ERROR]\033[0m Wrote maxmemory {tier['maxmemory']} to "
              f"{redis_conf_path} but the running instance still reports maxmemory=0 "
              f"after restart. The config file and the live process are out of sync — "
              f"aborting instead of reporting false success.")
        sys.exit(1)
    elif live_save != "":
        print(f"\033[1;31m[ERROR]\033[0m Expected RDB snapshotting to be disabled "
              f"(save \"\") but the running instance still reports save='{live_save}'. "
              f"Persistence is active when it shouldn't be — aborting instead of "
              f"reporting false success.")
        sys.exit(1)
    else:
        print(f"\033[1;32m -> Redis tuning applied and verified live "
              f"(maxmemory={live_maxmemory}, save disabled).\033[0m")

    # -------------------------------------------------------------------------
    # 4. MariaDB
    # -------------------------------------------------------------------------
    # NOTE: buffer_pool_mb is computed once in section 2 (min of 45% RAM and
    # BP_CAP_MB[profile]) so PHP-FPM sizing and MariaDB always agree on the
    # same memory budget.

    if profile == "micro":
        buffer_pool_str  = f"{buffer_pool_mb}M"
        innodb_log_size  = "32M";  innodb_log_buf = "8M"
        innodb_io_cap    = 200;    max_conn = 50
        toc = 128;  tdc = 128;  thread_cache = 4
        # WP postmeta joins spill to temp tables constantly — even 1 GB boxes
        # benefit from lifting the 16M default a little.
        tmp_tbl = "tmp_table_size = 32M\nmax_heap_table_size = 32M\n"
        join_buf = "1M"; sort_buf = "1M"; rnd_buf = "512k"
    elif profile == "small":
        buffer_pool_str  = f"{buffer_pool_mb}M"
        innodb_log_size  = "64M";  innodb_log_buf = "16M"
        innodb_io_cap    = 400;    max_conn = 100
        toc = 256;  tdc = 256;  thread_cache = 8
        tmp_tbl = "tmp_table_size = 48M\nmax_heap_table_size = 48M\n"
        join_buf = "2M"; sort_buf = "2M"; rnd_buf = "1M"
    elif profile == "standard":
        # ~45% of 4 GB ≈ 1.8 GB, capped 1.5G — leaves room for OS + Redis + PHP
        buffer_pool_str  = f"{buffer_pool_mb}M"
        innodb_log_size  = "128M"; innodb_log_buf = "32M"
        innodb_io_cap    = 600;    max_conn = 150
        toc = 512;  tdc = 512;  thread_cache = 16
        tmp_tbl = "tmp_table_size = 64M\nmax_heap_table_size = 64M\n"
        join_buf = "2M"; sort_buf = "2M"; rnd_buf = "1M"
    elif profile == "medium":
        buffer_pool_str  = f"{buffer_pool_mb}M"
        innodb_log_size  = "256M"; innodb_log_buf = "64M"
        innodb_io_cap    = 800;    max_conn = 300
        toc = 1024; tdc = 1024; thread_cache = 64
        tmp_tbl = "tmp_table_size = 128M\nmax_heap_table_size = 128M\n"
        join_buf = "2M"; sort_buf = "2M"; rnd_buf = "1M"
    elif profile == "large":
        bp_gb            = max(1, buffer_pool_mb // 1024)
        buffer_pool_str  = f"{bp_gb}G"
        innodb_log_size  = "512M"; innodb_log_buf = "128M"
        innodb_io_cap    = 1500;   max_conn = 400
        toc = 2048; tdc = 2048; thread_cache = 96
        tmp_tbl = "tmp_table_size = 256M\nmax_heap_table_size = 256M\n"
        join_buf = "2M"; sort_buf = "2M"; rnd_buf = "1M"
    else:  # xlarge
        bp_gb            = max(1, buffer_pool_mb // 1024)
        buffer_pool_str  = f"{bp_gb}G"
        innodb_log_size  = "1G";   innodb_log_buf = "256M"
        innodb_io_cap    = 2000;   max_conn = 600
        toc = 4096; tdc = 4096; thread_cache = 128
        tmp_tbl = "tmp_table_size = 256M\nmax_heap_table_size = 256M\n"
        join_buf = "2M"; sort_buf = "2M"; rnd_buf = "1M"

    # MariaDB reserves 128M for the MyISAM key cache and 128M for the Aria page cache by
    # default, although WordPress lives entirely in InnoDB. Shrink both on the small tiers
    # (Aria also backs on-disk temp tables, so bigger boxes keep its default size).
    # NOTE: innodb_buffer_pool_instances is intentionally NOT written any more — it has
    # been deprecated/ignored since MariaDB 10.5 (single buffer pool), so it did nothing on
    # 24.04 and is only a startup-failure risk on newer releases such as 26.04 (MariaDB 11.8).
    _key_buf  = {"micro": "8M", "small": "16M", "standard": "16M",
                 "medium": "32M", "large": "32M", "xlarge": "32M"}
    _aria_buf = {"micro": "16M", "small": "32M", "standard": "64M"}
    mem_extra = f"key_buffer_size = {_key_buf[profile]}\n"
    if profile in _aria_buf:
        mem_extra += f"aria_pagecache_buffer_size = {_aria_buf[profile]}\n"

    mysql_config = (
        "[mysqld]\n"
        "bind_address = 127.0.0.1\n"
        "connect_timeout = 10\n"
        "wait_timeout = 300\n"
        "interactive_timeout = 300\n"
        "query_cache_type = 0\n"
        "query_cache_size = 0\n"
        "default_storage_engine = InnoDB\n"
        "performance_schema = OFF\n"
        f"innodb_buffer_pool_size = {buffer_pool_str}\n"
        f"innodb_log_file_size = {innodb_log_size}\n"
        f"innodb_log_buffer_size = {innodb_log_buf}\n"
        "innodb_flush_log_at_trx_commit = 2\n"
        # innodb_flush_method is no longer written: O_DIRECT is already MariaDB's default
        # since 10.6 (24.04 ships 10.11) and the variable is deprecated since 11.0 (26.04: 11.8).
        f"innodb_io_capacity = {innodb_io_cap}\n"
        f"innodb_io_capacity_max = {innodb_io_cap * 2}\n"
        "innodb_read_io_threads = 4\n"
        "innodb_write_io_threads = 4\n"
        "innodb_file_per_table = 1\n"
        "innodb_stats_on_metadata = 0\n"
        + mem_extra
        + f"max_connections = {max_conn}\n"
        "max_allowed_packet = 64M\n"
        f"table_open_cache = {toc}\n"
        f"table_definition_cache = {tdc}\n"
        f"thread_cache_size = {thread_cache}\n"
        + (tmp_tbl if tmp_tbl else "")
        + f"join_buffer_size = {join_buf}\n"
        f"sort_buffer_size = {sort_buf}\n"
        f"read_rnd_buffer_size = {rnd_buf}\n"
        "slow_query_log = 1\n"
        "slow_query_log_file = /var/log/mysql/mariadb-slow.log\n"
        "long_query_time = 2\n"
        "log_queries_not_using_indexes = 0\n"
        "skip_log_bin\n"
        "skip_name_resolve\n"
        "character_set_server = utf8mb4\n"
        "collation_server = utf8mb4_unicode_ci\n"
    )

    os.makedirs("/etc/mysql/conf.d/", exist_ok=True)
    # The slow log lives in /var/log/mysql so the distro logrotate rule (/var/log/mysql/*.log)
    # covers it. The package normally creates that directory; if it is missing MariaDB would
    # refuse to start, so create it (owned like the package would) rather than risk that.
    if not os.path.isdir("/var/log/mysql"):
        os.makedirs("/var/log/mysql", exist_ok=True)
        run_cmd("chown mysql:adm /var/log/mysql", ignore_error=True)
    mysql_custom_path = "/etc/mysql/conf.d/z_custom_optimize.cnf"
    with open(mysql_custom_path, 'w') as f:
        f.write(mysql_config)

    # -------------------------------------------------------------------------
    # 5. Pre-flight config validation
    # -------------------------------------------------------------------------
    print("\n\033[1;34m[*] Validating configurations...\033[0m")

    php_check = subprocess.run(
        f"php-fpm{php_ver} -t", shell=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if php_check.returncode != 0:
        print("\033[1;31m[CONFIG ERROR]\033[0m PHP-FPM validation failed:")
        print(php_check.stderr.decode())
        sys.exit(1)

    nginx_check = subprocess.run(
        "nginx -t", shell=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if nginx_check.returncode != 0:
        print("\033[1;31m[CONFIG ERROR]\033[0m Nginx validation failed:")
        print(nginx_check.stderr.decode())
        sys.exit(1)

    # -------------------------------------------------------------------------
    # 6. Restart & health check
    # -------------------------------------------------------------------------
    run_cmd("systemctl daemon-reload")

    services = {
        "redis-server":           "Redis",
        "mariadb":                "MariaDB",
        f"php{php_ver}-fpm":      "PHP-FPM",
        "nginx":                  "Nginx",
    }

    for svc, name in services.items():
        print(f" -> Restarting {name}...")
        run_cmd(f"systemctl restart {svc}")
        status = subprocess.run(f"systemctl is-active --quiet {svc}", shell=True)
        if status.returncode != 0:
            print(f"\033[1;31m[SERVICE ERROR]\033[0m {name} failed to start. "
                  f"Check: journalctl -u {svc}")
            sys.exit(1)

    print("\033[1;32m -> All services optimized and verified healthy.\033[0m")

def setup_mariadb_secure():
    """Hardens MariaDB root account and removes insecure defaults.
    Equivalent to mysql_secure_installation — runs non-interactively.
    Idempotent: skips if root access is already locked down.
    """
    print("\033[1;32m[*] Hardening MariaDB (secure installation)...\033[0m")

    # Check if root can still connect passwordlessly (not yet secured)
    check = subprocess.run(
        [db_cli(), "-u", "root", "-e", "SELECT 1;"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    if check.returncode != 0:
        print(" -> MariaDB root already secured. Skipping.")
        return

    secure_statements = [
        # Remove anonymous users
        "DELETE FROM mysql.global_priv WHERE User='' OR User IS NULL;",
        # Disallow remote root login (keep only localhost / loopback)
        "DELETE FROM mysql.global_priv WHERE User='root' AND Host NOT IN ('localhost', '127.0.0.1', '::1');",
        # Remove test database
        "DROP DATABASE IF EXISTS test;",
        "DELETE FROM mysql.db WHERE Db='test' OR Db LIKE 'test\\_%';",
        # Apply changes
        "FLUSH PRIVILEGES;",
    ]

    for stmt in secure_statements:
        result = subprocess.run(
            [db_cli(), "-u", "root", "-e", stmt],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            print(f"\033[1;33m[WARNING]\033[0m MariaDB hardening step failed: {result.stderr.strip()[:200]}")

    print("\033[1;32m -> MariaDB: anonymous users removed, remote root disabled, test DB dropped.\033[0m")


def _download_wordpress_core(wp_path):
    """Downloads WordPress core into wp_path. wp-cli first (it verifies checksums); if that
    fails for any reason (GitHub-hosted phar unreachable, a nightly wp-cli build not yet
    happy with a brand-new PHP release...) fall back to the official wordpress.org tarball,
    so a deploy is not lost to a tooling hiccup. Returns True when wp-load.php exists.
    """
    marker = os.path.join(wp_path, "wp-load.php")
    run_cmd(f"wp core download --path={wp_path} --allow-root", ignore_error=True)
    if os.path.exists(marker):
        return True
    print("\033[1;33m -> wp-cli could not download WordPress; falling back to the wordpress.org tarball...\033[0m")
    run_cmd(f"curl -fsSL https://wordpress.org/latest.tar.gz | tar -xz --strip-components=1 -C {wp_path}", ignore_error=True)
    return os.path.exists(marker)

def deploy_wordpress(domain, db_name, db_user, db_prefix, php_ver=None):
    print("\n\033[1;32m[*] Deploying WordPress...\033[0m")
    if php_ver is None:
        php_ver = _detect_php_ver()

    wp_path = "/var/www/html"
    os.makedirs(wp_path, exist_ok=True)
    os.chdir(wp_path)

    run_cmd(f"curl -fsSL https://raw.githubusercontent.com/wp-cli/builds/gh-pages/phar/wp-cli.phar -o {WP_CLI_BIN}")
    run_cmd(f"chmod +x {WP_CLI_BIN}")
    # Fail fast (and clearly) if wp-cli cannot even start — every later step depends on it.
    if not run_cmd("wp --info --allow-root", ignore_error=True):
        print("\033[1;31m[ERROR]\033[0m WP-CLI could not start (download failed, or it is not compatible with this PHP version).")
        print("       Check the server's outbound access to raw.githubusercontent.com and run: wp --info --allow-root")
        sys.exit(1)
    if not _download_wordpress_core(wp_path):
        print("\033[1;31m[ERROR]\033[0m Could not download WordPress core (wp-cli and wordpress.org both failed).")
        print("       Check the server's outbound network access, then run option [1] again.")
        sys.exit(1)

    db_pass = secrets.token_urlsafe(20)

    run_cmd(f"{db_cli()} -u root -e \"CREATE DATABASE IF NOT EXISTS \\`{db_name}\\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\"")
    run_cmd(f"{db_cli()} -u root -e \"CREATE USER IF NOT EXISTS '{db_user}'@'localhost' IDENTIFIED BY '{db_pass}';\"")
    run_cmd(f"{db_cli()} -u root -e \"GRANT ALL PRIVILEGES ON \\`{db_name}\\`.* TO '{db_user}'@'localhost';\"")
    run_cmd(f"{db_cli()} -u root -e \"FLUSH PRIVILEGES;\"")

    run_cmd(
        f"wp config create "
        f"--dbname={db_name} --dbuser={db_user} --dbpass={db_pass} "
        f"--dbprefix={db_prefix} "
        f"--dbhost=\":/run/mysqld/mysqld.sock\" "
        f"--dbcharset=utf8mb4 "
        f"--dbcollate=utf8mb4_unicode_ci "
        f"--path=/var/www/html --allow-root"
    )

    redis_prefix = f"io_{secrets.token_hex(4)}:"

    redis_wp_inject = (
        "\n/* Redis Object Cache — Unix Socket */\n"
        "define( 'WP_REDIS_SCHEME', 'unix' );\n"
        "define( 'WP_REDIS_PATH', '/var/run/redis/redis.sock' );\n"
        "define( 'WP_REDIS_DATABASE', 0 );\n"
        "define( 'WP_REDIS_TIMEOUT', 1 );\n"
        "define( 'WP_REDIS_READ_TIMEOUT', 1 );\n"
        f"define( 'WP_REDIS_PREFIX', '{redis_prefix}' );\n"
        "\n/* WordPress Performance */\n"
        "define( 'WP_POST_REVISIONS', 5 );\n"
        "define( 'AUTOSAVE_INTERVAL', 120 );\n"
        "define( 'EMPTY_TRASH_DAYS', 7 );\n"
        "define( 'DISALLOW_FILE_EDIT', true );\n"
        "define( 'DISABLE_WP_CRON', true );\n"
    )

    stop_marker = "/* That's all, stop editing!"
    wp_config_path = "/var/www/html/wp-config.php"
    try:
        with open(wp_config_path, 'r') as f:
            content = f.read()
        if stop_marker in content:
            content = content.replace(stop_marker, redis_wp_inject + stop_marker)
        else:
            content += redis_wp_inject
        with open(wp_config_path, 'w') as f:
            f.write(content)
    except Exception as e:
        print(f"\033[1;31m[ERROR]\033[0m Failed to patch wp-config.php: {e}")
        sys.exit(1)

    # Create empty placeholder to prevent Nginx boot crashes before plugins generate it
    run_cmd("touch /var/www/html/nginx.conf")

    server_name = domain if domain != '_' else '_'
    nginx_vhost = f"""server {{
    listen 80;
    {ipv6_listen_line(80)}
    server_name {server_name};
    root /var/www/html;
    index index.php index.html index.htm;
    client_max_body_size 128m;

    location / {{
        limit_conn conn_limit_per_ip 30;
        limit_req zone=req_limit_per_ip burst=60 nodelay;
        try_files $uri $uri/ /index.php?$args;
    }}

    location ~ \\.php$ {{
        include snippets/fastcgi-php.conf;
        fastcgi_pass unix:/run/php/php{php_ver}-fpm.sock;
        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;
        include fastcgi_params;
        fastcgi_hide_header X-Powered-By;
    }}

    location ~* \\.(js|css|png|jpg|jpeg|gif|ico|svg|webp|woff|woff2|ttf|otf|eot)$ {{
        expires 1y;
        add_header Cache-Control "public, immutable";
        log_not_found off;
        access_log off;
    }}

    location ~ /\\.(?:ht|git|svn) {{ deny all; }}
    location ~* wp-config\\.php {{ deny all; }}
    location ~* /(?:uploads|files)/.*\\.php$ {{ deny all; }}

    location = /xmlrpc.php {{ deny all; }}

    include /var/www/html/nginx.conf;
}}"""

    with open('/etc/nginx/sites-available/wordpress', 'w') as f:
        f.write(nginx_vhost)

    if os.path.exists('/etc/nginx/sites-enabled/default'):
        os.remove('/etc/nginx/sites-enabled/default')
    if not os.path.exists('/etc/nginx/sites-enabled/wordpress'):
        os.symlink('/etc/nginx/sites-available/wordpress', '/etc/nginx/sites-enabled/wordpress')

    print(" -> Finalizing permissions for /var/www/html...")
    run_cmd("chown -R www-data:www-data /var/www/html")
    run_cmd("find /var/www/html -type d -exec chmod 755 {} +")
    run_cmd("find /var/www/html -type f -exec chmod 644 {} +")
    run_cmd("chmod 640 /var/www/html/wp-config.php")

    run_cmd("systemctl reload nginx")
    return db_pass

def setup_system_cron():
    print("\033[1;32m[*] Configuring System Cron for WordPress...\033[0m")

    # Full path to wp-cli: cron's PATH is only /usr/bin:/bin.
    cron_job    = f"* * * * * flock -n /tmp/wp-cron.lock {WP_CLI_BIN} cron event run --due-now --path=/var/www/html --quiet > /dev/null 2>&1\n"
    cron_marker = "# wp-cron managed by InitOps"

    result = subprocess.run(
        "crontab -u www-data -l",
        shell=True, capture_output=True, text=True
    )
    existing = result.stdout if result.returncode == 0 else ""

    if "wp cron event run" in existing:
        print("\033[1;32m -> System Cron already configured, skipping.\033[0m")
        return

    new_crontab = existing.rstrip("\n") + f"\n{cron_marker}\n{cron_job}"

    proc = subprocess.run(
        "crontab -u www-data -",
        shell=True, input=new_crontab, text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if proc.returncode != 0:
        print(f"\033[1;31m[ERROR]\033[0m Failed to set crontab: {proc.stderr.strip()}")
        sys.exit(1)

    print("\033[1;32m -> System Cron configured: WP-Cron runs every minute via www-data.\033[0m")

def repair_wp_cron_paths():
    """InitOps < 2.1.0 wrote `flock -n LOCK wp cron event run ...` into www-data's crontab.
    cron runs jobs with PATH=/usr/bin:/bin, so the bare `wp` (/usr/local/bin/wp) was never
    found (the error went to /dev/null). With DISABLE_WP_CRON set, WP-Cron then only ran if
    something else triggered wp-cron.php (an uptime monitor, a plugin loopback ...).
    Rewrites those lines to the full path. Idempotent, silent
    when there is nothing to fix, never raises. Returns the number of lines fixed."""
    try:
        if not os.path.exists(LOCK_FILE):
            return 0
        res = subprocess.run(["crontab", "-u", "www-data", "-l"], capture_output=True, text=True)
        if res.returncode != 0:
            return 0
        old = res.stdout
        new, count = re.subn(r'(flock -n \S+ )wp( cron event run)', rf'\g<1>{WP_CLI_BIN}\g<2>', old)
        if count == 0:
            return 0
        proc = subprocess.run(["crontab", "-u", "www-data", "-"], input=new, text=True,
                              capture_output=True)
        if proc.returncode != 0:
            print(f"\033[1;33m[WARN]\033[0m Could not repair the WP-Cron crontab: {proc.stderr.strip()}")
            return 0
        print(f"\033[1;32m[*] Fixed {count} WP-Cron job(s): they now call {WP_CLI_BIN} "
              f"(cron's PATH could not find a bare 'wp', so this system cron job was not running).\033[0m")
        return count
    except Exception as e:
        print(f"\033[1;33m[WARN]\033[0m WP-Cron repair skipped: {e}")
        return 0


def print_help_menu():
    _pv = _detect_php_ver()
    print("\n\033[1;36m--- Configuration File Locations ---\033[0m")
    print(" Nginx Main Config: /etc/nginx/nginx.conf")
    print(" Nginx Vhost:       /etc/nginx/sites-available/wordpress")
    print(" Plugin Nginx Rules:/var/www/html/nginx.conf")
    print(f" PHP-FPM Pool:      /etc/php/{_pv}/fpm/pool.d/z_custom_pm.conf")
    print(f" PHP INI Tuning:    /etc/php/{_pv}/fpm/conf.d/99-initops-runtime.ini")
    print(f" OPcache Tuning:    /etc/php/{_pv}/fpm/conf.d/98-initops-opcache.ini")
    print(" MariaDB Tuning:    /etc/mysql/conf.d/z_custom_optimize.cnf")
    print(" MariaDB Slow Log:  /var/log/mysql/mariadb-slow.log")
    print(f" PHP-FPM Log:       /var/log/php{_pv}-fpm.log")
    print(" Redis Config:      /etc/redis/redis.conf")
    print(" WP Config:         /var/www/html/wp-config.php")
    print(" Fail2Ban Config:   /etc/fail2ban/jail.local")
    print(" System Cron:       crontab -u www-data -l")
    print(" Kernel Tuning:     /etc/sysctl.d/99-initops-kernel.conf")
    print(" OS Swap File:      /swapfile (dynamically managed)")
    print("-" * 60)
    print(" \033[1;36m--- Server Monitor (Pulse) ---\033[0m")
    print(f" Pulse Config:      {PULSE_CONFIG_FILE}")
    print(f" Pulse Script:      {PULSE_SCRIPT_PATH}")
    print(f" Pulse Cron:        {PULSE_CRON_D_PATH}")
    print(f" Pulse State:       {PULSE_STATE_DIR}")
    print("-" * 60)
    print(" \033[1;36m--- Backups ---\033[0m")
    print(" DB Backup Dir:     /var/backups/wordpress/")
    print("-" * 60)
    print(" \033[1;33mTo install SSL Certificate (HTTPS):\033[0m")
    print(" 1. Ensure your domain points to this server's IP address.")
    print(" 2. Run this command: certbot --nginx")
    print("-" * 60)
    print("Press Enter to return to the main menu...")
    input()

def change_domain():
    """Extracts old domain from Nginx for display, fetches the exact 'home' option from DB as the Source of Truth, and migrates."""
    vhost_path = '/etc/nginx/sites-available/wordpress'
    wp_path = '/var/www/html'

    os.system('clear')
    print("\033[1;36m" + "=" * 60)
    print("              Change Domain & Renew SSL                      ")
    print("=" * 60 + "\033[0m")

    # -------------------------------------------------------------------------
    # STEP 1: Analyze Nginx Vhost & Fetch Absolute Source of Truth from WP DB
    # -------------------------------------------------------------------------
    try:
        with open(vhost_path, 'r') as f:
            vhost_content = f.read()
    except FileNotFoundError:
        print(f"\033[1;31m[ERROR]\033[0m Vhost file not found: {vhost_path}")
        print("Please run Option [1] to deploy WordPress first.")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    # Extract domain from Nginx just for informational display
    match = re.search(r'server_name\s+([^; \t\n]+)', vhost_content)
    nginx_domain = match.group(1).strip() if match else "_"

    # Fetching the sovereign source of truth from database
    print("\033[1;34m[*] Querying WordPress database for current URL...\033[0m")
    db_query = subprocess.run(
        f"wp option get home --path={wp_path} --allow-root", 
        shell=True, capture_output=True, text=True
    )
    
    # Clean the output from DB
    wp_old_url = db_query.stdout.strip() if db_query.returncode == 0 else ""

    # Smart Fallback if DB is unreachable or empty
    if not wp_old_url:
        if nginx_domain != "_":
            wp_old_url = f"https://{nginx_domain}"
            print(f" -> \033[1;33m[NOTE]\033[0m DB query failed. Using Nginx fallback URL.")
        else:
            wp_old_url = ""

    # Display findings to user
    print("\033[1;32m[*] System configuration analysis:\033[0m")
    if wp_old_url:
        print(f" -> Current active WP URL (from DB): \033[1;36m{wp_old_url}\033[0m")
    else:
        print(" -> Current active WP URL: \033[1;33mNot configured / Raw IP\033[0m")
    print(f" -> Current Nginx server_name: \033[1;35m{nginx_domain}\033[0m")
    print("-" * 60)

    print("\033[1;33m[!] WARNING:")
    print("    This will overwrite the Nginx vhost server_name, run Certbot for SSL,")
    print("    and perform a strict Search & Replace on the WordPress database.\033[0m")
    
    confirm = input("\nType 'yes' to proceed or press Enter to cancel: ").strip().lower()
    if confirm != "yes":
        print("Cancelled. No changes made.")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    # User inputs the new domain
    new_domain = validate_domain("\n-> Enter your NEW domain (e.g. newsite.com): ")
    if not new_domain or new_domain == "_":
        print("\033[1;31m[ERROR]\033[0m A real domain name is required for SSL. Aborting.")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    new_url = f"https://{new_domain}"

    # Prevent running if old url matches new url
    if wp_old_url.rstrip('/') == new_url.rstrip('/'):
        print("\033[1;31m[ERROR]\033[0m The new domain is identical to the currently configured domain!")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    # -------------------------------------------------------------------------
    # STEP 2: Update Nginx Vhost to the New Domain
    # -------------------------------------------------------------------------
    print(f"\n\033[1;32m[*] Updating Nginx vhost → server_name: {new_domain}\033[0m")
    updated_vhost = re.sub(
        r'(server_name\s+)[^\s;]+(\s*;)',
        rf'\g<1>{new_domain}\2',
        vhost_content
    )

    with open(vhost_path, 'w') as f:
        f.write(updated_vhost)

    # Validate Nginx configuration before reloading
    nginx_check = subprocess.run(
        "nginx -t", shell=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if nginx_check.returncode != 0:
        print("\033[1;31m[CONFIG ERROR]\033[0m Nginx validation failed after domain update:")
        print(nginx_check.stderr.decode())
        print("Reverting vhost to previous state...")
        with open(vhost_path, 'w') as f:
            f.write(vhost_content)
        print("\nPress Enter to return to the main menu...")
        input()
        return

    run_cmd("systemctl reload nginx")
    print("\033[1;32m -> Nginx reloaded with new domain.\033[0m")

    # -------------------------------------------------------------------------
    # STEP 3: Issue New SSL Certificate via Certbot
    # -------------------------------------------------------------------------
    print(f"\n\033[1;32m[*] Running Certbot for: {new_domain}\033[0m")
    print("    (Make sure DNS is already pointing to this server.)\n")

    certbot_result = subprocess.run(
        f"certbot --nginx -d {new_domain} --non-interactive --agree-tos "
        f"--register-unsafely-without-email --redirect",
        shell=True
    )

    if certbot_result.returncode == 0:
        print("\n\033[1;32m -> SSL issued successfully! Processing Database migration...\033[0m")

        # -------------------------------------------------------------------------
        # STEP 4: Strict Database Search & Replace using the True Old URL
        # -------------------------------------------------------------------------
        if wp_old_url:
            print(f"\n\033[1;34m[*] Performing precise Search & Replace in Database...\033[0m")
            print(f" -> Target: \033[1;31m{wp_old_url}\033[0m → \033[1;32m{new_url}\033[0m")
            subprocess.run(
                f"wp search-replace '{wp_old_url}' '{new_url}' --path={wp_path} --allow-root --precise --skip-columns=guid", 
                shell=True
            )
        
        # Double safety net: explicitly force core options update anyway
        print("\n -> Enforcing core WP URLs...")
        subprocess.run(f"wp option update siteurl '{new_url}' --path={wp_path} --allow-root", shell=True)
        subprocess.run(f"wp option update home '{new_url}' --path={wp_path} --allow-root", shell=True)

        # -------------------------------------------------------------------------
        # STEP 5: Flush Redis Object Cache
        # -------------------------------------------------------------------------
        print(" -> Flushing Redis Object Cache...")
        subprocess.run(f"wp cache flush --path={wp_path} --allow-root", shell=True)

        print(f"\n\033[1;32m{'=' * 60}")
        print(f" -> Domain changed, SSL issued, and Database updated successfully.")
        print(f" -> Site is now live at: {new_url}")
        print(f"{'=' * 60}\033[0m")
    else:
        print(f"\n\033[1;33m[WARNING]\033[0m Certbot failed to issue SSL (DNS might not be propagated).")
        print("  Nginx vhost has been updated to the new domain, but WP Database was NOT migrated.")
        print(f"  Please verify DNS and retry manually: certbot --nginx -d {new_domain}")

    print("\nPress Enter to return to the main menu...")
    input()

def _get_websites_list():
    """Scan all WordPress installations on the server."""
    sites = []

    # --- Root site (deploy_wordpress) at /var/www/html ---
    if os.path.exists('/var/www/html/wp-config.php'):
        domain = "html"
        try:
            res = subprocess.run(
                "wp option get home --path=/var/www/html --allow-root",
                shell=True, capture_output=True, text=True
            )
            if res.returncode == 0 and res.stdout.strip():
                url = res.stdout.strip()
                domain = re.sub(r'https?://(www\.)?', '', url).replace('/', '_').strip()
        except Exception:
            pass
        sites.append({'domain': domain, 'path': '/var/www/html', 'slug': 'html'})

    # --- Additional sites from WEBSITES_CONFIG_FILE ---
    if os.path.exists(WEBSITES_CONFIG_FILE):
        try:
            with open(WEBSITES_CONFIG_FILE, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    domain_m = re.search(r'domain=([^ ]+)', line)
                    path_m   = re.search(r'path=([^ ]+)', line)
                    if path_m:
                        path = path_m.group(1)
                        domain = domain_m.group(1) if domain_m else "site"
                        slug = os.path.basename(path)
                        # Only add if actually exists
                        if os.path.exists(os.path.join(path, 'wp-config.php')):
                            sites.append({'domain': domain, 'path': path, 'slug': slug})
        except Exception:
            pass

    return sites

def _backup_single_site(wp_path, site_slug, backup_dir):
    """Backup a single site. Returns (success_bool, result_msg)."""
    if not os.path.exists(os.path.join(wp_path, 'wp-config.php')):
        return False, f"WordPress not found at {wp_path}"

    os.makedirs(backup_dir, exist_ok=True)

    # Get domain for backup filename
    domain = site_slug
    res_home = subprocess.run(
        f"wp option get home --path={wp_path} --allow-root",
        shell=True, capture_output=True, text=True
    )
    if res_home.returncode == 0 and res_home.stdout.strip():
        url = res_home.stdout.strip()
        domain = re.sub(r'https?://(www\.)?', '', url).replace('/', '_').strip()

    if not domain or domain == "_":
        domain = site_slug

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    sql_filename = f"wp_db_{domain}_{timestamp}.sql"
    sql_path = os.path.join(backup_dir, sql_filename)
    gz_path = f"{sql_path}.gz"

    # Export DB. --single-transaction: consistent InnoDB snapshot WITHOUT locking tables, so
    # the live site keeps serving during the dump; --quick streams rows instead of buffering
    # whole tables in RAM (matters on small VPS tiers with big postmeta tables).
    export_cmd = subprocess.run(
        f"wp db export {sql_path} --single-transaction --quick --path={wp_path} --allow-root",
        shell=True, capture_output=True, text=True
    )
    if export_cmd.returncode != 0:
        return False, f"Export failed: {export_cmd.stderr.strip()}"

    # Compress
    compress_cmd = subprocess.run(f"gzip -f {sql_path}", shell=True)
    if compress_cmd.returncode != 0:
        return False, "Compression failed"

    return True, gz_path

def backup_database():
    """Backs up WordPress database — single site or all sites."""
    backup_dir = '/var/backups/wordpress'

    os.system('clear')
    print("\033[1;36m" + "=" * 60)
    print("              WordPress Database Backup                      ")
    print("=" * 60 + "\033[0m")

    sites = _get_websites_list()

    if not sites:
        print("\033[1;31m[ERROR]\033[0m No WordPress installations found.")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    print(f"\033[1;34m[*] Found {len(sites)} website(s) on this server:\033[0m")
    for i, site in enumerate(sites, 1):
        display_domain = site['domain'] if site['domain'] != "_" else "Direct IP"
        print(f" [{i}] {display_domain:20s}  ({site['path']})")
    print("-" * 60)
    print(" [1] Backup ALL websites")
    print(" [2] Backup specific website")
    print(" [0] Return to main menu")
    print("-" * 60)

    choice = input("Select option: ").strip()

    if choice == "0":
        return

    targets = []
    if choice == "1":
        targets = sites
    elif choice == "2":
        idx = input("Enter website number to backup: ").strip()
        try:
            n = int(idx)
            if 1 <= n <= len(sites):
                targets = [sites[n - 1]]
            else:
                print("\033[1;31m[ERROR]\033[0m Invalid selection.")
                input("\nPress Enter...")
                return
        except ValueError:
            print("\033[1;31m[ERROR]\033[0m Invalid input.")
            input("\nPress Enter...")
            return
    else:
        print("\033[1;31m[ERROR]\033[0m Invalid option.")
        input("\nPress Enter...")
        return

    print(f"\n\033[1;32m[*] Starting backup ({len(targets)} site(s))...\033[0m")
    success_count = 0

    for i, site in enumerate(targets, 1):
        display_name = site['domain'] if site['domain'] != "_" else "Direct IP"
        print(f"\n -> [{i}/{len(targets)}] Backing up \033[1;36m{display_name}\033[0m ...")
        ok, msg = _backup_single_site(site['path'], site['slug'], backup_dir)
        if ok:
            print(f"    \033[1;32mOK\033[0m -> {msg}")
            success_count += 1
        else:
            print(f"    \033[1;31mFAILED\033[0m -> {msg}")

    # Cleanup backups older than 30 days
    print("\n\033[1;34m[*] Running retention check (cleaning backups older than 30 days)...\033[0m")
    subprocess.run(
        f"find {backup_dir} -name 'wp_db_*.sql.gz' -mtime +30 -delete",
        shell=True
    )
    print("\033[1;32m -> Retention policy applied.\033[0m")

    print(f"\n\033[1;32m{'=' * 60}")
    print(f" Backup complete: {success_count}/{len(targets)} site(s) succeeded.")
    print(f" Backup directory: {backup_dir}")
    print(f"{'=' * 60}\033[0m")
    print("\nPress Enter to return to the main menu...")
    input()

# =============================================================================
# [6] SERVER MONITOR — bilingual Discord webhook alerting
# =============================================================================

_PULSE_STRINGS = {
    "en": {
        # Setup UI
        "header":            "Server Monitor — Discord Webhook Setup",
        "label_profile":     "Profile",
        "label_cron":        "Cron interval (auto-selected)",
        "label_monitors":    "Monitors",
        "found_existing":    "Existing config found",
        "keep_or_override":  "Press Enter to keep it, or paste a new URL to override.",
        "prompt_webhook_new":"Discord Webhook URL (required): ",
        "prompt_webhook_old":"Discord Webhook URL [Enter = keep current]: ",
        "err_webhook":       "Invalid URL. Expected: https://discord.com/api/webhooks/<id>/<token>",
        "testing_webhook":   "Testing webhook connection...",
        "err_test_failed":   "Could not reach the webhook. Check the URL and Discord channel permissions.",
        "webhook_ok":        "Webhook is live! Test message delivered successfully.",
        "summary_header":    "Server Monitor installed successfully!",
        "summary_config":    "Config",
        "summary_script":    "Pulse script",
        "summary_cron":      "Cron file",
        "summary_schedule":  "Schedule",
        "tip_uninstall":     "To uninstall the monitor, delete:",
        "press_enter":       "\nPress Enter to return to the main menu...",
        # Discord embed — install test
        "test_title":        "✅ InitOps — Connection successful",
        "test_desc": (
            "Server Monitor has been installed successfully!\n\n"
            "**Profile:** `{profile}`\n"
            "**Cron interval:** `{cron}`\n"
            "**Alert thresholds:** Disk >{disk}% | RAM >{ram}% | CPU >{cpu}%"
        ),
        # Discord embed — disk
        "disk_alert_title":    "🔴 Alert: Disk space critical!",
        "disk_alert_desc":     "**Server:** `{host}`\n{info}\nThreshold: **{threshold}%**",
        "disk_alert_info_row": "**{mount}**: {pct}% used",
        "disk_recv_title":     "🟢 Recovered: Disk space is healthy",
        "disk_recv_desc":      "**Server:** `{host}`\nDisk usage has returned to safe levels.",
        # Discord embed — RAM
        "ram_alert_title":     "🔴 Alert: RAM almost exhausted!",
        "ram_alert_desc":      "**Server:** `{host}`\nRAM in use: **{used}MB / {total}MB** ({pct}%)\nThreshold: **{threshold}%**",
        "ram_recv_title":      "🟢 Recovered: RAM is healthy",
        "ram_recv_desc":       "**Server:** `{host}`\nCurrent RAM: **{used}MB / {total}MB** ({pct}%)",
        # Discord embed — CPU
        "cpu_alert_title":     "🔴 Alert: CPU overloaded!",
        "cpu_alert_desc":      "**Server:** `{host}`\nLoad Average (1m): **{load}** / {cores} cores\nThreshold: **{threshold}%** per core",
        "cpu_recv_title":      "🟢 Recovered: CPU load is normal",
        "cpu_recv_desc":       "**Server:** `{host}`\nLoad Average (1m): **{load}** — back to safe range.",
        # Discord embed — MySQL
        "mysql_alert_title":   "🔴 Alert: MySQL is not responding!",
        "mysql_alert_desc":    "**Server:** `{host}`\n`mysqladmin ping` failed.\nPlease check the MariaDB service immediately.",
        "mysql_recv_title":    "🟢 Recovered: MySQL is back online",
        "mysql_recv_desc":     "**Server:** `{host}`\nMariaDB is responding normally.",
        # Discord embed — services (nginx / php-fpm / redis)
        "svc_alert_title":     "🔴 Alert: {svc} is down!",
        "svc_alert_desc":      "**Server:** `{host}`\nService `{svc}` is not running.\nCheck: `systemctl status {svc}` and `journalctl -u {svc} -n 50`",
        "svc_recv_title":      "🟢 Recovered: {svc} is running again",
        "svc_recv_desc":       "**Server:** `{host}`\nService `{svc}` is active again.",
        # Embed footer
        "embed_footer":        "InitOps v{version} • Server Monitor",
    },
    "vi": {
        # Setup UI
        "header":            "Server Monitor — Discord Webhook Setup",
        "label_profile":     "Profile",
        "label_cron":        "Cron interval (auto-selected)",
        "label_monitors":    "Monitors",
        "found_existing":    "Existing config found",
        "keep_or_override":  "Press Enter to keep it, or paste a new URL to override.",
        "prompt_webhook_new":"Discord Webhook URL (required): ",
        "prompt_webhook_old":"Discord Webhook URL [Enter = keep current]: ",
        "err_webhook":       "Invalid URL. Expected: https://discord.com/api/webhooks/<id>/<token>",
        "testing_webhook":   "Testing webhook connection...",
        "err_test_failed":   "Could not reach the webhook. Check the URL and Discord channel permissions.",
        "webhook_ok":        "Webhook is live! Test message delivered successfully.",
        "summary_header":    "Server Monitor installed successfully!",
        "summary_config":    "Config",
        "summary_script":    "Pulse script",
        "summary_cron":      "Cron file",
        "summary_schedule":  "Schedule",
        "tip_uninstall":     "To uninstall the monitor, delete:",
        "press_enter":       "\nPress Enter to return to the main menu...",
        # Discord embed — install test
        "test_title":        "✅ InitOps — Kết nối thành công",
        "test_desc": (
            "Server Monitor đã được cài đặt thành công!\n\n"
            "**Profile:** `{profile}`\n"
            "**Cron interval:** `{cron}`\n"
            "**Ngưỡng cảnh báo:** Disk >{disk}% | RAM >{ram}% | CPU >{cpu}%"
        ),
        # Discord embed — disk
        "disk_alert_title":    "🔴 Cảnh báo: Ổ đĩa gần đầy!",
        "disk_alert_desc":     "**Server:** `{host}`\n{info}\nNgưỡng: **{threshold}%**",
        "disk_alert_info_row": "**{mount}**: {pct}% đã dùng",
        "disk_recv_title":     "🟢 Phục hồi: Ổ đĩa đã ổn định",
        "disk_recv_desc":      "**Server:** `{host}`\nDung lượng ổ đĩa đã trở về mức an toàn.",
        # Discord embed — RAM
        "ram_alert_title":     "🔴 Cảnh báo: RAM sắp cạn!",
        "ram_alert_desc":      "**Server:** `{host}`\nRAM đang dùng: **{used}MB / {total}MB** ({pct}%)\nNgưỡng: **{threshold}%**",
        "ram_recv_title":      "🟢 Phục hồi: RAM đã ổn định",
        "ram_recv_desc":       "**Server:** `{host}`\nRAM hiện tại: **{used}MB / {total}MB** ({pct}%)",
        # Discord embed — CPU
        "cpu_alert_title":     "🔴 Cảnh báo: CPU quá tải!",
        "cpu_alert_desc":      "**Server:** `{host}`\nLoad Average (1m): **{load}** / {cores} cores\nNgưỡng: **{threshold}%** mỗi core",
        "cpu_recv_title":      "🟢 Phục hồi: CPU đã ổn định",
        "cpu_recv_desc":       "**Server:** `{host}`\nLoad Average (1m): **{load}** — đã về mức bình thường.",
        # Discord embed — MySQL
        "mysql_alert_title":   "🔴 Cảnh báo: MySQL không phản hồi!",
        "mysql_alert_desc":    "**Server:** `{host}`\n`mysqladmin ping` thất bại.\nVui lòng kiểm tra dịch vụ MariaDB ngay lập tức.",
        "mysql_recv_title":    "🟢 Phục hồi: MySQL đã hoạt động trở lại",
        "mysql_recv_desc":     "**Server:** `{host}`\nMariaDB đã phản hồi bình thường.",
        # Discord embed — dịch vụ (nginx / php-fpm / redis)
        "svc_alert_title":     "🔴 Cảnh báo: {svc} đã ngừng hoạt động!",
        "svc_alert_desc":      "**Server:** `{host}`\nDịch vụ `{svc}` không chạy.\nKiểm tra: `systemctl status {svc}` và `journalctl -u {svc} -n 50`",
        "svc_recv_title":      "🟢 Phục hồi: {svc} đã chạy lại",
        "svc_recv_desc":       "**Server:** `{host}`\nDịch vụ `{svc}` đã hoạt động trở lại.",
        # Embed footer
        "embed_footer":        "InitOps v{version} • Server Monitor",
    },
}

def _pulse_t(lang, key, **kwargs):
    """Translate + interpolate. Falls back to 'en' when key missing."""
    table = _PULSE_STRINGS.get(lang, _PULSE_STRINGS["en"])
    text  = table.get(key) or _PULSE_STRINGS["en"].get(key, key)
    return text.format(**kwargs) if kwargs else text

def _send_discord_webhook(webhook_url, title, description,
                          footer="InitOps • Server Monitor", color=0xED4245):
    """POST a Discord Rich Embed. Returns True on HTTP 200/204, False otherwise.
    Uses stdlib only — no third-party dependencies required."""
    payload = {
        "embeds": [{
            "title":       title,
            "description": description,
            "color":       color,
            "footer":      {"text": footer},
            "timestamp":   datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        }]
    }
    data = json.dumps(payload).encode("utf-8")
    req  = urllib.request.Request(
        webhook_url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent":   f"InitOps/{VERSION}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status in (200, 204)
    except Exception:
        return False

def _write_pulse_script(script_path, config_path):
    """Generate /usr/local/bin/init-server-pulse.sh.
    The script is fully self-contained:
    - Sources PULSE_CONFIG_FILE for webhook URL, lang, thresholds, cpu count
    - Bilingual string table embedded at generation time (no Python at cron runtime)
    - t() bash helper resolves STR_<lang>_<key> with English fallback
    - Anti-spam: one .lock file per metric; fires once on alert, once on recovery
    - JSON payload encoded via python3 to handle special characters safely
    - Native Linux commands only; total runtime < 0.1 s
    """
    # Flatten Python string table → bash variable assignments
    str_var_lines = []
    for lang_code, tbl in _PULSE_STRINGS.items():
        for key, val in tbl.items():
            safe = val.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`")
            str_var_lines.append(f'STR_{lang_code}_{key}="{safe}"')
    bash_string_block = "\n".join(str_var_lines)

    script = r"""#!/bin/bash
# =============================================================================
# init-server-pulse.sh — InitOps Server Monitor
# Auto-generated by InitOps v__VERSION__. Do not edit manually.
# Re-run option [6] from the InitOps menu to reconfigure.
# =============================================================================

CONFIG_FILE="__CONFIG_PATH__"
[ ! -f "$CONFIG_FILE" ] && exit 0

# shellcheck source=/dev/null
source "$CONFIG_FILE"

# Alert language lives in PULSE_LANG. Configs written before 2.1.0 used LANG=..., which also
# clobbered the system locale for every command below — accept it, then restore a sane LANG.
if [ -z "$PULSE_LANG" ]; then
    PULSE_LANG="$LANG"
    export LANG=C.UTF-8
fi
# Only en/vi accepted; fall back to en
[[ "$PULSE_LANG" != "vi" && "$PULSE_LANG" != "en" ]] && PULSE_LANG="en"

NL=$'\n'
LOCK_DIR="__STATE_DIR__"
mkdir -p "$LOCK_DIR"
# One-time move of state files from the pre-2.1.0 location (/tmp, wiped on reboot).
if [ -d /tmp/initops_pulse ]; then
    mv -n /tmp/initops_pulse/pulse_*.lock "$LOCK_DIR"/ 2>/dev/null
    rm -rf /tmp/initops_pulse
fi

# =============================================================================
# Embedded bilingual string table (generated at install time)
# =============================================================================
__STRING_TABLE__

# =============================================================================
# t() — translate and interpolate {placeholder} tokens
# Usage: t KEY [placeholder=value ...]
# =============================================================================
t() {
    local KEY="$1"; shift
    local VAR="STR_${PULSE_LANG}_${KEY}"
    local TEXT="${!VAR}"
    if [ -z "$TEXT" ]; then
        VAR="STR_en_${KEY}"
        TEXT="${!VAR}"
    fi
    for PAIR in "$@"; do
        local PH="${PAIR%%=*}"
        local VAL="${PAIR#*=}"
        TEXT="${TEXT//\{${PH}\}/${VAL}}"
    done
    printf '%s' "$TEXT"
}

# =============================================================================
# json_str() — safely JSON-encode a string via python3
# =============================================================================
json_str() {
    printf '%s' "$1" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()), end="")'
}

# =============================================================================
# send_discord() — POST a Rich Embed to the configured webhook
# $1=title  $2=description  $3=color_decimal (optional)
# =============================================================================
send_discord() {
    local TITLE="$1"
    local DESC="$2"
    local COLOR="${3:-15418949}"
    local TS FOOTER
    TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    FOOTER=$(t embed_footer "version=__VERSION__")

    curl -s -o /dev/null \
        -H "Content-Type: application/json" \
        -X POST \
        -d "{
  \"embeds\": [{
    \"title\":       $(json_str "$TITLE"),
    \"description\": $(json_str "$DESC"),
    \"color\":       ${COLOR},
    \"footer\":      {\"text\": $(json_str "$FOOTER")},
    \"timestamp\":   \"${TS}\"
  }]
}" \
        "$WEBHOOK_URL" 2>/dev/null
}

# =============================================================================
# handle_alert() — fire-once alert + fire-once recovery via lock files
# $1=metric_key  $2=alert_title  $3=alert_desc
# $4=recv_title  $5=recv_desc    $6=is_alert (1|0)
# =============================================================================
handle_alert() {
    local KEY="$1" ALERT_TITLE="$2" ALERT_DESC="$3"
    local RECV_TITLE="$4" RECV_DESC="$5" IS_ALERT="$6"
    local LOCK_FILE="$LOCK_DIR/pulse_${KEY}.lock"

    if [ "$IS_ALERT" -eq 1 ]; then
        if [ ! -f "$LOCK_FILE" ]; then
            send_discord "$ALERT_TITLE" "$ALERT_DESC" "15418949"
            touch "$LOCK_FILE"
        fi
    else
        if [ -f "$LOCK_FILE" ]; then
            send_discord "$RECV_TITLE" "$RECV_DESC" "5763719"
            rm -f "$LOCK_FILE"
        fi
    fi
}

HOSTNAME_VAL=$(hostname -f 2>/dev/null || hostname)

# =============================================================================
# METRIC 1: DISK — all real mount points vs DISK_THRESHOLD
# =============================================================================
DISK_ALERT=0
DISK_INFO=""

while IFS= read -r LINE; do
    PCT=$(echo "$LINE" | awk '{print $5}' | tr -d '%')
    MNT=$(echo "$LINE" | awk '{print $6}')
    if [ -n "$PCT" ] && [ "$PCT" -ge "$DISK_THRESHOLD" ] 2>/dev/null; then
        DISK_ALERT=1
        ROW=$(t disk_alert_info_row "mount=${MNT}" "pct=${PCT}")
        # Real newline (a literal "\n" used to show up as text in the Discord message).
        DISK_INFO="${DISK_INFO:+${DISK_INFO}${NL}}${ROW}"
    fi
# Filter by filesystem TYPE: snap packages are read-only squashfs loop mounts that always
# report 100% used, which used to trigger a permanent false "disk full" alert.
done < <(df -h -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs -x ramfs \
            --output=source,size,used,avail,pcent,target 2>/dev/null \
         | tail -n +2 \
         | grep -Ev '^(tmpfs|udev|none|overlay|shm)')

if [ "$DISK_ALERT" -eq 1 ]; then
    handle_alert "disk" \
        "$(t disk_alert_title)" \
        "$(t disk_alert_desc "host=${HOSTNAME_VAL}" "info=${DISK_INFO}" "threshold=${DISK_THRESHOLD}")" \
        "$(t disk_recv_title)" \
        "$(t disk_recv_desc  "host=${HOSTNAME_VAL}")" \
        1
else
    handle_alert "disk" "" "" \
        "$(t disk_recv_title)" \
        "$(t disk_recv_desc "host=${HOSTNAME_VAL}")" \
        0
fi

# =============================================================================
# METRIC 2: RAM — free -m vs RAM_THRESHOLD
# =============================================================================
RAM_TOTAL=$(free -m 2>/dev/null | awk '/^Mem:/{print $2}')
RAM_USED=$( free -m 2>/dev/null | awk '/^Mem:/{print $3}')
RAM_PCT=0
if [ -n "$RAM_TOTAL" ] && [ "$RAM_TOTAL" -gt 0 ] 2>/dev/null; then
    RAM_PCT=$(( RAM_USED * 100 / RAM_TOTAL ))
fi

RAM_ALERT=0
[ "$RAM_PCT" -ge "$RAM_THRESHOLD" ] 2>/dev/null && RAM_ALERT=1

handle_alert "ram" \
    "$(t ram_alert_title)" \
    "$(t ram_alert_desc "host=${HOSTNAME_VAL}" "used=${RAM_USED}" "total=${RAM_TOTAL}" "pct=${RAM_PCT}" "threshold=${RAM_THRESHOLD}")" \
    "$(t ram_recv_title)" \
    "$(t ram_recv_desc  "host=${HOSTNAME_VAL}" "used=${RAM_USED}" "total=${RAM_TOTAL}" "pct=${RAM_PCT}")" \
    "$RAM_ALERT"

# =============================================================================
# METRIC 3: CPU load avg (1m) — integer × 100, limit = CPU_CORES × CPU_THRESHOLD
# e.g. 4 cores × 90 = 360 → triggers at load avg ≥ 3.60
# =============================================================================
LOAD_RAW=$(uptime 2>/dev/null \
    | awk -F'load average[s]*:' '{print $2}' \
    | awk -F',' '{print $1}' \
    | tr -d ' ')
LOAD_INT=$(echo "$LOAD_RAW" | sed 's/\.//' | sed 's/^0*//')
[ -z "$LOAD_INT" ] && LOAD_INT=0
CPU_LIMIT=$(( CPU_CORES * CPU_THRESHOLD ))

CPU_ALERT=0
[ "$LOAD_INT" -ge "$CPU_LIMIT" ] 2>/dev/null && CPU_ALERT=1

handle_alert "cpu" \
    "$(t cpu_alert_title)" \
    "$(t cpu_alert_desc "host=${HOSTNAME_VAL}" "load=${LOAD_RAW}" "cores=${CPU_CORES}" "threshold=${CPU_THRESHOLD}")" \
    "$(t cpu_recv_title)" \
    "$(t cpu_recv_desc  "host=${HOSTNAME_VAL}" "load=${LOAD_RAW}")" \
    "$CPU_ALERT"

# =============================================================================
# METRIC 4: MySQL / MariaDB — mariadb-admin / mysqladmin ping (Unix socket, no credentials)
# =============================================================================
MYSQL_ALERT=0
# MariaDB 11.x (Ubuntu 26.04) deprecates the mysqladmin name; prefer mariadb-admin when it exists.
if command -v mariadb-admin >/dev/null 2>&1; then
    mariadb-admin ping --silent 2>/dev/null || MYSQL_ALERT=1
else
    mysqladmin ping --silent 2>/dev/null || MYSQL_ALERT=1
fi

handle_alert "mysql" \
    "$(t mysql_alert_title)" \
    "$(t mysql_alert_desc "host=${HOSTNAME_VAL}")" \
    "$(t mysql_recv_title)" \
    "$(t mysql_recv_desc  "host=${HOSTNAME_VAL}")" \
    "$MYSQL_ALERT"

# =============================================================================
# METRIC 5: core services — nginx, redis-server and every ENABLED php*-fpm unit
# (after a PHP switch the old branch is disabled, so it is not watched any more).
# Units that are not installed on this box are skipped.
# =============================================================================
SERVICES="nginx redis-server"
while read -r UNIT _; do
    [ -n "$UNIT" ] && SERVICES="$SERVICES ${UNIT%.service}"
done < <(systemctl list-unit-files 'php*-fpm.service' --state=enabled --no-legend 2>/dev/null)

for SVC in $SERVICES; do
    systemctl list-unit-files "${SVC}.service" --no-legend 2>/dev/null | grep -q . || continue
    SVC_ALERT=0
    systemctl is-active --quiet "$SVC" || SVC_ALERT=1
    handle_alert "svc_${SVC//[^a-zA-Z0-9_]/_}" \
        "$(t svc_alert_title "svc=${SVC}")" \
        "$(t svc_alert_desc  "host=${HOSTNAME_VAL}" "svc=${SVC}")" \
        "$(t svc_recv_title  "svc=${SVC}")" \
        "$(t svc_recv_desc   "host=${HOSTNAME_VAL}" "svc=${SVC}")" \
        "$SVC_ALERT"
done
"""

    script = script.replace("__VERSION__",      VERSION)
    script = script.replace("__STATE_DIR__",    PULSE_STATE_DIR)
    script = script.replace("__CONFIG_PATH__",  config_path)
    script = script.replace("__STRING_TABLE__", bash_string_block)

    with open(script_path, 'w') as f:
        f.write(script)

def refresh_pulse_script():
    """Regenerates an already-installed Pulse script when it was written by another InitOps
    version, so fixes reach existing servers without re-running option [6]. The config file
    is left as it is (the script understands both the old LANG= and the new PULSE_LANG=
    key). Silent no-op when the monitor is not installed. Never raises."""
    try:
        if not (os.path.exists(PULSE_CONFIG_FILE) and os.path.exists(PULSE_SCRIPT_PATH)):
            return False
        with open(PULSE_SCRIPT_PATH, 'r', encoding='utf-8', errors='replace') as f:
            if f"Auto-generated by InitOps v{VERSION}." in f.read():
                return False
        _write_pulse_script(PULSE_SCRIPT_PATH, PULSE_CONFIG_FILE)
        os.chmod(PULSE_SCRIPT_PATH, 0o755)
        print(f"\033[1;32m[*] Server Monitor script updated to v{VERSION} "
              f"(now also watches nginx / php-fpm / redis).\033[0m")
        return True
    except Exception as e:
        print(f"\033[1;33m[WARN]\033[0m Server Monitor refresh skipped: {e}")
        return False


def setup_server_monitor():
    """Interactive setup wizard for Server Monitor (option [6]).
    1. Language selection (en / vi)
    2. Discord Webhook URL input & live connectivity test
    3. Persist config to PULSE_CONFIG_FILE (chmod 600)
    4. Generate PULSE_SCRIPT_PATH bash monitor script
    5. Install PULSE_CRON_D_PATH cron job (root, profile-aware interval)
    Fully self-contained — zero side effects on existing flows.
    """
    cpu_cores, ram_mb, profile, profile_txt = get_system_resources()

    # Larger servers handle heavier traffic, so crashes happen faster and more
    # often — they need tighter monitoring, not looser.
    CRON_MAP = {
        "micro":    "*/10 * * * *",
        "small":    "*/10 * * * *",
        "standard": "*/10 * * * *",
        "medium":   "*/5 * * * *",
        "large":    "*/5 * * * *",
        "xlarge":   "*/5 * * * *",
    }
    cron_schedule = CRON_MAP.get(profile, "*/10 * * * *")

    # -------------------------------------------------------------------------
    # Language selection
    # -------------------------------------------------------------------------
    os.system('clear')
    print("\033[1;36m" + "=" * 60)
    print("            Server Monitor — Language / Ngôn ngữ              ")
    print("=" * 60 + "\033[0m")
    print(" [1] English  (default)")
    print(" [2] Tiếng Việt")
    print("-" * 60)
    while True:
        lc = input("Select / Chọn (1/2) [Enter = 1]: ").strip()
        if lc in ("", "1"):
            lang = "en"; break
        if lc == "2":
            lang = "vi"; break
        print(" Please enter 1 or 2.")

    def t(key, **kw):
        return _pulse_t(lang, key, **kw)

    # -------------------------------------------------------------------------
    # Header
    # -------------------------------------------------------------------------
    os.system('clear')
    print("\033[1;36m" + "=" * 60)
    print(f"  {t('header')}")
    print("=" * 60 + "\033[0m")
    print(f" [{t('label_profile')}]:   \033[1;33m{profile_txt}\033[0m")
    print(f" [{t('label_cron')}]:   \033[1;32m{cron_schedule}\033[0m")
    print(f" [{t('label_monitors')}]:   Disk >{PULSE_DISK_THRESHOLD}%  |  RAM >{PULSE_RAM_THRESHOLD}%  |  CPU >{PULSE_CPU_THRESHOLD}%  |  MySQL")
    print(f"                Services: nginx | php-fpm | redis-server")
    print("-" * 60)

    # -------------------------------------------------------------------------
    # Load existing webhook from config (if any)
    # -------------------------------------------------------------------------
    existing_webhook = ""
    if os.path.exists(PULSE_CONFIG_FILE):
        try:
            with open(PULSE_CONFIG_FILE, 'r') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("WEBHOOK_URL="):
                        existing_webhook = line.split("=", 1)[1].strip('"')
        except Exception:
            pass

    if existing_webhook:
        masked = existing_webhook[:46] + "..." if len(existing_webhook) > 46 else existing_webhook
        print(f" [!] {t('found_existing')}: \033[1;33m{masked}\033[0m")
        print(f"     {t('keep_or_override')}\n")

    # -------------------------------------------------------------------------
    # Webhook URL — input & format validation
    # -------------------------------------------------------------------------
    webhook_re = re.compile(r'^https://discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$')
    while True:
        if existing_webhook:
            raw = input(t("prompt_webhook_old")).strip()
            if not raw:
                webhook_url = existing_webhook
                break
        else:
            raw = input(t("prompt_webhook_new")).strip()
        if webhook_re.match(raw):
            webhook_url = raw
            break
        print(f"\033[1;31m[Error]\033[0m {t('err_webhook')}")

    # -------------------------------------------------------------------------
    # Live webhook test — abort before writing anything if unreachable
    # -------------------------------------------------------------------------
    print(f"\n\033[1;34m[*] {t('testing_webhook')}\033[0m")
    test_ok = _send_discord_webhook(
        webhook_url,
        title=t("test_title"),
        description=t(
            "test_desc",
            profile=profile_txt,
            cron=cron_schedule,
            disk=PULSE_DISK_THRESHOLD,
            ram=PULSE_RAM_THRESHOLD,
            cpu=PULSE_CPU_THRESHOLD,
        ),
        footer=t("embed_footer", version=VERSION),
        color=0x57F287,
    )
    if not test_ok:
        print(f"\033[1;31m[ERROR]\033[0m {t('err_test_failed')}")
        print(t("press_enter"))
        input()
        return
    print(f"\033[1;32m -> {t('webhook_ok')}\033[0m")

    # -------------------------------------------------------------------------
    # Persist config (root-only readable)
    # -------------------------------------------------------------------------
    config_lines = (
        f'WEBHOOK_URL="{webhook_url}"\n'
        f'PULSE_LANG="{lang}"\n'
        f'PROFILE="{profile}"\n'
        f'DISK_THRESHOLD="{PULSE_DISK_THRESHOLD}"\n'
        f'RAM_THRESHOLD="{PULSE_RAM_THRESHOLD}"\n'
        f'CPU_THRESHOLD="{PULSE_CPU_THRESHOLD}"\n'
        f'CPU_CORES="{cpu_cores}"\n'
        f'VERSION="{VERSION}"\n'
    )
    with open(PULSE_CONFIG_FILE, 'w') as f:
        f.write(config_lines)
    os.chmod(PULSE_CONFIG_FILE, 0o600)

    # -------------------------------------------------------------------------
    # Generate bash pulse script
    # -------------------------------------------------------------------------
    _write_pulse_script(PULSE_SCRIPT_PATH, PULSE_CONFIG_FILE)
    os.chmod(PULSE_SCRIPT_PATH, 0o755)

    # -------------------------------------------------------------------------
    # Install /etc/cron.d job — runs as root (needed for mysqladmin)
    # -------------------------------------------------------------------------
    cron_body = (
        "# initops-server-pulse — managed by InitOps. Do not edit manually.\n"
        "SHELL=/bin/bash\n"
        "PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin\n"
        f"{cron_schedule} root /bin/bash {PULSE_SCRIPT_PATH} > /dev/null 2>&1\n"
    )
    with open(PULSE_CRON_D_PATH, 'w') as f:
        f.write(cron_body)
    os.chmod(PULSE_CRON_D_PATH, 0o644)

    # -------------------------------------------------------------------------
    # Summary
    # -------------------------------------------------------------------------
    print(f"\n\033[1;32m{'=' * 60}")
    print(f"  {t('summary_header')}")
    print(f"{'=' * 60}\033[0m")
    print(f" -> {t('summary_config')}:        {PULSE_CONFIG_FILE}")
    print(f" -> {t('summary_script')}:  {PULSE_SCRIPT_PATH}")
    print(f" -> {t('summary_cron')}:       {PULSE_CRON_D_PATH}")
    print(f" -> {t('summary_schedule')}:     \033[1;33m{cron_schedule}\033[0m  ({profile})")
    print(f"\n \033[1;36m[TIP] {t('tip_uninstall')} {PULSE_CRON_D_PATH}\033[0m")
    print(t("press_enter"))
    input()

def _get_next_redis_db():
    """Returns the next available Redis database index for a NEW website.
    DB 0 is RESERVED for the first site (deploy_wordpress).
    Additional sites start from DB 1 and auto-increment.
    Reads WEBSITES_CONFIG_FILE to find the highest index in use."""
    if not os.path.exists(WEBSITES_CONFIG_FILE):
        return 1
    used = set()
    try:
        with open(WEBSITES_CONFIG_FILE, 'r') as f:
            for line in f:
                m = re.search(r'redis_db=(\d+)', line)
                if m:
                    used.add(int(m.group(1)))
    except Exception:
        pass
    db = 1
    while db in used:
        db += 1
    return db

def _detect_php_ver():
    """Detect the active PHP-FPM version installed on the server (8.3, 8.4 or 8.5).
    Priority: lock file (source of truth) → running socket → installed pool dir → OS default.

    Detection deliberately uses KNOWN_PHP_VERS rather than the per-OS install list: a
    server upgraded from Ubuntu 24.04 to 26.04 may still be running PHP 8.4 from the Sury repo
    and must be recognised as such, even though 26.04 itself only offers PHP 8.5.
    """
    # 1. Read from lock file (most reliable — written at deploy time)
    if os.path.exists(LOCK_FILE):
        try:
            with open(LOCK_FILE, 'r') as f:
                data = json.load(f)
            ver = data.get("php_ver", "")
            if ver in KNOWN_PHP_VERS:
                return ver
        except Exception:
            pass  # lock file is old plain-text format or corrupt → fall through

    # 2. Check running PHP-FPM socket (server is live)
    for ver in reversed(KNOWN_PHP_VERS):
        if os.path.exists(f"/run/php/php{ver}-fpm.sock"):
            return ver

    # 3. Check installed pool directory (service may be stopped)
    for ver in reversed(KNOWN_PHP_VERS):
        if os.path.exists(f"/etc/php/{ver}/fpm/pool.d"):
            return ver

    return current_os()["default_php"]  # fallback: this OS's recommended branch


def _read_lock():
    """Deploy lock file as a dict ({} when missing, unreadable or in the old plain-text format)."""
    try:
        with open(LOCK_FILE, 'r') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _update_lock(**fields):
    """Merge fields into the deploy lock file (no-op when the stack isn't deployed yet)."""
    if not os.path.exists(LOCK_FILE):
        return
    data = _read_lock()
    data.setdefault("deployed", True)
    data.update(fields)
    with open(LOCK_FILE, 'w') as f:
        json.dump(data, f, indent=2)
    os.chmod(LOCK_FILE, 0o600)


def add_website():
    """[7] Add a new WordPress website to the same server.
    - Provisions a new DB, WP-CLI install, Nginx vhost, and Redis DB index.
    - Web root: user-defined or auto-derived from domain
    - WP_REDIS_DATABASE starts from 1 (DB 0 reserved for first site), auto-incremented.
    - Does NOT touch the existing /var/www/html installation.
    """
    os.system('clear')
    print("\033[1;36m" + "=" * 60)
    print("                 Add New Website                              ")
    print("=" * 60 + "\033[0m")

    print("\033[1;34m--- New Website Configuration ---\033[0m")
    domain    = validate_domain("-> Domain name (e.g. site2.com) [Default: _]: ")
    db_name   = validate_input("-> Database name   [Default: wp_site2]: ", "wp_site2")
    db_user   = f"wp_user_{secrets.randbelow(8999) + 1000}"
    db_prefix = validate_input("-> Table prefix    [Default: wp_]:        ", "wp_", r'^[a-zA-Z0-9_]+$')

    # -------------------------------------------------------------------------
    # Custom web root input
    # -------------------------------------------------------------------------
    # Auto-suggest a slug from domain for convenience
    if domain and domain != "_":
        auto_slug = re.sub(r'[^a-zA-Z0-9_-]', '_', domain)
    else:
        auto_slug = db_name

    print(f"\n\033[1;34m--- Web Root Directory ---\033[0m")
    print(f" -> Auto-suggested: /var/www/\033[1;33m{auto_slug}\033[0m")
    print("    (Press Enter to accept, or type your own folder name)")
    
    while True:
        raw_folder = input(f"-> Folder name [Default: {auto_slug}]: ").strip()
        if not raw_folder:
            site_slug = auto_slug
            break
        # Validate: no slashes, no spaces, alphanumeric + underscore + hyphen + dot only
        if re.match(r'^[a-zA-Z0-9_.-]+$', raw_folder):
            site_slug = raw_folder
            break
        print("\033[1;31m[Error]\033[0m Invalid folder name. Use letters, numbers, underscores, hyphens, or dots only. No slashes or spaces.")

    wp_path = f"/var/www/{site_slug}"

    # Safety: refuse to clobber an existing installation
    if os.path.exists(os.path.join(wp_path, 'wp-config.php')):
        print(f"\033[1;31m[ERROR]\033[0m A WordPress installation already exists at {wp_path}.")
        print("Aborting to prevent data loss. Choose a different folder name.")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    print(f"\n\033[1;34m[*] Web root will be: {wp_path}\033[0m")
    confirm = input("Type 'yes' to proceed or press Enter to cancel: ").strip().lower()
    if confirm != "yes":
        print("Cancelled. No changes made.")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    php_ver = _detect_php_ver()
    print(f"\n\033[1;32m[*] Deploying WordPress to {wp_path} (PHP {php_ver})...\033[0m")

    os.makedirs(wp_path, exist_ok=True)

    # -------------------------------------------------------------------------
    # Database
    # -------------------------------------------------------------------------
    db_pass = secrets.token_urlsafe(20)

    run_cmd(f"{db_cli()} -u root -e \"CREATE DATABASE IF NOT EXISTS \\`{db_name}\\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\"")
    run_cmd(f"{db_cli()} -u root -e \"CREATE USER IF NOT EXISTS '{db_user}'@'localhost' IDENTIFIED BY '{db_pass}';\"")
    run_cmd(f"{db_cli()} -u root -e \"GRANT ALL PRIVILEGES ON \\`{db_name}\\`.* TO '{db_user}'@'localhost';\"")
    run_cmd(f"{db_cli()} -u root -e \"FLUSH PRIVILEGES;\"")
    print("\033[1;32m -> Database created.\033[0m")

    # -------------------------------------------------------------------------
    # WordPress core download & wp-config
    # -------------------------------------------------------------------------
    if not _download_wordpress_core(wp_path):
        print("\033[1;31m[ERROR]\033[0m Could not download WordPress core (wp-cli and wordpress.org both failed).")
        print("       The database was created but no files were deployed. Check outbound network access and retry.")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    run_cmd(
        f"wp config create "
        f"--dbname={db_name} --dbuser={db_user} --dbpass={db_pass} "
        f"--dbprefix={db_prefix} "
        f"--dbhost=\":/run/mysqld/mysqld.sock\" "
        f"--dbcharset=utf8mb4 "
        f"--dbcollate=utf8mb4_unicode_ci "
        f"--path={wp_path} --allow-root"
    )

    # -------------------------------------------------------------------------
    # Redis config — auto-assign next available DB index (starts from 1)
    # -------------------------------------------------------------------------
    redis_db    = _get_next_redis_db()
    redis_prefix = f"io_{secrets.token_hex(4)}:"

    redis_wp_inject = (
        "\n/* Redis Object Cache — Unix Socket */\n"
        "define( 'WP_REDIS_SCHEME', 'unix' );\n"
        "define( 'WP_REDIS_PATH', '/var/run/redis/redis.sock' );\n"
        f"define( 'WP_REDIS_DATABASE', {redis_db} );\n"
        "define( 'WP_REDIS_TIMEOUT', 1 );\n"
        "define( 'WP_REDIS_READ_TIMEOUT', 1 );\n"
        f"define( 'WP_REDIS_PREFIX', '{redis_prefix}' );\n"
        "\n/* WordPress Performance */\n"
        "define( 'WP_POST_REVISIONS', 5 );\n"
        "define( 'AUTOSAVE_INTERVAL', 120 );\n"
        "define( 'EMPTY_TRASH_DAYS', 7 );\n"
        "define( 'DISALLOW_FILE_EDIT', true );\n"
        "define( 'DISABLE_WP_CRON', true );\n"
    )

    stop_marker    = "/* That's all, stop editing!"
    wp_config_path = f"{wp_path}/wp-config.php"
    try:
        with open(wp_config_path, 'r') as f:
            content = f.read()
        if stop_marker in content:
            content = content.replace(stop_marker, redis_wp_inject + stop_marker)
        else:
            content += redis_wp_inject
        with open(wp_config_path, 'w') as f:
            f.write(content)
    except Exception as e:
        print(f"\033[1;31m[ERROR]\033[0m Failed to patch wp-config.php: {e}")
        print("\nPress Enter to return to the main menu...")
        input()
        return

    # -------------------------------------------------------------------------
    # Nginx vhost
    # -------------------------------------------------------------------------
    run_cmd(f"touch {wp_path}/nginx.conf")

    server_name = domain if domain != '_' else '_'
    nginx_vhost = f"""server {{
    listen 80;
    {ipv6_listen_line(80)}
    server_name {server_name};
    root {wp_path};
    index index.php index.html index.htm;
    client_max_body_size 128m;

    location / {{
        limit_conn conn_limit_per_ip 30;
        limit_req zone=req_limit_per_ip burst=60 nodelay;
        try_files $uri $uri/ /index.php?$args;
    }}

    location ~ \\.php$ {{
        include snippets/fastcgi-php.conf;
        fastcgi_pass unix:/run/php/php{php_ver}-fpm.sock;
        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;
        include fastcgi_params;
        fastcgi_hide_header X-Powered-By;
    }}

    location ~* \\.(js|css|png|jpg|jpeg|gif|ico|svg|webp|woff|woff2|ttf|otf|eot)$ {{
        expires 1y;
        add_header Cache-Control "public, immutable";
        log_not_found off;
        access_log off;
    }}

    location ~ /\\.(?:ht|git|svn) {{ deny all; }}
    location ~* wp-config\\.php {{ deny all; }}
    location ~* /(?:uploads|files)/.*\\.php$ {{ deny all; }}
    location = /xmlrpc.php {{ deny all; }}

    include {wp_path}/nginx.conf;
}}"""

    vhost_file = f"/etc/nginx/sites-available/{site_slug}"
    with open(vhost_file, 'w') as f:
        f.write(nginx_vhost)

    vhost_link = f"/etc/nginx/sites-enabled/{site_slug}"
    if not os.path.exists(vhost_link):
        os.symlink(vhost_file, vhost_link)

    # Validate before reload
    nginx_check = subprocess.run(
        "nginx -t", shell=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if nginx_check.returncode != 0:
        print("\033[1;31m[CONFIG ERROR]\033[0m Nginx validation failed:")
        print(nginx_check.stderr.decode())
        print("Reverting vhost...")
        os.remove(vhost_file)
        if os.path.exists(vhost_link):
            os.remove(vhost_link)
        print("\nPress Enter to return to the main menu...")
        input()
        return

    run_cmd("systemctl reload nginx")

    # -------------------------------------------------------------------------
    # Permissions
    # -------------------------------------------------------------------------
    run_cmd(f"chown -R www-data:www-data {wp_path}")
    run_cmd(f"find {wp_path} -type d -exec chmod 755 {{}} +")
    run_cmd(f"find {wp_path} -type f -exec chmod 644 {{}} +")
    run_cmd(f"chmod 640 {wp_path}/wp-config.php")

    # -------------------------------------------------------------------------
    # WP-Cron for new site
    # -------------------------------------------------------------------------
    cron_job    = f"* * * * * flock -n /tmp/wp-cron-{site_slug}.lock {WP_CLI_BIN} cron event run --due-now --path={wp_path} --quiet > /dev/null 2>&1\n"
    cron_marker = f"# wp-cron {site_slug} managed by InitOps"

    result = subprocess.run(
        "crontab -u www-data -l",
        shell=True, capture_output=True, text=True
    )
    existing = result.stdout if result.returncode == 0 else ""

    if wp_path not in existing:
        new_crontab = existing.rstrip("\n") + f"\n{cron_marker}\n{cron_job}"
        subprocess.run(
            "crontab -u www-data -",
            shell=True, input=new_crontab, text=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )

    # -------------------------------------------------------------------------
    # Record site in WEBSITES_CONFIG_FILE
    # -------------------------------------------------------------------------
    record = f"domain={domain} path={wp_path} db={db_name} db_user={db_user} redis_db={redis_db}\n"
    with open(WEBSITES_CONFIG_FILE, 'a') as f:
        f.write(record)
    os.chmod(WEBSITES_CONFIG_FILE, 0o600)

    # -------------------------------------------------------------------------
    # Summary
    # -------------------------------------------------------------------------
    print("\n\033[1;32m" + "=" * 60)
    print("          New website deployed successfully!                  ")
    print("=" * 60 + "\033[0m")
    print(f" -> Web root:          {wp_path}")
    print(f" -> Domain:            {domain if domain != '_' else 'Direct Public IP'}")
    print(f" -> Database:          {db_name}")
    print(f" -> Database user:     {db_user}")
    print(f" -> Database password: {db_pass}")
    print(f" -> Table prefix:      {db_prefix}")
    print(f" -> Redis DB index:    {redis_db}")
    print(f" -> Nginx vhost:       {vhost_file}")
    print("=" * 60)
    print("\033[1;33m[!] Save these credentials securely. They will not be shown again.\033[0m")
    if domain != "_":
        print(f"\n\033[1;36m[TIP] To enable HTTPS, ensure DNS points here then run:\033[0m")
        print(f"      certbot --nginx -d {domain}")
    print("\nOpen your domain/IP in a browser to complete the WordPress setup.\n")
    print("Press Enter to return to the main menu...")
    input()

def setup_cloudflare_ssl():
    """
    Configures Certbot to use DNS-01 challenge via Cloudflare for automatic
    SSL renewal — no HTTP challenge, no open port 80 required.

    What this does:
      1. Installs python3-certbot-dns-cloudflare plugin
      2. Prompts for a Cloudflare API token and writes it to
         /root/.secrets/cloudflare.ini with strict 600 permissions
      3. Patches the existing renewal config for the chosen domain so Certbot
         uses dns-cloudflare from the next renewal onward (no re-issuance)
      4. Creates a deploy hook that reloads Nginx after each successful renewal
      5. Enables and verifies the systemd certbot.timer
      6. Runs a --dry-run to confirm everything works before committing

    Guards:
      - Aborts if the domain has no existing cert / renewal config
      - Backs up the renewal config before patching
      - Validates all user inputs; never writes empty or whitespace values
      - Token is only stored in a root-only file, never logged or printed
    """

    SECRETS_DIR       = "/root/.secrets"
    CF_CREDS_FILE     = f"{SECRETS_DIR}/cloudflare.ini"
    DEPLOY_HOOK_DIR   = "/etc/letsencrypt/renewal-hooks/deploy"
    DEPLOY_HOOK_FILE  = f"{DEPLOY_HOOK_DIR}/reload-nginx.sh"
    RENEWAL_BASE_DIR  = "/etc/letsencrypt/renewal"

    os.system('clear')
    print("\033[1;36m" + "=" * 60)
    print("     Configure DNS-01 SSL Auto-Renewal (Cloudflare)        ")
    print("=" * 60 + "\033[0m")
    print()
    print("This option migrates your existing cert's renewal method")
    print("to DNS-01 via Cloudflare — no need to re-issue the cert.")
    print()

    # -------------------------------------------------------------------------
    # Step 1 — Domain input & guard: renewal config must already exist
    # -------------------------------------------------------------------------
    print("\033[1;34m[Step 1/6] Domain\033[0m")
    print(" Enter the domain whose SSL cert you want to configure.")
    print(" The cert must already exist (issued via certbot --nginx or similar).")
    print()

    while True:
        domain_input = input(" -> Domain (e.g. example.com): ").strip()
        if not domain_input:
            print("\033[1;31m[Error]\033[0m Domain cannot be empty.")
            continue
        if not re.match(r'^[a-zA-Z0-9._-]+$', domain_input):
            print("\033[1;31m[Error]\033[0m Invalid domain format.")
            continue

        renewal_conf = f"{RENEWAL_BASE_DIR}/{domain_input}.conf"
        if not os.path.exists(renewal_conf):
            print(f"\033[1;31m[Error]\033[0m No renewal config found at: {renewal_conf}")
            print("        Make sure a cert has already been issued for this domain.")
            print(f"        Example: certbot --nginx -d {domain_input}")
            print()
            retry = input(" Try a different domain? [y/N]: ").strip().lower()
            if retry != 'y':
                print("Aborted. Press Enter to return to the main menu...")
                input()
                return
            continue
        break

    print(f"\033[1;32m -> Found renewal config: {renewal_conf}\033[0m")
    print()

    # -------------------------------------------------------------------------
    # Step 2 — Cloudflare API token instructions & input
    # -------------------------------------------------------------------------
    print("\033[1;34m[Step 2/6] Cloudflare API Token\033[0m")
    print()
    print("  How to create your token:")
    print("  1. Go to: https://dash.cloudflare.com/profile/api-tokens")
    print("  2. Click  'Create Token'")
    print("  3. Use 'Create Custom Token', set these permissions:")
    print("       Zone → DNS  → Edit")
    print("       Zone → Zone → Read")
    print("  4. Under 'Zone Resources': Include → Specific zone → <your domain>")
    print("     (Do NOT select 'All zones' — limit scope for security)")
    print("  5. Create the token and copy it here.")
    print()
    print("  \033[1;33m[!] The token will be stored in a root-only file and never")
    print("      displayed again after this step.\033[0m")
    print()

    while True:
        cf_token = input(" -> Paste API token: ").strip()
        if not cf_token:
            print("\033[1;31m[Error]\033[0m Token cannot be empty.")
            continue
        if re.search(r'\s', cf_token):
            print("\033[1;31m[Error]\033[0m Token must not contain whitespace.")
            continue
        # Basic sanity: Cloudflare tokens are alphanumeric + hyphens, ~40 chars
        if len(cf_token) < 20:
            print("\033[1;31m[Error]\033[0m Token looks too short. Please paste the full token.")
            continue
        break

    print()

    # -------------------------------------------------------------------------
    # Step 3 — Install certbot-dns-cloudflare plugin
    # -------------------------------------------------------------------------
    print("\033[1;34m[Step 3/6] Installing certbot-dns-cloudflare plugin...\033[0m")
    if not run_cmd(f"{APT_GET} install -y python3-certbot-dns-cloudflare"):
        print("\033[1;31m[ERROR]\033[0m Failed to install python3-certbot-dns-cloudflare.")
        print("        Check your internet connection or apt sources.")
        print("Press Enter to return to the main menu...")
        input()
        return
    print("\033[1;32m -> Plugin installed.\033[0m")
    print()

    # -------------------------------------------------------------------------
    # Step 4 — Write credentials file with strict permissions
    # -------------------------------------------------------------------------
    print("\033[1;34m[Step 4/6] Writing Cloudflare credentials...\033[0m")
    try:
        os.makedirs(SECRETS_DIR, mode=0o700, exist_ok=True)
        with open(CF_CREDS_FILE, 'w') as f:
            f.write(f"dns_cloudflare_api_token = {cf_token}\n")
        os.chmod(CF_CREDS_FILE, 0o600)
        # Immediately discard token from memory (best-effort in Python)
        del cf_token
    except OSError as e:
        print(f"\033[1;31m[ERROR]\033[0m Could not write credentials file: {e}")
        print("Press Enter to return to the main menu...")
        input()
        return
    print(f"\033[1;32m -> Credentials saved to {CF_CREDS_FILE} (chmod 600).\033[0m")
    print()

    # -------------------------------------------------------------------------
    # Step 5 — Patch the renewal config (with backup)
    # -------------------------------------------------------------------------
    print("\033[1;34m[Step 5/6] Patching renewal config...\033[0m")

    # Backup before touching anything
    backup_path = f"{renewal_conf}.bak"
    try:
        shutil.copy2(renewal_conf, backup_path)
    except OSError as e:
        print(f"\033[1;31m[ERROR]\033[0m Could not create backup: {e}")
        print("Press Enter to return to the main menu...")
        input()
        return
    print(f" -> Backup saved: {backup_path}")

    try:
        with open(renewal_conf, 'r') as f:
            original = f.read()

        lines = original.splitlines()
        new_lines = []
        in_renewalparams = False

        # Lines we always want to remove/comment from [renewalparams]
        OLD_AUTH_KEYS = {
            'authenticator',
            'webroot_path',
            'webroot_map',
        }

        # DNS-cloudflare lines we will inject (only once)
        DNS_BLOCK = (
            "authenticator = dns-cloudflare\n"
            f"dns_cloudflare_credentials = {CF_CREDS_FILE}\n"
            "dns_cloudflare_propagation_seconds = 60\n"
        )
        dns_block_injected = False

        for line in lines:
            stripped = line.strip()

            if stripped == '[renewalparams]':
                in_renewalparams = True
                new_lines.append(line)
                # Inject DNS block right after the section header
                if not dns_block_injected:
                    new_lines.append(DNS_BLOCK.rstrip('\n'))
                    dns_block_injected = True
                continue

            if stripped.startswith('[') and stripped != '[renewalparams]':
                in_renewalparams = False

            if in_renewalparams:
                # Comment out old authenticator / webroot lines
                key = stripped.split('=')[0].strip().lower() if '=' in stripped else ''
                if key in OLD_AUTH_KEYS:
                    new_lines.append(f"# [initops-migrated] {line}")
                    continue

            new_lines.append(line)

        if not dns_block_injected:
            # [renewalparams] section was absent — append it
            new_lines.append('')
            new_lines.append('[renewalparams]')
            new_lines.append(DNS_BLOCK.rstrip('\n'))

        with open(renewal_conf, 'w') as f:
            f.write('\n'.join(new_lines) + '\n')

    except OSError as e:
        print(f"\033[1;31m[ERROR]\033[0m Failed to patch renewal config: {e}")
        print(f"        Your original config is preserved at: {backup_path}")
        print("Press Enter to return to the main menu...")
        input()
        return

    print(f"\033[1;32m -> {renewal_conf} updated.\033[0m")
    print()

    # -------------------------------------------------------------------------
    # Step 6 — Deploy hook + enable certbot.timer + dry-run
    # -------------------------------------------------------------------------
    print("\033[1;34m[Step 6/6] Deploy hook, timer & dry-run...\033[0m")

    # Deploy hook: reload nginx after successful renewal
    try:
        os.makedirs(DEPLOY_HOOK_DIR, exist_ok=True)
        hook_content = "#!/bin/bash\nsystemctl reload nginx\n"
        with open(DEPLOY_HOOK_FILE, 'w') as f:
            f.write(hook_content)
        os.chmod(DEPLOY_HOOK_FILE, 0o755)
        print(f" -> Deploy hook created: {DEPLOY_HOOK_FILE}")
    except OSError as e:
        print(f"\033[1;33m[WARNING]\033[0m Could not create deploy hook: {e}")
        print("         Nginx won't auto-reload after renewal — you can add it manually.")

    # Enable certbot.timer
    timer_status = subprocess.run(
        "systemctl is-enabled certbot.timer",
        shell=True, capture_output=True, text=True
    )
    if timer_status.stdout.strip() != "enabled":
        run_cmd("systemctl enable --now certbot.timer")
        print(" -> certbot.timer enabled and started.")
    else:
        print(" -> certbot.timer already enabled.")

    # Verify timer is actually active
    timer_active = subprocess.run(
        "systemctl is-active --quiet certbot.timer",
        shell=True
    )
    if timer_active.returncode != 0:
        print("\033[1;33m[WARNING]\033[0m certbot.timer is not active. Try: systemctl start certbot.timer")
    else:
        print(" -> certbot.timer is active (running twice daily).")

    # Dry-run test
    print()
    print(" Running dry-run renewal test (this may take ~60 seconds for DNS propagation)...")
    print()
    dry_run_result = subprocess.run(
        f"certbot renew --dry-run --cert-name {domain_input} --verbose",
        shell=True, capture_output=True, text=True
    )

    if dry_run_result.returncode == 0:
        print("\033[1;32m -> Dry-run passed! DNS-01 renewal is configured correctly.\033[0m")
    else:
        print("\033[1;31m[WARNING]\033[0m Dry-run failed. Output:")
        # Print last 30 lines of stderr for diagnosis — avoids flooding terminal
        err_lines = (dry_run_result.stderr or dry_run_result.stdout or "").splitlines()
        for l in err_lines[-30:]:
            print(f"         {l}")
        print()
        print(f"  Your config backup is at: {backup_path}")
        print(f"  To revert: cp {backup_path} {renewal_conf}")
        print()
        print("  Common causes:")
        print("   - API token has wrong permissions (needs Zone:DNS:Edit + Zone:Zone:Read)")
        print("   - DNS has not yet propagated (try again in a few minutes)")
        print("   - Domain in renewal config does not match Cloudflare zone")

    print()
    print("=" * 60)
    print("Press Enter to return to the main menu...")
    input()


# =============================================================================
# PHP Version Manager — install & switch PHP branches after deploy
# =============================================================================

PHP_BRANCH_NOTES = {
    "8.3": "security fixes only (until Dec 2027)",
    "8.4": "active support ends Dec 31 2026, security fixes until Dec 2028",
    "8.5": "stable, recommended (active support until Dec 2027, security until Dec 2029)",
    "8.6": "newest (active until Dec 2028, security until Dec 2030) — needs WordPress 7.2+",
}

def _installed_php_versions():
    """Branches with an FPM install present on this machine (any known branch — including
    ones the current OS would no longer offer for a fresh install, e.g. after an OS upgrade)."""
    return [v for v in KNOWN_PHP_VERS if os.path.exists(f"/etc/php/{v}/fpm")]

def choose_php_version():
    """Interactive PHP branch picker for the initial deploy. Only offers what the running
    OS can actually install (see SUPPORTED_UBUNTU): 24.04 → 8.3 / 8.4 / 8.5 / 8.6 and
    26.04 → 8.5 / 8.6, all from packages.sury.org/php (26.04 falls back to Ubuntu's own
    PHP 8.5 if Sury fails)."""
    os_info = current_os()
    versions = list(os_info["php_versions"])
    default = os_info["default_php"]

    if len(versions) == 1:
        only = versions[0]
        print(f" PHP Version: \033[1;33m{only}\033[0m — {os_info['pretty']} ships PHP {only} in its own "
              f"repositories (no third-party repository needed).")
        print("              It is the only PHP version supported on this Ubuntu release.")
        print(f"\033[1;32m -> PHP {only} selected.\033[0m\n")
        return only

    default_idx = versions.index(default) + 1
    while True:
        print(" PHP Version:")
        for i, v in enumerate(versions, 1):
            mark = "  <- default" if v == default else ""
            print(f"   [{i}] PHP {v} — {PHP_BRANCH_NOTES[v]}{mark}")
        raw = input(f"-> Select PHP version [Default: {default_idx}]: ").strip()
        if raw == "":
            php_ver = default
            break
        if raw.isdigit() and 1 <= int(raw) <= len(versions):
            php_ver = versions[int(raw) - 1]
            break
        print(f"\033[1;31m[Error]\033[0m Please enter a number between 1 and {len(versions)}.")
    print(f"\033[1;32m -> PHP {php_ver} selected.\033[0m\n")
    return php_ver

def _all_vhost_paths():
    """Every nginx vhost file that may carry a fastcgi_pass directive.

    Covers the main 'wordpress' vhost and every site created via
    add_website(). sites-enabled entries are symlinks into
    sites-available, so editing sites-available covers both.
    """
    paths = []
    d = "/etc/nginx/sites-available"
    if os.path.isdir(d):
        for name in sorted(os.listdir(d)):
            p = os.path.join(d, name)
            if os.path.isfile(p):
                paths.append(p)
    return paths

def _install_php_extra(v):
    """Installs an additional PHP branch post-deploy. Returns True on success.

    Unlike install_packages() this never sys.exit()s — a failed optional
    install must not kill an already-running production menu session.
    """
    os_info = current_os()
    if v not in os_info["php_versions"]:
        print(f"\033[1;31m[ERROR]\033[0m PHP {v} is not available on {os_info['pretty']} "
              f"(supported here: {', '.join(os_info['php_versions'])}).")
        return False

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    os.environ["NEEDRESTART_MODE"] = "a"

    archive_vers = os_info.get("archive_php_versions", ())
    had_sury = _sury_configured()
    print(f"\n\033[1;32m[*] Installing PHP {v}...\033[0m")
    if archive_vers and not had_sury:
        print("\033[1;33m -> Note: this adds packages.sury.org/php. The PHP branch already running here will\033[0m")
        print("\033[1;33m    also follow Sury's (newer) builds on the next 'apt upgrade'.\033[0m")
    # Also migrates a 24.04 server that is still on the frozen ppa:ondrej/php source.
    src = prepare_php_repo(v)
    if src is None:
        print(f"\033[1;31m[ERROR]\033[0m PHP {v} cannot be installed right now (no working package source).")
        return False

    pkgs = _php_package_list(v)
    ok = run_cmd(f"{APT_GET} install -y {pkgs}", ignore_error=True)
    if not ok and src == "sury" and v in archive_vers and not had_sury:
        print(f"\033[1;33m[WARN]\033[0m Sury packages failed to install; retrying PHP {v} from Ubuntu's repositories...\033[0m")
        _drop_sury_repo()
        if prepare_php_repo(v, allow_sury=False):
            ok = run_cmd(f"{APT_GET} install -y {_php_package_list(v)}", ignore_error=True)
    if not ok:
        print(f"\033[1;31m[ERROR]\033[0m Failed to install PHP {v} packages.")
        print(f"       Try 'apt-cache policy php{v}-fpm' to check package availability.")
        return False

    # apt auto-starts the new FPM on its stock config. Park it until the
    # user actually switches to it, so it doesn't idle-consume RAM.
    run_cmd(f"systemctl stop php{v}-fpm", ignore_error=True)
    run_cmd(f"systemctl disable php{v}-fpm", ignore_error=True)

    print(f"\033[1;32m -> PHP {v} installed (inactive until you switch to it).\033[0m")
    return True

def _switch_php_version(new_ver, old_ver, profile, ram_mb, cpu_cores):
    """Switches the whole stack from old_ver to new_ver with rollback safety.

    Order of operations is deliberate:
      1. Regenerate InitOps pool/ini drop-ins for the new branch
         (fresh apply of current hardware profile — not a blind file copy).
      2. Validate the new FPM config BEFORE touching anything live.
      3. Start the new FPM alongside the old one (both sockets up).
      4. Rewrite fastcgi_pass in every vhost, keeping in-memory backups.
      5. nginx -t: on failure, restore every vhost byte-for-byte and abort —
         the site never went down because the old FPM never stopped.
      6. Only after nginx reloads cleanly: retire the old FPM.
    Old packages are kept installed so rollback is a single re-switch.
    """
    print(f"\n\033[1;34m--- Switching PHP {old_ver} \u2192 {new_ver} ---\033[0m")

    # --- 1. Fresh InitOps tuning files for the new branch -------------------
    # Generated by the exact same code path as deploy / re-optimize, so a
    # switched-to branch is never "less tuned" than a fresh install (this
    # also upgrades pre-1.9.0 deploys that never had the OPcache drop-in).
    try:
        _write_php_fpm_tuning(profile, ram_mb, cpu_cores, new_ver)
        print(f" -> InitOps tuning (pool / runtime / OPcache) generated for PHP {new_ver}.")
    except Exception as e:
        print(f"\033[1;31m[ERROR]\033[0m Could not write tuning files for PHP {new_ver}: {e}")
        print(f" -> Nothing was changed. The server keeps running on PHP {old_ver}.")
        return False

    # --- 2. Validate new FPM before anything live is touched ----------------
    check = subprocess.run(
        f"php-fpm{new_ver} -t", shell=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if check.returncode != 0:
        print(f"\033[1;31m[ERROR]\033[0m PHP-FPM {new_ver} config validation failed:")
        print(check.stderr.decode())
        print(" -> Nothing was changed. The server keeps running on "
              f"PHP {old_ver}.")
        return False

    # --- 3. Start the new FPM alongside the old one -------------------------
    run_cmd(f"systemctl enable php{new_ver}-fpm", ignore_error=True)
    run_cmd(f"systemctl restart php{new_ver}-fpm")
    status = subprocess.run(f"systemctl is-active --quiet php{new_ver}-fpm", shell=True)
    if status.returncode != 0:
        print(f"\033[1;31m[ERROR]\033[0m php{new_ver}-fpm failed to start. "
              f"Check: journalctl -u php{new_ver}-fpm")
        print(f" -> The server keeps running on PHP {old_ver}. Nothing else was changed.")
        return False
    if not os.path.exists(f"/run/php/php{new_ver}-fpm.sock"):
        print(f"\033[1;31m[ERROR]\033[0m Socket /run/php/php{new_ver}-fpm.sock did not appear.")
        run_cmd(f"systemctl stop php{new_ver}-fpm", ignore_error=True)
        return False
    print(f" -> php{new_ver}-fpm is up (socket verified).")

    # --- 4. Point every vhost at the new socket ------------------------------
    sock_re = re.compile(r"php\d+\.\d+-fpm\.sock")
    backups = {}
    changed_files = 0
    for path in _all_vhost_paths():
        try:
            with open(path, 'r') as f:
                content = f.read()
        except Exception:
            continue
        if "-fpm.sock" not in content:
            continue
        new_content = sock_re.sub(f"php{new_ver}-fpm.sock", content)
        if new_content != content:
            backups[path] = content
            try:
                with open(path, 'w') as f:
                    f.write(new_content)
                changed_files += 1
            except Exception as e:
                print(f"\033[1;33m[WARNING]\033[0m Could not update {path}: {e}")
    print(f" -> Updated fastcgi_pass in {changed_files} vhost file(s).")

    # --- 5. Validate nginx; full rollback on failure -------------------------
    nginx_check = subprocess.run(
        "nginx -t", shell=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if nginx_check.returncode != 0:
        print("\033[1;31m[ERROR]\033[0m nginx -t failed after the vhost update:")
        print(nginx_check.stderr.decode())
        print(" -> Rolling back all vhost files...")
        for path, content in backups.items():
            try:
                with open(path, 'w') as f:
                    f.write(content)
            except Exception as e:
                print(f"\033[1;31m[ERROR]\033[0m Rollback failed for {path}: {e}")
        run_cmd(f"systemctl stop php{new_ver}-fpm", ignore_error=True)
        run_cmd(f"systemctl disable php{new_ver}-fpm", ignore_error=True)
        print(f" -> Rolled back. The server keeps running on PHP {old_ver}.")
        return False

    run_cmd("systemctl reload nginx")

    # --- 6. Retire the old FPM (packages stay installed for easy rollback) ---
    if old_ver != new_ver:
        run_cmd(f"systemctl stop php{old_ver}-fpm", ignore_error=True)
        run_cmd(f"systemctl disable php{old_ver}-fpm", ignore_error=True)

    # CLI binary follows the switch too — WP-Cron (crontab) and wp-cli shell
    # usage otherwise keep running the old branch silently.
    run_cmd(f"update-alternatives --set php /usr/bin/php{new_ver}", ignore_error=True)

    # --- 7. Persist so _detect_php_ver() / re-optimize follow along ----------
    try:
        with open(LOCK_FILE, 'r') as f:
            lock_data = json.load(f)
    except Exception:
        lock_data = {"deployed": True, "version": VERSION}
    lock_data["php_ver"] = new_ver
    lock_data["php_switched_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOCK_FILE, 'w') as f:
        json.dump(lock_data, f, indent=2)
    os.chmod(LOCK_FILE, 0o600)

    print(f"\n\033[1;32m -> Switch complete: the stack now runs on PHP {new_ver}.\033[0m")
    print(f"    PHP {old_ver} packages remain installed — switching back takes one menu action.")
    return True

def php_version_manager():
    """Menu [9]: view / install / switch PHP branches post-deploy."""
    while True:
        cpu_cores, ram_mb, profile, profile_txt = get_system_resources()
        active = _detect_php_ver()
        installed = _installed_php_versions()

        os.system('clear')
        print("\033[1;36m" + "=" * 60)
        print("                  PHP Version Manager")
        print("=" * 60 + "\033[0m")
        os_info = current_os()
        supported = os_info["php_versions"]
        if _sury_configured():
            src_txt = "packages.sury.org/php"
        elif os_info.get("archive_php_versions"):
            src_txt = "Ubuntu repositories (packages.sury.org/php added on next install)"
        else:
            src_txt = "packages.sury.org/php (added on next install)"
        print(f" {os_info['pretty']}  |  PHP source: {src_txt}")
        print("-" * 60)
        shown = [v for v in KNOWN_PHP_VERS if v in supported or v in installed]
        for v in shown:
            if v == active:
                mark = "\033[1;32mACTIVE\033[0m   "
            elif v in installed:
                mark = "\033[1;33minstalled\033[0m"
            else:
                mark = "\033[1;30m-        \033[0m"
            print(f"  PHP {v}   [{mark}]  {PHP_BRANCH_NOTES[v]}")
        print("-" * 60)
        print(" [1] Install another PHP version")
        print(" [2] Switch active PHP version")
        print(" [0] Back to main menu")
        print("-" * 60)

        choice = input("Option (0-2): ").strip()

        if choice == "1":
            candidates = [v for v in supported if v not in installed]
            if not candidates:
                if len(supported) == 1:
                    print(f"\nPHP {supported[0]} is the only version available on {os_info['pretty']} "
                          f"and it is already installed.")
                else:
                    print("\nAll supported PHP versions are already installed.")
                input("Press Enter to continue...")
                continue
            print("\nAvailable to install: " + ", ".join(candidates))
            target = input("-> Version to install (e.g. 8.5): ").strip()
            if target not in candidates:
                print("\033[1;31m[Error]\033[0m Not a valid / not an uninstalled version.")
                input("Press Enter to continue...")
                continue
            _install_php_extra(target)
            input("\nPress Enter to continue...")

        elif choice == "2":
            candidates = [v for v in installed if v != active]
            if not candidates:
                print("\nNo other installed PHP version to switch to.")
                print("Install one first with option [1].")
                input("Press Enter to continue...")
                continue
            print(f"\nCurrently active: PHP {active}")
            print("Switchable to:    " + ", ".join(candidates))
            target = input("-> Switch to version (e.g. 8.4): ").strip()
            if target not in candidates:
                print("\033[1;31m[Error]\033[0m Not a valid installed version.")
                input("Press Enter to continue...")
                continue
            print("\nThis will:")
            print(f"  1. Carry InitOps tuning (pool / ini / OPcache) to PHP {target}")
            print(f"  2. Start php{target}-fpm alongside php{active}-fpm (no downtime)")
            print(f"  3. Repoint every website's fastcgi_pass, validate, reload nginx")
            print(f"  4. Stop php{active}-fpm (packages kept for instant rollback)")
            confirm = input("Proceed? [y/N]: ").strip().lower()
            if confirm == "y":
                _switch_php_version(target, active, profile, ram_mb, cpu_cores)
            else:
                print("Cancelled.")
            input("\nPress Enter to continue...")

        elif choice == "0":
            return
        else:
            print("Invalid selection.")
            input("Press Enter to continue...")

def cmd_update():
    """Fetch the latest InitOps engine and replace the installed binary,
    validating the download before touching anything on disk. Never
    overwrites a working installation with a bad/partial/corrupted fetch."""
    print("\033[1;32m[*] Checking for InitOps updates...\033[0m")

    url = f"{INITOPS_INSTALL_URL}?v={int(time.time())}"
    tmp_dl_path = INITOPS_BIN_PATH + ".download"
    if os.path.exists(tmp_dl_path):
        os.remove(tmp_dl_path)

    # Use curl, not urllib — install.sh's curl fetch of this exact same URL
    # has worked cleanly on every deploy; Python's urllib.request gets a
    # Cloudflare 403 (most likely its default User-Agent/TLS fingerprint
    # reads as a bot to Cloudflare's WAF). Match the client that's already
    # proven to pass rather than trying to out-guess the WAF's rules.
    curl = subprocess.run(
        ["curl", "-fsSL", "-H", "Cache-Control: no-cache", url, "-o", tmp_dl_path],
        capture_output=True, text=True, timeout=30
    )
    if curl.returncode != 0 or not os.path.exists(tmp_dl_path):
        print(f"\033[1;31m[ERROR]\033[0m Failed to download update "
              f"(curl exit {curl.returncode}): {curl.stderr.strip() or 'no output'}")
        print("        Current installation left untouched.")
        if os.path.exists(tmp_dl_path):
            os.remove(tmp_dl_path)
        sys.exit(1)

    try:
        with open(tmp_dl_path, 'r', encoding='utf-8') as f:
            text = f.read()
    except UnicodeDecodeError:
        print("\033[1;31m[ERROR]\033[0m Downloaded file is not valid UTF-8 text.")
        print("        Current installation left untouched.")
        sys.exit(1)
    finally:
        if os.path.exists(tmp_dl_path):
            os.remove(tmp_dl_path)

    # Normalize line endings the same way install.sh does before it ever
    # runs the file, so a syntax check here matches what actually executes.
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    try:
        ast.parse(text)
    except SyntaxError as e:
        print(f"\033[1;31m[ERROR]\033[0m Downloaded file failed a syntax check: {e}")
        print("        Current installation left untouched.")
        sys.exit(1)

    version_match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not version_match:
        print("\033[1;31m[ERROR]\033[0m Downloaded file doesn't look like a valid "
              "InitOps engine (no VERSION marker found).")
        print("        Current installation left untouched.")
        sys.exit(1)
    new_version = version_match.group(1)

    # Compare by content hash, not just the VERSION string. VERSION doesn't
    # necessarily change on every fix (bugfixes can ship under the same
    # version number), so two files can share an identical VERSION string
    # while having genuinely different content — a length check isn't
    # airtight either, so hash the actual bytes.
    new_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        with open(INITOPS_BIN_PATH, 'r', encoding='utf-8') as f:
            current_text = f.read()
        current_hash = hashlib.sha256(current_text.encode("utf-8")).hexdigest()
    except OSError:
        current_hash = None

    if new_hash == current_hash:
        print(f"\033[1;32m -> Already up to date (v{VERSION}).\033[0m")
        return
    content_changed_same_version = (new_version == VERSION)

    # Keep exactly one rollback point. Best-effort: a failed backup still
    # allows the update to proceed, but is reported so it's not silent.
    try:
        shutil.copy2(INITOPS_BIN_PATH, INITOPS_BIN_PATH + ".bak")
    except Exception as e:
        print(f"\033[1;33m[WARN]\033[0m Could not back up current binary: {e}")

    tmp_path = INITOPS_BIN_PATH + ".new"
    try:
        with open(tmp_path, "w") as f:
            f.write(text)
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, INITOPS_BIN_PATH)  # atomic on the same filesystem
    except OSError as e:
        print(f"\033[1;31m[ERROR]\033[0m Failed to install the update: {e}")
        print("        Current installation left untouched.")
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        sys.exit(1)

    if content_changed_same_version:
        print(f"\033[1;32m -> Updated InitOps (v{VERSION}) — content refreshed, "
              f"version number unchanged.\033[0m")
    else:
        print(f"\033[1;32m -> Updated InitOps: v{VERSION} -> v{new_version}\033[0m")
    print(f"    Previous version backed up to {INITOPS_BIN_PATH}.bak")
    print("    Run 'initops' again to use the new version"
          " (it also moves an old ppa:ondrej/php source to packages.sury.org/php).")


def main():
    os_info = check_os()
    # Re-attach the terminal when launched at the end of `curl ... | sudo bash`. Without a
    # controlling terminal (CI, some web consoles) keep the inherited stdin instead of
    # crashing with an OSError before the menu is even shown.
    try:
        sys.stdin = open('/dev/tty', 'r')
    except OSError:
        pass
    while True:
        cpu, ram, profile, profile_txt = get_system_resources()
        is_deployed = os.path.exists(LOCK_FILE)

        os.system('clear')
        print("\033[1;36m" + "=" * 60)
        print(f"                    InitOps v{VERSION}                          ")
        print("=" * 60 + "\033[0m")
        print(f" [System]:              {cpu} CPU Cores | {ram} MB RAM")
        print(f" [OS]:                  {os_info['pretty']}")
        print(f" [Optimization Profile]: \033[1;33m{profile_txt}\033[0m")
        if is_deployed:
            deployed_os = _read_lock().get("os_version")
            if deployed_os and deployed_os != os_info["version"]:
                print(f" \033[1;33m[!] Deployed on Ubuntu {deployed_os}, now running Ubuntu {os_info['version']}. "
                      f"Verify your services, then use [2] to re-apply.\033[0m")
        print("-" * 60)

        if not is_deployed:
            print(" [1] Deploy LEMP Stack & WordPress")
        else:
            print(" \033[1;30m[1] Deploy LEMP Stack & WordPress (ALREADY INSTALLED)\033[0m")

        if is_deployed:
            print(" [2] Re-apply Performance Optimizations (Use after server upgrade)")
        else:
            print(" \033[1;30m[2] Re-apply Performance Optimizations (Deploy first)\033[0m")

        if is_deployed:
            print(" [3] Help & Tuning Paths")
        else:
            print(" \033[1;30m[3] Help & Tuning Paths (Deploy first)\033[0m")

        if is_deployed:
            print(" [4] Change Domain & Renew SSL")
        else:
            print(" \033[1;30m[4] Change Domain & Renew SSL (Deploy first)\033[0m")

        if is_deployed:
            print(" [5] Backup WordPress Database")
        else:
            print(" \033[1;30m[5] Backup WordPress Database (Deploy first)\033[0m")

        if is_deployed:
            print(" [6] Server Monitor (Discord Webhook)")
        else:
            print(" \033[1;30m[6] Server Monitor (Discord Webhook) (Deploy first)\033[0m")

        if is_deployed:
            print(" [7] Add New Website")
        else:
            print(" \033[1;30m[7] Add New Website (Deploy first)\033[0m")

        if is_deployed:
            print(" [8] Configure DNS-01 SSL Auto-Renewal (Cloudflare)")
        else:
            print(" \033[1;30m[8] Configure DNS-01 SSL Auto-Renewal (Deploy first)\033[0m")

        if is_deployed:
            _sep = " \u00b7 "
            if len(os_info["php_versions"]) > 1:
                _pvm_txt = f"Install / Switch {_sep.join(os_info['php_versions'])}"
            else:
                _pvm_txt = f"PHP {os_info['php_versions'][0]} from Ubuntu repositories"
            print(f" [9] PHP Version Manager ({_pvm_txt})")
        else:
            print(" \033[1;30m[9] PHP Version Manager (Deploy first)\033[0m")

        print(" [0] Exit")
        print("-" * 60)
        print(f" Tip: run \033[1;36minitops update\033[0m anytime to check for a newer version.")
        print("-" * 60)

        choice = input("Option (0-9): ").strip()

        if choice == "1":
            if is_deployed:
                print("\n\033[1;31m[ERROR]\033[0m Environment is already deployed.")
                print("To prevent data loss, re-installation is blocked.")
                print("Press Enter to continue...")
                input()
                continue

            print("\n\033[1;34m--- Deployment Configuration ---\033[0m")

            # PHP version selection (only what this OS can install — see SUPPORTED_UBUNTU)
            php_ver = choose_php_version()

            domain    = validate_domain("-> Domain name (e.g. site.com) [Default: _]: ")
            db_name   = validate_input("-> Database name   [Default: wp_production]: ", "wp_production")
            db_user   = f"wp_user_{secrets.randbelow(8999) + 1000}"
            db_prefix = validate_input("-> Table prefix    [Default: wp_]:           ", "wp_", r'^[a-zA-Z0-9_]+$')

            php_ver, php_source = install_packages(php_ver)
            setup_firewall()
            setup_fail2ban()
            setup_kernel_tuning()
            setup_swap(profile)
            apply_tuning(profile, ram, cpu, php_ver)
            setup_mariadb_secure()
            db_pass = deploy_wordpress(domain, db_name, db_user, db_prefix, php_ver)
            setup_system_cron()

            with open(LOCK_FILE, 'w') as f:
                json.dump({
                    "deployed": True,
                    "version":  VERSION,
                    "php_ver":  php_ver,
                    "php_source": php_source,
                    "os_version": os_info["version"],
                    "domain":   domain,
                    "db_name":  db_name,
                    "deployed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }, f, indent=2)
            os.chmod(LOCK_FILE, 0o600)

            print("\n\033[1;32m" + "=" * 60)
            print("              Deployment completed successfully               ")
            print("=" * 60 + "\033[0m")
            print(f" -> Version:           {VERSION}")
            print(f" -> OS:                {os_info['pretty']}")
            print(f" -> PHP Version:       {php_ver} "
                  f"({'packages.sury.org/php' if php_source == 'sury' else 'Ubuntu repositories'})")
            print(f" -> Web root:          /var/www/html")
            print(f" -> Domain:            {domain if domain != '_' else 'Direct Public IP'}")
            print(f" -> Database:          {db_name}")
            print(f" -> Database user:     {db_user}")
            print(f" -> Database password: {db_pass}")
            print(f" -> Table prefix:      {db_prefix}")
            print(f" -> Socket mode:       Enabled (MySQL + Redis)")
            print("=" * 60)
            print("\033[1;33m[!] Save these credentials securely. They will not be shown again.\033[0m")
            if domain != "_":
                print(f"\n\033[1;36m[TIP] To enable HTTPS, ensure your domain points here and run:\033[0m")
                print(f"      certbot --nginx -d {domain}")
            else:
                print("\n\033[1;36m[TIP] To enable HTTPS later, point a domain here and run 'certbot --nginx'\033[0m")
            print("\nOpen your domain/IP in a browser to complete the WordPress setup.\n")
            break

        elif choice == "2":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue

            print("\n\033[1;34m--- Re-applying Optimizations ---\033[0m")
            print("Detecting latest hardware specs...")
            php_ver = _detect_php_ver()
            print(f" -> PHP version detected: {php_ver}")
            apply_tuning(profile, ram, cpu, php_ver)
            _update_lock(os_version=os_info["version"])
            print("\nPress Enter to return to the main menu...")
            input()

        elif choice == "3":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue
            print_help_menu()

        elif choice == "4":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue

            change_domain()

        elif choice == "5":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue
            
            backup_database()

        elif choice == "6":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue
            setup_server_monitor()

        elif choice == "7":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue
            add_website()

        elif choice == "8":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue
            setup_cloudflare_ssl()

        elif choice == "9":
            if not is_deployed:
                print("\n\033[1;33m[WARNING]\033[0m Base stack not deployed yet. Please run Option 1 first.")
                print("Press Enter to continue...")
                input()
                continue
            php_version_manager()

        elif choice == "0":
            print("Exiting.")
            sys.exit(0)

        else:
            print("Invalid selection. Press Enter to try again...")
            input()

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "migrate-php-repo":
        # Manual trigger (also what the auto-migration below prints as the retry hint).
        if not migrate_php_repo(force=True):
            print("Nothing to migrate (no ppa:ondrej/php source found, or not Ubuntu 24.04).")
        sys.exit(0)
    # Existing 24.04 deployments: move off the frozen PPA on the first launch of this
    # version — covers both the menu and `initops update`.
    if migrate_php_repo():
        time.sleep(2)
    # One-time self-repairs for servers deployed by older versions (both are no-ops when
    # there is nothing to fix): WP-Cron crontab path, Server Monitor script.
    if get_os_info():
        repaired = [repair_wp_cron_paths(), refresh_pulse_script()]
        if any(repaired):
            time.sleep(2)
    if len(sys.argv) > 1 and sys.argv[1] == "update":
        cmd_update()
        sys.exit(0)
    main()