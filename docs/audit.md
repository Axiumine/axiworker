# The audit log and the per-request log

The dispatcher can write to PostgreSQL, and Grafana can read it back:

- **`dispatcher.request_events`** (the audit log): one row for every deadline expiry, cancellation and disconnect.
- **`dispatcher.request_log`** (the per-request log, `audit.request_log`): one row for every request that entered a queue and ended, with its
  wait in the queue, the time at the model, the token counts and the prefill and decode speed. The dashboard "Local worker: every request"
  reads this table.

Both hold **metadata only**: ids, times, counts, status. Never a prompt, an answer, a header or a key (the invariant of `AGENTS.md`).
This page takes you from a plain PostgreSQL server to "one row per request in Grafana", with every command. Names and addresses are
placeholders: `db.example.com` / `192.0.2.10` for the database, `grafana.example.com` for Grafana, `/etc/axiworker` for configuration.

```mermaid
flowchart LR
    S["Sessions"] --> D["Dispatcher<br/>(queue)"] --> M["Model"]
    D -->|"writer login, INSERT only, TLS"| PG[("PostgreSQL<br/>dispatcher.request_log<br/>dispatcher.request_events")]
    PG -->|"reader login, SELECT only, TLS"| DS["Grafana datasource<br/>axiworker-pg"]
    DS --> DB["Dashboard<br/>Local worker: every request"]
```

You need: a PostgreSQL 16 or newer server with TLS on, a database admin, the dispatcher machine (`docs/install.md`), a Grafana 12 or newer
(the dashboards need it; the datasource type is `grafana-postgresql-datasource`), and `python3-psycopg` on the dispatcher machine. A database that is down never stops
the dispatcher: rows wait in a spool directory and are replayed.

## 1. The database (a database admin does this once)

`dispatcher/schema.sql` and `deploy/grafana-reader.sql` hold the statements; both say how to run them.

1. **TLS and authentication on the server.** The dispatcher refuses a connection without TLS and requires `scram-sha-256`. In
   `postgresql.conf`: `ssl = on` with a certificate and key, `password_encryption = scram-sha-256`; in `pg_hba.conf` a `hostssl` line for the
   dispatcher machine and one for the Grafana host, method `scram-sha-256`.
2. **Roles and database** (schema.sql, parts 1 and 2), as an admin such as `postgres`: the owner role `llm_dispatcher_owner`, the writer
   `llm_dispatcher` (LOGIN, `CONNECTION LIMIT 10`, `statement_timeout 5s`), the NOLOGIN group role `llm_dispatcher_read`, and the database
   `llm_dispatcher`. Copy the statements from the header of `dispatcher/schema.sql`; leave the writer's password for step 4.
3. **Objects** (parts 3 and 4), connected to `llm_dispatcher`:
   ```
   psql -h db.example.com -U postgres -d llm_dispatcher -v ON_ERROR_STOP=1 -f dispatcher/schema.sql
   ```
   Part 4 creates `dispatcher.request_log`. The statements are idempotent; run the file again after an update. The writer can only INSERT;
   `llm_dispatcher_read` can only SELECT.
4. **The reader login for Grafana:**
   ```
   psql -h db.example.com -U postgres -d llm_dispatcher -v ON_ERROR_STOP=1 -f deploy/grafana-reader.sql
   ```
   It creates `grafana_llm_read` (read-only sessions, 15 s statements, `CONNECTION LIMIT 5`) without a password.
5. **Passwords.** Never put a password in a file of the repository or on a command line.
   - The writer's: on the dispatcher machine make the password file and print its SCRAM verifier (the server never sees the password):
     ```
     sudo install -d -m 0750 /etc/axiworker/dispatcher
     sudo /usr/bin/python3 dispatcher/tools/pg_secret.py /etc/axiworker/dispatcher/dispatcher-pg.pass
     ```
     Give the printed line to the admin: `ALTER ROLE llm_dispatcher PASSWORD '<verifier>';`.
   - The reader's: the admin runs `\password grafana_llm_read` in psql, and the same password goes into a file on the Grafana host (step 3).
