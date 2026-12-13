# SSTV station on Raspberry Pi

The dashboard captures a still image from a Hikvision NVR over RTSP and encodes it as SSTV audio for either a USB sound card or an Icom IC-9700 on the LAN. It supports Robot 36, Martin M1, Scottie S1, PD120 and PD290.

## Open the dashboard

On the `203.150.33.0/24` LAN, open the HTTP dashboard and sign in with the `sstv` account created when LAN access was enabled. This HTTP connection is unencrypted. [LAN dashboard](http://203.150.33.12:8080/)

On a network that can reach router `172.16.1.102`, use the `sstv-remote` account with the forwarded ports. The HTTPS endpoint uses a locally issued certificate. Compare its SHA-256 fingerprint against the one printed during setup before signing in. [HTTP on port 335](http://172.16.1.102:335/) · [HTTPS on port 336](https://172.16.1.102:336/)

For SSH tunneling, run this in PowerShell and leave the window open.

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 8080:127.0.0.1:8080 hs8prf@203.150.33.12
```

On first connection, compare the SSH fingerprint with `SHA256:4tYLdPvGu5606HpAd691QChPXJ67MG6L3SOpVH8C5MY`. Then open the dashboard on the same computer. [Local tunnel](http://127.0.0.1:8080/)

1. On **SSTV via USB**, open **NVR credentials** and save the credentials for an account with camera access. The Pi stores them in `/var/lib/sstv/camera-auth.json`.
2. Select camera 1–8 or use **Capture** to refresh the current camera. Review the preview, choose an SSTV mode and set the output volume. The Pi retains up to 1920 × 1080 pixels from the camera and preserves the dimensions of smaller images.
3. Use **Create WAV** to test the result in a decoder before transmitting.
4. On the USB tab, **Send SSTV** keys RTS, plays the sound card audio and releases PTT. **Stop** ends the current job and releases PTT.

Select **Full resolution** for the source preview or **SSTV resolution** to see the encoded dimensions. PD120 defaults to 640 × 496. PD290 uses 800 × 616 and takes about 4 minutes 50 seconds. [PD mode specifications](https://sstv.org.uk/docs/modes/pd/)

### Scheduled transmissions

In **Transmission schedule**, select **Every N minutes** or **Daily at set times**. Daily schedules use 24-hour Bangkok time and accept entries such as `07:00, 12:00, 18:30`. The schedule saves the camera, mode and volume and captures a fresh image each time.

The two tabs have independent schedules. In **IC-9700 via LAN**, select **Read status** in USB, LSB or FM before saving the schedule. It records the radio's frequency and mode, and checks them before each transmission. Set **MOD Input** to **LAN** and turn off **Split** for the radio to transmit. The Pi runs saved schedules when the browser is closed and resumes them after a reboot. The station skips missed times, busy periods and failed captures. Use **Cancel schedule** to cancel future runs, or **Stop** to end the running job.

## Set up the Pi

Copy the project to the Pi and run `sudo bash install.sh`. The installer enables `sstv.service` at boot and preserves existing `/etc/sstv/config.toml` settings.

- For LAN access, run `sudo bash enable-lan.sh 203.150.33.12 203.150.33.0/24`. The script prints the initial web password. Check the service with `systemctl status sstv-lan`.
- For router access, run `sudo bash enable-wan.sh 203.150.33.12 172.16.1.102 335 336`. Forward TCP 335 to `203.150.33.12:80` and TCP 336 to `203.150.33.12:443`. Check the proxy with `systemctl status sstv-wan`. Public access requires an upstream public IP that forwards traffic to this router.
- If the Pi has a directly reachable public IP on TCP 80 and 443, run `sudo bash enable-wan.sh 203.150.33.12` for a renewable IP certificate. [Let's Encrypt IP certificates](https://letsencrypt.org/2026/03/11/shorter-certs-certbot/)
- Set `camera_url` to `rtsp://203.150.33.194:1024/Streaming/Channels/301` for camera 3's main stream. Channel selection preserves the `01` main-stream suffix. [Hikvision RTSP format](https://supportusa.hikvision.com/support/solutions/articles/17000129024-do-you-have-an-example-showing-the-format-for-getting-a-rtsp-stream-from-a-nvr-dvr-)
- Use `plughw:CARD=Set,DEV=0` for the installed USB sound card. If you change cards, look up the new device with `aplay -l`.
- Set `ptt_line` to `rts` for DTE DB9 pin 7 and select the adapter under **USB and COM port**. The dashboard's saved port takes priority over `ptt_port` in the configuration. The default PTT lead time is 400 ms. Verify PTT timing with a dummy load and use a PTT interface compatible with RS-232 signal levels. [FTDI DB9 pinout](https://ftdichip.com/wp-content/uploads/2023/07/DS_US232R-10_R-100-500.pdf#page=11)
- The source and SSTV images can show `callsign`, `grid_locator` and `station_location` at the lower left. This station uses `HS8PRF`, `OK03ku` and `nongchok bangkok`.

After editing the configuration, restart with `sudo systemctl restart sstv`. Check `systemctl status sstv` and `sudo journalctl -u sstv -n 50`.

### IC-9700 via LAN

Open **LAN connection**, enter the radio IP, UDP port and Network User credentials, and select **Connect**. The Pi saves the settings in `/var/lib/sstv/icom.json`. The install-time configuration can also come from `/etc/sstv/icom.json` with keys `host`, `port`, `username` and `password`, owned by root with group `sstv` and mode `0640`. **Disconnect** closes the shared connection for both tabs and persists across reboots. Leave the IP, User and Password fields blank to reconnect with saved settings.

Select **Read status** to refresh the radio controls. To change the transmit audio source, open **MOD Input** and select **DATA OFF** or **DATA**, choose the source and select **Apply MOD Input** while the radio is in RX. For SSTV over LAN, select **LAN** for the active profile and turn off Split. [Icom CI-V reference](https://www.icomfrance.com/uploads/files/produit/not-IC-9700_ENG_CI-V_3a-en.pdf#page=8)

**Radio mode** offers USB, LSB, FM, AM, CW, CW-R, RTTY, RTTY-R and D-STAR DV. Select a mode and **Apply frequency and mode** to tune the radio. SSTV sending is available in USB, LSB and FM.

Under the camera preview, select **Start receiving** in **Receive SSTV** to decode Robot 36, Martin M1, Scottie S1, PD120 and PD290 from IC-9700 LAN audio. When the Pi detects an SSTV header, the preview appears and fills in as scan lines arrive. Reception runs on the Pi between browser visits and pauses during station transmissions. The Pi saves every completed image as a full-resolution PNG in `/var/lib/sstv/received/`. Filenames include the UTC timestamp and SSTV mode. The dashboard restores the latest saved image after a restart and offers **Download PNG**. [Analog SSTV mode timings](https://sstv.org.uk/docs/modes/)

Select **Listen** to hear radio audio in the browser. Open **Volume, squelch and RF power** for the related adjustments. **Hold to transmit (PTT)** works while the button is held and the browser renews its session. Releasing it, or losing the session for about two seconds, releases PTT.

**Show Spectrum** is under **Send SSTV** in both tabs. The spectrum uses the range configured on the radio. The station meters show receive signal strength and Pi CPU temperature. In TX, the dashboard estimates Po in watts from the CI-V output meter and the rated maximum for the transmitting band. It blanks Po if the transmit band is unknown. VD and ID are PA voltage and current. [Icom meter scales](https://www.icomfrance.com/uploads/files/produit/not-IC-9700_ENG_CI-V_3a-en.pdf#page=6) · [IC-9700 band ratings](https://www.icomjapan.com/lineup/products/IC-9700/specifications/?open=4)
