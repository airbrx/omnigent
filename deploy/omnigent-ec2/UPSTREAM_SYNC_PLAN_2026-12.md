# Upstream sync plan — December 2026 (2,423-commit catch-up)

Runbook for merging `upstream/main` into the airbrx fork and redeploying
`omnigent.airbrx.ai`. Supersedes `UPSTREAM_SYNC_PLAN_2026-10.md`. Same process
as October, plus one new gate: **run `sync-drop-sweep.sh` before the branch is
pushed.** October's merge silently dropped fork wiring from shared files and it
took six deploy-gate failures and six hotfix commits to find it all. Replayed
against that merge, the sweep reports every drop, both resurrected `host install`
symbols and the two-head alembic split in one local run.

## Where we are

| | ref | date | notes |
|---|---|---|---|
| Last sync (merge-base) | `f4f81681c` | 2026-10-15 | between v0.18.0 and v0.19.0 |
| Upstream tip | `3da6a64b2` | 2026-12-01 | v0.24.0 (v0.19 → v0.24 since last sync) |
| Our `main` | `a368de97d` | 2026-12-01 | includes the October deploy hotfixes (PR #153) |
| Deploy branch | `1e48d1881` | 2026-10-15 | same content as `main` |
| Our alembic head | `0d24f49ad180` | — | October merge revision |

- **Upstream ahead:** 2,423 commits (1,021 `fix`, 424 `feat`). Growing ~50/day.
- **Why sync:** 125 `fix(claude-native)`, 81 server, 67 runner, 34 host fixes —
  the surfaces every session runs through. Features worth having: long-term
  memory (pluggable backends + a skill that imports Claude Code / Codex memory),
  workflows + automations v2 (on by default upstream), Inbox, the workspace API
  (host file reads through the server or over SSH), the AWS Lambda MicroVMs
  sandbox provider, scripted sessions (`omnigent session create`), GitLab
  permission policies.

## Rule (do not skip)

Land the sync on **`main` first** via PR, then merge `main` →
`omnigent-airbrx-server`. Never commit fixes straight to the deploy branch; if
the deploy gate fails, fix on the sync branch / `main` and re-merge.

## 1. Alembic: two heads, one merge revision

Upstream's 29 new migrations form one chain rooted at `nf12ab34cd56`, whose
parent `mm1a2b3c4d5e` we already have. After the code merge there are exactly
two heads:

- `0d24f49ad180` — ours (October merge revision)
- `8e1a06fad781` — upstream (`add_scheduled_tasks_notifications`)

```bash
uv run alembic -c omnigent/db/alembic.ini heads     # expect exactly these two
uv run alembic -c omnigent/db/alembic.ini merge -m "merge upstream 3da6a64b2 into airbrx fork" \
  0d24f49ad180 8e1a06fad781
uv run alembic -c omnigent/db/alembic.ini heads     # expect one
```

Take the parents from `alembic heads`, not from this doc: in October the merge
revision named a stale fork head and left two heads. Rewrite the generated
file's annotations to `str | Sequence[str] | None` like the earlier merge
revisions, and keep `upgrade`/`downgrade` as `pass`. No upstream migration we
already ran was modified, and none touches our `hosts` columns.

### Migration risk

Most of the 29 add tables (`workflows`, `workflow_drafts`, `workflow_shares`,
`memories`, `inbox_items`, session journal, scheduled-task shares) or nullable
columns. The ones to watch:

| revision | what | risk |
|---|---|---|
| `nf12ab34cd56` | index `conversations` by host | `CREATE INDEX CONCURRENTLY` in `autocommit_block` |
| `f1c7a9e2b406` | `family_id` on `omnigent_conversation_metadata` + index | `CREATE INDEX CONCURRENTLY` in `autocommit_block` |
| `c7cd88f24c1c` | 3 nullable columns on `omnigent_conversation_metadata` | plain `ADD COLUMN` on PG |
| `c8e4f2a6b901` | `scheduled_tasks`/`_runs`: widen int→bigint, new columns, constraints | type change rewrites those (small) tables |
| `f7c2d8a4b901` | `workflows` recreate | table is new and empty here |

No long data rewrite on `conversations`/`conversation_items`.

**Gateway check (new since October).** Omnigent's DB traffic now goes through
the Airbrx stage gateway tenant `Omingent PG test`, and the boot runs
`alembic upgrade head` over the same `DATABASE_URL`. The two `CONCURRENTLY`
migrations must run outside a transaction, and the gateway defers `BEGIN`. In
the dry run (Phase 3), run `alembic upgrade head` **through the gateway URL**,
not just against Aurora directly. If it misbehaves, run the migration once
directly against the Aurora endpoint before the deploy restarts the server
(`alembic upgrade head` is idempotent; the boot then finds the DB at head).

After deploy, flush the tenant's cache (`invalidate_tenant_cache` on the stage
MCP). DDL doesn't trigger the `inval-*` rules; new columns change the
`standardizedSql` of the ORM's SELECTs so old entries just orphan, but flushing
removes any doubt.