6. **The server certificate.** Give the dispatcher and Grafana the CA certificate that signed it (or the server certificate itself if it is
   self-signed). `verify-full` (the host name is checked) needs the name in the certificate's subject alternative names; with `verify-ca`
   only the chain is checked. Never use `disable` or `allow`: the tools refuse them.

## 2. The dispatcher

With the installer (`deploy/install-localworker.sh`, see "With the audit log" in `docs/install.md`), set in `/etc/axiworker/axiworker.conf`:

```
AUDIT=yes
AUDIT_HOST=192.0.2.10        # an IP address: the unit allows no DNS lookup and lets the service reach this one address
AUDIT_REQUEST_LOG=yes        # also one row per request (part 4 of the schema must be applied first)
```

and put the two root-only files in `DISPATCHER_CONF_DIR` (default `/etc/axiworker/dispatcher`): `dispatcher-pg.pass` (step 1.5) and the server
CA as `db-ca.crt` (`sudo install -m 0600 -o root -g root ca.crt /etc/axiworker/dispatcher/db-ca.crt`). Then run the installer, dry run first.
`deploy/axiworker.conf.example` lists every audit key. An existing `config.json` is kept, so add the block yourself or use `--replace-config`.

Without the installer, put an `audit` block in the dispatcher config (`dispatcher/config.example.json` has all of it):

| Key | Meaning |
|---|---|
| `enabled` | `true` turns the audit log on (psycopg is needed only then) |
| `host`, `port`, `dbname`, `user` | the database and the writer login (`llm_dispatcher` on `llm_dispatcher`) |
| `password_file` | the writer's password, first line; with systemd `${CREDENTIALS_DIRECTORY}/dispatcher-pg.pass` |
| `sslmode`, `sslrootcert` | `require`, `verify-ca` or `verify-full` and the CA file (`${CREDENTIALS_DIRECTORY}/db-ca.crt`) |
| `spool` | directory for rows while the database is down (`${STATE_DIRECTORY}/spool`, mode 0700) |
| `request_log` | `true` also writes `dispatcher.request_log`; `request_log_rate_per_min` (600) is its own budget per key file |
| `key_rate_per_min`, `buffer_max`, `batch_rows`, `flush_interval_s`, `spool_max_bytes`, `connect_timeout_s`, `write_timeout_s`, `probe_interval_s`, `max_backoff_s` | tuning, see `dispatcher/README.md`, "Audit log" |

Restart and read the journal: `sudo systemctl restart dispatcher; journalctl -u dispatcher -n 20` must say `audit database reachable`.
`--check-config` (the unit runs it before every start) reads the password file and the spool directory and refuses a bad setting.

## 3. Grafana

On the Grafana host three things must exist: the datasource file, the reader's password file and the CA file; the dashboards go with them.
`grafana/deploy/deploy-grafana.sh` does it, here or over SSH, and keeps a backup of everything it replaces.

```
# on the Grafana host, as root; the password and the CA come from files you hand over
sudo bash grafana/deploy/deploy-grafana.sh --pg-url db.example.com:5432 \
  --pg-password-file /root/reader.pass --ca-file /root/db-ca.crt --pg-sslmode verify-full --dry-run
sudo bash grafana/deploy/deploy-grafana.sh --pg-url db.example.com:5432 \
  --pg-password-file /root/reader.pass --ca-file /root/db-ca.crt --health-url http://127.0.0.1:3000/api/health

# from another machine (needs ssh and tar here, and root or sudo on the Grafana host)
bash grafana/deploy/deploy-grafana.sh --ssh-target admin@grafana.example.com --pg-url db.example.com:5432 \
  --pg-password-file ./reader.pass --ca-file ./db-ca.crt
```

What it does, in order: renders `grafana/provisioning/datasource-localworker-pg.yaml` with your values, checks the CA file holds no private key,
checks both dashboards point at the datasource uids you use, copies the datasource file (0640), the password (0640) and the CA (0644)
as `root:grafana`, installs the dashboard provider and the two dashboards, restarts Grafana (`--reload-cmd`, default
`systemctl restart grafana-server`), waits for `--health-url` and **rolls back by itself** if the restart or the health check fails.
Files that are already identical are left alone; a second run changes nothing and does not restart Grafana.

