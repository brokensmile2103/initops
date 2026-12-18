# InitOps v2.1.0

> **One-command LEMP stack + WordPress deployment for Ubuntu 24.04 LTS and 26.04 LTS.**
> Auto-tuned for every VPS tier, from 1 GB micro instances to 32 GB+ dedicated servers.

[![Ubuntu](https://img.shields.io/badge/Ubuntu-24.04%20%7C%2026.04%20LTS-E95420?logo=ubuntu&logoColor=white)](https://ubuntu.com/)
[![Nginx](https://img.shields.io/badge/Nginx-1.24+-009639?logo=nginx&logoColor=white)](https://nginx.org/)
[![PHP](https://img.shields.io/badge/PHP-8.3%20%7C%208.4%20%7C%208.5%20%7C%208.6-777BB4?logo=php&logoColor=white)](https://www.php.net/)
[![MariaDB](https://img.shields.io/badge/MariaDB-10.11%20%7C%2011.8-003545?logo=mariadb&logoColor=white)](https://mariadb.org/)
[![Redis](https://img.shields.io/badge/Redis-7.0%20%7C%208.0-DC382D?logo=redis&logoColor=white)](https://redis.io/)
![License MIT](https://img.shields.io/badge/License-MIT-green?logo=opensourceinitiative&logoColor=white)

**InitOps** is a single-file, interactive Python CLI that turns a fresh Ubuntu server into a production-ready WordPress host in minutes. No Docker, no Ansible: run one command, answer a few prompts, and you get:

- **LEMP stack**: Nginx, MariaDB, PHP-FPM 8.3–8.6, Redis
- **Security**: iptables, Fail2Ban, socket-only MariaDB/Redis, MariaDB hardening
- **Auto-tuning**: 6 hardware profiles for Nginx, PHP-FPM, OPcache, MariaDB, Redis, kernel and swap
- **PHP Version Manager**: install and switch PHP branches with zero downtime
- **Multi-site**, **Discord monitoring**, **domain migration**, **DB backups** and **Cloudflare DNS-01 SSL renewal**

## What's New in v2.1.0

- **PHP 8.6** on both Ubuntu releases (deploy and PHP Version Manager).
- **PHP 8.5 is now the default on Ubuntu 24.04** (PHP 8.4 leaves active support on Dec 31, 2026).
- **Ubuntu 26.04 now installs PHP 8.5 / 8.6 from packages.sury.org**, with an **automatic fallback to Ubuntu's own PHP 8.5** if Sury is unreachable or its packages fail to install.
- **A missing extension no longer aborts the deploy.** `redis` / `imagick` / `xmlrpc` are checked first; if a brand-new PHP branch does not have them yet, InitOps warns and continues.
- **WP-Cron fix.** Older versions wrote a bare `wp` into the crontab. cron runs jobs with `PATH=/usr/bin:/bin`, so that system cron job never ran. It now uses `/usr/local/bin/wp`, and **existing servers are repaired automatically** the first time you run `initops`.
- **Server Monitor** now also watches **nginx, PHP-FPM and redis-server**. It also fixes the false "disk full" alert from snap mounts and the literal `\n` in Discord messages, and alert state now survives reboots.
- **Faster and safer**: batched permission changes, non-locking DB backups (`--single-transaction`), a removed deprecated MariaDB option, IPv6-less kernel support, and an `install.sh` that never reports a failed download as success.

## Quick Start

```bash
# Run as root on a fresh Ubuntu 24.04 or 26.04 LTS server
curl -fsSL https://raw.githubusercontent.com/brokensmile2103/initops/main/install.sh | bash
```

Or via the mirror:

```bash
curl -fsSL https://inithtml.com/initops/install.sh | bash
```

Both installers download the engine from this repository (`main/setup.py`), and `initops update` pulls from the same place.

Relaunch the menu with `initops`, and update in place with `initops update`. The download is validated before it replaces the current version, and the previous version is kept as `/usr/local/bin/initops.bak`.

## Requirements

| Requirement | Details |
|---|---|
| **OS** | Ubuntu 24.04 LTS or 26.04 LTS (anything else stops immediately) |
| **Privileges** | root |
| **RAM** | 1 GB minimum, 2 GB+ recommended |
| **Server** | A fresh OS install with Internet access |

| | Ubuntu 24.04 LTS | Ubuntu 26.04 LTS |
|---|---|---|
| **PHP source** | packages.sury.org | packages.sury.org, falling back to Ubuntu's repositories |
| **PHP versions** | 8.3, 8.4, **8.5 (default)**, 8.6 | **8.5 (default)**, 8.6 |
| **MariaDB / Redis** | 10.11 / 7.0 | 11.8 / 8.0 |
| **Fail2Ban backend** | iptables | nftables + systemd journal |

## Choosing a PHP Version

| Version | Support | Notes |
|---|---|---|
| **8.3** | Security fixes until Dec 2027 | Maximum compatibility |
| **8.4** | Active until Dec 31, 2026, security until Dec 2028 | |
| **8.5** | Active until Dec 2027, security until Dec 2029 | **Recommended** |
| **8.6** | Active until Dec 2028, security until Dec 2030 | Newest; requires **WordPress 7.2+** and some plugins may lag behind |

## Features

### Hardware Profiles
RAM and CPU are detected automatically, and the whole stack is tuned to match:

| Profile | RAM | OPcache | Swap |
|---|---|---|---|
| `micro` | < 1.5 GB | 96 MB | 2 GB |
| `small` | 1.5 – 3.5 GB | 192 MB | 2 GB |
| `standard` | 3.5 – 6 GB | 256 MB | 1 GB |
| `medium` | 6 – 14 GB | 384 MB | none |
| `large` | 14 – 24 GB | 512 MB | none |
| `xlarge` | 24 GB+ | 512 MB | none |

- PHP-FPM `pm.max_children` is calculated from the RAM left after the OS, MariaDB, Redis and OPcache.
- MariaDB's buffer pool gets about 45% of RAM, capped per tier.
- Redis gets a per-tier `maxmemory` with LRU eviction.
- Existing swap is detected and left alone.
- Kernel tuning in `/etc/sysctl.d/99-initops-kernel.conf`: TCP BBR, 65,535 connection backlogs, raised file limits, `vm.swappiness = 10`, `vm.overcommit_memory = 1`.

### PHP Version Manager (`[9]`)
- Install extra branches side by side. They stay inactive until you switch.
- Switch with **zero downtime**: the new FPM starts next to the old one, every vhost is repointed, `nginx -t` runs (with automatic rollback on failure), and only then is the old FPM stopped.
- Tuning is regenerated for the new branch, and the PHP CLI follows the switch.
- On Ubuntu 26.04, installing an extra branch adds packages.sury.org. The running PHP then follows Sury's newer builds on the next `apt upgrade`.

### Multi-Site (`[7]`)
Each site gets its own database, Redis DB index, Nginx vhost, web root and system cron. Backups can cover all sites or one at a time.

### Security
- Only ports 22, 80 and 443 are open; Fail2Ban bans after 5 failed SSH logins for 1 hour.
- MariaDB: anonymous users, the test DB and remote root are removed.
- WordPress: `DISALLOW_FILE_EDIT`, XML-RPC blocked, PHP blocked in `/uploads/`.
- Permissions: directories 755, files 644, `wp-config.php` 640.

### System Cron instead of WP-Cron
`DISABLE_WP_CRON = true`. A `www-data` cron runs `/usr/local/bin/wp cron event run` every minute, with `flock` preventing overlaps.

### Discord Server Monitor (`[6]`)
English or Vietnamese alerts for **disk, RAM, CPU, MariaDB, nginx, PHP-FPM and Redis**. Each problem sends 🔴 once when it starts and 🟢 once when it recovers. Checks run every 5–10 minutes depending on the profile.

### Other Tools
- **`[4]` Domain migration**: validated vhost change, new SSL certificate, serialized-safe search-replace, Redis flush.
- **`[5]` Backups**: `/var/backups/wordpress/wp_db_<domain>_<timestamp>.sql.gz`, taken without locking tables and kept for 30 days.
- **`[8]` Cloudflare DNS-01 renewal**: moves an existing certificate to DNS validation (token permissions: Zone → DNS → Edit and Zone → Zone → Read, scoped to one zone), then runs a `--dry-run` check.

## Interactive Menu

```
============================================================
                    InitOps v2.1.0
============================================================
 [System]:              2 CPU Cores | 4096 MB RAM
 [OS]:                  Ubuntu 26.04 LTS
 [Optimization Profile]: Standard (3.5 – 6 GB  |  e.g. 4 GB VPS)
------------------------------------------------------------
 [1] Deploy LEMP Stack & WordPress
 [2] Re-apply Performance Optimizations (Use after server upgrade)
 [3] Help & Tuning Paths
 [4] Change Domain & Renew SSL
 [5] Backup WordPress Database
 [6] Server Monitor (Discord Webhook)
 [7] Add New Website
 [8] Configure DNS-01 SSL Auto-Renewal (Cloudflare)
 [9] PHP Version Manager (Install / Switch 8.5 · 8.6)
 [0] Exit
------------------------------------------------------------
```

## Configuration Files

| Component | Path |
|---|---|
| Nginx | `/etc/nginx/nginx.conf`, `/etc/nginx/sites-available/wordpress` |
| PHP-FPM pool / runtime / OPcache | `/etc/php/<ver>/fpm/pool.d/z_custom_pm.conf`, `conf.d/99-initops-runtime.ini`, `conf.d/98-initops-opcache.ini` |
| PHP-FPM log | `/var/log/php<ver>-fpm.log` |
| MariaDB tuning / slow log | `/etc/mysql/conf.d/z_custom_optimize.cnf`, `/var/log/mysql/mariadb-slow.log` |
| Redis | `/etc/redis/redis.conf` |
| Fail2Ban | `/etc/fail2ban/jail.local` |
| Sury source / pin | `/etc/apt/sources.list.d/php.sources`, `/etc/apt/preferences.d/initops-php-sury.pref` (26.04) |
| Deploy lock / sites registry | `/etc/.initops_deployed.lock`, `/etc/.initops_websites.conf` |
| Monitor | `/etc/.initops_pulse.conf`, `/usr/local/bin/init-server-pulse.sh`, `/var/lib/initops/pulse/` |
| Cloudflare credentials | `/root/.secrets/cloudflare.ini` |

## After Deployment

1. Point your domain at the server, then run `certbot --nginx -d yourdomain.com`, or use menu `[4]`.
2. Save the database credentials. They are shown only once.
3. Install the **Redis Object Cache** plugin; the socket settings are already in `wp-config.php`.
4. *(Optional)* Add a page cache such as W3 Total Cache.

## Upgrading from v2.0.x

```bash
initops update && initops
```

On first launch, the new version repairs the WP-Cron crontab and refreshes the Server Monitor script automatically. Run **`[2]`** to apply the updated MariaDB tuning.

## License, Support & Disclaimer

MIT. See [LICENSE](LICENSE). Issues and pull requests are welcome at [github.com/brokensmile2103/initops](https://github.com/brokensmile2103/initops/issues).

**Use at your own risk**: InitOps changes system-level configuration. Back up first, or test on a non-production VM.

**Thanks to** [Ondřej Surý](https://deb.sury.org/) for packages.sury.org, the Ubuntu, WordPress and WP-CLI teams, and the Nginx, MariaDB and Redis communities.
