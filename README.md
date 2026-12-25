# redadm-computers

Export dns names from RedADM 1.10.0

## Usage

### Login → dns_names.txt

```bash
cd ~/Projects/redadm-computers

# token from the logged-in browser tab (via browse)
./get_token.py --save-env .env

# or token from username + password (prompts for the password)
./get_token.py -u <username> --save-env .env

# password non-interactively
./get_token.py -u <username> -p <password> --save-env .env
REDADM_PASSWORD=<password> ./get_token.py -u <username> --save-env .env

# export all hosts
./redadm_computers.py --no-browser -o dns_names.txt

# result
wc -l dns_names.txt
head dns_names.txt
```

### redadm_computers.py

```bash
./redadm_computers.py
./redadm_computers.py -o dns_names.txt
./redadm_computers.py --sort -o dns_names.txt
./redadm_computers.py --env-file ~/.env.redadm --no-browser -o dns_names.txt
./redadm_computers.py --base-url http://<redadm-host> --access-token <token> --no-browser
./redadm_computers.py --page-size 50000 --max-page-size 500000 -o dns_names.txt
```

### get_token.py

```bash
./get_token.py
./get_token.py --field json
./get_token.py --field refresh
./get_token.py --field env
./get_token.py --save tokens.json
./get_token.py --save-env .env
./get_token.py --env-file ~/.env.redadm --field json
./get_token.py -u <username>
./get_token.py -u <username> -p <password>
./get_token.py --refresh-token <refresh-token>
```

### .env

```bash
./get_token.py --save-env .env
./redadm_computers.py --no-browser -o dns_names.txt
```

```dotenv
REDADM_URL=http://<redadm-host>
REDADM_ACCESS_TOKEN=<token>
REDADM_REFRESH_TOKEN=<refresh-token>
```

`REDADM_URL` is required (via `.env`, the environment, or `--base-url`).

### Sync to slashipam (RedOS devices)

`sync.py` logs in with username and password on every run, fetches the full computer list in
strict mode (an unconfirmed list fails the run), validates hostnames, resolves them to IPv4
through `DNS_SERVER`, and replaces `redos_devices` in the shared slashipam database in one
transaction. A run with no hosts or fewer than `MIN_HOST_RATIO` of the last good run is rejected
and the previous table is kept. The last good run and last error are recorded in
`redos_export_status`.

```dotenv
REDADM_URL=http://<redadm-host>
REDADM_USERNAME=<username>
REDADM_PASSWORD=<password>
DNS_SERVER=<dns-server-ip>
IPAM_DB=/data/ipam.db
EXPORT_INTERVAL_SECONDS=43200
MIN_HOST_RATIO=0.5
IPAM_VOLUME=slashipam-dev_ipam-data
```

```bash
cp .env.example .env          # fill in the values
docker compose up -d --build  # runs once at start, then every EXPORT_INTERVAL_SECONDS
# or locally, once:
python3 sync.py --once
```

### Tests

```bash
python3 -m unittest discover -s tests -v
```