- Undo a run: `sudo bash grafana/deploy/deploy-grafana.sh --rollback /var/backups/axiworker/grafana/deploy-<time>` (the path is printed at the end).
- Every option can live in a file instead, `~/.config/axiworker/grafana-deploy.conf` or `/etc/axiworker/grafana-deploy.conf` (`KEY=VALUE`, the
  option names in capitals: `PG_URL=db.example.com:5432`, `HEALTH_URL=...`; no secrets in it, only paths), or in the environment as
  `AXIWORKER_GRAFANA_<NAME>`. Order: option, environment, file, default. `--help` lists them all.
- Your own Prometheus datasource uid? Pass `--prom-uid` and omit `--prom-url`. To provision a Prometheus datasource too, give `--prom-url`.
- **Dashboards through the Grafana HTTP API** instead of files (for example Grafana Cloud or a host you cannot write to): create a
  service-account token with the Editor role, put it in a file (one line, mode 0600), and add
  `--dashboards-mode api --api-url https://grafana.example.com --api-token-file /path/to/token`. The token is sent in a header and never printed;
  the dashboards that are replaced are saved under `~/.local/state/axiworker/grafana-backup/<time>/` and `--rollback-api <that folder>` puts them back.
  The datasource itself is still a provisioning file (`--skip-datasources` leaves it out when you manage it elsewhere).
- Check by hand that Grafana reads the file: **Connections > Data sources > Local worker requests (PostgreSQL) > Save & test** says "Database
  Connection OK". If you provisioned by hand, the examples in `grafana/provisioning/` say where each file goes.

The datasource uid is `axiworker-pg` and the dashboard expects exactly that uid; to use another one, pass `--pg-uid` and generate the
dashboard with the same `--pg-uid` (`grafana/README.md`).

## 4. Verify: one row per request

`dispatcher/tools/check_request_log.py` sends N small requests through the queue and compares the rows with what the dispatcher answered
(exactly one row per request, outcome `served`, status 200, `waited_ms` equal to the `X-Dispatcher-Wait-Ms` header, `ran_ms` above 0,
`total_ms = waited_ms + ran_ms`, token counts above 0, prefill and decode speed above 0, no row that it did not send). It changes nothing but
the N requests (a few tokens each), opens the database read-only, and never prints a key or a password.

```
# reader settings in a file (JSON; keys starting with _ are comments); the password stays in its own file
cat > /root/reader.json <<'JSON'
{"host": "db.example.com", "port": 5432, "dbname": "llm_dispatcher", "user": "grafana_llm_read",
 "password_file": "/root/reader.pass", "sslmode": "verify-full", "sslrootcert": "/root/db-ca.crt"}
JSON
/usr/bin/python3 -I dispatcher/tools/check_request_log.py --key-file /etc/localworker/key --db-config /root/reader.json -n 10 -v
```

It prints `OK: 10 of 10 requests served; 10 rows in dispatcher.request_log` and exits 0, or a `PROBLEM` line per defect and exits 1; exit 2 means
it could not run (bad settings, the dispatcher or the database unreachable). `--stream` tests streamed answers, `--json` prints one JSON object.
It needs a login that can SELECT: the dispatcher's own writer cannot, and the tool says so. Where only the dispatcher machine is at hand, use
`--metrics-only`: it checks that `dispatcher_audit_events_logged_total` grew by N, that nothing was rejected, dropped or missing its timings,
and that `dispatcher_audit_db_up` is 1. That proves the dispatcher wrote the rows, not that Grafana can read them.

By hand, as the reader:

```
psql "host=db.example.com dbname=llm_dispatcher user=grafana_llm_read sslmode=verify-full sslrootcert=/root/db-ca.crt" \
  -c "select ts, client_id, queue, outcome, waited_ms, ran_ms, prompt_tokens, completion_tokens, round(decode_tps) as decode_tps
      from dispatcher.request_log order by ts desc limit 10"
```

