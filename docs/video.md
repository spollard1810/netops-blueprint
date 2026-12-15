# Optional video console: Frigate

**Keep the existing AXIS recorders. Feed a separately operated Frigate instance instead of maintaining a UI fork.** The tracker is an inventory and network-health tool. A VMS manages live media and playback. An AXIS inventory export alone does not grant access to a video stream or to historical recordings.

| Product | Fit | Decision |
|---|---|---|
| [Frigate 0.18.4](https://github.com/blakeblackshear/frigate/releases/tag/v0.18.4) | [MIT](https://github.com/blakeblackshear/frigate/blob/v0.18.4/LICENSE), camera groups, live views and declarative [camera configuration](https://docs.frigate.video/configuration/cameras/) | Use upstream with a small GitOps exporter. If a fork becomes necessary retain the license, review third-party licenses and use distinct branding. |
| [ZoneMinder](https://github.com/ZoneMinder/zoneminder) | Established alternative video management system under [GPLv2](https://github.com/ZoneMinder/zoneminder/blob/master/COPYING) | Consider if already operated. Adds a second management plane; no ZoneMinder adapter in this repo. |
| [AXIS Camera Station Pro](https://www.axis.com/products/axis-camera-station-pro) | Vendor-supported AXIS recording and playback | Keep for existing recordings and device management. Not a fork target. |

## Feed reviewed cameras

1. Obtain separate authorization for live viewing. On each approved `cameras` entry set `frigate_stream_env: FRIGATE_WEST_DOCK`. Omit it to exclude a camera. Never put an RTSP URL, password or token in Git. The export will reject anything other than a unique `FRIGATE_` variable name.
2. Generate from the reviewed inventory. This command does not read secret values, call a camera, overwrite an installation or publish video.

```bash
mkdir -p artifacts
netops --inventory examples/inventory.yml frigate-export examples/cameras.yml > artifacts/config.yml
```

3. Review the diff. Stable internal key `cam_` + compact MAC, friendly label `nvr.cameraName`, group per assigned recorder. The two example inputs use `FRIGATE_LAB_ONE` and `FRIGATE_LAB_TWO`. Supply the complete approved, properly encoded stream URL at runtime through the VMS secret store. Use a dedicated viewer account. The exporter does not infer streams from PoE numbers or IP sightings.
4. Validate in a disposable directory on an isolated builder. The example uses non-routable test inputs and no network. Use only synthetic values because validation errors may print inputs. Require the success message **and** absence of validation errors or recovery-mode startup.

```bash
docker run --rm --network none --memory=2g --cpus=2 --cap-drop ALL --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -e FRIGATE_LAB_ONE=rtsp://192.0.2.1/lab -e FRIGATE_LAB_TWO=rtsp://192.0.2.2/lab \
  -v "$PWD/artifacts:/config" --entrypoint python3 \
  ghcr.io/blakeblackshear/frigate:0.18.4@sha256:8fb6d291e58e6ace8bf597a88090b54a4227f01f52573f3c7aec421e3de9821b \
  -m frigate --validate-config
```

5. Merge the generated `cameras` and `camera_groups` into an approved VMS configuration through review. Do not blindly replace existing camera definitions, recording schedules or access policies. Do not reconcile removals automatically. Keep Frigate on a separate host: [decoding continues even with detection off](https://docs.frigate.video/configuration/cameras/#setting-up-camera-inputs). The export disables detection, recording, snapshots and MQTT, but an enabled stream still processes video. Plan bandwidth, storage, retention and hardware acceleration before enabling media. No video workload belongs on the 100 GB automation VM by default.

## Access boundary

Use [Frigate authentication](https://docs.frigate.video/configuration/authentication/) on its authenticated endpoint. Do not expose internal API, stream relay or unauthenticated ports. Assign separate video-viewer permissions; do not reuse tracker cookies, OIDC client or device admin accounts. For corporate access, provision a separate Okta application and enforce the existing gateway policy **in addition to** VMS permissions. Verify signed-out, unauthorized, authorized and revoked access before providing links. No video credentials or media pass through NetOps.
