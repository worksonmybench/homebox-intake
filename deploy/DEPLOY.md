# Deploying

How I run this at home: one Docker host on the LAN, an nginx reverse proxy in front (Nginx
Proxy Manager), a local DNS server for the names, and a backup host reached over SSH. Treat it
as a worked example. Every address and name below is a placeholder:

| Placeholder | Stands for |
| --- | --- |
| `192.0.2.10` | the Docker host |
| `192.0.2.20` | the backup host |
| `192.0.2.30` | the reverse proxy |
| `homebox.example.test` | Homebox's name on your LAN |
| `inv.example.test` | intake's name on your LAN, printed on every label |

My Docker is the snap, which shapes a few things: units need `/snap/bin` on `PATH`, build
contexts and bind mounts can't live in `/tmp` or dot-directories, and `no-new-privileges`
must stay off. With Docker from apt, those quirks don't apply and the scripts still work.

If you pipe a script into a shell on stdin (`bash -s`), anything in it that reads stdin
(`ssh`, `restore-test.sh`, `docker compose run`) swallows the rest of the script: give those
`</dev/null`.

## 1. Homebox

Done when: you can log in from the phone, upload a photo, and last night's backup has been
restore-tested.

- [ ] Clone this repo on the Docker host as `~/homebox-intake`.
- [ ] First start. Creates `~/homebox` (the directory name sets the volume name
      `homebox_homebox-data`, which the backup unit expects), generates the API key pepper
      into `~/homebox/.env`, starts Homebox with registration on and waits for it to answer:

```bash
~/homebox-intake/deploy/homebox/install.sh
```

- [ ] Local DNS: `homebox.example.test` → the reverse proxy.
- [ ] Reverse proxy: `homebox.example.test` → `http://192.0.2.10:7745`, websockets on, and
      for nginx `client_max_body_size 50m;`.
- [ ] Open Homebox and register your account. Then turn registration off and check the
      Register button is gone:

```bash
~/homebox-intake/deploy/homebox/install.sh --lock
```

- [ ] Phone: upload a full-size photo to any item to prove the 50 MB path through the proxy.
      On Android, Private DNS has to be off or automatic for local names to resolve.
- [ ] Build the location tree for where containers live (`Garage → Rack → …`). Labelled
      containers are created by intake.
- [ ] API key for intake: Profile → API keys → create `intake` with an expiry years out
      (the default is 30 days). Keep the token for step 2.
- [ ] Optional: only the proxy and intake may reach `:7745`. Do this after intake is up.
      Set `PROXY_IP` in `deploy/homebox/homebox-firewall.sh`, fix the path in the unit, then:

```bash
sudo cp ~/homebox-intake/deploy/systemd/homebox-firewall.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now homebox-firewall.service
```

### Backups

`deploy/volume-backup.sh` snapshots the SQLite database with SQLite's backup API, checks its
integrity, rsyncs the attachment files, keeps dated database copies for 30 days and can
report to a Prometheus Pushgateway.

- [ ] Edit the two `*-backup.service` units: `DEST` (an rsync target, `user@host:/path`),
      `COMPOSE_FILE`, and `Environment=SSH_KEY=` / `PUSHGATEWAY=` if the defaults in the
      script don't suit (`PUSHGATEWAY=` empty turns reporting off).
- [ ] Install the script and units (as root):

```bash
install -m 755 deploy/volume-backup.sh /usr/local/bin/volume-backup.sh && cp deploy/systemd/*-backup.* /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now homebox-backup.timer
```

- [ ] Run one by hand and read the result:

```bash
systemctl start homebox-backup.service; journalctl -u homebox-backup.service -n 20 --no-pager
```

- [ ] Restore test (as root, with `SRC` set to the same target). Starts the newest backup in
      a scratch container on `127.0.0.1:17745`, prints integrity and row counts, touches
      nothing live:

```bash
sh deploy/restore-test.sh
```

## 2. Intake

Done when: you scan a label, shoot a container with the phone, approve the draft, and the
items show up in Homebox search.

- [ ] `.env`:

```bash
cd ~/homebox-intake && cp .env.example .env && chmod 600 .env
```

      Fill in `HOMEBOX_URL`, `HOMEBOX_PUBLIC_URL`, `HOMEBOX_API_KEY` (from step 1),
      `INTAKE_PUBLIC_URL` and `ANTHROPIC_API_KEY`.
- [ ] Deploy. This runs the test suite inside the image first and stops if a test fails:

```bash
cd ~/homebox-intake && ./deploy/update.sh --no-pull
```

- [ ] Local DNS: `inv.example.test` → the reverse proxy.
- [ ] Reverse proxy: `inv.example.test` → `http://192.0.2.10:8095`, with:

```
client_max_body_size 50m;
proxy_read_timeout 120s;
```

      No access list: the phone's camera app opens label URLs and a login prompt there gets
      in the way. **Keep it LAN only.** Intake has no login and holds two API keys; never
      put it behind a public tunnel or port forward.
- [ ] From the phone: open intake, type `1`, create `B001`, shoot a real box, approve. This
      is the first real call to the vision API, so check the draft carefully and look at
      `docker logs homebox-intake` if it fails.
- [ ] Backups: `systemctl enable --now homebox-intake-backup.timer`, run it once by hand.
- [ ] Later updates: `cd ~/homebox-intake && ./deploy/update.sh`.

### In-page camera (optional, needs https)

A phone's browser only lets a page use the camera on https. With it, "Take photo" and
"Close-up" are a viewfinder in the page (one tap per photo, nothing saved on the phone) and
`/scan` reads label QR codes. Still LAN only: no public DNS record, no tunnel.

- [ ] Reverse proxy: a host on a domain you own, `inv.<your domain>` →
      `http://192.0.2.10:8095`, same nginx settings as above, with a Let's Encrypt
      certificate by DNS challenge (so nothing has to be reachable from outside) and
      Force SSL on.
- [ ] Local DNS: `inv.<your domain>` → the reverse proxy. If you run two DNS servers, check
      both have the record before blaming the phone.
- [ ] `.env`: `INTAKE_SECURE_URL=https://inv.<your domain>`, then
      `./deploy/update.sh --no-pull`. `INTAKE_PUBLIC_URL` stays as printed on the labels;
      pages opened there are redirected.
- [ ] Phone: open `https://inv.<your domain>/scan`, allow the camera once, add the page to
      the home screen.

## 3. Labels

- [ ] `http://inv.example.test/labels.csv?from=1&to=60` gives `id,number,url` rows (`B001`,
      `001`, `http://inv.example.test/l/001`). Add `&kind=D` or `&kind=S` for drawers and
      shelves.
- [ ] Brother P-touch Editor: a 24 mm tape template with a QR code (about 18 mm) bound to
      `url` and large text bound to `id`. Print a strip of three and scan from 1 m before
      printing the batch.

## 4. Photo station

- [ ] On the station's Pi: install the capture service per `station/README.md`.
- [ ] Give the Pi a fixed address; check `http://<pi>:8096/preview.jpg` from another machine.
- [ ] Lock exposure and white balance once lights and camera height are final.
- [ ] Print and place the four markers, take a shot of the empty mat and write your own
      layout with `scripts/make_station_layout.py` (the shipped
      `intake/station_layout.json` describes my mat, not yours).
- [ ] `.env`: `INTAKE_STATION_URL=http://<pi>:8096`, then `./deploy/update.sh --no-pull`.
      If the Pi is on another network segment, the Docker host needs to reach it on TCP 8096;
      the Pi never needs to reach anything.
- [ ] Scan a label: the capture page shows **Shoot overhead**; a shot appears as a thumbnail
      within a few seconds.