Then open the dashboard "Local worker: every request": with a session working, the panels fill within a minute (the rows arrive about one
second after a request ends; `logged_at - ts` is larger than that only for rows that waited in the spool).

## 5. Operate

- **Retention.** Nothing deletes old rows. As the owner role or a superuser, for example monthly:
  `DELETE FROM dispatcher.request_log WHERE ts < now() - interval '90 days';` (in slices for a large backlog, see the end of `schema.sql`).
  `request_events` grows far more slowly.
- **Rotate the writer's password:** move the old password file away (`pg_secret.py` makes a new password only when the file does not exist) and
  run it again, give the printed verifier to the admin (`ALTER ROLE llm_dispatcher PASSWORD '<new verifier>'`), then `sudo systemctl restart dispatcher`.
- **Rotate the reader's password:** `\password grafana_llm_read`, then run `deploy-grafana.sh` again with `--pg-password-file` pointing at the
  new password; it keeps the old file in its backup folder and restarts Grafana.
- **Rotate the database CA or the server certificate:** replace `db-ca.crt` on the dispatcher machine (and restart `dispatcher`) and on the
  Grafana host (`--ca-file`). Until then rows wait in the spool and the dashboard shows no new data.
- **Alerts.** `prometheus/rules/localworker.yml` covers the queue and the model. For the database watch `dispatcher_audit_db_up == 0` for a few
  minutes and `rate(dispatcher_audit_events_dropped_total[5m]) > 0` (rows lost because the buffer or the spool was full).

## 6. Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| No rows at all, the journal says `audit database reachable` | `audit.request_log` is false | set `request_log: true` (or `AUDIT_REQUEST_LOG=yes`) and restart `dispatcher` |
| `dispatcher_audit_events_rejected_total` grows | `dispatcher.request_log` does not exist (part 4 not applied), or a value broke a CHECK | apply `dispatcher/schema.sql`; the error line in the journal names the cause |
| `dispatcher_audit_db_up` is 0, `dispatcher_audit_events_spooled` grows | the database is unreachable from the dispatcher: network, `pg_hba.conf`, a wrong password, a TLS problem | `journalctl -u dispatcher`; test with `psql` from the dispatcher machine; the rows are safe in the spool and are replayed |
| The journal says `certificate verify failed` | `db-ca.crt` is not the CA of the server certificate, or the certificate was renewed | install the right CA file and restart; with `verify-full` the host name must be in the certificate |
| The service cannot reach the database but `psql` can | the unit's address filter lets one IP through and no DNS | use the IP in `AUDIT_HOST` / `audit.host` and the same IP in `IPAddressAllow=` |
| `permission denied for table request_log` | a login without the read role, or the dispatcher's writer used for SELECT | use `grafana_llm_read` (member of `llm_dispatcher_read`); re-run `schema.sql` |
| `check_request_log.py` says `N rows ... expected 1` | the rows are late (database slow, spool replay) or `request_log` is off | raise `--wait`; look at `dispatcher_audit_events_spooled` |
| `check_request_log.py` says `decode_tps is None` | the model server sends no `timings` (an old llama.cpp) | `dispatcher_timings_missing_total` counts it; the token counts then come from `usage` and the speeds stay empty |
| Grafana: `pq: password authentication failed` | the password file differs from the role's password | run `\password grafana_llm_read` again and deploy the same password |
| Grafana: `x509: certificate signed by unknown authority` | `axiworker-pg-ca.crt` is not the server's CA | `deploy-grafana.sh --ca-file ...` |
| Grafana: `pq: SSL is not enabled on the server` | `ssl = off` on PostgreSQL (the datasource requires TLS) | turn it on (step 1.1) |
| Grafana: `Datasource ... was not found` in a panel | the dashboard's uid differs from the datasource's | same `--pg-uid` for the datasource and the dashboard generator |
| Panels empty, test is OK | the time range has no requests, or a variable (`client`, `queue`) filters everything out | widen the range, set the variables to All |
| `too many connections for role "grafana_llm_read"` | more than 5 sessions (the datasource keeps at most 4) | do not raise the datasource's connection limits above the role's limit |
