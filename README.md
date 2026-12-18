<div align="center">

<img src="docs/assets/readme-banner-2.png" alt="Registreasy — self-hosted Docker image registry with push and pull users">

</div>



## Why Registreasy?

- **One container, one port, one data folder.** Back up `./data` and keep your deployment configuration and credentials with it.
- **Simple users that match how you work.** Two accounts, and exactly that much.
- **See what you have.** A web page lists tagged images by repository and previews deletes before you confirm.

| Account | Can do |
| --- | --- |
| 🔑 `push` | Read images, publish images, delete tags in the web page |
| 👀 `pull` | Read images only. Leave `PULL_PASSWORD` unset to skip it and allow anonymous pulls |

Built on the [CNCF Distribution](https://distribution.github.io/distribution/) registry behind Nginx. Works with plain `docker login`, `push`, `pull` and Compose.

## Quick start

`docker-compose.yml`:

```yaml
services:
  registreasy:
    image: ghcr.io/dellarb/registreasy:latest
    restart: unless-stopped
    ports:
      - "0.0.0.0:5000:5000"   # LAN-reachable
    environment:
      PUSH_PASSWORD: "replace-with-a-long-random-push-password"
      PULL_PASSWORD: "replace-with-a-long-random-pull-password"   # omit to allow pulls with no password
    volumes:
      - ./data:/data
```

Replace each example password with a different random secret.

```bash
docker compose up -d
```

### One-click deploy on Railway

[![Deploy on Railway](https://railway.com/button.svg)](https://railway.com/deploy/registreasy)

The [Railway template](https://railway.com/deploy/registreasy) runs `ghcr.io/dellarb/registreasy:latest` with a volume on `/data` behind Railway's HTTPS domain. `PUSH_PASSWORD` and `PULL_PASSWORD` are generated per deployment; find them in the service's variables and use the Railway domain as the registry host, with no `insecure-registries` setting.

## Push and pull

The quick start publishes port `5000` on every IPv4 interface, so other machines on a trusted LAN or VPN can reach `localhost:5000` from the machine itself, or the same port on the registry host from elsewhere. Keep the `0.0.0.0` prefix: a bare `5000:5000` also listens on IPv6, where Docker's proxy hides the client address and internet clients would pass the private-address check. To keep the registry on the host only, use `127.0.0.1:5000:5000`. To use a different host port, publish it as `0.0.0.0:<port>:5000`. With plain HTTP, add the endpoint to the client's Docker `insecure-registries` setting and restart Docker. Only the push account can publish.

```bash
docker pull alpine:3.22
docker tag alpine:3.22 localhost:5000/example/alpine:demo
docker login localhost:5000 -u push
docker push localhost:5000/example/alpine:demo
docker logout localhost:5000
docker image rm localhost:5000/example/alpine:demo

# Omit this login when PULL_PASSWORD is unset.
docker login localhost:5000 -u pull
docker pull localhost:5000/example/alpine:demo
```

Docker keeps one login per hostname, so a `docker login -u push` and a `docker login -u pull` overwrite each other. Pushing needs the push login; pulling needs whichever account your `PULL_PASSWORD` setting requires.

Replace `localhost` with the registry host's address when you work from another machine. Images are stored under the repository name you choose, here `example/alpine`.

## Web Administration

Open the web inventory at http://localhost:5000 and sign in. The pull account provides a read-only view when configured. The push account can preview and confirm tagged-image deletes.

Routine deletes leave the registry online. In **Settings**, the push user can run offline garbage collection on demand or enable a daily window. See [maintenance and recovery](docs/maintenance.md) for downtime, backups, and rollback. The registry-size card measures the on-disk total automatically when you open the inventory.

Telemetry is optional and off until a **push-account** user opts in (banner or **Settings → Privacy & Telemetry**); the pull account sees the current state and the data previews but cannot change the choice. There is also a **Feedback** button, open to either account. It is pseudonymous installation telemetry: counts and error categories only, never image names, tags or users, and you can preview exactly what each option sends and turn it off at any time. See [telemetry, privacy and feedback](docs/telemetry.md).

<div align="center">

<img src="docs/assets/inventory.png" alt="The Registreasy web inventory, showing repositories, tags, sizes and build dates" width="900">

</div>

## Advanced

**HTTPS.** By default, plain HTTP is accepted only from private addresses (loopback, 10/8, 172.16/12, 192.168/16, 169.254/16, 100.64/10 and IPv6 ULA/link-local). Keep plain HTTP on a trusted LAN or VPN. For anything public, put a TLS proxy in front, bind the registry port to loopback, set `REQUIRE_HTTPS=1`, and point `TRUSTED_PROXY` at the proxy's IP so the forwarded client address and scheme are trusted. `/healthz` remains available over plain HTTP for monitors, including when `REQUIRE_HTTPS=1`.

**Pull without a password.** Leave `PULL_PASSWORD` unset or empty. Anyone who reaches the port can pull every image. Writes and the web page still need a sign-in. Use it only on a LAN or VPN, or behind HTTPS with appropriate access controls. In this mode `GET /v2/` returns a `401` Bearer challenge that points to an anonymous token endpoint. Docker and other clients that support registry tokens pull without a login. Clients without token support treat the registry as needing credentials.

**Configuration.**

| Variable | Default | Meaning |
| --- | --- | --- |
| `PUSH_PASSWORD` | required | Push user password |
| `PULL_PASSWORD` | unset (anonymous pulls) | Pull user password; set it to require authenticated pulls |
| `PUSH_USERNAME` | `push` | Push account name (must differ from `PULL_USERNAME`) |
| `PULL_USERNAME` | `pull` | Pull account name (must differ from `PUSH_USERNAME`) |
| `BIND_ADDRESS` | `0.0.0.0` | Compose host bind address; set `127.0.0.1` to keep the registry on loopback |
| `PORT` | `5000` | Compose host port published for the registry's port `5000` |
| `REQUIRE_HTTPS` | `0` | Require HTTPS except for health checks |
| `TRUSTED_PROXY` | unset | IP address of the TLS proxy |
| `TZ` | `UTC` | Default IANA timezone for scheduled garbage collection; a timezone saved in Settings takes precedence |
| `GC_DRAIN_SECONDS` | `30` | Seconds allowed for each drain wait before garbage collection |
| `GC_TIMEOUT_SECONDS` | `900` | Seconds allowed for a garbage collection run |
| `SESSION_IDLE_SECONDS` | `1800` | Web session idle timeout |
| `SESSION_MAX_SECONDS` | `43200` | Maximum web session lifetime |
| `SESSION_LIMIT` | `1000` | Maximum signed-in sessions kept; the least recently used is dropped first |

**Build from source.** `git clone https://github.com/dellarb/registreasy.git`, set `PUSH_PASSWORD` in `.env` and optionally `PULL_PASSWORD` to require authenticated pulls, then `docker compose up -d --build`.

## Contributing and license

Pull requests welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Report vulnerabilities via [SECURITY.md](SECURITY.md). Registreasy's own code is licensed under the [AGPL-3.0](LICENSE).


## Acknowledgements

Registreasy builds on [CNCF Distribution](https://github.com/distribution/distribution), [Nginx](https://nginx.org/), [Alpine Linux](https://alpinelinux.org/), Python and [QuollCall](https://github.com/dellarb/quollcall). Thanks to the maintainers and contributors who make these projects possible. See [third-party software and licences](THIRD_PARTY_NOTICES.md) for details.


## Testing

Run `bash tests/run-tests.sh` for unit tests. Start with `tests/.test-runs/latest/failures.txt` when a check fails and read its detail log for more context. See the [contributor test instructions](CONTRIBUTING.md#project-layout-and-tests) for HTTP smoke tests and runner options.
