# Runtime base image for the Work Items API and worker

Decided 2026-12-16.

## Choice

Both runtime stages use the same `alpine:3.25` image (3.25.1), pinned by multi-platform index digest. The build
installs no packages, so the runtime contents change only when the digest in the Dockerfiles changes.

## Why

The release gate (`tools/delivery-image-gate`, HIGH and CRITICAL) rejected the previous `alpine:3.22` base for
CVE-2026-107494, CVE-2026-124709 and CVE-2026-140044 in OpenSSL and BusyBox. On 2026-12-16:

| Option | Result |
|---|---|
| Current `alpine:3.22`, `3.23`, `3.24` images | Each failed the gate with the same findings |
| Same base plus `apk upgrade` or pinned `apk add` | Fixed packages existed, but builds would depend on a mutable repository, which also drops old versions |
| `alpine:3.25.1` | Passed, with no finding at any severity |
| Distroless or `scratch` | Removes `wget`, which the API health check uses; a larger change than needed |

The scanner does cover Alpine 3.25: a control with old 3.25 package versions reported the three CVEs above.

## Known residual

Alpine lists CVE-2026-38753 (BusyBox `awk` use-after-free; MITRE rates it MEDIUM, CISA HIGH) as fixed in
`busybox 1.38.0-r10`. The pinned image carries `r9`, and the scanner did not report it. Neither service runs `awk`.
Move to the next 3.25 image that carries `r10` or later.

## Reproducibility

Two uncached builds on one machine gave bit-identical Go binaries and identical file contents, modes and owners.
Image IDs differ because of timestamps. `adduser` records the current day, so builds on different days also differ in
`/etc/shadow`. The `docker/dockerfile:1` frontend tag is not pinned. The scanner's database changes daily, so a pass
is true for the day it ran.

## Updating

1. `docker buildx imagetools inspect alpine:<version>` and copy the index digest into both Dockerfiles.
2. Build both images and run `tools/delivery-image-gate` on each.
3. Run `python3 scripts/test-go-toolchain-alignment.py`.

## Backlog: the migrate image

`tools/migrate/Dockerfile` is not one of the two release images, the hosted pipeline does not scan it, and this change
leaves it as it was. The same gate rejected a local build of it on 2026-12-16: 19 findings, all HIGH, 14 distinct CVEs.

| Where | Installed | CVEs | Fixed in |
|---|---|---|---|
| Go standard library in `migrate` | 1.27.1 | 9: CVE-2026-78667, -78669, -97031, -97044, -97047, -97048, -97049, -97053, -111943 | Go 1.27.5 covers all |
| `libssl3`, `libcrypto3` | 3.5.8-r0 | CVE-2026-107494, -124709 | 3.5.10-r0 |
| `busybox`, `busybox-binsh`, `ssl_client` | 1.37.0-r20 | CVE-2026-140044 | 1.37.0-r21 |
| `musl`, `musl-utils` | 1.2.5-r12 | CVE-2026-107891 | 1.2.5-r13 |
| `zlib` | 1.3.2-r0 | CVE-2026-85091 | 1.3.2-r1 |

Likely remedy, not yet tried: the same builder and runtime pins as the two services, then gate it in CI.