## 2. Fork wiring in shared files

143 files changed on both sides since the merge-base. `omnigent/airbrx/` is
fork-only and untouched upstream; the risk is the wiring that connects it.
Upstream churn on the main hot spots: `orchestration.py` +3,017,
`cli.py` +2,266, `app.py` +2,180, `connect.py` +1,878, `frames.py` +1,089,
`hosts.py` +1,032, `host_store.py` +561.

| Fork feature | Wiring lives in |
|---|---|
| Iris / Eva / Tally / gateway / Superset routers, agent avatars, admin router | `server/app.py` |
| Agent registration at start (`*_bindings`, `expand_env=False`), host runtime flags | `cli.py` |
| Host secret references + launch environment | `host/frames.py`, `host/connect.py`, `routes/_host_launch.py`, `routes/hosts.py`, `routes/sessions/routes_core.py`, `routes/_sessions/helpers.py` |
| Shared / always-on hosts (`--shared`, `--workroot`) | `stores/host_store.py`, `routes/hosts.py`, `host/service.py`, `host/connect.py` |
| OIDC admin claim | `routes/auth.py`, `server/admin_list.py`, `server/oidc.py` |
| Runner-side `env_expansion` | `spec/__init__.py`, `spec/parser.py`, `spec/types.py` |
| claude-native `/clear` + relaunch fixes | `inner/claude_native_executor.py`, `runner/native/orchestration.py` |
| Deploy packaging (`iris = []`, airbrx package-data) | `pyproject.toml` |

**Resolution rule:** for a shared file, take upstream and re-graft the fork's
hunks. Never resolve a shared file with a wholesale `checkout --ours` /
`--theirs` — that is exactly how October's drops and zombies happened. The
symbol list for the sweep is `sync-drop-symbols.txt`; add a line whenever a new
fork feature hooks into a shared file.

### Overlaps to reconcile (keep both)

- **Host service:** upstream fixed `host/service.py` (multiline env values,
  wrapper-installed services). Keep those and our `auto_upgrade/shared/workroot`
  parameters on `enable_user_host_service`.
- **Sharing:** upstream's session/host *sharing* toggles are a different concept
  from our host *reachability* (`visibility`/`workroot`). Keep both.
- **`hosts.token_expires_at`** (upstream, managed-host launch token) is not our
  `login_token_expires_at`. No collision.

### `.github` modify/delete conflicts

48 files the fork deleted (upstream release, triage, rotation and CI tooling)
were modified upstream. Keep the deletions. Then disable the upstream workflows
that can't run on the fork — **E2E Tests**, **E2E UI Tests** and
**Auto-assign Reviewer Test** fail on `main` every day because their helper
scripts (e.g. `.github/scripts/ci/e2e-shard-matrix.sh`) and
`.github/issue-prioritization-labels.json` were deleted. Delete those workflow
files or add `if: github.repository == 'omnigent-ai/omnigent'` to their jobs.
Keep our fork-only workflows: `deploy-omnigent-airbrx.yml`,
`devbox-power.yml`, `iris-verdict-log.yml`.

## 3. Deploy path

- The gate runs `uv sync --frozen --extra iris --extra databricks --extra tracing --group dev`.
  `databricks` and `tracing` exist upstream; `iris` is ours (keep `iris = []`).
  Regenerate `uv.lock` after the merge — `--frozen` reads the lockfile.
- `.github/triage_v2` is still a uv workspace member upstream; keep its
  `pyproject.toml`.
- Upstream added a `postgres` extra. Optional follow-up: use it instead of the
  box-side psycopg reinstall after `uv sync`.
- Web build: upstream pins `pnpm@11.15.1` in `packageManager`; check
  `release-webui.sh` / `setup-pnpm` still build.
- Regenerate `openapi.json` (`.venv/bin/python scripts/dump_openapi.py`).
- Known pre-existing pyrefly errors in `omnigent/airbrx/iris/{records,routes,viewer/app}.py`
  block pre-commit; fix them on the sync branch.

## Execution

