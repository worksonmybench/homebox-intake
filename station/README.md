# Photo station capture service

Runs on the station's Raspberry Pi 5 (Pi HQ camera). Intake calls it when you tap
**Shoot overhead** on a container's capture page; the photo comes back in the reply and
intake files it into that container's job. The Pi never calls intake and holds no keys.

Running on my station's Pi since 2026-11-30 as a user service. Full-resolution shots (4056×3040) work, from the Pi itself and from the intake
container. Locked 2026-12-01 under the two LED bars with the lens a little wider than f/8:
`STATION_EXPOSURE_US=440000`, `STATION_GAIN=1.44`, `STATION_AWB_RED=2.71`,
`STATION_AWB_BLUE=1.79`. At f/4 and wider this lens cannot hold the centre and the corners
in focus together; at f/8 both are sharp; slightly wider keeps the centre crisp with softer but readable
corners and 2.5x the light. A shot takes about a
second. Redo these if the lights, aperture or camera height change.

## Camera setup (Arducam IMX477 on a Pi 5)

The Arducam HQ camera is not found by auto-detect on the Pi 5. In
`/boot/firmware/config.txt`, replace `camera_auto_detect=1` with:

```
camera_auto_detect=0
dtoverlay=imx477
```

That uses the port marked `1` (`dtoverlay=imx477,cam0` for port `0`). Cable contacts face
the Ethernet jack on the Pi and the circuit board on the camera. After a reboot,
`rpicam-hello --list-cameras` must list `imx477` or the service will not start.

## Install on the Pi

```bash
sudo apt install -y python3-picamera2
sudo install -D capture_server.py /opt/station/capture_server.py
sudo install -m 644 station-capture.env.example /etc/default/station-capture
sudo install -m 644 station-capture.service /etc/systemd/system/station-capture.service
sudo systemctl daemon-reload
sudo systemctl enable --now station-capture
```

Set `User=` in the unit to the Pi's login user (it needs the `video` group).

### Without sudo (how the station Pi is set up, 2026-11-30)

As the login user, as a user service that starts at boot (`enable-linger`):

```bash
mkdir -p ~/station ~/.config/systemd/user
install -m 644 capture_server.py ~/station/capture_server.py
install -m 644 station-capture.env.example ~/.config/station-capture.env
install -m 644 station-capture.user.service ~/.config/systemd/user/station-capture.service
loginctl enable-linger
systemctl --user daemon-reload && systemctl --user enable --now station-capture
```

Settings then live in `~/.config/station-capture.env`; restart with
`systemctl --user restart station-capture`, logs with `journalctl --user -u station-capture`.

## Check it

- `http://<pi>:8096/preview.jpg` in a browser shows a live shot: use it for framing while
  tuning the camera height.
- `http://<pi>:8096/healthz` shows whether exposure is locked and what the last shot used.

## Lock exposure and white balance

1. With the lights on and the empty mat in place, open `/preview.jpg`, then `/healthz`.
2. Copy `ExposureTime`, `AnalogueGain` and the two `ColourGains` (red, blue) from `"last"`
   into `/etc/default/station-capture`.
3. `sudo systemctl restart station-capture`; `/healthz` should now say `"locked": true`.

## Point intake at it

Give the Pi a fixed address (DHCP reservation, plus a local DNS name if you like), then set
in intake's `.env` on the Docker host and redeploy:

```
INTAKE_STATION_URL=http://<pi>:8096
```

Without that setting the capture page has no "Shoot overhead" button.

The service has no login: anyone on the LAN can take a picture of the mat. Keep it LAN only.

## Reference shot

`reference/empty-mat-2026-12-01.jpg` is the empty mat with the four markers attached, at the
locked settings above; `reference/markers-2026-12-01.json` has each marker's pixel position
in it. Markers as the camera sees them: 100 top-left, 101 top-right, 102 bottom-right,
103 bottom-left. Scale is about 4.9 px/mm, about 2.6% larger at the top than the bottom
(a camera tilt of roughly 3 degrees), which the marker-based straightening absorbs. Retake
both if a marker, the camera or the lens is moved.

## Marker layout

Intake finds items in a station shot from `intake/station_layout.json`: where each marker
sits on the mat, in mm. Regenerate it whenever a marker, the camera or the lens moves, from
a fresh shot of the empty mat:

```bash
uv run --with scipy python scripts/make_station_layout.py station/reference/empty-mat-2026-12-01.jpg --top-mm 750.9
```

`--top-mm` is the taped centre-to-centre distance between markers 100 and 101 (29 9/16 in,
measured 2026-12-01); without it sizes come out about 2.5% long. Then redeploy intake.
