English | [Simplified Chinese](../zh-CN/deployment.md)

# Deployment

This page covers deploying AgentLab for multiple users: `prod.sh` without Docker, the Docker offline bundle, the data directory, backups, and upgrades. It is for operators. For starting AgentLab during development, see [Development](development.md). The user interface is currently available in Simplified Chinese only.

## Choose a method

- **Without Docker**: `./scripts/prod.sh` builds the frontend on the machine and has the backend serve the pages too.
- **Docker offline bundle**: build a bundle on a machine with internet access, then copy it to an offline machine that has only Docker Engine.

Both methods have **login off by default**: anyone on the same network who can open the page can use every feature. Turn on login before multiple people use it; see [Identity, Permissions, and Security](identity-and-security.md#login-modes). Behind a reverse proxy, set the public URL (see [Configuration](configuration.md#public-url)).

## Without Docker: prod.sh

```bash
./scripts/prod.sh               # build the frontend (if needed) and start at http://127.0.0.1:8000
./scripts/prod.sh --workers 4   # multiple processes; switch the app database to PostgreSQL first
```

- One process by default, without hot reload.
- The frontend is rebuilt only when the build output is missing or older than the source; `--build` / `--no-build` forces or skips the build.
- `--port` (or `AGENTLAB_PORT`) changes the port; `--host` listens on all network interfaces.
- The data directory defaults to `data/` under the repository; change it with `AGENTLAB_DATA_DIR`.
- The app database defaults to SQLite in the data directory, which **supports a single process only**: when a service is already using the same data directory, a second process refuses to start and says so plainly. Don't add `--workers` to uvicorn; `prod.sh` stops you first when `--workers` is greater than 1.
- Multiple processes are possible only after switching to PostgreSQL; see [PostgreSQL and Scaling](postgresql-and-scaling.md#multiple-processes).

## Docker offline bundle

1. On the packaging machine, run `./scripts/package-docker.sh`. It builds a Linux image (the local architecture by default; add `--platform linux/arm64` or `linux/amd64` when the target machine differs) and packs it, together with a one-step deploy script, a configuration template, and deployment notes, into `release/agentlab-<version>-linux-<arch>.tar`.
2. Copy it to an offline machine that has only Docker Engine, unpack it, edit `agentlab.env` as needed, and run `./deploy.sh`. Docker Compose isn't needed.

For installation, upgrades, backups, sandbox permissions, and common problems, see the deployment notes in the bundle ([deploy/README.md](../../deploy/README.md) in the repository; written in Chinese).

- `deploy.sh` recognizes the data directory by its `.agentlab-data` marker file (or by `agentlab.db` or `.secret_key`); don't delete it.
- The schema and default data are filled in automatically at startup.

### Upgrading an existing site in WSL

Use the standard Linux bundle in the original WSL distribution with Docker Desktop integration enabled for Linux containers. Run all commands in that WSL terminal.

1. Check `docker context show` and `docker ps -a` to confirm the original container is visible. Keep the old bundle, image, container and data directory in place. This workflow requires one directory bind mount at `/data` with no nested mounts.
2. Extract the new tar into a separate directory on the Linux filesystem. Run `sha256sum -c SHA256SUMS` there before copying the previous `agentlab.env`. Preserve the original container name, port, encryption key and any effective `DEPLOY_*` overrides.
3. Set `DATA_DIR` to the original **absolute Linux path in WSL**, such as `/home/alice/agentlab_data`. Resolve an old relative path against the old bundle directory. Avoid Windows paths, the container's `/data` and Docker Desktop's internal paths. When the paths differ, the script compares read-only mounts inside a container. If it cannot confirm they refer to the same directory, check the WSL distribution, context and configuration. Keep the original container for this check.
4. Schedule downtime, stop other writers and take an independent backup outside both bundle directories and the data directory. For SQLite, run `./deploy.sh stop` before backing up the entire data directory and configuration. With PostgreSQL, also take a database dump while the database is available.
5. From the new bundle, run **one** command. Use `./deploy.sh migrate-to-postgres` to move an existing SQLite site to built-in PostgreSQL. Use `./deploy.sh upgrade` to keep the current database. Check `./deploy.sh status` afterward. A failed migration can leave a previously stopped SQLite container stopped. Confirm the original deployment was restored before running `./deploy.sh start`.
6. Reopen an existing workspace, check answers and attachments, read an uploaded table, save a change and verify it after a restart. Test access to any external Oracle database separately over the required VPN.

### Where the app database goes

There are three ways to place the app database; choose one:

| Option | How |
|---|---|
| Built-in PostgreSQL (standard bundle) | A new site with an empty directory, no existing app container and a bundled PostgreSQL image uses PostgreSQL by default. Existing SQLite sites stay on SQLite until you run `./deploy.sh migrate-to-postgres`. The script verifies the application and checkpoint stores before switching. |
| SQLite | Use `./deploy.sh install --sqlite` for a new site. Packages built with `--no-postgres` default to SQLite unless configured with an external database. |
| External PostgreSQL | Set `AGENTLAB_DATABASE_URL` in `agentlab.env` |

- Built-in and external PostgreSQL are mutually exclusive.
- `./deploy.sh upgrade` backs up automatically before upgrading: SQLite is copied to `backups/sqlite/` in the data directory, and the built-in PostgreSQL is saved with `pg_dump` to `backups/postgres/`; each keeps the latest 5 copies (`BACKUP_KEEP`), readable only by the owner.
- `restart` restarts only the service by default; `restart --postgres` restarts the database too.
- Multiple processes: add the line `AGENTLAB_WORKERS=4` to `agentlab.env`.

For details on the three options, see the PostgreSQL section of deploy/README.md.

### The code sandbox in the bundle

- By default the image includes the microVM runtime and sandbox image (about 150 MB); add `--no-microvm` when packaging to leave them out.
- When the target machine has KVM, `deploy.sh` first tries to boot a microVM in a temporary container. If it boots, `/dev/kvm` is handed to the container and code executes inside a microVM. No network access is needed during deployment.
- Without KVM (Docker Desktop on Mac or Windows, most cloud hosts), under default permissions the code sandbox falls back to a local subprocess, and the only isolation boundary is the container itself.

## The data directory

The data directory (`data/` by default) holds files for every deployment. SQLite deployments also keep their databases here.

| Path | Contents |
|---|---|
| `agentlab.db` | SQLite application database |
| `checkpoints.db` | SQLite execution checkpoints |
| `artifacts/` | Artifact store |
| `workspace/` | Sandbox files |
| `uploads/` | Uploaded files |
| `records/` | Form-submission record tables |
| `files/` | Form attachments |
| `.secret_key` | Encryption key |

- Keep the entire directory, including keys and the built-in database's `.postgres/` configuration.
- When the app database uses PostgreSQL, `agentlab.db` and `checkpoints.db` are no longer used, and the application data and checkpoints live in PostgreSQL; everything else stays in `data/`, so you still need the data directory and still need to back it up.
- For sharing one data directory across several machines, see [Multiple machines](postgresql-and-scaling.md#multiple-machines).

## Backups

- With SQLite, the data directory is all the data; back up the whole directory. For Docker deployments, see the data and backup section of deploy/README.md.
- With PostgreSQL, a backup is `pg_dump` plus the data directory; see [Backups](postgresql-and-scaling.md#backups).
- The form-submission record tables `records/*.db` are SQLite files appended in place, so copying them while the service is running may capture a half-written file. Either copy them with the service stopped, or copy them one by one with SQLite's backup API.

## Upgrades

- Before every upgrade, read the [Upgrade Notes](upgrade-notes.md): they list the changes that affect users and operators, and what you need to do.
- For Docker deployments, use `./deploy.sh upgrade`: it stops the old container first (all worker processes inside stop with it), backs up, and then starts the new version.
- Processes of an old and a new version can't be connected to the same database at the same time, and the code enforces this; see [Upgrading a multi-process deployment](postgresql-and-scaling.md#upgrades).
- Whether process instances can continue after an upgrade is covered in [Apps](apps.md#process-instances-across-upgrades).