**Phase 0 — prep.**
```bash
aws sso login                                       # snapshot + box checks need it
git fetch upstream origin
git switch -c sync/upstream-2026-12 origin/main
TS=$(date -u +%Y%m%d-%H%M)
aws rds create-db-cluster-snapshot --db-cluster-identifier omnigent-pg \
  --db-cluster-snapshot-identifier omnigent-pg-pre-sync-2026-12-dryrun-$TS
```
Restore that snapshot to a throwaway cluster for the Phase 3 dry run (a restore
always creates a new cluster), and delete it after:
```bash
aws rds restore-db-cluster-from-snapshot --db-cluster-identifier omnigent-pg-syncdry \
  --snapshot-identifier omnigent-pg-pre-sync-2026-12-dryrun-$TS --engine aurora-postgresql \
  --db-subnet-group-name omnigent-pg-subnets --vpc-security-group-ids sg-09785e493a94bd66b \
  --db-cluster-parameter-group-name omnigent-aurora-pg16 \
  --serverless-v2-scaling-configuration MinCapacity=0.5,MaxCapacity=2
aws rds create-db-instance --db-instance-identifier omnigent-pg-syncdry-1 \
  --db-cluster-identifier omnigent-pg-syncdry --db-instance-class db.serverless --engine aurora-postgresql
```
The parameter group matters: the database has the `pgaudit` extension, and
without production's `shared_preload_libraries=pgaudit` every DDL statement
fails with "pgaudit must be loaded via shared_preload_libraries".

Run the migration with the URL in an environment variable, not as an argument
to `omnigent debug db-upgrade`: on failure, the crash handler prints the whole
command line, password included.

Checked 2026-12-01: the box's `DATABASE_URL` goes through the stage gateway
(`giddy-arrow-sprocket.stage-gateway.airbrx.ai`), so the boot-time migration does
too. Re-check (redacted):
```bash
aws ssm send-command --instance-ids i-02eb2f52439574844 --document-name AWS-RunShellScript \
  --parameters 'commands=["sudo grep -h ^DATABASE_URL /etc/omnigent/server.env | sed -E \"s#://[^@]*@#://***@#\""]'
```

**Phase 1 — merge.** `git merge upstream/main --no-ff --no-commit`, resolve
conflicts per section 2.

**Phase 2 — alembic** per section 1.

**Phase 3 — sweep + local verification (before pushing).**
```bash
deploy/omnigent-ec2/sync-drop-sweep.sh origin/main  # must print SWEEP CLEAN (checks alembic too)
uv lock && .venv/bin/python scripts/dump_openapi.py
uv run pytest tests/airbrx tests/server/test_launch_env_identity.py \
  tests/server/test_launch_env_every_path.py tests/host/test_agent_secret_env.py \
  tests/host/test_service.py tests/host/test_cli_host.py \
  tests/server/test_eva_app_mount.py tests/server/test_tally_app_mount.py \
  tests/server/test_openapi_drift.py -q -p no:randomly
uv run pytest tests/airbrx tests/server/routes tests/server/scheduled tests/runtime \
  tests/host tests/spec tests/server --collect-only -q   # every gate shard collects
pre-commit run --all-files
```
Dry-run the migration against the `omnigent-pg-syncdry` clone from Phase 0:
directly with `alembic upgrade head`, and through the gateway with a tenant
pointed at the clone (section 1). Then delete the clone.

**Phase 4 — PR to `main`.** Push, open the PR, merge when green.

**Phase 5 — deploy.**
```bash
TS=$(date -u +%Y%m%d-%H%M)
aws rds create-db-cluster-snapshot --db-cluster-identifier omnigent-pg \
  --db-cluster-snapshot-identifier omnigent-pg-pre-sync-2026-12-$TS
# wait for status "available", then:
git switch omnigent-airbrx-server && git pull && git merge origin/main && git push
gh run watch --repo airbrx/omnigent "$(gh run list --repo airbrx/omnigent \
  --workflow deploy-omnigent-airbrx.yml --limit 1 --json databaseId --jq '.[0].databaseId')"
```

**Phase 6 — verify.**
- https://omnigent.airbrx.ai loads; sign in through JumpCloud.
- Iris, Eva and Tally appear in the agent drawer with portraits.
- Start a native Claude session on a connected host and run a turn; `/clear`
  and keep going.
- Settings ▸ Admin ▸ Members shows the usage rollup.
- Connected hosts come back at the new short SHA within a few minutes.
- Flush the gateway tenant cache; confirm `cache-*` rules return to HIT.

**Rollback.** An Aurora restore creates a new cluster; it never rewinds
`omnigent-pg` in place.
1. `aws rds restore-db-cluster-from-snapshot` the Phase 5 snapshot to a new
   cluster with `omnigent-pg`'s settings (subnet group `omnigent-pg-subnets`,
   `sg-09785e493a94bd66b`, `MinCapacity=0,MaxCapacity=2,SecondsUntilAutoPause=300`),
   plus a `db.serverless` instance.
2. Point the stage gateway tenant `Omingent PG test` at the new cluster's
   endpoint (`update_tenant_config`). The box's `DATABASE_URL` names the gateway,
   so it needs no change. If the box was moved to a direct Aurora URL, update
   `/etc/omnigent/server.env` instead.
3. On the box: `git reset --hard 1e48d1881`, `pull-webui.sh webui-1e48d18`,
   `systemctl restart omnigent-server`.
4. Keep the migrated `omnigent-pg` until the rollback is confirmed, then delete it.
